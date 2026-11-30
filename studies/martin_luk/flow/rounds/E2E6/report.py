"""Reconcile the sealed E2E6 replay and render the paired historical readout."""
from collections import Counter, defaultdict
import csv
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import avg, groups, hard_lines, score_lines, show, stats_lines, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows
from studies.martin_luk.flow.rounds.LK1 import likeness

from .pool import ARMS, BASE, DIMENSIONS
from .run import LEVELS, METRICS, OUT, ROOT, SEEDS, YEARS, cases, controls, dump, ea, key

CANDIDATES = ARMS[1:]


def verify():
    seal = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(path) == sha for path, sha in seal['sources'].items())
    assert all(ea.Q.sha(OUT/path) == sha for path, sha in seal['outputs'].items())
    rows = list(likeness.read_rows(OUT/'accounts.jsonl'))
    by_key = {key(row): row for row in rows}
    assert len(rows) == len(by_key) == seal['count'] and tuple(by_key) == tuple(cases())
    seen = set()
    archived = controls()
    checked = Counter()
    for ledger in likeness.read_rows(OUT/'ledgers.jsonl.gz'):
        case = key(ledger)
        assert case not in seen
        seen.add(case)
        row = by_key[case]
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        arm, pool, level, seed, sort = case
        assert row['mask_sha256'] == seal['masks'][str(seed)]
        if arm == BASE and sort == 'PF1':
            old = archived[pool, level, seed]
            assert row['ledger_sha256'] == old['ledger_sha256'] and row['summary'] == old['summary']
            checked['archived_controls'] += 1
        if arm != BASE:
            pair = compare_rows(row, by_key[BASE, pool, level, seed, sort], METRICS)
            assert pair == row['vs_ridx'] and all(p['delta'] is None and p['reasons'] for p in pair.values())
            checked['primary_contract_pairs' if pool == 'full' and sort == 'PF1' else
                    'code_contract_pairs' if sort == 'code' else 'hint_contract_pairs'] += 1
        if sort == 'code':
            assert compare_rows(row, by_key[arm, pool, level, seed, 'PF1'], METRICS) == row['vs_pf1']
            checked['sorting_contract_pairs'] += 1
        if pool == 'L0':
            assert row['ledger_sha256'] == by_key[BASE, pool, level, seed, sort]['ledger_sha256']
    assert seen == by_key.keys()
    counts = defaultdict(Counter)
    with (OUT/'segments.csv').open(encoding='utf-8', newline='') as stream:
        for detail in csv.DictReader(stream):
            case = (detail['arm'], 'full', detail['leverage'], int(detail['seed']), detail['sort'])
            counts[case][detail['year']] += 1
    assert set(counts) == {case for case in by_key if case[1] == 'full'}
    assert all(c == {'2024': 9, '2025': 19} for c in counts.values())
    return rows, dict(checked, ledgers=len(seen), segments=sum(sum(c.values()) for c in counts.values()),
                      peak_rss_mib=seal['peak_rss_mib'])


def likeness_table(full):
    body = []
    for arm in ARMS:
        lines = likeness.render({level: {r['seed']: r['likeness'] for r in full[arm, level, False]}
                                 for level in LEVELS}).splitlines()
        body.extend(f'| {arm} {line}' for line in lines[2:])
    return '\n'.join([f'| 方案 {lines[0]}', f'| --- {lines[1]}', *body])


def spirit_rows(full):
    for row, group in zip(stats_lines(full), full.values(), strict=True):
        winners = [t for seed in group for t in seed['taste']]
        extra = [median(t['turnover']/1e6 for t in winners), median(t['adr'] for t in winners)] if winners else [None, None]
        yield [*row, show(extra[0], '.0f'), show(extra[1], '.2%'),
               f'{sum(t["known_leg"] for t in winners)}/{len(winners)}',
               show(avg(r['top3_share'] for r in group), '.2%')]


def pool_lines(full):
    for (arm, level, _), rows in full.items():
        for year in YEARS:
            annual = [r['annual_pool'][year] for r in rows]
            labels = ('pool', 'signal_count', 'entries', 'in_pool', 'held', 'queue', 'queue_valid',
                      'late', 'late_step6', 'half', 'holdings', 'money')
            values = [show(fmean(r[k] for r in annual), '.2%' if k == 'money' else '.2f') for k in labels]
            yield [arm, level, year, *values]


def pair_values(row, other, chosen, field='vs_ridx'):
    values = row.get(field) or compare_rows(row, other, METRICS)
    score = values[chosen]
    return show(score['reference']), show(score['candidate'])


def contract_lines(full):
    for arm in CANDIDATES:
        for level in LEVELS:
            rows = full[arm, level, False]
            pairs = [r['vs_ridx']['v4'] for r in rows]
            totals = [show(fmean(p[value] for p in pairs)) for value in ('reference', 'candidate')]
            diagnostic = sum(p['kind'] == 'diagnostic' for p in pairs)
            yield [arm, level, *totals, f'{diagnostic}/{len(pairs)}', '—']


def seed_lines(rows, sort):
    indexed = {key(row): row for row in rows}
    pools = ('full',) if sort == 'code' else ('L0', 'N1')
    for pool in pools:
        for level in LEVELS:
            for arm in ARMS:
                row = indexed[arm, pool, level, 0, sort]
                base = indexed[BASE, pool, level, 0, sort]
                summary = row['summary']
                score_base, score = pair_values(row, base, 'v4')
                if sort == 'code':
                    score_pf1, _ = pair_values(row, indexed[arm, pool, level, 0, 'PF1'], 'v4', 'vs_pf1')
                    head = [arm, level, score_pf1, score, score_base]
                else:
                    head = [pool, arm, level, score_base, score]
                yield [*head, *[show(summary['annual'][y]['return_'], '+.2%') for y in YEARS],
                       show(summary['compound'], '+.2%'), show(summary['drawdown'], '.2%'),
                       show(summary['half'], '.0f'), show(summary['money_share'], '.2%')]


def direction(arms, full):
    result = {}
    for arm in arms:
        result[arm] = {}
        for level in LEVELS:
            rows = full[arm, level, False]
            pairs = [r['vs_ridx'] for r in rows]

            def both(metric):
                return [fmean(p[metric][side] for p in pairs) for side in ('candidate', 'reference')]

            result[arm][level] = dict(
                **{name: c < b for name in ('queue', 'late', 'holdings')
                   for c, b in [both(f'2025/{name}')]},
                **{name: c >= b for name in ('in_pool', 'half')
                   for c, b in [both('2025/in_pool' if name == 'in_pool' else 'half')]},
                money=both('2025/money')[0] > both('2025/money')[1],
                hard=all(all(r['hard'].values()) for r in rows))
    return result


def report(rows, checks, fit):
    primary = [r for r in rows if r['sort'] == 'PF1']
    full = groups(primary)
    assert all(len(full[arm, lev, False]) == len(SEEDS) for arm in ARMS for lev in LEVELS)
    decision = direction(CANDIDATES, full)
    supported = [arm for arm, levels in decision.items() if all(all(tests.values()) for tests in levels.values())]

    def annual(arm, level, year, metric):
        return fmean(r['annual_pool'][year][metric] for r in full[arm, level, False])

    def common(year, metric):
        return '／'.join(show(annual(arm, 'L2.8', year, metric), '.2f') for arm in ARMS)

    def cap_pair(metric, fmt='.2f'):
        return '／'.join(show(annual(arm, 'L2.8', '2025', metric), fmt) for arm in (BASE, 'P-cap'))

    def annual_returns(arm):
        return '／'.join(show(fmean(r['summary']['annual']['2025']['return_']
                                   for r in full[arm, level, False]), '+.2%') for level in LEVELS)

    hard_pass = all(all(r['hard'].values()) for r in primary if r['pool'] == 'full')
    summary = (
        '2025 年全池日均观察数在 R-idx、P-q、P-cap、P-sector 下依次为 '
        f'{common("2025", "pool")} 只，日均信号为 {common("2025", "signal_count")} 个。\n'
        f'2025 年 L2.8 下，R-idx 和 P-cap 的中点后首开段数分别为 {cap_pair("late")}，'
        f'日均持仓为 {cap_pair("holdings")} 只，钱在公开段上的比例为 {cap_pair("money", ".2%")}。\n'
        + ('三种取值均守住账户硬线，' if hard_pass else '')
        + (f'方向条件满足者为 {"、".join(supported)}，比较合同将本轮归为历史诊断，底座保留 R-idx。'
           if supported else '均未同时满足两档方向条件，底座保留 R-idx。'))
    format_feature = {'adr20': ('ADR20', 1, '.2%'), 'turnover20': ('20 日均额（百万美元）', 1e6, '.2f'),
                      'return_rank': ('60／126 日涨幅分位', 1, '.2%'),
                      'week_location': ('完成四周区间位置', 1, '.2%')}
    fit_rows = []
    for i, name in enumerate(DIMENSIONS):
        label, scale, fmt = format_feature[name]
        fit_rows.append([label, fit['counts'][i], *[show(q[i]/scale, fmt) for q in fit['quantiles']]])
    anchor_counts = [sum(a['in_pool'][arm] for a in fit['anchors']) for arm in ARMS]
    flags = {'queue': '未成交段', 'late': '买晚', 'holdings': '持仓', 'in_pool': '中点前入池',
             'half': '两年半段', 'money': '段内资金', 'hard': '硬线'}
    failed = [[arm, level, '、'.join(flags[name] for name, passed in tests.items() if not passed) or '—']
              for arm, levels in decision.items() for level, tests in levels.items()]
    results_cols = ['2024 收益', '2025 收益', '两年复合', '最大回撤', '两年半段', '两年钱在段上']
    parts = [
        '# E2E6 · 收窄观察池和偏好区间', summary,
        '## 像不像他', likeness_table(full),
        'LK1 的胜率和平均赢亏按已平仓计算。收盘仓位峰值包含价格漂移。' + likeness.sources(),
        '## 神似标尺',
        table(['方案', '档', '胜率（20–30%）', '平均赢（+18% 到 +25%）', '平均亏（−4% 到 −6%）',
               '盈亏比（3–4）', '平均持仓（5–8 只）', '赢家主动仓位中位', '赢家收盘峰值中位（20–30%）',
               '最大回撤（幅度 ≤45%）', '两年收益', '前三大赢单的 20 日均额中位（百万美元）',
               '前三大赢单的 ADR 中位', '前三大赢单交叠公开段', '账户前三笔占正利润'], spirit_rows(full)),
        '审美取各种子已平仓贡献最大的三笔多头。流动性和 ADR 使用入场前夜值，Martin 的段首前夜中位分别为 '
        '323 百万美元和 7.74%。交叠列记录实际买到的公开主升浪。 [E2E2 审美口径](../E2E2/REPORT_CN.md)',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年份', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '2024 年多空分项缺少公开基准，2025 年纯多账户该项为 0。冻结胜率分项在 30% 以内给满分。',
        '## 观察池与段内资金',
        table(['方案', '档', '年份', '日均池', '日均信号', '日均首开', '中点前入过池', '持有交叠段',
               '阶段 3', '阶段 3 有效单', '中点后首开', '阶段 6 中点后首开', '半段', '日均收盘持仓', '钱在他段上'],
              pool_lines(full)),
        '2024 年 9 段，2025 年 19 段。阶段 3 沿 E2E4，指中点前有池内 A/B 信号但到段峰无交叠交易。'
        '阶段 3 有效单要求至少一日通过股日掩码和初始保护价检查。这个计数同时受上游供单和账户约束影响。'
        '中点后首开涵盖所有阶段，阶段 6 子集给出 E2E4 的 3.73 段口径。建仓早于段首且延续到段内计作已覆盖。'
        '段内资金以各账户全年段内收盘权重日除以全部多头收盘权重日后按种子等权。'
        ' [逐段逐种子](/root/replication-jobs/e2e6/segments.csv)',
        '## 年收益、回撤与硬线',
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年复合', '最大回撤',
               '最差月均值', '最低单月（月 · 种子 · 收益）'], outcome_lines(full)),
        table(['方案', '档', '胜率超 35% 种子数 24/25', '不足 52 笔种子数 24/25', '同时最多',
               '每日最多', '最高主动仓位', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        '## 合同配对与判定',
        table(['方案', '档', 'R-idx v4 原值均值', '候选 v4 原值均值', '合同判为诊断的配对', '合同分差'],
              contract_lines(full)),
        '各账户按同档同种子送入 contract.compare。沿 AUD6，3,433 只底层股票来自事后冻结的快照，'
        '合同保留原值和拒配理由，分差留空。2024–25 合并拟合同时用于区间和 PF1，收盘成交沿用收盘前代理。'
        ' [AUD6](/root/replication-jobs/aud6/AUDIT_CN.md) · [合同原始记录](/root/replication-jobs/e2e6/accounts.jsonl)',
        table(['方案', '档', '未达到预登记的方向条件'], failed),
        '2025 年 P-q 和 P-sector 的阶段 3 段数大幅减少。'
        f'R-idx、P-q、P-cap、P-sector 的中点前入池段数依次为 {common("2025", "in_pool")} 段。'
        'P-q 和 P-sector 在 L2.8 的段内交叠与半段数也都低于 R-idx。'
        'P-cap 收窄后，TSLA 和 AMD 的对应公开段在中点前均未入池。'
        f'P-cap 的两档 2025 年收益原值为 {annual_returns("P-cap")}，R-idx 为 {annual_returns(BASE)}。'
        f'P-cap L2.8 的段内资金偏低，L1 中点后才首开为 {annual("P-cap", "L1", "2025", "late"):.2f} 段，'
        f'R-idx 为 {annual(BASE, "L1", "2025", "late"):.2f} 段。'
        ' [逐段逐种子](/root/replication-jobs/e2e6/segments.csv)',
        '## 撤掉 PF1 排序 · 全池种子 0',
        table(['方案', '档', '原 PF1 v4', '代码序 v4', '代码序 R-idx v4', *results_cols], seed_lines(rows, 'code')),
        '只把账户竞争时的 PF1 换成完整代码序。各方案仍使用自身的池子，P-cap 仍以偏好距离截池。'
        '代码序 R-idx L2.8 种子 0 的 v4、两年收益和回撤与 AUD6 一致。',
        '## L0 和 N1 · 种子 0 提示诊断',
        table(['提示池', '方案', '档', '本提示池 R-idx v4', '方案 v4', *results_cols], seed_lines(rows, 'PF1')),
        'L0 沿冻结执行诊断直接提供公开票和日期。N1 仅提供公开票，按全池入池资格与当日信号建仓。合同将两类记为提示诊断。',
        '## 偏好拟合与复算',
        table(['前夜特征', '有效段首', 'P10', 'P20', 'P50', 'P80', 'P90'], fit_rows),
        f'P-cap 的上限 N 为 {fit["cap"]} 只。R-idx、P-q、P-cap、P-sector 在公开段首实际入池分别为 '
        + '／'.join(map(str, anchor_counts)) + ' 段，分母 28。P-sector 用 PF0 已冻结的七个 ETF，根据前夜 60 日收益相关性配对，'
        '以匹配 ETF 的 JS1 多头阶段判资格。 [预登记](PREREG_CN.md) · [逐日观察池和拟合数据](/root/replication-jobs/e2e6/pool.json)',
        f'核验 {checks["ledgers"]} 个账户账本，{checks["archived_controls"]} 个原 R-idx 的逐笔、净值与分数对齐 E2E2。'
        f'全池主读数合同配对 {checks["primary_contract_pairs"]} 对，研究进程峰值 RSS {checks["peak_rss_mib"]:.1f} MiB。'
        ' [复算](README_CN.md) · [验证记录](/root/replication-jobs/e2e6/verification.json)',
    ]
    return '\n\n'.join(parts) + '\n', decision, supported


if __name__ == '__main__':
    rows, checks = verify()
    result, decision, supported = report(rows, checks, ea.reading(OUT/'pool.json'))
    dump(OUT/'verification.json', dict(checks, decision=decision, supported=supported))
    for folder in (OUT, ROOT):
        (folder/'REPORT_CN.md').write_text(result, encoding='utf-8')
