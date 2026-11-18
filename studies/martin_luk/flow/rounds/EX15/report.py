"""Render the frozen R05 proof measurements and selected daily trails."""
import csv
import json
from statistics import fmean, stdev

from .measure import ARMS, DEFINITIONS, OUT, r05, saved_rows, select


def percent(value):
    return '—' if value is None else f'{value:.2%}'


def ratio(numerator, denominator):
    return (f'{numerator}/{denominator} · {percent(numerator / denominator)}'
            if denominator else '—')


def measure_table(measurement):
    lines = [
        '| 定义 | 峰前证实段 | 延迟中位（交易日） | 28 段平均延迟 | 已走比例中位 | 全池证实数 | 五日清出 | 五日观察不足 | 证实后 +2R | 当晚已达 +2R | 期末估值 |',
        '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    for arm in ARMS:
        r = measurement['summary'][arm]
        lag = '—' if r['lag_median'] is None else f"{r['lag_median']:g}"
        lines.append(f"| {arm} | {r['segments']}/28 | {lag} | {r['lag_sum']/28:.2f} | "
                     f"{percent(r['progress_median'])} | {r['proofs']} | {ratio(r['cleared'], r['known'])} | "
                     f"{r['proofs'] - r['known']} | {ratio(r['two_r'], r['proofs'])} | "
                     f"{r['two_r_now']} | {r['marked_at_end']} |")
    return lines


def phase_table(measurement):
    lines = [
        '| 无阶段定义 | 空头 清出／存活 | 中性 清出／存活 | 多头 清出／存活 | 缺值 清出／存活 | 三态 AUC |',
        '| --- | ---: | ---: | ---: | ---: | ---: |',
    ]
    for arm in DEFINITIONS:
        counts = measurement['summary'][arm]['phase_counts']
        rows = [tuple(counts.get(phase, {}).get(k, 0) for k in ('cleared', 'survived')) for phase in ('0', '1', '2', 'None')]
        known = rows[:3]
        pairs = sum(c for c, _ in known) * sum(s for _, s in known)
        wins = sum(s * c * (1. if i > j else .5) for i, (_, s) in enumerate(known)
                   for j, (c, _) in enumerate(known) if i >= j)
        auc = f'{wins/pairs:.3f}' if pairs else '—'
        lines.append('| ' + ' | '.join([arm, *(f'{c}／{s}' for c, s in rows), auc]) + ' |')
    return lines


def segment_table(measurement):
    lines = [
        '| 标的 | 段首至峰日 | R05 首仓 | ' + ' | '.join(ARMS) + ' |',
        '| --- | --- | --- | ' + ' | '.join(['---'] * len(ARMS)) + ' |',
    ]
    for row in measurement['segments']:
        cells = [row['code'], f"{row['start']} 至 {row['peak']}", row['entry'] or '—']
        for arm in ARMS:
            e = row['events'].get(arm)
            cells.append(f"{e['day'][5:]}／{e['lag']}／{e['progress']:.0%}" if e else '—')
        lines.append('| ' + ' | '.join(cells) + ' |')
    return lines


def daily_review(measurement):
    chosen = measurement['selected'] or 'A1'
    events = measurement['sample']
    assert len({(event['code'], event['entry']) for event in events}) == 10
    assert [event['event']['cleared'] for event in events] == [False] * 5 + [True] * 5
    lines = ['# EX15 · 全池十次证实逐日账', '',
             f'R05 全池 L2.8 种子 0。用 {chosen} 判定证实，当日以完整收盘为准。'
             '两组各按证实日、完整代码、开仓日取最早 5 笔。表中的交易动作出自 R05 原账。'
             '成交股数以两年期初权益为 1 的模拟单位表示，end 表示期末估值。', '']
    for i, trade in enumerate(events, 1):
        event = trade['event']
        end = '五日内清出' if event['cleared'] else '五日存活'
        lines.extend([f"## {i}. {trade['code']} · {end}", '',
            f"{trade['entry']} 首仓 {trade['fill']:.4f}，初始止损 {trade['stop']:.4f}。"
            f"{event['day']} 收盘证实，{trade['exit']} 原账离场（`{trade['exit_reason']}`）。"
            f"证实后首次 +2R 为 {event['two_r_day'] or '—'}。", '',
            '| 日期 | 开 | 高 | 低 | 收 | EMA9 | 收盘 R | JS1 | 证实 | R05 成交动作 |',
            '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |'])
        for row in trade['rows']:
            bars = [f'{row[k]:.4f}' if row[k] is not None else '—'
                    for k in ('open', 'high', 'low', 'close', 'e9')]
            value_r = f"{row['value_r']:+.2f}R" if row['value_r'] is not None else '—'
            actions = '，'.join(f"{a['action']} {a['price']:.4f} × {a['shares']:.6g}" for a in row['executions'])
            stage = '—' if row['phase'] is None else str(row['phase'])
            lines.append('| ' + ' | '.join([row['day'], *bars, value_r, stage,
                '是' if row['confirmed'] else '—', actions or '—']) + ' |')
        lines.append('')
    return '\n'.join(lines).rstrip()


def account_tables(result, baseline, baseline_runs):
    from .run import ARMS as CANDIDATES

    rows = result['rows'] | {
        k: dict(v, cumulative=v['compound'], weights=v['exposure_days'],
                after_first_proof=result['baseline_after_first_proof'][k])
        for k, v in baseline.items() if k.startswith('R05/')}
    arms = ('R05', *CANDIDATES)
    lines = [
        '| 杠杆 | 取值 | L0 v4（不可比） | L0 两年 | L0 回撤 | 全池种子 0 v4 | 全池种子 0 两年 | 全池种子 0 回撤 |',
        '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    for lev in r05.LEVELS:
        for arm in arms:
            l0, full = (rows[f'{arm}/{pool}/{lev}/0'] for pool in ('L0', 'full'))
            lines.append(f"| {lev} | {arm} | {l0['score']:.2f} | {l0['cumulative']:+.2%} | {-l0['drawdown']:.2%} | "
                         f"{full['score']:.2f} | {full['cumulative']:+.2%} | {-full['drawdown']:.2%} |")
    lines.extend([
        '', '## 全池 11 种子配对', '',
        '| 杠杆 | 取值 | v4 均分 | 配对均差 ± 标准误 | 正差 | 两年平均收益 | 平均最大回撤 | 亏损种子 |',
        '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |',
    ])
    for lev in r05.LEVELS:
        for arm in arms:
            group = [rows[f'{arm}/full/{lev}/{seed}'] for seed in r05.dn.SEEDS]
            score, ret, dd = (fmean(v[k] for v in group) for k in ('score', 'cumulative', 'drawdown'))
            if arm == 'R05':
                paired = positive = '—'
            else:
                differences = [v['comparison']['delta'] for v in group]
                mean = fmean(differences)
                paired = f'{mean:+.2f} ± {stdev(differences) / len(group)**.5:.2f}'
                if abs(mean) < 3:
                    paired += '（噪声内）'
                positive = f'{sum(value > 0 for value in differences)}/11'
            losses = sum(v['cumulative'] < 0 for v in group)
            status = '（不可用）' if ret < 0 else ''
            lines.append(f'| {lev} | {arm} | {score:.2f} | {paired} | {positive} | {ret:+.2%}{status} | {-dd:.2%} | {losses}/11 |')

    lines.extend([
        '', '## 捕获、利润来源与实际清出', '',
        'L0 取种子 0，全池取 11 种子均值。段内外多头损益以两年期初权益为分母。'
        '实际证实取首次加仓尝试所对应的证实日，次开拒单也计入。五日清出比例合并已知结局的事件。', '',
        '| 股票池 | 杠杆 | 取值 | 及时成交 | 半段数 | 段内权重日 | 段内多头 | 段外多头 | 实际证实五日清出 |',
        '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |',
    ])
    for pool in ('L0', 'full'):
        for lev in r05.LEVELS:
            for arm in arms:
                seeds = (0,) if pool == 'L0' else r05.dn.SEEDS
                group = [rows[f'{arm}/{pool}/{lev}/{seed}'] for seed in seeds]
                timely, half, weights, inside, outside = (
                    fmean(v[k] for v in group) for k in ('timely', 'half', 'weights', 'pnl_in', 'pnl_out'))
                failed, known = (sum(v['after_first_proof'][k] for v in group) for k in ('cleared', 'known'))
                faster = ratio(failed, known)
                lines.append(f'| {pool} | {lev} | {arm} | {timely:.2f} | {half:.2f} | {weights:.2f} | '
                             f'{inside:+.2%} | {outside:+.2%} | {faster} |')
    lines.extend([
        '', '## 年度收益、胜率项与利润集中度', '',
        'L0 为种子 0，全池为 11 种子均值。实际胜率按已平仓计算。'
        '冻结 v4 在实际胜率 30% 及以下给该项满分。前三笔占正利润按开仓年计算。', '',
        '| 股票池 | 杠杆 | 取值 | 2024／25 收益 | 实际胜率 | **胜率分** | 前三笔占正利润 | 开仓笔数 |',
        '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |',
    ])
    for pool in ('L0', 'full'):
        for lev in r05.LEVELS:
            for arm in arms:
                seeds = (0,) if pool == 'L0' else r05.dn.SEEDS
                group = [rows[f'{arm}/{pool}/{lev}/{seed}']['annual'] for seed in seeds]
                annual = []
                for year in r05.dn.YEARS:
                    metrics = [row[year] for row in group]
                    entries = (fmean(baseline_runs[pool, lev, seed]['behavior'][year]['entries'] for seed in seeds)
                               if arm == 'R05' else fmean(v['trades'] for v in metrics))
                    annual.append([f'{fmean(v["ret"] for v in metrics):+.2%}',
                        f'{fmean(v["win"] for v in metrics):.2%}',
                        f'{fmean(v["parts"]["win"] for v in metrics):.2f}',
                        f'{fmean(v["top3"] for v in metrics):.2%}', f'{entries:g}'])
                cells = ['／'.join(values) for values in zip(*annual, strict=True)]
                lines.append('| ' + ' | '.join([pool, lev, arm, *cells]) + ' |')
    return lines


def publish():
    measurement = json.loads((OUT/'measurement.json').read_text())
    assert select(measurement['summary']) == measurement['selected']
    (OUT/'SELF_REVIEW_CN.md').write_text(daily_review(measurement) + '\n', encoding='utf-8')
    for table in (measure_table, phase_table, segment_table):
        print('\n'.join(table(measurement)), end='\n\n')
    if (OUT/'results.json').exists():
        result = json.loads((OUT/'results.json').read_text())
        baseline = json.loads((r05.OUT/'results.json').read_text())['seeds']
        (OUT/'account-tables.md').write_text('\n'.join(account_tables(result, baseline, saved_rows())) + '\n',
                                             encoding='utf-8')
        with (OUT/'paired.csv').open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(['arm', 'pool', 'leverage', 'seed', 'v4', 'v4_r05', 'delta', 'noise',
                             'return', 'return_r05', 'drawdown', 'drawdown_r05'])
            for key, candidate in result['rows'].items():
                arm, pool, lev, seed = key.split('/')
                ref = baseline[f'R05/{pool}/{lev}/{seed}']
                comparison = candidate['comparison']
                delta = comparison['delta']
                noise = '噪声内' if delta is not None and abs(delta) < 3 else ''
                writer.writerow([arm, pool, lev, seed, comparison['candidate'], comparison['reference'], delta, noise,
                    candidate['cumulative'], ref['compound'], candidate['drawdown'], ref['drawdown']])


if __name__ == '__main__':
    publish()
