"""Render the E2E2 report only after reconciling every saved account."""
from collections import defaultdict
from math import fsum, isclose
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1 import report as previous
from studies.martin_luk.flow.rounds.E2E1.run import dn
from studies.martin_luk.flow.rounds.KN1.report import pair_summary
from studies.martin_luk.flow.rounds.LK1 import likeness

from .diagnose import OUT, STATES, ea, feedback, identity
from .run import ARMS, LEVELS, ROOT, SEEDS, YEARS, METRICS, compare_rows

avg, show, table = previous.avg, previous.show, previous.table


def bucket(days, seeds):
    if not days:
        return [0, '—', '—', '—', '—']
    return [show(len(days)/seeds),
            show(fsum(d['pnl'] for d in days)/seeds, '+.2%'),
            show(fsum(min(d['pnl'], 0) for d in days)/seeds, '+.2%'),
            show(fmean(d['prior_gross'] for d in days), '.2f'),
            show(fmean(d['prior_holdings'] for d in days), '.2f')]


def diagnosis_section(diagnosis):
    source = diagnosis['accounts']
    days = [d for records in source.values() for d in records]
    seeds = len(source)
    columns = ['日数', '年初净值净贡献', '负日累计贡献', '前夜毛敞口均值（倍）', '前夜持仓均值']
    by_month = defaultdict(list)
    by_market, by_below, by_feedback = defaultdict(list), defaultdict(list), defaultdict(list)
    for d in days:
        by_month[d['day'][:7]].append(d)
        by_below[d['index_below'], d['prior_gross'] >= 2.52].append(d)
        for index, state in d['states'].items():
            by_market[index, state].append(d)
        by_feedback[d['feedback'], d['prior_holdings'] == 15].append(d)
    both_below = [d for d in days if d['index_below'] == 2]
    feedback_weak = [d for d in days if d['feedback'] not in ('正常', '未满十笔')]
    joint = [d for d in days if d['states']['QQQ/SPY'] == d['states']['IWM'] == '多头']
    return [
        '## E-a L2.8 的 2025 年亏损发生在哪里',
        '每个交易日用净值变化除以 2024 年末净值。表内净贡献可按组相加，全年合计 '
        f'{bucket(days, seeds)[1]}。负日累计贡献只加净值下跌日。前夜敞口、持仓、指数和反馈均按实际可见时点归组。',
        table(['月份', *columns], [[m, *bucket(rows, seeds)] for m, rows in by_month.items()]),
        table(['指数', 'JS1 三态', *columns], [[index, state, *bucket(by_market[index, state], seeds)]
              for index in ('QQQ/SPY', 'QQQ', 'SPY', 'IWM') for state in STATES]),
        table(['前夜低于 50EMA 的指数数', '前夜毛敞口 ≥2.52 倍', *columns],
              [[n, '是' if high else '否', *bucket(by_below[n, high], seeds)]
               for n in range(3) for high in (False, True)]),
        table(['最近十笔已平仓反馈', '前夜 15 仓', *columns],
              [[status, '是' if full else '否', *bucket(by_feedback[status, full], seeds)]
               for status in ('两项弱', '仅胜率弱', '仅损益弱', '正常') for full in (False, True)]),
        f'两指数同时低于 50EMA 的 {bucket(both_below, seeds)[0]} 天贡献 '
        f'{bucket(both_below, seeds)[1]}，其中前夜接近毛敞口上限的日子贡献 {bucket(by_below[2, True], seeds)[1]}。'
        f'前夜 QQQ/SPY 与 IWM 均属 JS1 多头的日子也贡献了 {bucket(joint, seeds)[1]}。'
        f'反馈转弱日贡献 {bucket(feedback_weak, seeds)[1]}，其中两项均弱且占满 15 仓的日子贡献 '
        f'{bucket(by_feedback["两项弱", True], seeds)[1]}。指数和反馈描述了重叠日期，归因读数不足以预判降仓效果。'
        ' [MS1 行情拆分](/root/replication-jobs/ms1/REPORT_CN.md) · [EX7 三态](/root/replication-jobs/ex7/REPORT_CN.md)',
    ]


def outcome_lines(full):
    for (arm, level, _), rows in full.items():
        yield [arm, level, *[show(fmean(r['summary']['annual'][year]['return_'] for r in rows), '+.2%')
                            for year in YEARS],
               f"{sum(r['summary']['annual']['2025']['return_'] < 0 for r in rows)}/{len(rows)}",
               *[show(fmean(r['summary'][key] for r in rows), '+.2%') for key in ('compound', 'drawdown', 'worst_month')],
               worst(rows)]


def worst(rows):
    row = min(rows, key=lambda r: r['summary']['worst_month'])
    return f"{row['summary']['worst_month_date']} · {row['seed']} · {row['summary']['worst_month']:+.2%}"


def pair_lines(full):
    for arm in ARMS:
        for level in LEVELS:
            rows = full[arm, level, False]
            pairs = pair_summary([r['vs_ea'] for r in rows])
            score = pairs['v4']
            v4 = f"{score['delta']:+.2f} ± {score['se']:.2f}（{score['positive']}/11 为正）"
            if abs(score['delta']) < 3:
                v4 += '，噪声内'
            yield [arm, level, v4, *[show(pairs[k]['delta'], '+.2%') for k in
                                    (*YEARS, 'compound', 'drawdown', 'worst_month', 'money_share')],
                   show(pairs['half']['delta'], '+.2f')]


def gate_lines(full):
    for arm in ARMS:
        for level in LEVELS:
            rows = full[arm, level, False]
            for year in YEARS:
                states = [r['gate']['year'][year] for r in rows]
                yield [arm, level, year, *[show(fmean(r[k]/r['days'] for r in states), '.2%')
                                            for k in ('tight', 'gross_cut', 'count_cut', 'above')]]


def cover_lines(full):
    for arm in ARMS:
        for level in LEVELS:
            rows = full[arm, level, False]
            data = [r['gate'] for r in rows]
            pairs = pair_summary([r['tight_coverage_pair'] for r in rows])
            cells = [show(fmean(r['candidate']['eligible'] for r in data))]
            for field in ('held', 'opened', 'early'):
                c, b = (fmean(len(r[k][field]) for r in data) for k in ('candidate', 'reference'))
                lost = fmean(len(set(r['reference'][field])-set(r['candidate'][field])) for r in data)
                cells.append(f'{b:.2f} → {c:.2f}（少覆盖 {lost:.2f}，净差 {pairs[field]["delta"]:+.2f}）')
            c, b = (fmean(r[k]['capital'] for r in data) for k in ('candidate', 'reference'))
            yield [arm, level, *cells, f'{b:.2f} → {c:.2f}（{pairs["capital"]["delta"]:+.2f}）']


def taste_lines(full, baseline_anatomy):
    for (arm, level, _), rows in full.items():
        seed_zero = next(row for row in rows if row['seed'] == 0)
        dist = baseline_anatomy if arm == 'G1' else seed_zero['anatomy']
        cases = [t for r in rows for t in r.get('taste', ())]
        yield [arm, level, show(dist[2], '+.2%'),
               show(median([r['turnover']/1e6 for r in cases]) if cases else None, '.0f'),
               show(median([r['adr'] for r in cases]) if cases else None, '.2%'),
               f'{sum(r["known_leg"] for r in cases)}/{len(cases)}' if cases else '—',
               show(fmean(r['top3_share'] for r in rows), '.2%')]


def likeness_table(full):
    body = []
    for arm in ('G1', 'E-a', *ARMS):
        lines = likeness.render({
            level: {r['seed']: r['likeness'] for r in full[arm, level, False]}
            for level in LEVELS}).splitlines()
        body.extend(f'| {arm} {line}' for line in lines[2:])
    return '\n'.join([f'| 方案 {lines[0]}', f'| --- {lines[1]}', *body])


def local_lines(rows, baselines):
    index = {(r['arm'], *identity(r)): r for r in rows if r['seed'] == 0}
    index.update({('G1', pool, level, seed): r for (_, pool, level, seed), r in baselines.items() if seed == 0})
    for pool in ('L0', 'N1'):
        for level in LEVELS:
            for arm in ('G1', 'E-a', *ARMS):
                row = index[arm, pool, level, 0]
                baseline = index[arm, 'full', level, 0]
                yield [pool, level, arm, *[show(row['summary'][k], fmt) for k, fmt in (
                    ('v4', '.2f'), ('compound', '+.2%'), ('drawdown', '.2%'), ('half', '.0f'), ('money_share', '.2%'))],
                    show(baseline['summary']['v4'])]


def intro(full, diagnosis):
    leverage = 'L2.8'
    base = full['E-a', leverage, False]
    options = [full[arm, leverage, False] for arm in ARMS]
    best = max(options, key=lambda rows: fmean(r['summary']['v4'] for r in rows))
    name = best[0]['arm']
    best_pair = pair_summary([r['vs_ea'] for r in best])['v4']
    mean_25 = lambda rows: fmean(r['summary']['annual']['2025']['return_'] for r in rows)
    mean_dd = lambda rows: fmean(r['summary']['drawdown'] for r in rows)
    days = diagnosis['accounts']
    joint = fsum(d['pnl'] for rows in days.values() for d in rows
                 if d['states']['QQQ/SPY'] == d['states']['IWM'] == '多头') / len(days)
    return '\n'.join([
        f'E-a 的 2025 年亏损在 QQQ 与 IWM 同低于 50EMA 时有明显集中，'
        f'QQQ/SPY 合成与 IWM 同属 JS1 多头的日期也贡献 {joint:+.2%}。',
        f'全池 L2.8 的最高分闸门为 {name}，v4 为 {fmean(r["summary"]["v4"] for r in best):.2f}，'
        f'对 E-a 配对 {best_pair["delta"]:+.2f} 分，2025 年收益为 {mean_25(best):+.2%}（E-a {mean_25(base):+.2%}），'
        f'平均最大回撤 {mean_dd(best):.2%}（E-a {mean_dd(base):.2%}）。',
        '三种闸门的两档全池读数均低于 80 分，G1 因成交时点不同保留为同种子原值对照。',
    ])


def conclusion(full):
    index = {level: pair_summary([r['vs_ea'] for r in full['R-idx', level, False]]) for level in LEVELS}
    fb = {arm: pair_summary([r['vs_ea'] for r in full[arm, 'L2.8', False]]) for arm in ('R-fb', 'R-both')}
    tight = pair_summary([r['tight_coverage_pair'] for r in full['R-idx', 'L2.8', False]])
    lev, unlev = index['L2.8'], index['L1']
    return f"""## 本轮判断

R-idx 在 L2.8 的 2025 年净收益提高 {lev['2025']['delta']*100:.2f} 个百分点，回撤变浅 {lev['drawdown']['delta']*100:.2f} 个百分点。收紧日段内资金少了 {abs(tight['capital']['delta']):.2f} 个权重日，全期半段净增 {lev['half']['delta']:.2f} 个。L1 的 v4 配对差为 {unlev['v4']['delta']:+.2f} 分，2025 年收益低 {abs(unlev['2025']['delta'])*100:.2f} 个百分点。指数闸门的改善主要见于高杠杆档。

R-fb 和 R-both 在 L2.8 的 v4 配对差分别为 {fb['R-fb']['v4']['delta']:+.2f} 和 {fb['R-both']['v4']['delta']:+.2f} 分。反馈弱日承受了 E-a 的大部分亏损，但按已平仓阈值收紧还压低了 2024 年收益。收盘成交近似、合并拟合和 2025 年亏损诊断共同限定了本轮结论的适用范围。"""


def verify(rows, seal, g1):
    fingerprints = {(r['arm'], *identity(r)): r for r in rows}
    assert len(fingerprints) == len(rows) == seal['count']
    seen = set()
    for ledger in likeness.read_rows(OUT/'ledgers.jsonl.gz'):
        key = ledger['arm'], *identity(ledger)
        assert key not in seen
        seen.add(key)
        row = fingerprints[key]
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert row['periods'] == dn.period_results(ledger['curve'])
        assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
        base = g1['pooled', *identity(row)]
        assert row['vs_g1'] == compare_rows(row, base, METRICS)
        if 'gate' not in ledger:
            continue
        historic = fingerprints['E-a', *identity(row)]
        assert row['vs_ea'] == compare_rows(row, historic, METRICS)
        fills = defaultdict(int)
        for t in ledger['trades']:
            assert t['side'] == 1
            fills[t['entry']] += 1
        closed = [t for t in ledger['trades'] if t['why'] != 'end']
        trace = ledger['gate']
        assert [d['day'] for d in trace] == ledger['curve']['days']
        for i, d in enumerate(trace):
            if i:
                assert d['cutoff'] == trace[i-1]['day']
            status = feedback([t['pnl'] for t in closed if t['exit'] < d['day']][-10:])[0]
            assert d['feedback'] == status and fills[d['day']] == d['entries'] <= d['max_new']
            idx = ledger['arm'] in ('R-idx', 'R-both')
            weak = ledger['arm'] in ('R-fb', 'R-both') and status not in ('正常', '未满十笔')
            cap = min(float(row['leverage'][1:]), (2.8, 1.8, 1.)[d['index_below']] if idx else 2.8,
                      1. if weak else 2.8)
            assert (d['max_gross'], d['max_new']) == (cap, 2 if weak or (idx and d['index_below'] == 2) else 5)
        assert isclose(row['cash_error'], 0., abs_tol=1e-8)
    assert seen == fingerprints.keys()
    print(f'Verified {len(seen)} account traces, daily curves, masks and contract pairs.', flush=True)


def main():
    data = list(likeness.read_rows(OUT/'accounts.jsonl'))
    seal = previous.reading(OUT/'manifest.json')
    for path, digest in seal['sources'].items():
        assert ea.Q.sha(path) == digest, path
    diagnosis = previous.reading(OUT/'diagnosis.json')
    anchor_anatomy = previous.reading(ea.OUT/'diagnosis.json')['summary']
    context, _, panel = ea.load()
    ea.Q.OUT = OUT
    bases = previous.baseline(context, panel)
    verify(data, seal, bases)
    full = previous.groups([*bases.values(), *data])
    assert all(sorted(r['seed'] for r in rows) == list(SEEDS) for rows in full.values())
    parts = [
        '# E2E2 · 日 K 行情阶段闸门', intro(full, diagnosis), '## 1. 像不像他',
        '按 LK1 逐个读账户，再对 11 个同掩码种子等权。', likeness_table(full),
        likeness.sources(), '## 2. 神似标尺',
        table(['方案', '杠杆', '胜率（20–30%）', '平均赢（+18–25%）', '平均亏（−4–6%）',
               '盈亏比（3–4）', '持仓均值（5–8）', '赢家主动仓位中位', '赢家收盘峰值中位（20–30%）',
               '最大回撤（≤45%）', '两年收益'], previous.stats_lines(full)),
        '## 3. 冻结 v4',
        table(['方案', '杠杆', '年份', 'v4 合并', 'v4 年内', '收益', '覆盖', '盈亏比', '胜率', '空头'],
              previous.score_lines(full)),
        '2024 缺公开空头基准。2025 空头仍按冻结权重评分。E-a 和三种闸门沿用纯多版本。',
        '## 重仓赢家的选股审美',
        table(['方案', '杠杆', '种子 0 前夜 C/EMA9 中位', '前三大盈利多头前夜 20 日均额中位（百万美元）',
               '前三大盈利多头前夜 ADR 中位', '前三大盈利多头重叠公开段', '前三笔盈利占正贡献'],
              list(taste_lines(full, anchor_anatomy['G1']['ce9']))),
        f'Martin 的 28 个公开段首前夜，C/EMA9 中位 {anchor_anatomy["Martin"]["ce9"][2]:+.2%}，'
        f'20 日均成交额中位 {anchor_anatomy["Martin"]["turnover20"][2]/1e6:.0f} 百万美元，'
        f'ADR 中位 {anchor_anatomy["Martin"]["adr"][2]:.2%}。',
        '选股审美用实际前夜贴线、流动性、波幅和重叠公开段核对。每个种子按含费净盈利取前三笔已平多头。'
        'G1 的贴线中位来自 E2E1 的 L2.8 种子 0 归档。前三笔盈利占正贡献列按所有正贡献统计，含期末标记。',
        *diagnosis_section(diagnosis),
        '## 全池收益、风险和硬线',
        table(['方案', '杠杆', '2024', '2025', '2025 亏损种子', '两年复合', '最大回撤', '账户最差月均值',
               '最低单月（月 · 种子 · 收益）'],
              list(outcome_lines(full))),
        table(['方案', '杠杆', '胜率超线种子 24/25', '不足 52 笔种子 24/25', '同时最多', '每日最多',
               '主动多头峰值', '两年亏损种子', '最差两年收益'], previous.hard_lines(full)),
        '逐种子执行 35% 胜率、每年 52 笔、15 仓、主动单票 30% 和两年不亏硬线。'
        '收盘仓位可随价格和权益漂移。最差月按每账户月度净值先取最低，再在种子间等权。'
        '最低单月列保留最差的单一实际账户及月份。',
        '### 同种子对 E-a 的配对',
        table(['候选', '杠杆', 'v4 均差 ± 标准误', '2024', '2025', '两年', '最大回撤', '最差月',
               '段内资金占比', '半段数'], list(pair_lines(full))),
        '收益及权重差以百分点报告。回撤用负值，正差表示回撤变浅。'
        'G1 已逐种子送入 contract.compare。G1 包含前夜预置与开盘、盘中路径，E2E2 沿用 E-a 的收盘代理与次开管理。'
        '合同对 G1 返回诊断及空分差。 [预登记](PREREG_CN.md) · [逐种子合同记录](/root/replication-jobs/e2e2/accounts.jsonl)',
        '## 闸门实际收紧与公开段覆盖',
        table(['方案', '杠杆', '年份', '收紧日', '毛预算下降日', '开仓限额下降日', '收紧且收盘超有效预算日'],
              list(gate_lines(full))),
        '占比以该年交易日作分母。收紧指毛预算或开仓限额至少一项下降。'
        'L1 下 1.8 倍名义预算不改变 1.0 倍实际预算。闸门只限制新增资金，收盘超预算反映存量及价格漂移。',
        table(['候选', '杠杆', '收紧日交叠的公开段', '有持仓段数', '段内首开段数', '中点前首开段数', '段内资金权重日'],
              list(cover_lines(full))),
        '两边使用每个候选在该种子实际收紧的同一批日子，再对种子等权。'
        '少覆盖统计 E-a 覆盖、候选丢失的段数，净差同时计入候选新增的段。'
        '一个权重日相当于一天把净值的 100% 用于公开段。反馈由各账户自身的已平结果驱动。',
        '## L0 和 N1 诊断',
        table(['池', '杠杆', '方案', 'v4', '两年收益', '最大回撤', '半段', '段内资金占比', '同档全池种子 0 v4'],
              list(local_lines(data, bases))),
        'L0 喂公开标的和日期，N1 喂冻结的公开标的。合同将两种提示池配对标为诊断。',
        conclusion(full),
        '## 核对',
        f'{seal["count"]} 个账户的成交与逐日净值逐一对账，E-a 26 个账户逐笔和净值摘要与 E2E1 完全一致。'
        f'首开、次开加仓均核对成交后毛敞口。最大现金残差 {max(r["cash_error"] for r in data):.2e}，'
        f'重放峰值 RSS {seal["peak_rss_mib"]:.1f} MiB。所有结果来自 2024–25 合并拟合。'
        ' [运行记录](/root/replication-jobs/e2e2/replay.log) · [输入和代码指纹](/root/replication-jobs/e2e2/manifest.json)',
    ]
    (OUT/'REPORT_CN.md').write_text('\n\n'.join(parts)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
