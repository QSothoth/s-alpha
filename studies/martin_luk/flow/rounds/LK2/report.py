"""Verify the serialized accounts and render the LK2 comparison."""
from collections import Counter, defaultdict
from math import sqrt
from pathlib import Path
from statistics import fmean

from studies.martin_luk.flow.rounds.KN1.report import pair_summary, pp, show, table
from studies.martin_luk.flow.rounds.LK1 import likeness

from .run import CAPS, OUT, PERIOD, YEARS, Q, deployment, dn, ex1, identity, kn1, kn3, kn4, pair_metrics

GROUPS = tuple((pool, arm, lev) for pool in ('full', 'L0', 'N1')
               for arm in CAPS for lev in kn1.LEVELS)
FULL = tuple(group for group in GROUPS if group[0] == 'full')


def fills(ledger):
    return {(t['entry'], t['code'], t['side']) for t in ledger['trades']}


def blocked_stats(row, ledger, reference, segments):
    orders = ledger['slot_rejected']
    ids = {(e['day'], e['code'], e['side']) for e in orders}
    assert len(ids) == len(orders)
    assert all(PERIOD[0] <= e['day'] <= PERIOD[1] and e['positions'] == CAPS[row['arm']] for e in orders)
    stats = Counter(total=0, long=0, inside=0, timely=0, reference_fills=0, reference_inside=0)
    timely_segments = set()
    for day, code, side in ids:
        stats['total'] += 1
        stats['long'] += side > 0
        matches = [s for s in segments.get(code, ()) if side > 0 and s['start'] <= day <= s['peak']]
        stats['inside'] += bool(matches)
        if (day, code, side) in reference:
            stats['reference_fills'] += 1
            stats['reference_inside'] += bool(matches)
    for order in orders:
        if order['side'] < 0:
            continue
        timely = {s['key'] for s in segments.get(order['code'], ()) if s['start'] <= order['day'] <= s['peak']
                  and 0 < order['price'] <= sqrt(s['prev_close'] * s['peak_close'])}
        stats['timely'] += bool(timely)
        timely_segments.update(timely)
    assert dict(total=stats['total'], long=stats['long'], inside=stats['inside'],
                sha256=Q.digest(orders)) == row['slot_rejected']
    return dict(stats, timely_segments=sorted(timely_segments))


def collect():
    seal = ex1.read(OUT / 'manifest.json')
    assert all(Q.sha(p) == digest for k in ('inputs', 'sources') for p, digest in seal[k].items())
    assert Q.digest(dict(inputs=seal['inputs'], sources=seal['sources'])) == seal['fingerprint']
    new = {identity(r): r for r in likeness.read_rows(OUT / 'accounts.jsonl')}
    old = {identity(r): r for r in likeness.read_rows(kn4.OUT / 'accounts-pooled.jsonl') if r['arm'] == 'G1'}
    expected = {(*group, seed) for group in GROUPS for seed in
                (dn.SEEDS if group[0] == 'full' and group[1] != 'G1' else (0,))}
    assert new.keys() == expected and len(new) == seal['count'] == 84
    prices = ex1.read(OUT.parent / 'orc1/results.json')['prices']
    segments = defaultdict(list)
    for s in prices:
        assert PERIOD[0] <= s['start'] <= s['peak'] <= PERIOD[1]
        segments[s['code']].append(s)
    values, blocks, reference_fills = {}, {}, {}
    for ledger in likeness.read_rows(kn4.OUT / 'ledgers-pooled.jsonl.gz'):
        key = identity(ledger)
        assert key not in values
        values[key] = dict(likeness.measure(ledger, old[key]), **deployment(ledger))
        reference_fills[key] = fills(ledger)
    assert values.keys() == old.keys()

    seen = set()
    for ledger in likeness.read_rows(OUT / 'ledgers.jsonl.gz'):
        key = identity(ledger)
        pool, arm, lev, seed = key
        row = new[key]
        assert key not in seen and row['manifest']['code'] == seal['fingerprint']
        assert tuple(row['manifest']['period']) == PERIOD and row['mask_sha256'] == seal['masks'][str(seed)]
        seen.add(key)
        measured = dict(likeness.measure(ledger, row), **deployment(ledger))
        assert all(row[k] == measured[k] for k in ('median_entry', 'median_deployed'))
        assert dn.period_results(ledger['curve']) == row['periods']
        assert measured['concurrent_peak'] == row['max_holdings'] <= CAPS[arm]
        for year in YEARS:
            annual = row['summary']['annual'][year]
            assert (measured[f'{year}/entries'], measured[f'{year}/win_rate']) == (annual['entries'], annual['win'])
        key_base = pool, 'G1', lev, seed
        if key in values:
            assert measured == values[key]
        values[key] = measured
        if pool != 'full' and arm == 'G1':
            reference_fills[key] = fills(ledger)
        blocks[key] = blocked_stats(row, ledger, reference_fills[key_base], segments)
        if arm != 'G1':
            reference = (old if pool == 'full' else new)[key_base]
            assert pair_metrics(row, reference) == row['pair']
    assert seen == new.keys()

    records = {**new, **old}
    result = {}
    for group in GROUPS:
        pool, arm, lev = group
        keys = [(*group, seed) for seed in (dn.SEEDS if pool == 'full' else (0,))]
        rows = [records[k] for k in keys]
        summaries = [r['summary'] for r in rows]
        stats = {metric: fmean(s[metric] for s in summaries)
                 for metric in ('v4', 'compound', 'drawdown', 'money_share', 'half')}
        stats['loss_seeds'] = [r['seed'] for r in rows if r['summary']['compound'] < 0]
        stats['worst_seed'] = min(s['compound'] for s in summaries)
        stats['max_daily'] = max(r['max_daily'] for r in rows)
        stats['max_holdings'] = max(r['max_holdings'] for r in rows)
        stats['likeness'] = {str(k[-1]): values[k] for k in keys}
        stats['slot_counts'] = {str(k[-1]): blocks[k] for k in keys if k in blocks}
        stats['annual'] = {}
        for year in YEARS:
            card = [s['annual'][year] for s in summaries]
            stats['annual'][year] = dict(v4=fmean(s['v4'] for s in card),
                parts={name: None if value is None else fmean(s['parts'][name] for s in card)
                       for name, value in card[0]['parts'].items()},
                min_entries=min(s['entries'] for s in card), max_win=max(s['win'] for s in card))
        stats['hard_pass'] = (not stats['loss_seeds'] and stats['max_holdings'] <= CAPS[arm]
                              and all(s['min_entries'] >= 52 and s['max_win'] <= .35
                                      for s in stats['annual'].values()))
        if arm != 'G1':
            pairs = [r['pair'] for r in rows]
            if pool == 'full':
                stats['paired'] = pair_summary([{k: v for k, v in p.items() if k not in YEARS} for p in pairs])
                stats['paired_parts'] = {year: pair_summary([p[year] for p in pairs]) for year in YEARS}
            else:
                stats['comparison_reasons'] = pairs[0]['v4']['reasons']
        if pool == 'full':
            stats['timing'] = {k: fmean(r['measures'][k] for r in rows)
                               for k in ('timely_sizing', 'timely', 'timely_weight')}
            stats['attribution'] = {k: fmean(r['measures']['attribution'][k] for r in rows)
                                    for k in ('long_in_segment', 'long_outside')}
            stats['top3'] = {year: fmean(r['measures']['concentration'][year] for r in rows) for year in YEARS}
        result['/'.join(group)] = stats

    return dict(groups=result, manifest=seal, worst_cash_error=max(row['measures']['cash_error'] for row in new.values()),
                likeness_source_sha256=Q.sha(likeness.__file__),
                output_sha256={name: Q.sha(OUT / name) for name in ('accounts.jsonl', 'ledgers.jsonl.gz')})


def like_mean(group, metric):
    return fmean(row[metric] for row in group['likeness'].values())


def behavior_pass(row, reference):
    return all(likeness.gap(like_mean(row, field), target)[0] <
               likeness.gap(like_mean(reference, field), target)[0] - 1e-12
               for field, target in (('concurrent_mean', (3, 4)), ('median_deployed', (.25, .30))))


def render(result):
    groups = {tuple(k.split('/')): v for k, v in result['groups'].items()}
    candidates = tuple(CAPS)[1:]
    meets = [arm for arm in candidates if all(
        (row := groups['full', arm, lev])['hard_pass'] and row['paired']['v4']['delta'] >= 0
        and behavior_pass(row, groups['full', 'G1', lev]) for lev in kn1.LEVELS)]
    spec = lambda arm, lev: groups['full', arm, lev]

    def joined(lev, metric, arms=CAPS, fmt='.2f'):
        return '／'.join(format(like_mean(spec(arm, lev), metric), fmt) for arm in arms)

    def changes(lev):
        return '／'.join(f"{spec(arm, lev)['paired']['v4']['delta']:+.2f}" for arm in candidates)

    lines = ['# LK2 · 降低同时持仓上限', '',
             f"全池 G1／M11／M8／M6 的收盘同持均值在 L2.8 依次为 "
             f"**{joined('L2.8', 'concurrent_mean')} 只**，L1 为 "
             f"**{joined('L1', 'concurrent_mean')} 只**，Martin 通常为 3–4 只。",
             f"M11／M8／M6 对 G1 的配对 v4 分差在 L2.8 为 **{changes('L2.8')}**，"
             f"在 L1 为 **{changes('L1')}**。",
             (f"按预登记，{'、'.join(meets)}满足本轮假设。" if meets else
              "三个候选均未同时满足预登记的仓位、分数和硬线条件。"), '',
             '## 像不像他 · 全池', '']
    for arm in CAPS:
        lines += [f'### {arm} · 上限 {CAPS[arm]} 只', '',
                  likeness.render({lev: {int(seed): row for seed, row in spec(arm, lev)['likeness'].items()}
                                   for lev in kn1.LEVELS}), '']
    g1, m11 = (spec(arm, 'L2.8') for arm in ('G1', 'M11'))
    typical = [like_mean(spec(arm, lev), 'median_deployed') for arm in candidates for lev in kn1.LEVELS]
    typical_range = '–'.join(dict.fromkeys(f'{value:.2%}' for value in (min(typical), max(typical))))
    displaced = [sum(row['reference_inside'] for row in spec('M11', lev)['slot_counts'].values())
                 for lev in kn1.LEVELS]
    lines += [likeness.sources(), '', '## 判定', '',
              f"三个候选的全池逐笔下单仓位中位数为 **{typical_range}**。"
              f"G1 L2.8 为 {like_mean(g1, 'median_deployed'):.2%}，Martin 的公开单票仓位约 25%–30%。"
              '名额上限控制可同时持有的股票数，实际投到每笔的资本仍由 G1 的首仓目标和加仓规则决定。', '',
              f"M11 在 L2.8／L1 两档分别挡掉 {displaced[0]}／{displaced[1]} 笔 G1 实际成交的段内首开"
              f"（各为 11 个种子合计），L2.8 的半段数从 {g1['half']:.2f} 降到 {m11['half']:.2f}。"
              '两档 M11 均通过硬线，M8、M6 均出现两年净亏种子。'
              '本轮三个上限均不晋升。', '',
              '## v4 与账户结果', '',
              '全池为 2024–25 合并拟合的 11 个种子等权。L0、N1 各档仅种子 0，属于不可比诊断。'
              'L0 的基线是 KN2 T15n 喂票与日期路径，N1 基线是 G1 限于 MS2 事后段票名册。'
              '两年收益按每个账户的期末权益算，回撤为各账户最大回撤的均值，半段分母为 28。', '']
    lines += table(('池', '方案', '杠杆', 'v4', '两年净收益', '最大回撤', '亏损种子', '最差种子收益',
                    '钱在他段上', '半段数'),
                   [[pool, arm, lev, show(g['v4']), show(g['compound'], '+.2%'), show(g['drawdown'], '.2%'),
                     f"{len(g['loss_seeds'])}/{len(g['likeness'])}", show(g['worst_seed'], '+.2%'),
                     show(g['money_share'], '.2%'), show(g['half'])] for (pool, arm, lev), g in groups.items()])

    lines += ['', '### 年度分项', '']
    lines += table(('池', '方案', '杠杆', '年', 'v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'),
                   [[pool, arm, lev, year, show(y['v4']),
                     *(show(y['parts'][part]) for part in ('return', 'coverage', 'payoff', 'win', 'short'))]
                    for (pool, arm, lev), g in groups.items() for year, y in g['annual'].items()])
    lines += ['', '### 全池同种子配对', '',
              '分差与指标差来自 `contract.compare`。SE 为配对分差的标准误，种子共享同一段行情。'
              '回撤差为正表示变浅。胜率分 100 是 v4 对合格胜率的封顶。', '']
    lines += table(('方案', '杠杆', 'v4 差', 'SE', '正差种子', '收益差', '回撤差', '段内资金差', '半段差'),
                   [[arm, lev, f"{d['v4']['delta']:+.2f}", show(d['v4']['se']), f"{d['v4']['positive']}/11",
                     pp(d['compound']['delta']), pp(d['drawdown']['delta']), pp(d['money_share']['delta']),
                     f"{d['half']['delta']:+.2f}"]
                    for pool, arm, lev in FULL if arm != 'G1' for d in (groups[pool, arm, lev]['paired'],)])

    lines += ['', '## 硬线与资金集中', '',
              '胜率取各年所有种子的最差上限，首开笔数取各年所有种子的最小值。硬线按单个种子检查。'
              '单笔仓位按多头逐笔取首开及各次加仓成交后的最高仓位，再取中位数。日终单票峰值含价格漂移。', '']
    lines += table(('池', '方案', '杠杆', '最高胜率 2024／25', '最少首开 2024／25', '同持峰值',
                    '日首开峰值', '四条硬线', '首仓中位', '逐笔仓位中位', '收盘单票峰值'),
                   [[pool, arm, lev, '／'.join(show(y['max_win'], '.2%') for y in g['annual'].values()),
                     '／'.join(str(y['min_entries']) for y in g['annual'].values()), g['max_holdings'], g['max_daily'],
                     '通过' if g['hard_pass'] else '未过',
                     *(show(like_mean(g, k), '.2%') for k in ('median_entry', 'median_deployed', 'single_peak'))]
                    for (pool, arm, lev), g in groups.items()])

    lines += ['', '## 名额挡掉的信号', '',
              '统计同种子去重后的股日与方向。段内只计同票段首至峰日的多头信号。'
              '及时指拒单时价格到段峰仍剩至少一半对数涨幅。'
              '原版曾成交指原上限账户在同股、同日、同方向实际首开。'
              '全池 G1 拦截只观测种子 0，三个候选列 11 个种子合计。', '']
    fields = ('total', 'long', 'inside', 'timely', 'reference_fills', 'reference_inside')
    lines += table(('池', '方案', '杠杆', '种子数', '挡单', '挡多头', '其中段内', '其中段内及时',
                    '原版曾成交', '其中段内曾成交'),
                   [[pool, arm, lev, len(b), *(sum(r[field] for r in b.values()) for field in fields)]
                    for (pool, arm, lev), g in groups.items() for b in (g['slot_counts'],)])

    lines += ['', '## 全池逐层时点与利润来源', '',
              '公开 28 段中，最早日 K 收盘入场的及时上限为 26 段。'
              '正利润集中度按每年净损益为正的整笔交易作分母。段内和段外归因为多头实际持有日的净值贡献。', '']
    lines += table(('方案', '杠杆', '及时到定仓', '及时成交', '及时且到 10%', '半段',
                    '段内多头', '段外多头', '头三笔占正利润 2024／25'),
                   [[arm, lev, *(show(g['timing'][k]) for k in ('timely_sizing', 'timely', 'timely_weight')),
                     show(g['half']), *(pp(g['attribution'][k]) for k in ('long_in_segment', 'long_outside')),
                     '／'.join(show(g['top3'][year], '.2%') for year in YEARS)]
                    for key in FULL for _, arm, lev in (key,) for g in (groups[key],)])

    lines += ['', '## 复算与核验', '',
              f"84 个重放账户逐笔检查价格、仓位、加仓和净值，逐日净值复核的最大误差为 "
              f"`{result['worst_cash_error']:.2e}`，Python 峰值 RSS {result['manifest']['rss_mib']:.1f} MiB。"
              '全池 G1 与 L0 T15n 两档种子 0 的账本摘要均复现。账户仅用截至 2025-12-31 的冻结数据。',
              '', '[预登记](PREREG_CN.md) · [逐种子账户](/root/replication-jobs/lk2/accounts.jsonl) · '
              '[账本](/root/replication-jobs/lk2/ledgers.jsonl.gz) · '
              '[汇总及分项配对](/root/replication-jobs/lk2/results.json) · '
              '[输入与源码指纹](/root/replication-jobs/lk2/manifest.json) · '
              '[复算命令](README_CN.md) · [测试状态](/root/replication-jobs/lk2/check-status.log)', '']
    return '\n'.join(lines)


def main():
    result = collect()
    with (OUT / 'results.json').open('x', encoding='utf-8') as stream:
        dn.write_row(stream, result)
    (OUT / 'REPORT_CN.md').write_text(render(result), encoding='utf-8')


if __name__ == '__main__':
    main()
