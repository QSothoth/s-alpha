"""Render a version table from replayed events without rewriting historical reports."""
from pathlib import Path


def render(state, path):
    lines = ['# 版本总表', '',
             '历史明细见[原版本总表](../workflow/VERSIONS_CN.md)。2024、2025 为选择年；'
             '2026 已反复查看，标为留出*，不是独立样本外。', '',
             '| 版本 | 年份 | 档位 | 收益 | 最高杠杆 | 峰前持有 |',
             '|---|---|---|---:|---:|---:|']
    for version in state['versions']:
        if not version['version'].startswith('v') or not version['version'][1:].isdigit():
            continue
        for profile in ('L1', 'L2', 'L2.8'):
            for year, row in version['scorecard'][profile].items():
                label = year + (' 留出*' if year == '2026' else '')
                lines.append(f"| {version['version']} | {label} | {profile} | {row['return']:+.1%} | "
                             f"{row['max_gross']:.2f} | {row['peak_held']}/{row['segments']} |")
    lines.extend(['', '## 工程核对（G1）', '',
                  '| 版本 | 数据 | 截断对比（含 IE47 选股上游） | 成交价 | 胜率 | 总体 |',
                  '|---|---|---|---|---|---|',
                  '| v0 | 原参考系统凭据 | 原参考系统凭据 | 原参考系统凭据 | 原参考系统凭据 | 见原记录 |'])
    for version in ('v1', 'v2'):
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
