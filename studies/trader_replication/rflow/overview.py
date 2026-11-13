"""Render a trader's evidence and enforce its freshness before a new round."""
import hashlib
import json
import math
from pathlib import Path
import re

from . import events, layers, machine, profile, scoring

NAMES = {'A': '覆盖漏斗', 'B': '收益差距归因', 'C': '逐笔画像对照',
         'D': '原话对照表', 'E': '分层上限', 'F': '试过什么', 'G': '未解问题清单'}
MARKER = '<!-- rflow-overview: '


def state(directory):
    return machine.replay(events.read(Path(directory) / 'events.jsonl'))


def identity(current):
    """Ignore an in-progress round, but invalidate on every recorded outcome or decision."""
    relevant = {'version': current.get('current_version'),
                'components': {k: v.get('version') for k, v in current.get('components', {}).items()},
                'history': current.get('history', []), 'decisions': current.get('decisions', {}),
                'approvals': current.get('approvals', {}),
                'matching_standard': scoring.MATCHING_STANDARD,
                'standard_change': (current.get('standard_changes') or [{}])[-1].get('to')}
    return hashlib.sha256(json.dumps(relevant, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def render(current, evidence=None):
    evidence = evidence or {}
    sections = evidence.get('sections', {})
    issues = sorted(evidence.get('issues', []), key=lambda row: (-row['impact'], row['id']))
    metadata = {'identity': identity(current), 'version': current.get('current_version'),
                'diagnosis_version': evidence.get('diagnosis_version'),
                'diagnosis_evidence': evidence.get('diagnosis_evidence')}
    lines = ['# 交易员复刻全景', '',
             f"当前版本：{current.get('current_version') or '未量'}。", '',
             MARKER + json.dumps(metadata, ensure_ascii=False, sort_keys=True) + ' -->', '']
    if evidence.get('timing_layers'):
        lines += ['## 逐层时点表（选择期，报告项）', '', *layers.render(evidence['timing_layers']), '']
    for key, title in NAMES.items():
        lines += [f'## {key} {title}', '']
        if key == 'G':
            lines += ['影响分是诊断优先级的启发式排序，不是匹配度、收益预测或转正依据。', '']
            lines += [f"- [{row['id']}] {row['text']}（影响分 {row['impact']:.1f}）" for row in issues] or ['未量']
        else:
            lines += sections.get(key) or ['未量']
        lines.append('')
    text = '\n'.join(lines)
    body = re.sub(r'^<!-- rflow-overview: .+ -->\n', '', text, count=1, flags=re.M)
    metadata['body_sha256'] = hashlib.sha256(body.encode()).hexdigest()
    return re.sub(r'^<!-- rflow-overview: .+ -->$', MARKER + json.dumps(metadata, ensure_ascii=False,
                  sort_keys=True) + ' -->', text, count=1, flags=re.M)


def refresh(directory):
    directory = Path(directory)
    current = state(directory)
    cfg = profile.load(directory)
    adapter = profile.adapter(directory)
    evidence = adapter.overview(directory, current, cfg) if hasattr(adapter, 'overview') else {}
    if hasattr(adapter, 'process_evidence'):
        evidence['timing_layers'] = adapter.process_evidence(directory, current, cfg)['layers']
    path = directory/'overview-diagnosis.json'
    if path.is_file():
        apply_diagnosis(directory, current, cfg, evidence)
    text = render(current, evidence)
    target = directory / 'OVERVIEW_CN.md'
    tmp = target.with_suffix('.md.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(target)
    return target


def apply_diagnosis(directory, current, cfg, evidence):
    """Allow a separately recorded diagnosis to replace the adapter's historical one."""
    path = Path(directory)/'overview-diagnosis.json'
    sections = evidence.setdefault('sections', {})
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        source = (Path(directory)/data['source']['path']).resolve()
        if not source.is_relative_to(Path(directory).resolve()) or not source.is_file():
            raise ValueError('诊断来源缺失或越出 flow 目录')
        with source.open('rb') as stream:
            source_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
        if source_hash != data['source']['sha256']:
            raise ValueError('诊断来源摘要不符')
        years = list(map(str, cfg['selection_years']))
        if data.get('cutoff') != max(years)+'-12-31':
            raise ValueError('诊断截止日与选择年不符')
        matching = cfg.get('user', {}).get('matching', {})
        if 'coverage_min_weight' in matching and data.get('standard') != scoring.MATCHING_STANDARD:
            raise ValueError('分层诊断的匹配度标准已过期')
        labels = {'sorting': '排序', 'capacity': '名额', 'timing': '时机', 'selection': '选股'}
        rows = data['layers']
        lines = [f"分层诊断版本：{data['version']}；当前版本：{current.get('current_version')}。",
                 '| 环节 | 诊断说明 | 分数 | 分年覆盖 |', '|---|---|---:|---|']
        for key, label in labels.items():
            row = rows[key]
            score, coverage, explanation = row['score'], row['coverage'], row['description']
            if (isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or
                    not 0 <= score <= 100 or not isinstance(explanation, str) or not explanation.strip() or
                    set(coverage) != set(years)):
                raise ValueError(f'{label}诊断的分数、说明或选择年覆盖无效')
            text = []
            for year in years:
                held, total = coverage[year]['held'], coverage[year]['segments']
                if type(held) is not int or type(total) is not int or not 0 <= held <= total or total == 0:
                    raise ValueError(f'{label}诊断的 {year} 覆盖无效')
                if data.get('standard') == 'v4':
                    effective = coverage[year].get('effective_coverage')
                    full = coverage[year].get('capture_full_count')
                    if (isinstance(effective, bool) or not isinstance(effective, (int, float)) or
                            not math.isfinite(effective) or not 0 <= effective <= 1 or
                            type(full) is not int or not 0 <= full <= total):
                        raise ValueError(f'{label}诊断的 {year} 有效覆盖无效')
                    text.append(f'{year} {effective:.1%}（满分 {full}/{total}；峰前旧 {held}/{total}）')
                else:
                    text.append(f'{year} {held}/{total}')
            lines.append(f"| {label} | {explanation} | {score:.2f} | {'；'.join(text)} |")
        components = {k: v.get('version') for k, v in current.get('components', {}).items()}
        valid = data['version'] == current.get('current_version') and data['components'] == components
        if not valid:
            lines.insert(1, '**已过期**：版本或冻结组件与当前流程账不一致。')
        sections['E'] = lines
        evidence['diagnosis_version'] = data['version'] if valid else None
        evidence['diagnosis_evidence'] = [
            {'path': str(path.relative_to(directory)), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()},
            {'path': str(source.relative_to(Path(directory).resolve())), 'sha256': source_hash}]
        evidence['issues'] = [row for row in evidence.get('issues', []) if row['id'] not in ('E-missing', 'E-stale')]
        if not valid:
            evidence['issues'].append({'id': 'E-stale', 'text': '分层诊断与当前版本或组件不一致，已过期', 'impact': 20.})
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        sections['E'] = [f'未量：分层诊断凭据无效（{exc}）。']
        evidence['diagnosis_version'] = None
        evidence['diagnosis_evidence'] = None
        evidence.setdefault('issues', []).append({'id': 'E-invalid', 'text': '分层诊断凭据无效，须先修复', 'impact': 20.})


def inspect(directory, current=None):
    directory = Path(directory)
    current = current or state(directory)
    path = directory / 'OVERVIEW_CN.md'
    if not path.is_file():
        return False, '全景页未生成', set()
    text = path.read_text(encoding='utf-8')
    match = re.search(r'^<!-- rflow-overview: (.+) -->$', text, re.M)
    try:
        meta = json.loads(match.group(1)) if match else {}
    except json.JSONDecodeError:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    issues = dict(re.findall(r'^- \[([A-Za-z0-9_.-]+)\] (.*)$', text, re.M))
    body = re.sub(r'^<!-- rflow-overview: .+ -->\n', '', text, count=1, flags=re.M)
    if meta.get('body_sha256') != hashlib.sha256(body.encode()).hexdigest():
        return False, '全景页内容已改变', issues
    if meta.get('identity') != identity(current):
        return False, '全景页与流程账不一致', issues
    if meta.get('diagnosis_version') != current.get('current_version') or not meta.get('diagnosis_version'):
        return False, '分层上限未量或与当前版本不一致', issues
    evidence = meta.get('diagnosis_evidence') or []
    if isinstance(evidence, dict):
        evidence = [evidence]
    if not evidence:
        return False, '分层诊断凭据缺失', issues
    for row in evidence:
        if not isinstance(row, dict) or not isinstance(row.get('path'), str):
            return False, '分层诊断凭据无效', issues
        source = (directory / row.get('path', '')).resolve()
        if not source.is_relative_to(directory.resolve()) or not source.is_file():
            return False, '分层诊断凭据缺失', issues
        with source.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != row.get('sha256'):
            return False, '分层诊断凭据已改变', issues
    return True, '已刷新', issues


def require_current(directory, current=None):
    ok, reason, issues = inspect(directory, current)
    if not ok:
        raise ValueError(reason + '；先运行 overview 并补齐当前版本分层诊断')
    return issues


def summary(directory, current=None):
    path = Path(directory) / 'OVERVIEW_CN.md'
    ok, reason, _ = inspect(directory, current)
    lines = ['全景：' + ('已刷新' if ok else reason)]
    if path.exists():
        text = path.read_text(encoding='utf-8')
        for key, title in NAMES.items():
            match = re.search(rf'^## {key} [^\n]*\n\n(.*?)(?=\n## [A-G] |\Z)', text, re.M | re.S)
            body = match.group(1).splitlines() if match else []
            if key in ('A', 'B'):
                selected = [line for line in body if re.match(r'^\| 20\d\d', line)][:3]
            elif key == 'C':
                selected = [line for line in body if re.search(r'^\| \d{4} \| (笔数|胜率|盈亏比) \|.*超过 20%', line)][:3]
            elif key == 'D':
                selected = [line for line in body if '| 无出处 |' in line][:3]
            elif key == 'E':
                selected = [line for line in body if re.match(r'^\| (排序|名额|时机|选股) \|', line)][:4]
            elif key == 'F':
                selected = [line for line in body if re.match(r'^\| (选股|仓位市况) \|', line)][:2]
            elif key == 'G':
                selected = [line for line in body if line.startswith('- [')][:5]
            else:
                selected = [next((line for line in body if line.strip() and not line.startswith('|')), '未量')]
            if not selected:
                selected = [next((line for line in body if line.strip() and not line.startswith('|')), '未量')]
            lines.append(f'{key} {title}：' + (selected[0][:180] if selected else '未量'))
            lines.extend('  ' + line[:180] for line in selected[1:])
    lines.append(f'全景页：{path.resolve()}')
    return '\n'.join(lines)


def validate_plan(plan, issue_ids, holdout_year=None):
    links = plan.get('overview_targets')
    candidates = plan.get('candidates', {})
    if not isinstance(links, dict) or set(links) != set(candidates):
        raise ValueError('every candidate requires an overview_targets entry')
    for name, row in links.items():
        if not isinstance(row, dict) or row.get('issue') not in issue_ids:
            raise ValueError(f'{name}: overview issue does not exist')
        issue_text = issue_ids.get(row['issue'], '') if isinstance(issue_ids, dict) else ''
        values = ' '.join(str(row.get(k, '')) for k in ('metric', 'expected'))
        if ('holdout' in (row['issue']+' '+issue_text).lower() or '留出' in issue_text or
                '留出' in values or 'holdout' in values.lower() or
                (holdout_year and str(holdout_year) in values)):
            raise ValueError(f'{name}: holdout observations cannot be used to design candidates')
        if not isinstance(row.get('metric'), str) or not re.match(r'^[ABC][.:：]', row['metric']) \
                or len(row['metric'].strip()) < 4:
            raise ValueError(f'{name}: metric must name an A, B, or C measure and expected change')
        if not isinstance(row.get('expected'), str) or not re.search(r'\d', row['expected']):
            raise ValueError(f'{name}: expected must state a numeric target or change')


def leaves(node, prefix=''):
    for name, value in node.items():
        key = prefix + '.' + name if prefix else name
        if isinstance(value, dict) and value:
            yield from leaves(value, key)
        else:
            yield key


def validate_sources(plan, rules_path):
    sources = plan.get('rule_sources', {})
    diagnostic = set(plan.get('diagnostic_candidates', []))
    try:
        rules = Path(rules_path).read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        rules = []
    for name, candidate in plan.get('candidates', {}).items():
        if name in diagnostic:
            continue
        rows = sources.get(name, {}) if isinstance(sources, dict) else {}
        for component in leaves(candidate):
            source = rows.get(component, {}) if isinstance(rows, dict) else {}
            quote = source.get('quote_line') if isinstance(source, dict) else None
            practice = source.get('common_practice') if isinstance(source, dict) else None
            valid_quote = (isinstance(quote, int) and not isinstance(quote, bool) and 1 <= quote <= len(rules)
                           and rules[quote-1].startswith('|') and len(rules[quote-1].split('|')) >= 4
                           and '出处' not in rules[quote-1] and '---' not in rules[quote-1])
            valid_practice = isinstance(practice, str) and len(practice.strip()) >= 6 and practice.strip() != '无出处'
            if valid_practice and re.search(r'再平衡|rebalance|比例.*(减仓|卖回|调回)|超.{0,12}(卖回|调回)', practice, re.I):
                valid_practice = False
            if not valid_quote and not valid_practice:
                raise ValueError(f'{name}: {component} 无出处；填写原话行号或具体常见交易员做法')


def validate_checkpoint(text):
    for key in NAMES:
        match = re.search(rf'^{key}[：:][ \t]*(\S[^\r\n]*)$', text, re.M)
        if not match or match.group(1).strip() in ('待填写', '未量', '无') or match.group(1).strip().startswith('待填写'):
            raise ValueError(f'检查点须逐块回答 A–G；{key} 尚未作答')
