"""Render the QO1 selection-period diagnostics from the sealed output."""
from collections import Counter, defaultdict
import csv
from math import sqrt
from statistics import fmean, median, stdev

from studies.martin_luk.flow.rounds.E2E1.report import table

from .run import COMPARISONS, DAILY, GROUPS, METRICS, ORDERS, OUT, PERIOD, PLANS, SEEDS, ea, vr

LABELS = ('v4', '覆盖 2024', '覆盖 2025', '半段', '段内资金', '2024 收益', '2025 收益', '两年累计', '最大回撤')


def records(name):
    with (OUT/name).open(newline='') as stream:
        yield from csv.DictReader(stream)


def group(row):
    return row['arm'], row['leverage']


def share(n, d):
    return f'{n:,}/{d:,}（{n/d:.1%}）' if d else '—'


def distribution(counts):
    return '、'.join(f'{n} 笔×{days:,} 日' for n, days in sorted(counts.items()) if n)


def report():
    seal = ea.reading(OUT/'manifest.json')
    assert tuple(seal['period']) == PERIOD and seal['pressure']
    assert all(ea.Q.sha(OUT/file) == sha for file, sha in seal['outputs'].items())
    days, events, quantiles, symbols = defaultdict(list), Counter(), defaultdict(Counter), defaultdict(Counter)
    for r in records(DAILY):
        key = group(r)
        days[key].append(r)
        assert int(r['slot_excess']) == max(0, int(r['eligible_triggers'])-int(r['room']))
        assert int(r['triggers']) == int(r['filled'])+int(r['funding'])
        assert int(r['eligible_triggers']) == int(r['slot_unsubmitted'])+int(r['triggers'])
    for r in records(ORDERS):
        key = group(r), r['status'], int(r['segment'])
        events[key] += 1
        if int(r['segment']):
            symbols[key][r['code']] += 1
    count_rows, order_rows, incidence = [], [], {}
    for key, rows in days.items():
        n = len(rows)
        calendar = {r['day'] for r in rows}
        assert len({(r['day'], r['seed']) for r in rows}) == n == len(calendar)*len(SEEDS)
        assert (min(calendar), max(calendar)) == PERIOD
        funding = sum(int(r['funding']) > 0 for r in rows)
        slots = sum(int(r['slot_excess']) > 0 for r in rows)
        combined = sum(int(r['slot_excess'])+int(r['funding']) > 0 for r in rows)
        active = sum(int(r['triggers']) > 0 for r in rows)
        unique_funding = len({r['day'] for r in rows if int(r['funding'])})
        by_phase = sum(int(r['same_phase_split']) for r in rows)
        assert combined == seal['totals'][' '.join(key)]['excess_days']
        incidence[key] = share(funding, n), share(combined, n)
        count_rows.append([' '.join(key), share(funding, n), share(funding, active), share(unique_funding, len(calendar)),
                           share(slots, n), share(combined, n), share(by_phase, n),
                           f'{sum(int(r["open_rejects"]) for r in rows):,}',
                           f'{sum(int(r["intraday_rejects"]) for r in rows):,}'])
        for column in ('funding', 'partial', 'slot_unsubmitted', 'slot_excess'):
            quantiles[column][key] = Counter(int(r[column]) for r in rows)
            total = sum(n*days for n, days in quantiles[column][key].items())
            if column == 'slot_excess':
                order_rows.append([' '.join(key), '名额需求净超额', f'{total:,}', '—', '—', '—'])
                continue
            inside, outside = (events[key, column, segment] for segment in (1, 0))
            assert total == inside+outside
            named = '、'.join(f'{code}×{num}' for code, num in symbols[key, column, 1].most_common(5))
            order_rows.append([' '.join(key), {'funding': '已挂全额拒绝', 'partial': '成交缩量',
                                             'slot_unsubmitted': '名额截断后仍越价'}[column],
                               f'{total:,}', f'{inside:,}', f'{outside:,}', named or '—'])
    pressure = {(group(r), r['seed']): r for r in ea.read_rows(OUT/vr.ACCOUNTS)}
    pending = pressure.copy()
    for ledger in ea.read_rows(OUT/vr.LEDGERS):
        row = pending.pop((group(ledger), ledger['seed']))
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
        assert ea.dn.period_results(ledger['curve']) == row['periods']
    assert not pending and len(pressure) == len(GROUPS)*len(SEEDS)
    pairs = defaultdict(list)
    for row in ea.read_rows(OUT/COMPARISONS):
        assert set(METRICS) <= row['metrics'].keys()
        assert all(m['kind'] == 'diagnostic' and m['delta'] is None for m in row['metrics'].values())
        pairs[group(row)].append(row)
    choices = {}
    for key, rows in pairs.items():
        assert {r['seed'] for r in rows} == set(SEEDS) and len(rows) == len(SEEDS)
        choices[key] = {}
        for metric in METRICS:
            records_ = [r['metrics'][metric] for r in rows]
            reference, candidate = ([r[side] for r in records_] for side in ('reference', 'candidate'))
            delta = [b-a for a, b in zip(reference, candidate, strict=True)]
            choices[key][metric] = dict(reference=fmean(reference), candidate=fmean(candidate), delta=fmean(delta),
                                        se=stdev(delta)/sqrt(len(SEEDS)), positives=sum(v > 0 for v in delta))
    plan_stats, risk_rows = defaultdict(Counter), []
    for r in records(PLANS):
        slots, submitted, triggered, filled = (int(r[k]) for k in ('room', 'submitted', 'triggers', 'filled'))
        assert 0 <= filled <= triggered <= submitted <= slots
        assert float(r['reserved']) <= float(r['budget'])+1e-12
        plan_stats[group(r)].update(days=1, submitted=submitted, triggers=triggered, filled=filled,
                                    funding_days=int(filled < triggered), funding=triggered-filled)
    for key, directory in GROUPS.items():
        arm, level = key
        originals = {k[2]: r for k, r in vr.archive_rows(directory) if (k[0], k[1], k[3]) == (arm, level, vr.MAIN)}
        stress = [pressure[key, seed] for seed in SEEDS]
        for pair in pairs[key]:
            seed = pair['seed']
            assert vr.e21.compare_rows(pressure[key, seed], originals[seed],
                                       {name: vr.METRICS[name] for name in METRICS}) == pair['metrics']
        for variant, rows in [('原文', list(originals.values())), ('前夜按资金截单', stress)]:
            assert len(rows) == len(SEEDS)
            assert all(ea.summarize(r) == r['summary'] for r in rows)
            risk_rows.append([' '.join(key), variant, f'{fmean(r["top3_share"] for r in rows):.2%}',
                              *(f'{fmean(r["attribution"][k] for r in rows):+.2%}' for k in ('inside', 'outside')),
                              f'{sum(r["summary"]["compound"] < 0 for r in rows)}/11',
                              f'{sum(all(r["hard"].values()) for r in rows)}/11'])
        p = plan_stats[key]
        assert p['days'] == len(days[key])
        assert p['filled'] == sum(r['reject']['filled'] for r in stress)
        assert p['funding'] == sum(r['reject'].get('risk_or_gross', 0) for r in stress)
    base_a, base_b = tuple(GROUPS)
    diffs = [choices[k]['v4'] for k in GROUPS]

    def line(key, side):
        return [f'{choices[key][metric][side]:.2f}' if metric in METRICS[:4]
                else f'{choices[key][metric][side]:+.2%}' if metric != 'money_share'
                else f'{choices[key][metric][side]:.2%}' for metric in METRICS]

    def difference(key):
        cells = []
        for i, metric in enumerate(METRICS):
            m = choices[key][metric]
            scale = 1 if i < 4 else 100
            cells.append(f'{scale*m["delta"]:+.2f} ± {scale*m["se"]:.2f}（{m["positives"]}/11）')
        return cells

    lines = [
        '# QO1 · K-pre 触发单的资金分配顺序', '',
        f'2024–25 年原文口径下，已挂触价单遭资金全额拒绝的交易日占比，K-pre L1 为 {incidence[base_a][0]}，'
        f'K-pre+C-50 L2.8 为 {incidence[base_b][0]}，计入潜在触价需求超过名额时分别为 {incidence[base_a][1]}、{incidence[base_b][1]}。',
        f'前夜只挂能全额预留资金的订单后，两档 v4 分别从 {diffs[0]["reference"]:.2f} 到 {diffs[0]["candidate"]:.2f}'
        f'（{diffs[0]["delta"]:+.2f}），从 {diffs[1]["reference"]:.2f} 到 {diffs[1]["candidate"]:.2f}（{diffs[1]["delta"]:+.2f}）。',
        'K-pre 原账户整体不能称为纯因果实盘复现，日 K 无法验证资金紧张时各只股票触价的真实先后及其实际分配。', '',
        '## 原文口径下的拥挤', '',
        table(('配置', '资金拒绝日', '占已挂单触价日', '至少一种子资金拒绝的日历日', '名额需求超限日',
               '任一超限', '同阶段有成交且有拒绝', '开盘拒单', '盘中拒单'), count_rows), '',
        '每档 11 个种子，各 502 个交易日。主分母是种子交易日。同阶段指同一日的开盘组或盘中组，'
        '组内同时有成交及全额拒绝，日 K 无法验证该组的实际先后。开盘组先于盘中组，'
        '统计并未假定盘中涨过前高的票一定早于别的票。缩量成交另外列出。', '',
        '前夜名额取 R-idx 日开上限与 15 减前收持仓数的较小值。'
        '名额需求按有资格、未持有、未被该种子掩码且当天严格越过前高的股票计数。'
        '这些需求超限大多在挂单之前已被截断。被名额截断但当天越价的股票即使在名额未耗满时也不会补挂，'
        '因此逐单截断数可大于名额净超额。实际已挂单未出现触价后才被名额拒绝的情况。', '',
        table(('配置', '逐单口径', '合计', '段内', '段外', '段内出现最多'), order_rows), '',
    ]
    for key in GROUPS:
        slot_counts = quantiles['slot_excess'][key]
        positive_slots = (n for n, frequency in slot_counts.items() if n for _ in range(frequency))
        lines += [f'**{" ".join(key)}**。资金全拒日分布为 {distribution(quantiles["funding"][key])}，'
                  f'名额超限日的净超额中位数为 {median(positive_slots):g} 笔，最多 {max(slot_counts)} 笔。']
    lines += [
        '', '段内按同一完整股票代码及触价日在公开 28 段的锚定日到峰日（含）判定。'
        '逐日笔数见 [daily.csv](daily.csv)。逐日逐票的量、价、前夜名次和段标签见 [displaced.csv](displaced.csv)。', '',
        '## 前夜按资金截单', '',
        '前夜按原 R-idx 档位、前收权益和毛敞口算可新增名义额，计买费。每张票用前高作触发价、'
        '前低作风险锚，按原 0.5% 风险目标及 15% 首仓上限锁定额度。沿原前夜队列保留能逐张全额预留的最长前缀，'
        '遇到第一张资金不足即停。未触发的额度当天不补给队尾。触价时用原账户规则定量，'
        '再限于该单预留名义额。实盘可按该额度把触发单转为有数量和买入价格上限的委托。'
        '回放沿用原触价和成交价，未模拟限价导致的漏单、流动性、整股取整或滑点。', '',
        table(('配置', '挂单', '触价', '成交', '残余资金拒单', '残余资金拒绝日'),
              [[' '.join(k), *(f'{p[c]:,}' for c in ('submitted', 'triggers', 'filled', 'funding')),
                share(p['funding_days'], p['days'])] for k, p in plan_stats.items()]), '',
        '压力行仍按原引擎记录开盘旧仓、已安排的加仓、新挂单和盘中止损。'
        '开盘跳空、旧仓和加仓可改变实际可用资金，触发时仍受实时风控。'
        '各日的前收资金、预留与实际成交见 [reservations.csv](reservations.csv)。', '',
        table(('配置', '口径', *LABELS),
              [[' '.join(k), label, *line(k, side)] for k in GROUPS
               for label, side in [('原文', 'reference'), ('前夜按资金截单', 'candidate')]]), '',
        table(('配置', *LABELS), [[' '.join(k), *difference(k)] for k in GROUPS]), '',
        '上表为同档同种子的压力行减原文，用未舍入的原值计算配对均值 ± 样本标准误，括号是严格正差种子数。'
        '收益、资金占比和回撤以百分点表示。11 个种子共享行情。'
        'R-idx 冻结名单含事后成分，PF1 用两年选择期合并拟合。合同逐对核对数据、期间、费率、时点与种子，'
        '只保留诊断和两侧原值。日内顺序的其他敏感性见 [AUD7](../aud7/AUDIT_CN.md)。', '',
        table(('配置', '口径', '前三笔占正利润', '2025 段内贡献', '2025 段外贡献',
               '两年累计亏损种子', '守全部硬线'), risk_rows), '',
        '2025 段内、段外贡献按同一账户年初净值计，两者之和再扣融资费得到当年收益。'
        '冻结 v4 胜率项在低于目标上限时可满分，2025 两档仍为纯多，多空分为零。'
        '逐种子核对见 [comparisons.jsonl](comparisons.jsonl)，运行凭据见 [manifest.json](manifest.json)。', '',
    ]
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines), encoding='utf-8')
    print(f'Verified {sum(map(len, days.values())):,} baseline sessions, '
          f'{sum(events.values()):,} displaced or reduced tickets, {sum(map(len, pairs.values()))} pairs.')


if __name__ == '__main__':
    report()
