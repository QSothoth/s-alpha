"""Render the PS1 evidence, aligned with the locked selection-period gates."""
from statistics import fmean

from .gt1 import BASES, paired_stats
from .gt1_report import candidate_stats, comparison_table, likeness_table, mean, metric_label, table, taste_table
from .guard import install_guard, preflight_check, read_json
from .ps1 import MODES, PS1, STRESSES


def join(values):
    return '/'.join(map(str, values))


def pct(value):
    return '—' if value is None else f'{value:+.2%}'


def state_table(cases, preflight):
    result = []
    for case in cases:
        level, mode = case['level'], case['mode']
        stat = preflight[f'{mode} {level}']
        row = case['rows'][0]['ps1']
        result.append((mode, level, join(stat['days']), stat['switches'], f'{stat["mean_run"]:.2f}',
                       join(len(s['signal_days']) for s in stat['signals']),
                       join(len(s['touched']) for s in stat['signals']), len(stat['weakened']),
                       len(stat['defensive_weakened']), row['confirmations'], row['unlocks'],
                       '止步' if stat['stop'] else '通过'))
    return table(('候选', '杠杆', 'S1–S4 天数', '切换', '平均连续天数', '首半段信号日', '信号覆盖段',
                  '削弱段', 'S3/S4 削弱段', '+1R 确认', '反馈升档天数', '预检'), result)


def right_tail(cases, bases):
    result = []
    for case in cases:
        rows = case['rows']
        refs = [bases[case['level']][str(row['seed'])] for row in rows]
        candidate, reference = [fmean(sum(w['pnl'] for w in r['taste']) for r in group) for group in (rows, refs)]
        avg_win = mean(rows, ('trade_stats', 'mean_win')) / mean(refs, ('trade_stats', 'mean_win'))
        stats = candidate_stats(case)
        retention = stats['compound']['candidate']/stats['compound']['reference']
        tail = [(mean(rows, ('ps1', 'annual_tail', year, key))) for year in ('2024', '2025')
                for key in ('top3_net_share', 'return_without_max')]
        result.append((case['mode'], case['level'], len(rows), f'{retention:.2%}', f'{candidate/reference:.2%}',
                       f'{avg_win:.2%}', *(pct(x) for x in tail)))
    return table(('候选', '杠杆', '种子数', '两年收益保留', '前三赢家净利保留', '平均赢保留',
                  '2024 前三 / 净利润', '2024 去最大笔后', '2025 前三 / 净利润', '2025 去最大笔后'), result)


def timing_table(labels, groups, available):
    results = []
    for label, group in zip(labels, groups, strict=True):
        signal = available.get(label)
        timely = fmean(sum(r['timely'] for r in row['segments'].values()) for row in group)
        weighted = fmean(sum(r['max_weight'] >= .1 for r in row['captures'].values()) for row in group)
        half = mean(group, ('summary', 'half'))
        money = mean(group, ('summary', 'money_share'))
        results.append((label, len(group), 28, signal if signal is not None else '—',
                        f'{timely:.2f}', f'{weighted:.2f}', f'{half:.2f}', f'{money:.2%}'))
    return table(('配置', '种子数', '公开段数', '首半段可触发段（种子 0）', '首半段成交',
                  '触及 10% 权重', '捕获至少半段', '资金在公开段'), results)


def monthly_tables(cases, preflight, base_monthly):
    lines = ['## 2024–25 逐月状态与盈亏', '',
             '种子 0。各状态的盈亏按当日收盘净值差除以月初净值归属，四态之和等于当月净收益。包含隔夜持仓和费用。', '']
    for level, (_, name) in BASES.items():
        modes = [c['mode'] for c in cases if c['level'] == level]
        rows = []
        for month, ref in base_monthly[level].items():
            cells = []
            for mode in modes:
                stat = preflight[f'{mode} {level}']['monthly'][month]
                cells.append(f'{join(stat["days"])} · {pct(stat["return_"])} · {join(map(pct, stat["state_pnl"]))}')
            rows.append((month, pct(ref['return_']), *cells))
        lines += [f'### {level}', '',
                  table(('月份', f'{name} 净收益', *(f'{mode} 天数 · 净收益 · 分态盈亏' for mode in modes)), rows), '']
    return lines


def render(out):
    preflight_check(out, (out,))
    install_guard(out, (out,), ())
    results, pre = (read_json(out/'run'/f'{name}.json') for name in ('pooled', 'preflight'))
    cases, bases, winner = results['cases'], results['bases'], results['winner']
    labels, groups = [], []
    available = {}
    for level, (_, name) in BASES.items():
        label = f'{level} {name}'
        labels.append(label)
        groups.append(list(bases[level].values()))
        available[label] = len({leg for state in pre['static'][level]['signals'] for leg in state['touched']})
        for case in (c for c in cases if c['level'] == level):
            label = f'{level} {case["mode"]}'
            labels.append(label)
            groups.append(case['rows'])
            items = pre['cases'][f'{case["mode"]} {level}']['signals']
            available[label] = len({leg for state in items for leg in state['touched']})
    labels.append('L2.8 PF1_C50')
    groups.append(list(results['pf1'].values()))
    pair_reads = '，'.join(f'{c["mode"]} {c["level"]} {metric_label(candidate_stats(c))}（{len(c["rows"])} 种子）'
                           for c in cases)
    state_reads = '，'.join(f'{name} {join(stat["days"])} 天、削弱 {len(stat["weakened"])} 段'
                            for name, stat in pre['cases'].items())
    stress = [read_json(out/stage/'stress.json') for stage in STRESSES] if winner else []
    winner_pairs = [p for c in cases if c['mode'] == winner for p in c['pairs']]
    required_stress = [c for stage in stress if stage['stage'] != 'next-open' for c in stage['cases']]
    promotes = (bool(required_stress) and all(p['v4']['kind'] == 'promotable' for p in winner_pairs)
                and all(c['passed'] and c['pair']['v4']['kind'] == 'promotable' for c in required_stress))
    verdict = (f'{winner} 通过转正。' if promotes else f'{winner} 进入压力检查，本轮不转正。' if winner else
               '本轮不转正，两档沿用封存底座。')
    lines = ['# PS1 · 突破延续度与行情仓位', '',
             f'各候选对同档同种子底座的读数依次为 v4 差、最大回撤及其差、两年收益及其差，{pair_reads}。',
             f'种子 0 从 S1 到 S4 的天数和被削弱的段数为 {state_reads}。', verdict, '',
             '## LK1 与神似标尺', '',
             '底座和 PF1 均用封存 11 种子。候选列用实际抵达阶段的种子。括号为相对公开值的差距。', '',
             likeness_table(groups, tuple(labels)), '', '## 同种子配对', '',
             '固定股票池带事后成分。合同判为诊断，正式差值为空，下表的研究差来自合同同种子原值。'
             '回撤差为正表示回撤收窄。v4 胜率项按冻结规则在 30% 以内满分。', '',
             comparison_table(cases), '',
             'L2.8 相对 PF1_C50 的同种子 v4、回撤和两年收益研究差见下表。', '',
             table(('候选', '种子数', 'Δv4', 'Δ回撤 pp', 'Δ收益 pp'),
                   [(c['mode'], len(c['rows']), f'{s["v4"]["delta"]:+.2f}', f'{s["drawdown"]["delta"]*100:+.2f}',
                     f'{s["compound"]["delta"]*100:+.2f}') for c in cases if c['level'] == 'L2.8'
                    for s in [paired_stats(c['pf1_pairs'])]]), '',
             '## 预检及分态', '',
             f'自进程入口计，静态核验 {pre["static_seconds"]:.2f} 秒，精确种子 0 核验 {pre["seconds"]:.2f} 秒。'
             '两项均超过 5 秒目标。快轨沿用种子 0 账目。首半段信号的日期在每个状态内去重。', '',
             state_table(cases, pre['cases']), '',
             '## 逐层时点及段内外收益', '',
             '首半段可触发段按底座信号口径。10% 与收益捕获沿用 v4 层级数据。'
             'PF1 的原封存资料未带本轮同口径的可触发段核验。', '',
             timing_table(labels, groups, available), '',
             taste_table(labels, groups), '',
             '前三净利和按初始 NAV 计，平均赢按投入计。分年去最大笔按平仓年扣除，跨年持有会影响该诊断。', '',
             right_tail(cases, bases), '', '## 转正检查', '']
    for mode, checks in results['checks'].items():
        failed = [key for key, ok in checks.items() if not ok]
        names = {'full_seeds': '两档达到 11 种子', 'v4': 'v4 差', 'return': '两年收益保留',
                 'top_three': '前三净利保留', 'mean_win': '平均赢保留', 'hard_lines': '账户行为硬线',
                 'drawdown': '回撤改善', 'no_new_losing_seed': '不新增亏年种子'}
        if failed:
            failed = [' '.join([*(key.split()[:-1]), names[key.split()[-1]]]) for key in failed]
            lines.append(f'- {mode} 未达' + '、'.join(failed) + '。')
        else:
            lines.append(f'- {mode} 通过合并期门槛。')
    if not winner:
        lines += ['', '双向跨年、AUD7 与次开的候选回放未达到预登记启动条件。']
    for stage in stress:
        lines += ['', f'### {stage["stage"]}', '',
                  table(('档位', 'v4', '净收益', '最大回撤', '各项均不退步'),
                        [(c['level'], *(f'{c["pair"][k]["reference"]:.4f} → {c["pair"][k]["candidate"]:.4f}'
                                        for k in ('v4', 'compound', 'drawdown')), c['passed'])
                         for c in stage['cases']])]
    lines += ['', *monthly_tables(cases, pre['cases'], results['base_monthly']),
              '[预登记](PREREG_CN.md) · [状态及逐日证据](run/preflight.json) · [逐种子合同](run/pooled.json) · '
              '[自审](SELF_REVIEW_CN.md)', '']
    (out/'REPORT_CN.md').write_text('\n'.join(lines), encoding='utf-8')


if __name__ == '__main__':
    render(PS1)
