"""Render a version table from replayed events without rewriting historical reports."""
from copy import deepcopy
from pathlib import Path

from . import profile, scoring


def account(version, cfg, directory):
    """Add the saved side counts without changing the historical version record."""
    annual = deepcopy(version['scorecard'][cfg['capital']['acceptance_profile']])
    path = Path(directory)/'score_evidence.json'
    evidence = profile.read(path).get(version['version'], {}) if path.exists() else {}
    for year, row in annual.items():
        side = evidence.get('annual', {}).get(year)
        if side and side['trades'] == row.get('trades') and 0 <= side['short'] <= side['trades']:
            row['short_share'] = side['short']/side['trades'] if side['trades'] else None
    return {'annual': annual}


def selection_account(version, cfg, directory):
    """Use only the saved selection-period coverage for promotion comparisons."""
    if 'selection_annual' in version:
        annual = deepcopy(version['selection_annual'])
    else:
        path = Path(directory)/'selection_evidence.json'
        evidence = profile.read(path) if path.exists() else {}
        cutoff = max(map(str, cfg['selection_years']))+'-12-31'
        if evidence.get('cutoff') != cutoff or evidence.get('legs_sha256') != cfg['legs']['sha256']:
            return {'annual': {}}
        held = evidence.get('versions', {}).get(version['version'], {})
        full = account(version, cfg, directory)['annual']
        annual = {}
        for year in map(str, cfg['selection_years']):
            coverage = evidence.get('annual', {}).get(year)
            if coverage is None or year not in held:
                continue
            row = {key: full[year].get(key) for key in
                   ('return', 'win', 'payoff', 'trades', 'closed', 'short_share')}
            row.update(peak_held=held[year], segments=len(coverage['segment_ids']),
                       segment_ids=coverage['segment_ids'], peak_pending=coverage['peak_pending'])
            annual[year] = row
    path = Path(directory)/'matching-v4.json'
    if path.is_file():
        evidence = profile.read(path)
        matching = cfg['user']['matching']
        if (evidence.get('cutoff') == max(map(str, cfg['selection_years']))+'-12-31' and
                evidence.get('legs_sha256') == cfg['legs']['sha256'] and
                evidence.get('coverage_min_weight') == matching.get('coverage_min_weight') and
                evidence.get('coverage_full_capture') == matching.get('coverage_full_capture')):
            saved = evidence.get('versions', {}).get(version['version'], {}).get('annual', {})
            for year, row in annual.items():
                facts = saved.get(year, {})
                if (facts.get('segment_ids') == row.get('segment_ids') and
                        facts.get('peak_pending') == row.get('peak_pending')):
                    for key in ('effective_coverage', 'capture_full_count', 'payoff_invested'):
                        if key not in row and key in facts:
                            row[key] = facts[key]
    return {'annual': annual}


def selection_score(version, cfg, directory):
    return scoring.match_score(selection_account(version, cfg, directory), cfg)


def scores(version, cfg, directory):
    """Preserve the previously reported full-period v3 summary, including holdout."""
    record = account(version, cfg, directory)
    chosen = scoring.match_score(record, cfg, standard='v3')
    holdout = scoring.match_score(record, cfg, [cfg['holdout']['year']], standard='v3')
    return chosen, holdout


def format_score(value):
    return '—' if value is None else f'{value:.1f}'


def missing_reasons(row):
    labels = {'return': '收益', 'coverage': '覆盖', 'payoff': '盈亏比', 'win': '胜率', 'short': '多空'}
    reasons = {'no_sourced_target': '本人无符合条件的出处，未计',
               'no_own_short_evidence': '本系统逐笔方向无凭据，未计',
               'missing_or_invalid_account_evidence': '本系统凭据缺失或无效，不能计分'}
    return [labels[key] + '：' + reasons[part['excluded']] for key, part in row['parts'].items()
            if part['excluded']]


def format_year(year, row):
    names = (('return', '收益'), ('coverage', '覆盖'), ('payoff', '盈亏比'),
             ('win', '胜率'), ('short', '多空'))
    parts = '、'.join(f"{label} {format_score(row['parts'][key]['score'])}" for key, label in names)
    notes = missing_reasons(row)
    return f"{year} {format_score(row['score'])}（{parts}）" + ('；' + '；'.join(notes) if notes else '')


def render(state, path):
    cfg = profile.load(Path(path).parent)
    lines = ['# 版本总表', '',
             '历史明细见[原版本总表](../workflow/VERSIONS_CN.md)。2024、2025 为选择年；'
             '2026 已反复查看，标为留出*，不是独立样本外。', '',
             '| 版本 | 年份 | 档位 | 收益 | 最高杠杆 | 峰前持有 |',
             '|---|---|---|---:|---:|---:|']
    for version in state['versions']:
        if not version['version'].startswith('v') or not version['version'][1:].isdigit():
            continue
        for leverage in ('L1', 'L2', 'L2.8'):
            for year, row in version['scorecard'][leverage].items():
                label = year + (' 留出*' if year == '2026' else '')
                lines.append(f"| {version['version']} | {label} | {leverage} | {row['return']:+.1%} | "
                             f"{row['max_gross']:.2f} | {row['peak_held']}/{row['segments']} |")
    lines.extend(['', '## 历史匹配度（L2.8，v3 完整年度段表口径）', '',
                  '分项按 0–100 报告；按档案权重加权，未计项的权重按比例分配。'
                  '保留 v3 历史口径；版本分数是选择年均值；留出*只报告。'
                  '此表仅在留出后读数，不参与转正。历史版本按当时规则接受。', '',
                  '| 版本 | 选择年均值 | 最低年 | 年份 | 年度分 | 收益 | 覆盖 | 盈亏比 | 胜率 | 多空 |',
                  '|---|---:|---|---|---:|---:|---:|---:|---:|---:|'])
    notes = []
    for item in state['versions']:
        name = item['version']
        if name.startswith('v') and name[1:].isdigit():
            if 'user' not in cfg:
                continue
            score, holdout = scores(item, cfg, Path(path).parent)
            for year, row in {**score['annual'], **holdout['annual']}.items():
                label = year + (' 留出*' if year == str(cfg['holdout']['year']) else '')
                parts = [format_score(row['parts'][key]['score']) for key in
                         ('return', 'coverage', 'payoff', 'win', 'short')]
                lines.append(f"| {name} | {format_score(score['score'])} | {score['worst_year'] or '—'} | "
                             f"{label} | {format_score(row['score'])} | " + ' | '.join(parts) + ' |')
                notes.extend(f'{name} {label} {reason}' for reason in missing_reasons(row))
    if notes:
        lines.extend(['', '未计或缺失：' + '；'.join(notes) + '。'])
    lines.extend(['', '## 匹配度（L2.8，转正口径）', '',
                  '覆盖只计选择期末已完成的段；待定段另列，不进分子和分母。'
                  f'按 {scoring.MATCHING_STANDARD} 标准计分；本表与历史完整年度口径不能互作比较基准。', '',
                  '| 版本 | 选择年均值 | 最低年 | 年份 | 年度分 | 有效覆盖均分 | 峰前持有（旧）/ 已完成 | 待定 |',
                  '|---|---:|---|---|---:|---:|---:|---:|'])
    for item in state['versions']:
        name = item['version']
        if name.startswith('v') and name[1:].isdigit() and 'user' in cfg:
            account_row = selection_account(item, cfg, Path(path).parent)
            selected = scoring.match_score(account_row, cfg)
            for year, row in selected['annual'].items():
                coverage = account_row['annual'].get(year, {})
                held, total, pending = (coverage.get(key, '—') for key in
                                        ('peak_held', 'segments', 'peak_pending'))
                effective = coverage.get('effective_coverage')
                effective = '—' if effective is None else f'{effective:.1%}'
                lines.append(f"| {name} | {format_score(selected['score'])} | {selected['worst_year'] or '—'} | {year} | "
                             f"{format_score(row['score'])} | {effective} | {held}/{total} | {pending} |")
    lines.extend(['', 'v0 的旧 G1 凭据已通过，尚未迁入本流程的事件状态；'
                  '详见[原凭据](../workflow/rounds/WF00/G1_master.json)。'
                  'L5 保留冻结加前向记录的定义，用户决定暂不开前向记录，流程没有实现 L5 判定。'
                  '本人 2024 公开多空样本少于档案下限，故不计；2026 本人收益截至 7 月。'
                  '逐笔多空计数和来源摘要见 [score_evidence.json](score_evidence.json)。', '', '## 工程核对（G1）', '',
                  '| 版本 | 数据 | 截断对比（含 IE47 选股上游） | 成交价 | 胜率 | 总体 |',
                  '|---|---|---|---|---|---|',
                  '| v0 | 原参考系统凭据 | 原参考系统凭据 | 原参考系统凭据 | 原参考系统凭据 | 见原记录 |'])
    names = [row['version'] for row in state['versions']
             if row['version'].startswith('v') and row['version'][1:].isdigit() and row['version'] != 'v0']
    for version in names:
        result = state.get('g1', {}).get(version)
        if not isinstance(result, dict):
            lines.append(f'| {version} | 待核对 | 待核对 | 待核对 | 待核对 | 未验证 |')
            continue
        checks = result['checks']
        def mark(name):
            row = checks[name]
            if row.get('status') == 'unchecked':
                return '未检查'
            return '通过' if row['ok'] else '未通过'
        fills, win = checks['fills'], checks['win_rate']
        rate = '—' if win['win'] is None else f"{win['win']:.2%}"
        lines.append(f"| {version} | {mark('data')} | {mark('lookahead')} | "
                     f"{mark('fills')}（{fills['executions']} 次，异常 {fills['n_bad']}） | "
                     f"{mark('win_rate')}（{rate}，已平 {win['trades']} 笔） | "
                     f"{'通过' if result['status'] == 'passed' else '未验证'} |")
    lines.extend(['', 'G1 明细见 [G1.json](G1.json)。截断发生在前复权之后，'
                  '无法验证后续公司行动对历史复权价的影响。名单为快照，期间退市股不在内。', ''])
    Path(path).write_text('\n'.join(lines), encoding='utf-8')
