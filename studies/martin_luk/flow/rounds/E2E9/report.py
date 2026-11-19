"""Reconcile the research outputs and publish the two E2E9 report copies."""

from collections import Counter, defaultdict
import csv
import gzip
from math import fsum, isclose
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.LK1 import likeness

from .run import (
    ACCOUNTS, BASE, CAUSES, E8, LEDGERS, LEVELS, METRICS, NEW_LEVELS, ORDERS, OUT, POSITIONS,
    REJECTIONS, ROOT, SEGMENTS, case_key, cases, compare_rows, ea, pools, read_rows, source_seal,
)

TITLES = ('毛敞口', '15 仓', '日上限', '排序', '指数闸门', '其他')
OLD_LEVELS = ('L2.8', 'L1')


def csv_rows(name):
    opener = gzip.open if name.endswith('.gz') else open
    with opener(OUT/name, 'rt', newline='', encoding='utf-8') as stream:
        yield from csv.DictReader(stream)


def average(values, format_spec):
    return format(fmean(values), format_spec) if values else '—'


def ratio(numerator, denominator):
    return f'{numerator}/{denominator}（{numerator/denominator:.1%}）' if denominator else '0/0'


def subset(rows, field):
    return [r for r in rows if r[field] == '1']


def verify():
    manifest = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(p) == sha for p, sha in manifest['inputs'].items())
    assert all(ea.Q.sha(OUT/name) == sha for name, sha in manifest['outputs'].items())
    _, archives = source_seal()
    rows = {case_key(r): r for r in read_rows(ACCOUNTS)}
    assert tuple(rows) == tuple(cases()) and len(rows) == manifest['cases'] == 48
    seen = set()
    day_zero_exits = 0
    for ledger in read_rows(LEDGERS):
        k = case_key(ledger)
        row = rows[k]
        assert k not in seen and ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        seen.add(k)
        assert row['periods'] == ea.dn.period_results(ledger['curve'])
        assert row['likeness'] == likeness.measure(ledger, row)
        assert row['mask_sha256'] == manifest['masks'][str(row['seed'])]
        assert max(g['entries'] for g in ledger['gate']) == row['max_daily']
        level, seed, sort, delayed = k
        nominal = float(level[1:])
        for d in ledger['gate']:
            below = d['index_below']
            expected = (2.8, 1.8, 1.)[below]
            expected = expected*(nominal/2.8) if level in NEW_LEVELS else min(expected, nominal)
            assert isclose(d['max_gross'], expected) and d['max_new'] == (2 if below == 2 else 5)
        if delayed:
            previous = {g['day']: g['cutoff'] for g in ledger['gate']}
            for t in ledger['trades']:
                assert previous[t['entry']] == t['signal_day']
                day_zero_exits += any(e.get('signal_day') == t['entry'] for e in t['executions'])
        if k in archives:
            assert row['archived'] and row['ledger_sha256'] == archives[k]['ledger_sha256']
            assert row['summary'] == archives[k]['summary']
        if 'comparison' in row:
            ref = archives[level if delayed or sort == 'code' else 'L2.8', seed, 'PF1', False]
            assert row['comparison'] == compare_rows(row, ref, METRICS)
    assert seen == rows.keys() and day_zero_exits > 0
    assert len(archives) == manifest['exact_replays'] == 24
    check = dict(ledgers=len(seen), exact_replays=len(archives), next_open_day_zero_exit_signals=day_zero_exits,
                 peak_rss_mib=manifest['peak_rss_mib'])
    return rows, manifest, check


def orders_report(manifest, check):
    rows = list(csv_rows(ORDERS))
    keys = {(r['day'], r['code']) for r in rows}
    assert len(keys) == len(rows)
    public = [r for r in rows if r['segment']]
    early, anchor = subset(public, 'early'), subset(public, 'anchor')
    baseline = ea.reading(E8.with_name('e2e7')/'preflight.json')['measured']['R-idx']['segments']
    base_early = {r['segment'] for r in baseline if r['signals']}
    base_anchor = {r['segment'] for r in baseline if r['anchor'] in r['signals']}
    prior_early = {r['segment'] for r in early}
    prior_anchor = {r['segment'] for r in anchor}
    new_early = prior_early - base_early
    results = {}
    lines = []
    for label, scope in (('全池', rows), ('公开段至峰日', public), ('其中首半段', early), ('其中锚定日', anchor)):
        weak = subset(scope, 'weak')
        extras = [r for r in weak if not r['channel']]
        results[label] = dict(fills=len(scope), weak=len(weak), extra=len(extras),
                              days=len({r['day'] for r in scope}), segments=len({r['segment'] for r in scope if r['segment']}))
        lines.append([label, len(scope), results[label]['days'], results[label]['segments'] if label != '全池' else '—',
                      ratio(len(weak), len(scope)), len(weak)-len(extras), len(extras),
                      sum(r['gap'] == '1' for r in scope)])
    performance = []
    for label, scope in (('全池', rows), ('公开段至峰日', public)):
        for group, selected in (('强收盘', [r for r in scope if r['weak'] == '0']),
                                ('弱收盘', subset(scope, 'weak'))):
            stats = [label, group, len(selected)]
            for field in ('return5', 'return20'):
                values = [float(r[field]) for r in selected if r[field]]
                stats.extend([len(values), average(values, '+.2%'), f'{median(values):+.2%}' if values else '—',
                              ratio(sum(v > 0 for v in values), len(values))])
            hits = [int(r['stop_close5']) for r in selected if r['stop_close5']]
            performance.append([*stats, ratio(sum(hits), len(hits))])
    touches = manifest['touches']
    retained = {r['segment'] for r in public if r['half_left'] == '1'}
    only_weak = {r['segment'] for r in public if r['half_left'] == '1' and not r['channel']}
    assert len(base_early) == sum(bool(r['signals']) for r in baseline)
    added = '、'.join(s.split(':')[0].removeprefix('US.') for s in sorted(new_early))
    weak5 = [float(r['return5']) for r in rows if r['weak'] == '1' and r['return5']]
    strong5 = [float(r['return5']) for r in rows if r['weak'] == '0' and r['return5']]
    earlier = sum(
        bool(item['signals']) and any(r['segment'] == item['segment'] and r['day'] < item['signals'][0] for r in early)
        for item in baseline
    )
    extra_lines = []
    for item in baseline:
        s = item['segment']
        attempts = [r for r in public if r['segment'] == s]
        before = subset(attempts, 'early')
        extra_lines.append([s, item['signals'][0] if item['signals'] else '—',
                            before[0]['day'] if before else '—', len(attempts), len(subset(attempts, 'weak')),
                            len(subset(attempts, 'half_left'))])
    check['prior_order_fills'] = len(rows)
    return results, new_early, '\n\n'.join((
        table(['范围', '成交股日', '有成交的交易日', '涉及段数', '弱收盘', '弱收盘仍发 B', '弱收盘且原版无信号',
               '高开越过前高'], lines),
        f'首半段原 A／B 有信号 {len(base_early)}/28，前夜挂单可成交 {len(prior_early)}/28。'
        f'两者重合 {len(prior_early & base_early)} 段，挂单补到 {len(new_early)} 段（{added}），'
        f'并在 {earlier} 个共同段提前触发。锚定日原 A／B 有信号 {len(base_anchor)} 段，挂单可成交 '
        f'{len(prior_anchor)} 段。按成交价算，到峰日仍余至少半段的挂单覆盖 {len(retained)}/28，'
        f'其中有 {len(only_weak)} 段出现过同日原版无信号的弱收盘单。'
        f'另有仅触前高的全池 {touches.get("full", 0)} 个股日，公开段 {touches.get("public", 0)} 个股日。',
        table(['范围', '收盘', '成交', '5 日样本', '5 日均值', '5 日中位', '5 日正收益',
               '20 日样本', '20 日均值', '20 日中位', '20 日正收益', '随后 5 日收破前日低'], performance),
        f'全池弱收盘单占挂单成交 {results["全池"]["weak"]/len(rows):.1%}，五日中位回报 '
        f'{median(weak5):+.2%}，强收盘单为 {median(strong5):+.2%}。'
        '公开段内的弱收盘股日五日中位回报高于全池弱收盘组，公开段本身按后续走势选出。',
        '假设只挂一日，有效盘中严格越过前高即以该价估成交，高开越过按开盘。回报从估计成交价计至固定收盘，'
        '买卖各扣 5 基点，固定窗末端缺报价者剔除。前日低用于统计保护线触发，固定窗收益按当日收盘标记。'
        '这些订单可重叠。股日触发和剩余段幅是可达上限，日 K 看不到排队和滑点，也没有模拟资金、离场和总敞口，'
        '因此这里能量回补的段和票，无法量回补的账户收益。'
        ' [逐股日挂单](/root/replication-jobs/e2e9/prior-orders.csv.gz)',
        table(['公开段', '原 A／B 首半段首信号', '挂单首半段首成交', '至峰日成交股日', '弱收盘股日', '余半段股日'], extra_lines),
    ))


def rejection_report(rows, check):
    totals = defaultdict(Counter)
    raw, engine = defaultdict(Counter), defaultdict(Counter)
    for r in csv_rows(REJECTIONS):
        level, seed, cause = r['leverage'], int(r['seed']), r['cause']
        for scope in ('full', 'public', 'missed'):
            if scope == 'full' or r[scope] == '1':
                totals[level, seed, scope][cause] += 1
                raw[level, scope][r['raw']] += 1
                if r['engine_reason']:
                    engine[level, seed, scope][r['engine_reason']] += 1
    episodes = defaultdict(Counter)
    per_rejecting_segment = defaultdict(Counter)
    for r in csv_rows(SEGMENTS):
        level, seed = r['leverage'], int(r['seed'])
        assert sum(int(r[c]) for c in ('filled', *CAUSES)) == int(r['signals'])
        episodes[level, seed]['all'] += 1
        if r['overlap'] == '0' and int(r['signals']):
            assert int(r['filled']) == 0
            episodes[level, seed]['missed'] += 1
            for cause in CAUSES:
                episodes[level, seed][cause] += int(r[cause]) > 0
                per_rejecting_segment[level, r['segment']][cause] += int(r[cause])
    lines, segment_lines = [], []
    for level in OLD_LEVELS:
        n = sum(episodes[level, seed]['missed'] for seed in ea.SEEDS)
        assert sum(episodes[level, seed]['all'] for seed in ea.SEEDS) == 28*len(ea.SEEDS)
        segment_lines.append([level, f'{n}/{28*len(ea.SEEDS)}',
            *[ratio(sum(episodes[level, seed][c] for seed in ea.SEEDS), n) for c in CAUSES]])
        for scope, label in (('missed', '公开段有信号无持仓'), ('public', '公开段全部股日'), ('full', '全池')):
            total = Counter()
            for seed in ea.SEEDS:
                count = totals[level, seed, scope]
                key = level, seed, 'PF1', False
                assert count == Counter(rows[key]['admission'].get(scope, {}))
                if scope == 'full':
                    assert sum(count.values()) == sum(rows[key]['signal_count'])
                    assert engine[level, seed, scope] == Counter(rows[key]['reject'])
                total.update(count)
            denied = sum(total[c] for c in CAUSES)
            lines.append([level, label, sum(total.values()), total['filled'], denied,
                          *[ratio(total[c], denied) for c in CAUSES]])
    examples = []
    for (level, segment), count in sorted(per_rejecting_segment.items()):
        examples.append([level, segment, *[count[c] for c in CAUSES]])
    other = []
    for level in OLD_LEVELS:
        for scope in ('missed', 'full'):
            rec = raw[level, scope]
            actual = Counter()
            for seed in ea.SEEDS:
                actual.update(engine[level, seed, scope])
            other.append([level, '漏段股日' if scope == 'missed' else '全池',
                          *[rec[k] for k in ('same_code', 'masked', 'invalid_stop_or_price')],
                          *[actual[k] for k in ('risk_or_gross', 'max_open', 'daily_long', 'daily_all')]])
    check['classified_signals'] = sum(sum(totals[level, seed, 'full'].values())
                                      for level in OLD_LEVELS for seed in ea.SEEDS)
    counts = {level: Counter({c: sum(totals[level, seed, 'missed'][c] for seed in ea.SEEDS) for c in CAUSES})
              for level in OLD_LEVELS}
    return counts, '\n\n'.join((
        table(['档', '范围', '信号股日', '成交', '未成交', *TITLES], lines),
        table(['档', '有信号却未持有的段种子', *TITLES], segment_lines),
        '全池和公开段的股日按每个账户的实际队列去重。漏段取首半段出现信号、到峰日仍无持仓交叠的段。'
        '一个段可以跨多日、遇到多种限制。其他项包含持有同票、掩码、无效保护价及少量无法归到前五项的引擎原因。'
        '把单子提到当日队头仍能成交、实际先成交的单子已用掉额度时，主因归排序。'
        '排序反映实际队列的先后，含未触发 PF1 排序时的代码序。'
        '解除指数闸门的收紧能让该单成交时，归闸门。排序先于闸门归因，逐股日表保留引擎原始原因。'
        '主因表的日上限为零，下表仍有日上限拒单。这些单排在已成交个股之后，或出现在日上限从 5 笔降到 2 笔的日期，'
        '另外可与已有同票重叠。'
        ' [逐种子逐股日拒单](/root/replication-jobs/e2e9/rejections.csv.gz) · [28 段逐种子](/root/replication-jobs/e2e9/segments.csv)',
        table(['档', '范围', '已持同票', '掩码', '无效价格或止损', '引擎毛敞口或风险', '引擎 15 仓',
               '引擎多头日上限', '引擎总日上限'], other),
        table(['档', '漏段', *TITLES], examples),
    ))


def positions_report(rows, check):
    parts = defaultdict(list)
    for r in csv_rows(POSITIONS):
        parts[r['leverage']].append(r)
    big_lines, capital_lines, quality, confirmations = [], [], [], []
    capital_notes, quick_notes = [], []
    check['position_lifecycles'] = sum(map(len, parts.values()))
    for level in OLD_LEVELS:
        trade_rows = parts[level]
        assert len(trade_rows) == sum(rows[level, seed, 'PF1', False]['channels']['A'] +
            rows[level, seed, 'PF1', False]['channels'].get('B', 0) for seed in ea.SEEDS)
        big = [r for r in trade_rows if r['first_big']]
        overlap = [r for r in big if float(r['inside_weight_days']) > 0.]

        def big_in_segment(r):
            return float(r['inside_peak']) >= .20 or (r['add_in_segment'] == '1' and float(r['active']) >= .20)

        on_segment = [r for r in big if big_in_segment(r)]
        outside = [r for r in big if float(r['inside_weight_days']) == 0.]
        peak_outside = [r for r in big if not big_in_segment(r)]
        capital_notes.append(f'{level} 有 {ratio(len(on_segment), len(big))} 笔大仓在段内达到 20%，'
                             f'全程在段外的大仓贡献 {fsum(float(r["pnl"]) for r in outside)/len(ea.SEEDS):+.2%}')
        for scope, group in (('所有 ≥20%', big), ('交易与段交叠', overlap), ('段内到过 20%', on_segment),
                             ('交易全程在段外', outside), ('段内没到过 20%', peak_outside)):
            pnl = fsum(float(r['pnl']) for r in group)/len(ea.SEEDS)
            big_lines.append([level, scope, len(group), sum(float(r['active']) >= .20 for r in group),
                              len(subset(group, 'first_big_in_segment')), f'{pnl:+.2%}',
                              ratio(sum(float(r['pnl']) > 0 for r in group), len(group))])
        for scope, group in (('全部交易', trade_rows), ('≥20% 交易', big),
                             ('<20% 交易', [r for r in trade_rows if not r['first_big']])):
            wt = fsum(float(r['weight_days']) for r in group)
            inside = fsum(float(r['inside_weight_days']) for r in group)
            capital_lines.append([level, scope, f'{wt/len(ea.SEEDS):.2f}', f'{inside/len(ea.SEEDS):.2f}',
                                  f'{inside/wt:.2%}'])
        for seed in ea.SEEDS:
            record = rows[level, seed, 'PF1', False]['capital']
            own = [r for r in trade_rows if int(r['seed']) == seed]
            assert isclose(fsum(float(r['weight_days']) for r in own), record['weight_days'], abs_tol=1e-8)
            assert isclose(fsum(float(r['inside_weight_days']) for r in own), record['segment_weight_days'], abs_tol=1e-8)
        added = [r for r in trade_rows if r['add_lag']]
        assert all(int(r['add_lag']) == int(r['proof_lag']) + 1 for r in added)
        tried = [r for r in trade_rows if r['first_proof_status']]
        attempted = [int(r['five_attempt']) for r in tried if r['five_attempt']]
        confirmations.append([level, len(tried), sum(r['first_proof_status'] != 'filled' for r in tried),
                              ratio(sum(attempted), len(attempted)),
                              ratio(sum(r['two_attempt'] == '1' for r in tried), len(tried))])
        quick = [r for r in added if int(r['add_lag']) <= 2]
        off_segment = [r for r in quick if r['add_in_segment'] == '0']
        quick_notes.append(f'{level} 快速组的增量净损益 {fsum(float(r["add_pnl"]) for r in quick)/len(ea.SEEDS):+.2%}，'
                           f'其中加仓日在段外的子组为 {fsum(float(r["add_pnl"]) for r in off_segment)/len(ea.SEEDS):+.2%}')
        for label, group in (('全池实际加仓', added), ('加仓发生在公开段', subset(added, 'add_in_segment')),
                             ('首开后 1–2 日加仓', quick),
                             ('首开后 1–2 日且段外加仓', off_segment),
                             ('首开后 ≥3 日加仓', [r for r in added if int(r['add_lag']) >= 3])):
            data = [[int(r[key]) for r in group if r[key]] for key in ('five_fill', 'five_proof')]
            seed_pnl = Counter()
            for r in group:
                seed_pnl[int(r['seed'])] += float(r['add_pnl'])
            quality.append([level, label, len(group), f'{median(float(r["width"]) for r in group):.2%}',
                f'{median(int(r["add_lag"]) for r in group):g}', *[ratio(sum(v), len(v)) for v in data],
                ratio(sum(r['two_fill'] == '1' for r in group), len(group)),
                ratio(sum(r['two_proof'] == '1' for r in group), len(group)),
                sum(r['two_at_proof'] == '1' for r in group),
                sum(r['two_at_add_close'] == '1' for r in group),
                f'{fsum(seed_pnl.values())/len(ea.SEEDS):+.2%}',
                f'{sum(v < 0 for v in seed_pnl.values())}/{len(ea.SEEDS)}'])
    return '\n\n'.join((
        '## 大仓位去了哪里',
        table(['档', '交易范围', '交易数', '主动到过 20%', '首次到 20% 在段内', '单种子平均净损益',
               '盈利交易占比'], big_lines),
        table(['档', '交易范围', '单种子平均总权重日', '单种子平均段内权重日', '该组段内占比'], capital_lines),
        '段内权重日主要来自大仓，但大仓的大部分权重日投在段外。' + '。'.join(capital_notes) + '。',
        '20% 可由成交主动达到，也可由收盘价格漂移达到。段内用资只计段首至峰日的实际收盘仓位。'
        '大仓损益计整笔生命周期、包含成交费，并将期末仓标记到最后收盘。各账户先以两年期初权益归一，'
        '再对 11 个种子等权。资本表的比例以两列权重日相除，LK1 则把每个账户的比例等权平均。'
        ' [逐持仓数据](/root/replication-jobs/e2e9/positions.csv.gz)',
        '## 加仓质量',
        table(['档', '首次实际加仓组', '笔数', '初始止损中位', '加仓延迟中位（日）',
               '加仓起 5 日全平', '证实起 5 日全平', '加仓后收盘达 +2R', '证实后收盘达 +2R',
               '证实当晚已达 +2R', '加仓当晚已达 +2R', '增量股数净损益', '增量亏损种子'], quality),
        table(['档', '首次证实且已送次开', '首次尝试未加成', '证实起 5 日全平', '证实后收盘达 +2R'], confirmations),
        '。'.join(quick_notes) + '。快速组混有短期清仓和后续延伸的单子。段内加仓的观察结果明显更强。',
        'R 固定为首仓成交价减初始保护，+2R 只看清仓前持有收盘。加仓后 +2R 从加仓次日开始计。'
        '证实收盘后 +2R 沿 EX15 的观察窗口，加仓当天的收盘可计入。五日全平的分母剔除期末仍持有、'
        '且距观察起点不足五日的样本。增量股数按实际卖出占比分摊，扣双边费，融资留在账户层。'
        'EX15 的 L2.8 快加仓 P2 在实账中证实起五日清出 48.04%，原 R05 为 22.83%。'
        'L1 两者为 32.43% 和 24.36%。第二张表与 EX15 一样包含首个证实后的次开尝试失败。'
        'E8-c 账本上的成交分组仍受原保护、1R 确认与资金约束，延迟与收益的关系是描述性的。'
        ' [E2E5 证实与退出](/root/replication-jobs/e2e5/REPORT_CN.md) · [EX15 测量和实账](/root/replication-jobs/ex15/REPORT_CN.md)',
    ))


def main():
    rows, manifest, check = verify()
    full = groups(r for r in rows.values() if r['sort'] == 'PF1' and not r['delayed'])
    by_level = {level: group for (_, level, _), group in full.items()}
    order_counts, recovered, orders = orders_report(manifest, check)
    denied_counts, denied = rejection_report(rows, check)
    sizing = positions_report(rows, check)
    top_denials = []
    for level in OLD_LEVELS:
        cause, count = denied_counts[level].most_common(1)[0]
        n = sum(denied_counts[level].values())
        top_denials.append(f'{level} {TITLES[CAUSES.index(cause)]} {ratio(count, n)}')
    sensitivity = []
    for level in OLD_LEVELS:
        for sort, delayed, label in (('PF1', False, '收盘代理'), ('PF1', True, '次开'), ('code', False, '代码序')):
            row = rows[level, 0, sort, delayed]
            s = row['summary']
            sensitivity.append([level, label, f'{s["v4"]:.2f}', *[f'{s["annual"][yr]["return_"]:+.2%}' for yr in ea.YEARS],
                                f'{s["compound"]:+.2%}', f'{s["drawdown"]:.2%}', s['half'], f'{s["money_share"]:.2%}'])
    readings = []
    direction = []
    for level in LEVELS:
        account = by_level[level]
        holds = [r['likeness']['concurrent_mean'] for r in account]
        dd = [r['summary']['drawdown'] for r in account]
        cnt = sum(5 <= h <= 8 and d >= -.45 and r['summary']['compound'] > 0
                  for h, d, r in zip(holds, dd, account, strict=True))
        readings.append([level, f'{fmean(holds):.2f}', f'{min(holds):.2f} 至 {max(holds):.2f}',
                         f'{fmean(dd):.2%}', f'{min(dd):.2%} 至 {max(dd):.2%}',
                         sum(5 <= h <= 8 for h in holds), sum(d >= -.45 for d in dd), cnt,
                         f'{fmean(r["summary"]["half"] for r in account):.2f}'])
        if level in NEW_LEVELS:
            direction.append(f'{level} 两年 {fmean(r["summary"]["compound"] for r in account):+.2%}、'
                             f'{fmean(holds):.2f} 只、回撤 {fmean(dd):.2%}，双线 {cnt}/11')
    pre = order_counts['公开段至峰日']
    intro = [
        'E8-c 种子 0 两年收益由收盘代理换到次开时，' + '，'.join(
            f'{level} 为 {rows[level,0,"PF1",False]["summary"]["compound"]:+.2%} → '
            f'{rows[level,0,"PF1",True]["summary"]["compound"]:+.2%}' for level in OLD_LEVELS) +
        f'，前夜挂单在首半段补到 {len(recovered)} 个原 A／B 未触发的段，'
        f'公开段有 {pre["fills"]} 个可成交股日，其中 {pre["weak"]} 个弱收盘。',
        '他有信号却全段未持有的股日，主因分别为 ' + '、'.join(top_denials) + '。',
        '杠杆中间两档的持仓与回撤结果为 ' + '，'.join(direction) + '。',
    ]
    report = '\n\n'.join((
        '# E2E9 · E8-c 成交与仓位诊断', '\n'.join(intro),
        '## LK1 · 像不像他',
        likeness.render({level: {r['seed']: r['likeness'] for r in account} for level, account in by_level.items()}),
        likeness.sources(),
        '## 神似标尺',
        table(['方案', '档', '胜率 20–30%', '平均赢 +18% 至 +25%', '平均亏 −4% 至 −6%', '盈亏比 3–4',
               '平均持仓 5–8', '赢家主动仓位中位', '赢家收盘峰值中位 20–30%', '最大回撤幅度 ≤45%', '两年收益',
               '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单交叠公开段', '前三笔占正利润'],
              list(spirit_rows(full))),
        '审美用每个种子最大三笔已平仓多头，公开段本人前夜 20 日均成交额和 ADR 中位为 323 百万美元及 7.74%。'
        '交叠依公开段时点计算。 [前轮同口径](/root/replication-jobs/e2e8/REPORT_CN.md)',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '胜率低于或等于 30% 时该项满分。2024 无公开多空计分基准，2025 的纯多账户多空项为 0。',
        '## 两档中间杠杆',
        table(['档', '持仓均值', '各种子均值范围', '最大回撤均值', '各种子回撤范围', '5–8 只种子',
               '回撤 ≤45% 种子', '双线且盈利种子（共 11）', '半段均值'], readings),
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年复合', '最大回撤',
               '最差月均值', '最低单月（月 · 种子 · 收益）'], list(outcome_lines(full))),
        table(['方案', '档', '胜率超 35% 24／25', '不足 52 笔 24／25', '同时最多', '日首开最多',
               '主动单票最高', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        table(['档', '指数弱 0／1／2 的新增敞口上限', 'T-D 回撤阈值', 'T-D 三月涨幅阈值'],
              [[level, '／'.join(f'{cap:.3f}' for cap in (
                   tuple(c*float(level[1:])/2.8 for c in (2.8, 1.8, 1.)) if level in NEW_LEVELS else
                   tuple(min(c, float(level[1:])) for c in (2.8, 1.8, 1.)))),
                f'{.15*float(level[1:])/2.8:.2%}', f'{.5*float(level[1:])/2.8:.2%}'] for level in LEVELS]),
        'L1 对照沿封存 E8-c 的 1／1／1 闸门。L1.8、L2.2 按 L2.8 的相对比例收紧三个档位。'
        '每档放的是不同的账户政策。日首开限制沿 5／5／2。E8-c 相对中间档的 v4 合同归类为历史诊断，'
        '表中列原值。 [预登记](PREREG_CN.md)',
        'L1.8 和 L2.2 的两年均值接近。L1.8 持仓较少、回撤较浅，L2.2 在 2025 年盈利的种子较多。'
        '两档的 11 个种子均超出持仓和回撤标尺。L1 有 2 个种子同时满足持仓和回撤，均值仍略超两条线。',
        '## 收盘成交与 PF1 排序',
        table(['档', '种子 0 口径', 'v4', '2024 收益', '2025 收益', '两年复合', '最大回撤', '半段', '段内资金'],
              sensitivity),
        '次开两行保留信号日强收盘确认和保护价。次开不高于保护线的单子跳过。'
        '代码序撤掉 PF1 数值，用完整股票代码打破竞争次序。两种读数各只使用种子 0。'
        'L2.8 的结果对合并拟合 PF1 和收盘成交代理都很敏感。'
        'E2E1 的 E-a 历史读数以 11 种子取均值，两年收益在收盘和次开口径分别为 +170.54% 和 +32.29%。'
        ' [E2E1 原报告](/root/replication-jobs/e2e1/REPORT_CN.md)',
        '## 前夜挂单',
        orders,
        '## 拒单原因',
        denied,
        sizing,
        '## 时点与对账',
        table(['环节', '可用信息及成交时点'], [
            ['观察池、贴线、收窄、PF1、指数闸门', '前夜收盘及以前'],
            ['原 A／B 首开', '当日完整日 K 确认，同收盘价代理'],
            ['次开敏感性', '当日完整日 K 确认，下一交易日开盘成交'],
            ['挂单测量', '前夜定单，日 K 开盘及高点估触发，收盘与未来日 K 只用于评价'],
            ['加仓、分批、退出', '完成日确认，下一有效开盘成交'],
            ['T-D', '完成日账户权益，三月涨幅窗口截止前一收盘'],
        ]),
        f'用 2023 暖机及 2024–25 冻结选择期，沿用事后冻结股票名单和合并拟合 PF1。'
        f'核对 {check["ledgers"]} 个回放，其中 {check["exact_replays"]} 个与 E2E8 封存账本逐笔及净值一致。'
        f'对账覆盖 {check["classified_signals"]:,} 个拒单表股日与 {check["position_lifecycles"]:,} 笔持仓。'
        f'回放峰值 RSS {check["peak_rss_mib"]:.1f} MiB。'
        ' [复算](README_CN.md) · [封存清单](/root/replication-jobs/e2e9/manifest.json) · '
        '[核验](/root/replication-jobs/e2e9/verification.json)',
    )) + '\n'
    pools.DUMP(OUT/'verification.json', check)
    (OUT/'REPORT_CN.md').write_text(report, encoding='utf-8')
    (ROOT/'REPORT_CN.md').write_text(report, encoding='utf-8')
    print(check, flush=True)


if __name__ == '__main__':
    main()
