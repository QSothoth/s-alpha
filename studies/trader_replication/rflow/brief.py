"""Small selection-period views of the current frozen system and its history."""
import json
from collections import Counter
from pathlib import Path

from . import events, machine, profile, versions
from .adopt import ROOT, trader_paths


def state_for(trader):
    old, directory = trader_paths(trader)
    state = machine.replay(events.read(directory/'events.jsonl'))
    return old, directory, state


def ledger(state, line=None, mechanism=None, limit=5, text_limit=180, scores=None):
    rows = []
    for item in state['history']:
        if line and item.get('line') != line:
            continue
        text = str(item.get('mechanism') or '')
        if mechanism and mechanism.casefold() not in text.casefold():
            continue
        rows.append(item)
    output = [f'匹配 {len(rows)} 条，显示最近 {min(limit, len(rows))} 条。']
    for row in rows[-limit:]:
        text = str(row.get('mechanism') or '未标注')
        text = text[:text_limit] + ('…' if len(text) > text_limit else '')
        score = (scores or {}).get(row.get('id'), {}).get('match_score')
        score_text = f"完整年度口径匹配度 {versions.format_score(score)} | " if scores is not None else ''
        output.append(f"{row.get('id') or '—'} | {row.get('line') or '—'} | {row.get('verdict') or '未标注'} | "
                      f'{score_text}{text}')
    return '\n'.join(output)


def profile_view(trader, line='merge'):
    _, directory = trader_paths(trader)
    settings = profile.read(directory/'profile.json')
    capital, regime = settings['capital'], settings['regime']
    cap_name = capital['acceptance_profile']
    cap = capital['profiles'][cap_name]
    limits = {'capital_profile': cap_name,
              'capital': {k: cap[k] for k in ('initial', 'maintenance', 'margin_rate')},
              'deleverage_methods': capital['deleverage_methods'],
              'legacy_regime': {k: regime[k] for k in ('enabled', 'max_states', 'max_switches', 'max_overrides_per_line_state')},
              'legacy_regime_status': regime['calendar']['status'],
              'matching': settings.get('user', {}).get('matching'),
              'legacy_regime_accept': settings['accept']['regime']}
    return ('用户目标：' + '；'.join(item['quote'] for item in settings['goal']) + '\n' +
            '档案约束：' + json.dumps(limits, ensure_ascii=False, separators=(',', ':')) + '\n' +
            '情境画像：' + settings.get('stage', {}).get('report', '缺失') + '\n' +
            '档内用量、减仓方法、单只上限和持仓数可优化；档位、验收档和追保时点由用户定。\n' +
            '各线按完整账户匹配度择优；行情层冻结规则不变。\n')


def render(trader, line='merge', mechanism=None):
    old, directory, state = state_for(trader)
    settings = profile.read(directory/'profile.json')
    years = list(map(str, settings['selection_years']))
    version = next(v for v in state['versions'] if v['version'] == state['current_version'])
    frozen = state['components']['merge']['version']
    funnel_path = old/'frozen'/'merge'/frozen/'funnel.json'
    measured = json.loads(funnel_path.read_text()) if funnel_path.exists() else None
    cutoff = max(years)+'-12-31'
    rows = [row for row in (measured or {}).get('per_leg', []) if row['year'] in years
            and row.get('coverage', {}).get('peak_eve', '9999-12-31') <= cutoff]
    names = Counter(row['code'] for row in rows)
    anchors = Counter(row['key'].rsplit(':', 1)[0] for row in rows)
    layers = {f'L{i}': [] for i in range(7)}
    for row in rows:
        anchor = row['key'].rsplit(':', 1)[0]
        name = row['key'] if anchors[anchor] > 1 else anchor if names[row['code']] > 1 else row['code']
        layers[row['layer']].append(name)
    lines = [f"{trader}：{state['current_version']}，当前主线 {frozen}；只列选择年已完成段。"]
    if 'user' in settings:
        cfg = profile.load(directory)
        for item in state['versions']:
            if item['version'].startswith('v') and item['version'][1:].isdigit():
                selected = versions.selection_score(item, cfg, directory)
                evidence = versions.selection_account(item, cfg, directory)['annual']
                lines.append(f"{item['version']} 转正口径匹配度 {versions.format_score(selected['score'])}；"
                             f"最低年 {selected['worst_year'] or '—'}。")
                lines.extend(versions.format_year(y, row) + f"；待定 {evidence.get(y, {}).get('peak_pending', '—')} 段"
                             for y, row in selected['annual'].items())
    if measured is None:
        lines.append('当前版本没有逐段漏斗凭据，无法列出 L0–L6；下列年度覆盖使用版本选择期凭据。')
    else:
        lines.append('同名多段附首锚日，完整段表见冻结凭据。')
        lines.extend(f"{layer}（{len(keys)}）：" + ('、'.join(keys) if keys else '—')
                     for layer, keys in layers.items())
    for year in years:
        if 'user' in settings:
            current = versions.selection_account(version, cfg, directory)['annual'].get(year, {})
            lines.append(f"{year}：已完成段峰前 {current.get('peak_held', '—')}/{current.get('segments', '—')}；"
                         f"待定 {current.get('peak_pending', '—')} 段。")
            continue
        if measured is None:
            lines.append(f'{year}：缺少逐段漏斗凭据。')
            continue
        annual = measured['annual'][year]
        behaviour = annual['behaviour_gap']
        gaps = '；'.join(f"{key} {item['value']:.3g} / {item['target']:.3g}"
                        for key, item in behaviour['items'].items()
                        if item.get('value') is not None and item.get('target') is not None)
        score = version['scorecard'][settings['capital']['acceptance_profile']][year]
        lines.append(f"{year}：峰前 {annual['peak_held']}/{annual['n']}；收益 {score['return']:+.1%}；{gaps}")
    measurement = old/'rounds/WF06/measure.json'
    if measurement.exists():
        cells = json.loads(measurement.read_text())['cells']
        cell_line = 'merge' if line == 'joint' else line
        cell = next((c for c in cells if c['line'] == cell_line and c['state'] == 'common'), None)
        component = state['components'].get(cell_line, {})
        if cell and cell['frozen'] == component.get('version'):
            lines.append(f"历史粗上限（WF06 既有量度，非新计算）：{cell_line} "
                         f"当前 {cell['current']}，上限 {cell['reachable_upper']}；尚需检查资金与名额约束。")
        else:
            lines.append('当前冻结版本没有可用的历史上限量度。')
    history_line = 'joint' if line == 'merge' else line
    lines.append('同线历史：' + ledger(state, history_line, mechanism, limit=3, text_limit=35))
    backlog = directory/'backlog.jsonl'
    if backlog.exists():
        items = (json.loads(row) for row in backlog.read_text(encoding='utf-8').splitlines() if row.strip())
        parked = [f"{row['id']} {row['direction']}" for row in items if row['status'] == 'parked'
                  and (line in ('merge', 'joint') or row['line'] == line)]
        lines.append('暂存方向：' + ('；'.join(parked) if parked else '—'))
    return '\n'.join(lines)+'\n'


def design_sources():
    return [ROOT/'AGENTS.md', ROOT/'studies/AGENTS.md', ROOT/'skills/trader-replication/SKILL.md',
            ROOT/'skills/trader-replication/references/RULES_CORE_CN.md',
            Path(__file__).parent/'cards/design.md', ROOT/'studies/martin_luk/notes/RULES_CN.md']
