"""Verify the archived accounts and render the E2E7 historical readout."""
from collections import Counter, defaultdict
import csv
from math import isclose
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E6.report import pool_lines, spirit_rows
from studies.martin_luk.flow.rounds.LK1 import likeness

from .pool import BASE, MIN_SEGMENTS, PLANS
from .run import (
    DUMP, LEVELS, METRICS, OUT, PREVIOUS, ROOT, SEEDS, YEARS, cases,
    compare_rows, controls, ea, key, previous, read_rows,
)

RETURN_COLUMNS = ['2024 收益', '2025 收益', '两年复合', '最大回撤', '半段', '钱在段上']


def verify():
    seal = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/p) == digest for p, digest in seal['outputs'].items())
    gate = ea.reading(OUT/'preflight.json')
    chosen, measured = gate['chosen'], gate['measured']
    assert len(measured[BASE]['segments']) == 28
    for arm, fallback in PLANS:
        primary = measured[arm]['early'] >= MIN_SEGMENTS
        assert (fallback in measured) == (not primary)
        expected = arm if primary else fallback if measured[fallback]['early'] >= MIN_SEGMENTS else None
        assert chosen.get(arm) == expected
    for arm, value in measured.items():
        members = value['segments']
        assert len(members) == 28 and len({r['segment'] for r in members}) == 28
        for year, stats in value['annual'].items():
            legs = [r for r in members if r['anchor'].startswith(year)]
            daily = [r for d, r in gate['daily'][arm].items() if d.startswith(year)]
            assert len(legs) == {'2024': 9, '2025': 19}[year]
            assert len(daily) == {'2024': 252, '2025': 250}[year]
            assert stats['early'] == sum(bool(r['pool_days']) for r in legs)
            assert stats['pool'] == fmean(r['main']+r['small'] for r in daily)
            assert stats['signals'] == fmean(r['a']+r['b'] for r in daily)
        assert value['early'] == sum(stats['early'] for stats in value['annual'].values())
    old = controls(ea.reading(PREVIOUS/'manifest.json'))
    archived = previous.controls()
    for k, row in old.items():
        _, pool, level, seed, sort = k
        if sort == 'PF1':
            original = archived[pool, level, seed]
            assert row['ledger_sha256'] == original['ledger_sha256'] and row['summary'] == original['summary']
    control_code = old[BASE, 'full', 'L2.8', 0, 'code']['summary']
    audit = ea.reading(previous.AUD6)
    for metric, reference in (('v4', audit['card']['score']), ('compound', audit['cumulative']),
                              ('drawdown', audit['drawdown'])):
        assert isclose(control_code[metric], reference, abs_tol=1e-9)

    rows = list(read_rows(OUT/'accounts.jsonl'))
    current = {key(r): r for r in rows}
    assert len(rows) == seal['count'] and tuple(cases(chosen)) == tuple(current)
    checked = set()
    counts = Counter()
    for path, source in ((PREVIOUS/'ledgers.jsonl.gz', old), (OUT/'ledgers.jsonl.gz', current)):
        for ledger in read_rows(path):
            k = key(ledger)
            if k not in source:
                continue
            assert k not in checked
            checked.add(k)
            row = source[k]
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
            assert ea.dn.period_results(ledger['curve']) == row['periods']
            assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
            arm, pool, level, seed, sort = k
            if arm != BASE:
                reference = old[BASE, pool, level, seed, sort]
                pair = compare_rows(row, reference, METRICS)
                assert pair == row['vs_ridx']
                assert all(p['kind'] == 'diagnostic' and p['delta'] is None and p['reasons'] for p in pair.values())
                counts['full_pf1_pairs' if pool == 'full' and sort == 'PF1' else
                       'code_pairs' if sort == 'code' else 'n1_pairs'] += 1
                if sort == 'code':
                    assert compare_rows(row, current[arm, pool, level, seed, 'PF1'], METRICS) == row['vs_pf1']
                    if arm == 'C3-soft':
                        parent = current[gate['inherited']['C3'], pool, level, seed, sort]
                        assert row['ledger_sha256'] == parent['ledger_sha256']
    assert checked == old.keys() | current.keys()
    segments = defaultdict(set)
    with (OUT/'segments.csv').open(encoding='utf-8', newline='') as stream:
        for leg in csv.DictReader(stream):
            k = leg['arm'], 'full', leg['leverage'], int(leg['seed']), leg['sort']
            assert leg['segment'] not in segments[k]
            segments[k].add(leg['segment'])
    assert segments.keys() == {k for k in current if k[1] == 'full'}
    for k, values in segments.items():
        assert values == {r['segment'] for r in measured[k[0]]['segments']}
    counts.update(controls=len(old), ledgers=len(current), segments=sum(map(len, segments.values())))
    return old | current, gate, dict(counts, peak_rss_mib=seal['peak_rss_mib'])


def likeness_table(full, arms):
    body = []
    for arm in arms:
        by_level = {level: {r['seed']: r['likeness'] for r in full[arm, level, False]} for level in LEVELS}
        lines = likeness.render(by_level).splitlines()
        body.extend(f'| {arm} {line}' for line in lines[2:])
    return '\n'.join([f'| 方案 {lines[0]}', f'| --- {lines[1]}', *body])


def gate_table(gate):
    measured, chosen = gate['measured'], gate['chosen']
    order = [BASE, *(a for pair in PLANS for a in pair)]
    for arm in order:
        if arm not in measured:
            yield [arm, *(['—']*5), '主值达到门禁，回退未触发']
            continue
        row = measured[arm]
        annual = row['annual']
        cols = ['／'.join(show(annual[y][k], fmt) for y in YEARS)
                for k, fmt in (('early', '.0f'), ('anchor', '.0f'), ('pool', '.2f'), ('signals', '.2f'))]
        decision = '历史对照' if arm == BASE else '进入账户' if arm in chosen.values() else '停止在门禁'
        yield [arm, f'{row["early"]}/28', *cols, decision]


def seeds(index, arms, sort):
    pools = ('full',) if sort == 'code' else ('L0', 'N1')
    for pool in pools:
        for arm in arms:
            for level in LEVELS:
                reference = index[BASE, pool, level, 0, sort]
                if pool == 'L0':
                    row = reference
                    pair = compare_rows(row, reference, METRICS)
                else:
                    row = index.get((arm, pool, level, 0, sort))
                    if row is None:
                        yield [arm, level, *(['—']*9)]
                        continue
                    pair = row.get('vs_ridx') or compare_rows(row, reference, METRICS)
                amounts = [show(pair[k]['candidate'], fmt) for k, fmt in zip(
                    (*YEARS, 'compound', 'drawdown', 'half', 'money_share'),
                    ('+.2%', '+.2%', '+.2%', '.2%', '.0f', '.2%'), strict=True)]
                scores = [show(pair['v4'][field]) for field in ('reference', 'candidate')]
                if sort == 'code':
                    pf1 = index[arm, pool, level, 0, 'PF1']
                    same_arm = row.get('vs_pf1') or compare_rows(row, pf1, METRICS)
                    yield [arm, level, show(same_arm['v4']['reference']), *scores, *amounts]
                else:
                    full_score = index[arm, 'full', level, 0, 'PF1']['summary']['v4']
                    yield [pool, arm, level, *scores, show(full_score), *amounts]


def direction_rows(full, arms):
    for arm in arms:
        for level in LEVELS:
            rows = full[arm, level, False]
            pairs = [r['vs_ridx'] for r in rows]
            def pair(metric, fmt):
                return '／'.join(show(fmean(p[metric][side] for p in pairs), fmt)
                                for side in ('reference', 'candidate'))
            yield [arm, level, pair('v4', '.2f'), pair('2024', '+.2%'), pair('2025', '+.2%'),
                   pair('compound', '+.2%'), pair('drawdown', '.2%'), pair('half', '.2f'),
                   pair('2025/holdings', '.2f'), pair('money_share', '.2%'),
                   f'{sum(p["v4"]["kind"] == "diagnostic" for p in pairs)}/{len(rows)}']


def attribution_rows(full):
    e2e5 = {(r['leverage'], r['seed']): r for r in read_rows(OUT.with_name('e2e5')/'accounts.jsonl')
            if r['pool'] == 'full' and r['arm'] == BASE}
    for (arm, level, _), rows in full.items():
        if arm == BASE:
            archived = [e2e5[level, r['seed']] for r in rows]
            assert all(a['ledger_sha256'] == r['ledger_sha256'] for a, r in zip(archived, rows, strict=True))
            rows = archived
        yield [arm, level, *[show(fmean(r['attribution'][k] for r in rows), '+.2%')
                             for k in ('inside', 'outside', 'post_peak')],
               show(-fmean(r['attribution']['finance'] for r in rows) or 0., '+.2%')]


def render(index, gate, checks):
    chosen = list(gate['chosen'].values())
    arms = [BASE, *chosen]
    full = groups(r for r in index.values() if r['sort'] == 'PF1')
    assert all(len(full[a, l, False]) == len(SEEDS) for a in arms for l in LEVELS)
    measured = gate['measured']
    stop = [a for a in measured if a not in arms]
    for arm in stop:
        assert measured[arm]['early'] < MIN_SEGMENTS
    excluded = {a: [r['segment'] for r in measured[a]['segments'] if not r['first_in_pool']] for a in measured}
    hard_stop = [g.split(':') for g in excluded['C3'] if g not in excluded[gate['inherited']['C3']]]
    stop_names = '、'.join(f'{code.removeprefix("US.")}（{anchor}）' for code, anchor, _ in hard_stop)

    def avg_metric(arm, level, group, metric):
        return fmean(r[group][metric] for r in full[arm, level, False])

    def code(arm, level, metric):
        row = index[arm, 'full', level, 0, 'code']
        pair = row.get('vs_ridx') or compare_rows(row, row, METRICS)
        return pair[metric]['candidate']

    def strength_line(arm):
        return '／'.join(show(code(arm, lev, 'v4')) for lev in LEVELS)

    intro = (
        f'C2 将 2025 年观察池由 {measured[BASE]["annual"]["2025"]["pool"]:.1f} 只收至 '
        f'{measured["C2"]["annual"]["2025"]["pool"]:.1f} 只，并保住 {measured["C2"]["early"]}/28 段，'
        f'C3 硬筛只保住 {measured["C3"]["early"]}/28 段，按预登记回退到仅在竞争时加分。\n'
        f'种子 0 撤掉 PF1 后，R-idx 的 L2.8／L1 v4 为 {strength_line(BASE)}，'
        f'C1 为 {strength_line("C1")}，C2 与 C3-soft 同为 {strength_line("C2")}。\n'
        f'C2 的 L2.8 两年平均持仓为 {avg_metric("C2", "L2.8", "likeness", "concurrent_mean"):.2f} 只'
        f'（R-idx {avg_metric(BASE, "L2.8", "likeness", "concurrent_mean"):.2f} 只），'
        f'两年复合均值 {avg_metric("C2", "L2.8", "summary", "compound"):+.2%}'
        f'（R-idx {avg_metric(BASE, "L2.8", "summary", "compound"):+.2%}），'
        '本轮保留 R-idx 为基线。'
    )
    results = [
        '# E2E7 · 收干净观察池', intro,
        '## 像不像他',
        likeness_table(full, arms),
        '账户表按 11 个种子等权。LK1 的胜率和平均赢亏按已平仓计算，收盘仓位峰值含价格漂移。' + likeness.sources(),
        '## 神似标尺',
        table(['方案', '档', '胜率（20–30%）', '平均赢（+18% 到 +25%）', '平均亏（−4% 到 −6%）',
               '盈亏比（3–4）', '平均持仓（5–8 只）', '赢家主动仓位中位', '赢家收盘峰值中位（20–30%）',
               '最大回撤（幅度 ≤45%）', '两年收益', '前三大赢单的 20 日均额中位（百万美元）',
               '前三大赢单的 ADR 中位', '前三大赢单交叠公开段', '账户前三笔占正利润'], spirit_rows(full)),
        '审美列用每个种子贡献最大的三笔已平仓多头。Martin 段首前夜 20 日均额和 ADR 中位分别为 '
        '323 百万美元和 7.74%。 [E2E2 口径](../E2E2/REPORT_CN.md)',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年份', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '冻结胜率项在 30% 以内给满分。2024 年多空项缺公开基准，2025 年纯多账户该项为 0。',
        '## 撤掉 PF1 排序 · 全池种子 0',
        table(['方案', '档', '原 PF1 v4', 'R-idx 代码序 v4', '代码序 v4', *RETURN_COLUMNS],
              seeds(index, [BASE, *(a for a in measured if a != BASE)], 'code')),
        'C3 硬筛停在门禁。纯代码序使用完整代码排序，保留 C2 的三维截池，同时移除 PF1 和 C3-soft 的同伴组加分。'
        'C2 和 C3-soft 的两档种子 0 逐笔及净值哈希相同。 [AUD6 代码序复核](/root/replication-jobs/aud6/AUDIT_CN.md)',
        '## 前置门禁',
        table(['取值', '首半段曾入池', '入池段数 24／25', '段首入池 24／25', '日均池 24／25',
               '日均信号 24／25', '处置'], gate_table(gate)),
        f'门禁用时 {gate["seconds"]:.1f} 秒，覆盖区间为锚定日至交易日中点（含中点）。'
        f'相对 C2，C3 硬筛额外挡掉 {len(hard_stop)} 段，分别是 {stop_names}。'
        '信号为股日掩码和账户限制前的 A／B 日 K 触发。'
        ' [逐段和逐日门禁](/root/replication-jobs/e2e7/preflight.json)',
        'R-idx、C1、C2 的首半段名单覆盖是同一批 25 段，缺 AMC、QUBT 和 CRCL。'
        'C2 保留了上一轮 P-cap 漏掉的 TSLA 和 AMD，分别在 10 月 6 日和 10 月 9 日首次入池。'
        '2025 年段首入池由 15 降到 10，首半段有信号由 15 降到 12。'
        ' [E2E6 观察池结果](../E2E6/REPORT_CN.md)',
        '## 观察池、入场与资金',
        table(['方案', '档', '年份', '日均池', '日均信号', '日均首开', '中点前曾入池', '持仓交叠段',
               '有信号未成交段', '有有效单未成交段', '中点后首开段', '阶段 6 中点后首开',
               '半段', '日均收盘持仓', '钱在他段上'], pool_lines(full)),
        '未成交段沿 E2E4 阶段 3，指中点前有 A／B 信号却到段峰仍无持仓交叠。有效单还须过股日掩码和初始保护价检查，'
        '余下的未成交同时可能涉及队列、仓位及敞口预算。中点后首开含所有阶段。段内资金为段内权重日除以全部多头权重日。'
        ' [逐段逐种子](/root/replication-jobs/e2e7/segments.csv)',
        '## 年收益、回撤与硬线',
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年复合',
               '最大回撤', '最差月均值', '最低单月（月 · 种子 · 收益）'], outcome_lines(full)),
        table(['方案', '档', '胜率超 35% 种子 24／25', '不足 52 笔种子 24／25',
               '同时最多', '每日最多', '主动单票最高', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        '## 合同配对',
        table(['方案', '档', 'v4', '2024 收益', '2025 收益', '两年复合', '最大回撤', '两年半段',
               '2025 平均持仓', '两年段内资金', '历史诊断对数'], direction_rows(full, chosen)),
        '表内各格按 R-idx／候选给出同档同种子原值均值。底层 3,433 个代码来自事后冻结快照，'
        '比较合同将配对归为历史诊断，扣除 PF1 后仍保留样本内拟合的池阈值。'
        ' [合同原始记录](/root/replication-jobs/e2e7/accounts.jsonl) · [AUD6 数据时点](/root/replication-jobs/aud6/AUDIT_CN.md)',
        'L2.8 下，三组代码序 v4 与两年收益原值都高于 R-idx，对应种子 0 回撤稍深。'
        '11 种子主跑里，C1 仍拿到 7.82 个半段，接近 R-idx 的 8.45，'
        '2025 年收益为 +55.06%／+47.21%。C2 把池收到 80 只以内，2025 年买晚从 3.73 段降到 2.45，'
        '两年半段降到 4.18。C3-soft 的回撤 −55.71% 为本档最浅，2025 年收益 +64.35%，'
        '两年收益仍低于 R-idx。三个取值的两年平均持仓均超过 12 只，持续供单和持仓集中是不同的结果。',
        'L1 下，C1 和 C2 主跑两年分别为 +131.22% 和 +149.18%（R-idx +125.93%），'
        '最大回撤幅度均约 41%，2025 年均为 0/11 亏损（R-idx 7/11）。'
        'C1 捕获半段 3.64 和段内资金 7.02%，均高于 R-idx 的 2.18 和 6.27%。'
        'C2 的 2025 年收益 +46.24% 为本档最高，半段 1.91，段内资金 5.11%。'
        'C3-soft 继续减少买晚，半段和两年收益分别为 1.00 和 +97.89%。'
        '三组代码序都只量了种子 0，C1 两档均多拿了半段，C2／C3-soft 在 L2.8 与 R-idx 同为 2 段。',
        '## 2025 年段内与段外收益',
        table(['方案', '档', '段内贡献', '段外贡献', '其中段后贡献', '融资贡献'], attribution_rows(full)),
        '按股日盯市及含费成交对账，单位为各账户年初净值的百分点。跨年仓从年初重新计贡献。'
        ' [E2E4 归因口径](/root/replication-jobs/e2e4/REPORT_CN.md)',
        '## L0 与 N1 · 种子 0 提示诊断',
        table(['提示池', '方案', '档', '同提示池 R-idx v4', '方案 v4', '全池种子 0 PF1 v4', *RETURN_COLUMNS],
              seeds(index, arms, 'PF1')),
        'L0 给票给日期，直接沿用已核验的 R-idx 账本。N1 仅给票名，在全池资格和排序确定后限制为公开票名单。'
        '全池种子 0 的 PF1 与代码序 v4 在前表并列。',
        '## 时点与复算',
        table(['环节', '冻结时点'], [
            ('池资格、三维截池、同伴组、PF1、指数闸门', '下单日前一交易日收盘及以前'),
            ('A／B 触发与首开', '当日日 K 确认并用同一收盘成交代理'),
            ('加仓、分批和离场', '收盘确认后次个可交易期开盘'),
            ('样本与评估', '2023 暖机，2024–25 合并拟合，公开段用于拟合及事后评价'),
        ]),
        'C3 的走强取冻结 JS1／CAP1 前夜同伴分数 >0.5，沿缓存的缺组回退。'
        'C3-soft 在竞争时将走强票的 PF1 logits 加 1.0。C2 的成交额只作资格下限，'
        '截池距离使用 ADR、涨幅经验分位和已完成四周区间位置。',
        f'核验 {checks["ledgers"]} 个新增账本和 {checks["controls"]} 个归档 R-idx 账本。'
        f'主读数同种子配对 {checks["full_pf1_pairs"]} 对，研究运行峰值 RSS {checks["peak_rss_mib"]:.1f} MiB。'
        ' [预登记](PREREG_CN.md) · [复算](README_CN.md) · [核验记录](/root/replication-jobs/e2e7/verification.json)',
    ]
    return '\n\n'.join(results)+'\n'


if __name__ == '__main__':
    index, gate, checks = verify()
    result = render(index, gate, checks)
    DUMP(OUT/'verification.json', checks)
    for folder in (OUT, ROOT):
        (folder/'REPORT_CN.md').write_text(result, encoding='utf-8')
