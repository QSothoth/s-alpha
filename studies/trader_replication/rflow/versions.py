"""Render a version table from replayed events without rewriting historical reports."""
import math
from pathlib import Path

from . import profile


def level(version, cfg, g1):
    """Read the documented level from the selection years; never decide acceptance."""
    try:
        years = [str(year) for year in cfg['selection_years']]
        rows = [version['scorecard'][cfg['capital']['acceptance_profile']][year] for year in years]
        hard = cfg['hard_lines']
        held, total = sum(row['peak_held'] for row in rows), sum(row['segments'] for row in rows)
        result = 'L1'
        if total and 2*held >= total and all(row['return'] >= hard['annual_return_min'] for row in rows):
            result = 'L2'
            behaviour = []
            for year, row in zip(years, rows):
                card = cfg['behaviour_card'][year]
                behaviour.extend((row['trades'] >= hard['min_entries_per_year'], row['win'] <= hard['max_win']))
                for key in ('win', 'payoff', 'days'):
                    target = card.get(key)
                    if target is not None and card.get('sources', {}).get(key):
                        value = row.get(key)
                        behaviour.append(value is not None and target != 0 and
                                         abs(value/target-1) <= hard['behaviour_tolerance']+1e-12)
            if all(behaviour):
                result = 'L3'
                account = []
                for year, row in zip(years, rows):
                    card = cfg['behaviour_card'][year]
                    target = card.get('return')
                    if target is not None and card.get('sources', {}).get('return'):
                        account.append(row['return'] > -1 and target > -1 and
                                       abs(math.log1p(row['return'])-math.log1p(target)) <= hard['max_log_return_gap'])
                if account and all(account):
                    result = 'L4'
        if g1 is None:
            result += '（G1 未迁入）'
        elif not isinstance(g1, dict) or g1.get('status') != 'passed':
            result += '（G1 未验证）'
        return result
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return '资料不足'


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
    lines.extend(['', '## 复刻级别（只读，不参与接受判定）', '', '| 版本 | 级别 |', '|---|---|'])
    for item in state['versions']:
        name = item['version']
        if name.startswith('v') and name[1:].isdigit():
            lines.append(f"| {name} | {level(item, cfg, state.get('g1', {}).get(name))} |")
    lines.extend(['', 'v0 的旧 G1 凭据已通过，尚未迁入本流程的事件状态；'
                  '详见[原凭据](../workflow/rounds/WF00/G1_master.json)。'
                  'L5 需要用户同意冻结和前向记录；当前没有该证据。', '', '## 工程核对（G1）', '',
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
