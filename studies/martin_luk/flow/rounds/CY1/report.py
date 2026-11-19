"""Check the account artifacts and render the per-fold and stitched results."""
from collections import Counter
from dataclasses import replace
from math import exp
from statistics import fmean

from studies.martin_luk.flow.rounds.KN1.report import average, pair_summary, pp, show, table
from studies.martin_luk.flow.rounds.KN4.report import cohort_label
from studies.trader_replication.contract import Manifest

from .replay import ARMS, BASES, LEVELS, OUT, Q, ROOT, SEEDS, YEARS, dn, ex1, kn1, write_row

METRICS = ('v4', 'compound', 'drawdown', 'money_share', 'half', 'weight_days', 'segment_days')
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
STITCHED = '两年拼接'


def identity(row):
    return tuple(row[k] for k in ('method', 'arm', 'leverage', 'seed'))


def stitch(early, late):
    assert identity(early) == identity(late) and early['mask_sha256'] == late['mask_sha256']
    a, b = (r['curve'] for r in (early, late))
    assert a['days'][-1] < b['days'][0]
    factor = a['equity'][-1]
    curve = dict(days=[*a['days'], *b['days']], equity=[*a['equity'], *(factor * x for x in b['equity'])])
    periods = dn.period_results(curve)
    annual = {**early['summary']['annual'], **late['summary']['annual']}
    metrics = dict(annual=annual, v4=fmean(x['v4'] for x in annual.values()),
                   compound=periods['cumulative'], drawdown=periods['drawdown'],
                   max_daily=max(r['summary']['max_daily'] for r in (early, late)))
    for k in ('segment_days', 'weight_days', 'half'):
        metrics[k] = sum(r['summary'][k] for r in (early, late))
    metrics['money_share'] = metrics['segment_days'] / metrics['weight_days']
    m1, m2 = (Manifest.from_dict(r['manifest']) for r in (early, late))
    manifest = replace(m1 if m1.hindsight else m2, period=(curve['days'][0], curve['days'][-1]))
    return dict(early, year=STITCHED, curve=curve, summary=metrics, annual=annual,
                manifest=manifest.to_dict(), segments=early['segments'] + late['segments'],
                positions=max(early['positions'], late['positions']),
                attribution={k: early['attribution'].get(k, 0.) + factor * late['attribution'].get(k, 0.)
                             for k in early['attribution'].keys() | late['attribution'].keys()},
                concentration={**early['concentration'], **late['concentration']},
                timely=early['timely'] + late['timely'], timely_weight=early['timely_weight'] + late['timely_weight'],
                cash_error=max(early['cash_error'], late['cash_error']))


def read_year(year, rules):
    account_path, ledger_path = (OUT / f'{name}-{year}.{ext}' for name, ext in
                                 (('accounts', 'jsonl'), ('ledgers', 'jsonl.gz')))
    seal = ex1.read(OUT / f'manifest-{year}.json')
    assert seal['rules'] == Q.sha(OUT / 'rules.json') and seal['seal'] == rules['seal']
    assert seal['fingerprint'] == Q.digest(dict(seal=seal['seal'], rules=seal['rules']))
    assert seal['accounts'] == Q.sha(account_path) and seal['ledgers'] == Q.sha(ledger_path)
    records = {}
    for row in kn1.jsonl(account_path):
        key = identity(row)
        assert key not in records and row['year'] == year and row['manifest']['code'] == seal['fingerprint']
        assert row['mask_sha256'] == seal['seal']['masks'][str(row['seed'])]
        summary, curve = row['summary'], row['curve']
        assert row['manifest']['period'] == [curve['days'][0], curve['days'][-1]] == seal['seal']['periods'][year]
        periods = dn.period_results(curve)
        assert (periods['cumulative'], periods['drawdown']) == (summary['compound'], summary['drawdown'])
        assert summary['v4'] == row['score']['score'] == summary['annual'][year]['v4']
        assert row['positions'] <= 15 and summary['max_daily'] <= 6
        records[key] = row
    train, = (y for y in YEARS if y != year)
    arms = (*BASES, *ARMS, *(('G1',) if rules['rules'][train]['rule'] is not None else ()))
    expected = {('cross', a, lev, s) for a in arms for lev in LEVELS for s in SEEDS}
    expected |= {('pooled', a, lev, s) for a in ARMS for lev in LEVELS for s in SEEDS}
    assert records.keys() == expected
    seen = set()
    g1 = {}
    for ledger in kn1.jsonl(ledger_path, compressed=True):
        key = identity(ledger)
        row = records[key]
        assert key not in seen and ledger['curve'] == row['curve']
        seen.add(key)
        assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert len(ledger['trades']) == row['summary']['annual'][year]['entries']
        assert len(ledger['blocked']) == row['blocked_intents']
        if row['arm'] == 'U1' and row['method'] == 'cross':
            g1[key[2:]] = {(t['entry'], t['code']): t for t in ledger['trades'] if t['side'] > 0}
        if row['arm'] == 'G1':
            denied = {(e['day'], e['code']) for e in ledger['blocked']}
            overlap = [t for key, t in g1.pop(key[2:]).items() if key in denied]
            row['matched_original'] = dict(n=len(overlap), pnl=sum(t['pnl'] for t in overlap))
    assert seen == {k for k in records if k[1] != 'T15n'}
    return records


def aggregate(rows):
    summary = [r['summary'] for r in rows]
    stats = {k: average(summary, k) for k in METRICS}
    segments = {r['segments'] for r in rows}
    assert len(segments) == 1
    stats.update(segments=segments.pop(), peak=max(r['positions'] for r in rows),
                 max_daily=max(m['max_daily'] for m in summary),
                 low=min(r['compound'] for r in summary),
                 loss_seeds=[row['seed'] for row in rows if row['summary']['compound'] < 0],
                 outside=fmean(r['attribution'].get('long_outside', 0.) for r in rows),
                 inside=fmean(r['attribution'].get('long_in_segment', 0.) for r in rows),
                 timely=average(rows, 'timely'), timely_weight=average(rows, 'timely_weight'),
                 cash_error=max(r['cash_error'] for r in rows), annual={})
    for year in summary[0]['annual']:
        annual = [r['annual'][year] for r in summary]
        stats['annual'][year] = dict(
            {k: average(annual, k) for k in ('v4', 'return_', 'win', 'entries')},
            top3=fmean(r['concentration'][year] for r in rows),
            parts={k: average([r['parts'] for r in annual], k) for k in PARTS},
            win_breaches=[row['seed'] for row, a in zip(rows, annual, strict=True) if a['win'] > .35],
            entry_breaches=[row['seed'] for row, a in zip(rows, annual, strict=True) if a['entries'] < 52],
            max_win=max(a['win'] for a in annual), min_entries=min(a['entries'] for a in annual),
            peak=max(a['peak'] for a in annual))
    if any('matched_original' in r for r in rows):
        stats['blocked'] = fmean(r['blocked_intents'] for r in rows)
        stats['matched_n'] = fmean(r['matched_original']['n'] for r in rows)
        stats['matched_pnl'] = fmean(r['matched_original']['pnl'] for r in rows)
    return stats


def compare_rows(candidate, reference):
    pairs = []
    for a, b in zip(candidate, reference, strict=True):
        assert (a['year'], a['leverage'], a['seed'], a['mask_sha256']) == (
            b['year'], b['leverage'], b['seed'], b['mask_sha256'])
        pairs.append(kn1.comparison(a, b))
    return pair_summary(pairs)


def collect():
    rules, fits = (ex1.read(OUT / name) for name in ('rules.json', 'fits.json'))
    assert all(Q.sha(p) == sha for field in ('sources', 'inputs') for p, sha in rules['seal'][field].items())
    folds = {year: read_year(year, rules) for year in YEARS}
    a, b = (folds[y] for y in YEARS)
    folds[STITCHED] = {key: stitch(a[key], b[key]) for key in a.keys() & b.keys()}
    results = {}
    for year, rows in folds.items():
        groups, comparisons = {}, {}
        for lev in LEVELS:
            for method, arms in (('cross', (*BASES, *ARMS, 'G1')), ('pooled', ARMS)):
                for arm in arms:
                    if (method, arm, lev, SEEDS[0]) not in rows:
                        continue
                    cases = [rows[method, arm, lev, seed] for seed in SEEDS]
                    groups[f'{method}/{lev}/{arm}'] = aggregate(cases)
                    if arm in BASES:
                        continue
                    comparisons[f'{method}/{lev}/{arm}/T15n'] = compare_rows(
                        cases, [rows['cross', 'T15n', lev, s] for s in SEEDS])
                    if arm == 'U1' and method == 'cross':
                        comparisons[f'cross/{lev}/U1/DK2-a'] = compare_rows(
                            cases, [rows['cross', 'DK2-a', lev, s] for s in SEEDS])
                    if arm == 'G1':
                        comparisons[f'cross/{lev}/G1/U1'] = compare_rows(
                            cases, [rows['cross', 'U1', lev, s] for s in SEEDS])
                    if method == 'pooled':
                        comparisons[f'pooled/{lev}/{arm}/cross'] = compare_rows(
                            cases, [rows['cross', arm, lev, s] for s in SEEDS])
        results[year] = dict(groups=groups, comparisons=comparisons)
    return results, rules['rules'], fits['fits']


def rate(value):
    return f'{value:+.2%}'


def verdict(stats):
    return (stats['peak'] <= 15 and
            not any(x['win_breaches'] or x['entry_breaches'] for x in stats['annual'].values()))


def gate_direction(candidate, baseline):
    gaps = {k: candidate[k] - baseline[k] for k in ('outside', 'money_share', 'half')}
    passed = gaps['outside'] > 0 and gaps['money_share'] >= 0 and gaps['half'] >= 0 and verdict(candidate)
    return gaps, passed


def render(results, rules, fits):
    joined = results[STITCHED]['groups']
    direction = {}
    for year in YEARS:
        groups = results[year]['groups']
        for lev in LEVELS:
            if (g1 := groups.get(f'cross/{lev}/G1')) is not None:
                direction[year, lev] = gate_direction(g1, groups[f'cross/{lev}/U1'])
    passed = (len(direction) == 4 and all(ok for _, ok in direction.values())
              and all(not joined[f'cross/{lev}/G1']['loss_seeds'] for lev in LEVELS))

    leads, insample = [], []
    for lev in LEVELS:
        u, t, d = (joined[f'cross/{lev}/{a}'] for a in ('U1', *BASES))
        t_gap, d_gap = (u['compound'] - a['compound'] for a in (t, d))
        leads.append(f'{lev} v4 **{u["v4"]:.2f}／{t["v4"]:.2f}／{d["v4"]:.2f}**，'
                     f'U1 两年收益比 T15n {pp(t_gap)}、比 DK2-a {pp(d_gap)}，'
                     f'亏损 {len(u["loss_seeds"])}/11 个种子')
        p = joined[f'pooled/{lev}/U1']
        insample.append(f'{lev} U1 **{p["v4"]:.2f} → {u["v4"]:.2f}**')
    lines = ['# CY1 · 干净跨年名单与 G1 两折验证', '',
             '干净跨年名单两年拼接后，按 U1／T15n／DK2-a 顺序，' + '，'.join(leads) + '。', '',
             '固定逐年空仓起跑，合并拟合换成只用对方年份拟合后，' + '、'.join(insample) + '。', '',
             ('G1 两折两档均达到预登记条件。' if passed else
              f'G1 的四组验证仅 {sum(ok for _, ok in direction.values())} 组达到条件，继续保留为候选。'), '',
             '## 标签和名单', '',
             '峰值按 Y1 的完整 60 个交易日窗口，用训练年内的最高价重新计算。大段门槛为自锚点收盘上涨至少 30%。'
             '段首到段中点的股日与已成熟的明确日期多头台账并集。台账按交易日期归档，逐条首次公开时间未核验。', '']
    lines += table(['训练→评估', '移除旧段', '移除其中跨年峰', '正例原始／合资格（旧→新）',
                    '拟合负例', 'K10 阈值／实到日均', 'K20 阈值／实到日均'], [
        (f'{y}→{e}', len(f['labels']['removed_segments']), sum(s['cross_year'] for s in f['labels']['removed_segments']),
         f'{f["labels"]["old_raw"]}／{f["labels"]["old_eligible"]} → {f["labels"]["raw"]}／{f["labels"]["eligible"]}',
         f'{f["negative"]:,}',
         *(f'{1 / (1 + exp(-f["cutoffs"][a][0])):.4%}／{f["widths"][e][a]:.2f}' for a in ('K10', 'K20')))
        for y, e in (YEARS, YEARS[::-1]) for f in (fits[y],)])
    lines += ['', *table(['训练年', '移除旧段', '跨年峰', '旧正例实际移除 原始／合资格'], [
        (y, s['key'].removeprefix('US.'), '是' if s['cross_year'] else '否',
         f'{s["raw_removed"]}／{s["eligible_removed"]}')
        for y in YEARS for s in fits[y]['labels']['removed_segments']]), '',
        '只在训练年标注日拟合负例秩和 LOG+ 系数。阈值用训练年全部交易日定为日均 10 和 20，'
        '评估年沿用阈值。个股、市场与同伴特征读取前一交易日或之前，周线用已完成周。'
        '2025→2024 是反向迁移。DK2-a 的四项区间和交易器沿用历史选择期的冻结值，全池保留原样本构成。'
        '两折属于偏好名单的跨年检查，2026 前向记录仍未验证。', '', '## 全池账户', '',
        '各方案同种子共用股日掩码，11 个种子共享同一段行情。K10 采用 KN1 的名单替代和排队方式，执行改用 T15n。'
        'U1 沿用 KN3 并集和优先级。两年按种子复合净值，保留跨年高水位计算回撤，账户在年度边界空仓重启。'
        '半段按 v4，每折只计年内完成段，2024 为 8 段、2025 为 19 段。跨年 SOFI 的收盘权重日仍计入段内资金。'
        '段内资金按账户加总两年的段内与全部多头权重日，再按种子等权。', '']
    cross = [(year, lev, arm, g) for year in (*YEARS, STITCHED) for lev in LEVELS
             for arm in (*BASES, *ARMS, 'G1') if (g := results[year]['groups'].get(f'cross/{lev}/{arm}'))]
    lines += table(['评估', '杠杆', '方案', 'v4', '区间收益', '最大回撤', '亏损种子', '最低收益',
                    '钱在他段上', '半段'], [
        (year, lev, arm, show(g['v4']), rate(g['compound']), rate(g['drawdown']),
         f'{len(g["loss_seeds"])}/11', rate(g['low']), f'{g["money_share"]:.2%}', f'{g["half"]:.2f}/{g["segments"]}')
        for year, lev, arm, g in cross])
    lines += ['', '### 年度 v4 分项和行为硬线', '',
        '2024 无公开多空目标。两年 v4 为两年年度分数等权，胜率项 30% 以内记满分，35% 为行为硬线。'
        '首开笔数以开仓年计，胜率以当年首开的已平笔为分母。双年硬线取同种子复合收益，单年亏损另列于上表。', '']
    lines += table(['评估', '杠杆', '方案', 'v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分',
                    '实际胜率均值／最高', '首开均值／最低', '同持峰值', '胜率超线／笔数不足种子'], [
        (year, lev, arm, show(a['v4']), *(show(a['parts'][k]) for k in PARTS),
         f'{a["win"]:.2%}／{a["max_win"]:.2%}', f'{a["entries"]:.1f}／{a["min_entries"]}', a['peak'],
         f'{len(a["win_breaches"])}／{len(a["entry_breaches"])}')
        for year, lev, arm, g in cross if year in YEARS for a in (g['annual'][year],)])
    lines += ['', *table(['杠杆', '方案', '胜率 ≤35%', '每年 ≥52', '同持 ≤15', '每日首开 ≤6', '两年不亏', '硬线'], [
        (lev, arm, '达' if not any(a['win_breaches'] for a in g['annual'].values()) else '未达',
         '达' if not any(a['entry_breaches'] for a in g['annual'].values()) else '未达',
         f'{g["peak"]}／15', f'{g["max_daily"]}／6', '达' if not g['loss_seeds'] else f'亏损种子 {g["loss_seeds"]}',
         '全达' if verdict(g) and not g['loss_seeds'] else '未全达') for year, lev, arm, g in cross if year == STITCHED]),
        '', '各方案的单票下单上限为 30%。价格变化后的收盘权重随持仓自然漂移。', '', '### 对照与合并拟合', '',
        '两年合并训练名单也按评估年重启账户。下表的 v4 原值把两种名单放到同日、同掩码和同执行上。'
        '合并版把评估样本用于标签、秩和阈值。两种读数的变化也含跨年训练样本减少与名单宽度变化。', '']
    lines += table(['评估', '杠杆', '方案', '合并名单 v4 → 跨年', '合并名单收益 → 跨年',
                    '合并名单回撤 → 跨年', '合并名单段内资金 → 跨年'], [
        (year, lev, arm, f'{p["v4"]:.2f} → {g["v4"]:.2f}', f'{rate(p["compound"])} → {rate(g["compound"])}',
         f'{rate(p["drawdown"])} → {rate(g["drawdown"])}', f'{p["money_share"]:.2%} → {g["money_share"]:.2%}')
        for year, lev, arm, g in cross if arm in ARMS for p in (results[year]['groups'][f'pooled/{lev}/{arm}'],)])
    lines += ['', 'KN3 连续账户的合并 U1 为 L2.8 48.38、L1 40.99。KN4 的原 G1 为 49.08、40.72，'
              '同时在两年里选格和评估。上述逐年重启对照直接衡量 U1 的名单变化，G1 的原读数还含选格差异。'
              ' [KN3](/root/replication-jobs/kn3/REPORT_CN.md) · [KN4](/root/replication-jobs/kn4/REPORT_CN.md)', '',
              '可比的 v4 配对分差由 `contract.compare` 计算，小于 3 分列为噪声内。'
              'DK2-a 的执行无收盘证实、次开加仓路径。合并拟合、反向迁移与含反向折的拼接按诊断列 v4 原值。', '']
    comparisons = []
    for year in (*YEARS, STITCHED):
        section = results[year]
        for lev in LEVELS:
            for arm, base in (('K10', 'T15n'), ('U1', 'T15n'), ('U1', 'DK2-a'), ('G1', 'U1')):
                pair = section['comparisons'].get(f'cross/{lev}/{arm}/{base}')
                if pair is None:
                    continue
                gap = pair['v4']['delta']
                a, b = (section['groups'][f'cross/{lev}/{name}'] for name in (arm, base))
                score = f'{gap:+.2f}' + ('（噪声内）' if abs(gap) < 3 else '') if gap is not None else (
                    f'{a["v4"]:.2f}／{b["v4"]:.2f}（诊断）')
                comparisons.append((year, lev, f'{arm}／{base}', score,
                                    f'{pair["v4"]["se"]:.2f}' if gap is not None else '—',
                                    f'{pair["v4"]["positive"]}/11' if gap is not None else '—'))
    lines += table(['评估', '杠杆', '对照', 'v4 配对差／原值', 'SE', '正差种子'], comparisons)
    lines += ['', '## G1 选格与评估', '',
              '每年用当年拟合的 K10 生成 U1 训练账本，L2.8 的 11 种子共用一格，冻结后用在另一年两档。'
              '阶段均取入场前一交易日。选格时剔除未走完峰窗的公开锚点之后同票入场。', '']
    selection = []
    for year in YEARS:
        rule = rules[year]['rule']
        cell = '/'.join(map(str, rule)) if rule else None
        row = rules[year]['grid'].get(cell, Counter())
        selection.append((year, cohort_label(cell) if cell else '无', row['inside_n'], row['outside_n'],
                          pp(row['outside_pnl'] / len(SEEDS)), rules[year]['ignored']))
    lines += table(['选格年', '名单来源 × 个股阶段 × 大盘阶段', '训练段内笔数', '训练段外笔数',
                    '训练段外入场整笔盈亏均值', '未成熟段剔除笔数'], selection)
    lines += ['', *table(['评估年', '杠杆', 'G1 对 U1 段外贡献变化', '段内资金变化', '半段变化',
                         '首开意图被挡／原成交命中', '命中原成交净盈亏', '单折方向'], [
        (year, lev, pp(gap['outside']), pp(gap['money_share']), f'{gap["half"]:+.2f}',
         f'{g["blocked"]:.1f}／{g["matched_n"]:.1f}', pp(g['matched_pnl']), '符合' if ok else '不符合')
        for (year, lev), (gap, ok) in direction.items() for g in (results[year]['groups'][f'cross/{lev}/G1'],)]),
        '', '段外贡献以期初权益为分母，按实际持有日归因。被挡意图包含原本未成交的单子，'
        '命中原成交仅查其相同股日的实际净盈亏。方向须同时改善段外贡献并至少保持段内资金与半段数。', '',
        '## 成交与损益自查', '',
        '及时指在主升段内建仓时仍有至少半段对数涨幅，仓位行再要求段内达到 10%。'
        '段内外多头按持有日归因，拼接时 2025 年损益乘 2024 年末权益，融资及空头另计。'
        '前三大赢家占全部正交易利润按年计算。', '',
        *table(['杠杆', '方案', '及时成交', '及时且仓位达标', '段内多头', '段外多头', '前三大赢家占比 2024／2025'], [
            (lev, arm, f'{g["timely"]:.2f}', f'{g["timely_weight"]:.2f}', pp(g['inside']), pp(g['outside']),
             '／'.join(f'{a["top3"]:.2%}' for a in g['annual'].values()))
            for year, lev, arm, g in cross if year == STITCHED]), '',
        '## 复算', '',
        '另存原产物并创建 `/root/replication-jobs/cy1/work/`，在仓库根目录用'
        ' `.venv/bin/python -B -m studies.martin_luk.flow.rounds.CY1.fit_lists build` 重算特征，'
        '同入口以 `fit` 拟合和生成名单。然后依序运行 `CY1.replay select`、`CY1.replay evaluate` 和 `CY1.report`，'
        '后三个命令沿同一模块前缀。环境使用 `RFLOW_SELECTION_ONLY=1`、`PYTHONUTF8=1` 和 BLAS 单线程。'
        '计算的外层限制为 CPU1、80%、850 MiB。', '',
        '[预登记](PREREG_CN.md) · [账户和比较汇总](/root/replication-jobs/cy1/results.json) · '
        '[标签、拟合和阈值](/root/replication-jobs/cy1/fits.json) · '
        '[K10、K20 股日名单](/root/replication-jobs/cy1/watchlists.jsonl.gz) · '
        '[冻结选格](/root/replication-jobs/cy1/rules.json) · [测试状态](/root/replication-jobs/cy1/check-status.log)', '']
    return '\n'.join(lines), passed


def main():
    results, rules, fits = collect()
    report, passed = render(results, rules, fits)
    (ROOT / 'REPORT_CN.md').write_text(report, encoding='utf-8')
    (OUT / 'REPORT_CN.md').write_text(report, encoding='utf-8')
    with (OUT / 'results.json').open('w') as stream:
        write_row(stream, dict(periods=results, g1_passed=passed))


if __name__ == '__main__':
    main()
