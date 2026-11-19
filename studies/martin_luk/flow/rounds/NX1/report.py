"""Render the NX1 comparison evidence as the same report in both output directories."""
from collections import Counter
import gzip
import json
from statistics import fmean, stdev

from .run import OUT, Q, ROOT, YEARS, buy_dates, ex1, kn3, verify

PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
REASONS = {'same_code': '已有同票多仓', 'max_open': '满 15 仓',
           'risk_or_gross': '毛敞口不足', 'filled': '及时首开',
           'daily_long': '每日多头上限', 'daily_all': '每日总上限'}


def percent(value):
    return f'{value:+.2%}'


def points(value):
    return '—' if value is None else f'{value:.2f}'


def split(values, form=points):
    return ' / '.join(form(value) for value in values)


def ticker(key):
    return key.split(':')[0].removeprefix('US.')


def table(out, headers, rows):
    out.extend(('| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join(['---'] * len(headers)) + ' |'))
    out.extend('| ' + ' | '.join(map(str, row)) + ' |' for row in rows)
    out.append('')


def signals(case):
    return sum(bool(c['timely_signal_days']) for c in case['cases'].values())


def total_dates(dates, kind):
    return sum(bool(x[kind]) for x in dates.values())


def summarize(rows):
    return {k: fmean(row[k] for row in rows) for k in
            ('score', 'compound', 'drawdown', 'money_share', 'timely', 'timely_sizing',
             'timely_at_weight', 'timely_add', 'timely_buy', 'half', 'pnl_in', 'pnl_out')}


def averaged_annual(records):
    result = {}
    for year in YEARS:
        rows = [r['annual'][year] for r in records]
        result[year] = {key: fmean(r[key] for r in rows) for key in
                        ('v4', 'ret', 'win', 'entries', 'top3', 'without_largest')}
        result[year]['parts'] = {key: None if rows[0]['parts'][key] is None else
                                 fmean(r['parts'][key] for r in rows) for key in PARTS}
    return result


def full_baselines(u1, prices):
    found = {}
    path = kn3.OUT / 'ledgers-pooled.jsonl.gz'
    with gzip.open(path, 'rt') as stream:
        for raw in stream:
            ledger = json.loads(raw)
            if (ledger['arm'], ledger['leverage']) != ('U1', 'L2.8'):
                continue
            seed = str(ledger['seed'])
            account = u1[seed]['baseline']
            assert seed not in found and Q.digest([ledger['trades'], ledger['curve']]) == account['ledger_sha256']
            summary, measures = (account[k] for k in ('summary', 'measures'))
            attribution, concentration = measures['attribution'], verify.audit.annual_concentration(ledger)
            buys = buy_dates(ledger, prices)
            annual, previous = {}, 1.
            for year in YEARS:
                value = summary['annual'][year]
                annual[year] = dict(value, ret=value['return_'], top3=concentration[year]['top3_share'],
                                    without_largest=concentration[year]['without_largest'] / previous)
                previous *= 1 + value['return_']
            found[seed] = dict(summary, annual=annual, timely=measures['timely'], timely_sizing=measures['timely_sizing'],
                               timely_at_weight=measures['timely_weight'], score=summary['v4'],
                               pnl_in=attribution['long_in_segment'], pnl_out=attribution['long_outside'],
                               timely_add=total_dates(buys, 'add'),
                               timely_buy=sum(bool(v['entry'] or v['add']) for v in buys.values()),
                               max_holdings=account['max_holdings'], max_daily=account['max_daily'])
            assert total_dates(buys, 'entry') == measures['timely']
    assert set(found) == set(u1)
    return found


def explain_day(row):
    routes = '、'.join(f'{"预置" if a["kind"].startswith("js1_pending") else "收盘"}'
                      f'{REASONS.get(a["reason"], a["reason"])}'
                      f'（{a["positions"]} 仓，已开 {a["new_all"]} 笔）' for a in row.get('attempts', ()))
    pending = row.get('pending', {}).get('reason')
    if pending and pending != 'triggered':
        routes += ('；' if routes else '') + ('预置未触发' if pending == 'untriggered' else pending)
    return routes or '未到定仓'


def diagnose(out, diagnosis):
    out.extend([
        '## 六段逐日拆查', '',
        '六段沿 MS2 的 R05 L2.8 账本锁定。对这六段，T15n 两档均重现相同的 24 个及时信号日。及时按段首前收至峰值收盘的对数涨幅计算，拟成交价或实际成交价须至少还剩一半。',
        '下表仓数与已开笔数取每个队列订单被处理时的账内实值。同一天可先有预置转收盘，再有普通收盘信号。结构宽度是今收至今昨两日较低低点的距离，除以前一日 ADR。', '',
    ])
    slow, cash = (diagnosis['accounts'][lev]['traces'] for lev in ('L2.8', 'L1'))
    rows = []
    for key, trace in slow.items():
        alternate = {r['day']: r for r in cash[key] if r['signal']}
        assert list(alternate) == diagnosis['targets'][key] == [r['day'] for r in trace if r['signal']]
        for day in trace:
            if day['signal']:
                ratio = day['structure_width'] / day['prior_adr']
                rows.append((ticker(key), day['day'], f'{ratio:.2f}', explain_day(day), explain_day(alternate[day['day']])))
    assert len(rows) == 24

    def totals(traces):
        segments, days = Counter(), Counter()
        for trace in traces.values():
            reasons = [{a['reason'] for a in row.get('attempts', ())} for row in trace if row['signal']]
            segments.update(set().union(*reasons))
            for day in reasons:
                days.update(day)
        return segments, days

    assert totals(slow) == ({'same_code': 4, 'max_open': 2}, {'same_code': 19, 'max_open': 5})
    assert totals(cash) == ({'same_code': 4, 'max_open': 1, 'filled': 1, 'risk_or_gross': 2},
                           {'same_code': 17, 'max_open': 1, 'filled': 1, 'risk_or_gross': 5})
    table(out, ('段票', '及时信号日', '结构宽度 / ADR', 'T15n L2.8', 'T15n L1'), rows)
    table(out, ('原因', 'L2.8 受阻段 / 股日', 'L1 受阻段 / 股日', '凭据'),
          [('同票已有仓', '4 / 19', '4 / 17', 'SMR、BBAI、AMPX、RIVN。L1 的 SMR 另有及时首开'),
           ('同时持仓满 15', '2 / 5', '1 / 1', 'L2.8 为 ACHR、AMD，L1 为 SMR 1 月 7 日'),
           ('1 ADR 限宽', '0 / 0', '0 / 0', '当前关闭，仍要求有效结构止损'),
           ('预置挂单未触发', '0 / 0', '0 / 0', '在 3 段的及时信号日另有预置未触发，收盘路径均已到队列'),
           ('每日首开上限', '0 / 0', '0 / 0', '逐单已开数未到 6'),
           ('再试冷却', '0 / 0', '0 / 0', '及时信号均已通过供单'),
           ('毛敞口不足', '0 / 0', '2 / 5', 'L1 的 ACHR、AMD 为 1.0× 毛敞口不足')])
    out.extend([
        '另有两个在价格及时窗口内出现的原始形态被再试趋势条件挡在供单之前，分别为 SMR 1 月 3 日与 AMD 10 月 1 日。两日的距上次止损时间分别为 20、18 个交易日。未触发的预置订单、完整窗口和队列原记录见诊断文件。',
        'L2.8 四个同票持仓分别在 1 月 6 日、1 月 30 日、8 月 4 日和 11 月 5 日开立。SMR 原账户最高段内权重仅 2.99%，BBAI 的原 A1 首加在 2 月 5 日次开，AMPX 在 9 月 17 日次开，RIVN 在 12 月 16 日次开。此处把已有仓收到的新信号视为加仓机会，原始及时首开的定义仍按开立新交易计算。',
        '按 T15n 全 28 段重算，L2.8 有 9 段、L1 有 15 段属于有及时信号但无及时首开且未半段。T15n L2.8 额外三段是 2024-11 的 COIN，以及 FUTU、TSLA。原任务锁定的六段用于选本轮规则。',
        '', '[逐日诊断、原值与输入指纹](/root/replication-jobs/nx1/diagnosis.json)', '',
    ])


def hard_lines(out, groups):
    out.extend(['## 硬线与利润来源', ''])
    rows = []
    for label, records in groups:
        wins = max(r['annual'][y]['win'] for r in records for y in YEARS)
        entries = min(r['annual'][y]['entries'] for r in records for y in YEARS)
        holds = max(r['max_holdings'] for r in records)
        daily = max(r['max_daily'] for r in records)
        min_return = min(r['compound'] for r in records)
        losses = sum(r['compound'] < 0 for r in records)
        rows.append((label, f'{wins:.2%}', entries, holds, daily, f'{losses}/{len(records)}',
                     percent(min_return), '守住' if wins <= .35 and entries >= 52 and holds <= 15
                     and daily <= 6 and losses == 0 else '触线'))
    table(out, ('账户', '最高年胜率', '最少年首开', '最多同时持仓', '最多每日首开',
                '两年亏损', '最低两年收益', '核对'), rows)
    out.extend(['主动投入上限为 30%。首仓按 1.5% 上限及敞口定仓，原 A1 加仓逐笔核对 15%／30% 上限及 1% 含费风险。单票收盘权重包含价格和权益漂移。', ''])
    table(out, ('账户', '段内多头净损益', '段外多头净损益', '2024 / 2025 前三笔占毛盈利',
                '2024 / 2025 去最大笔后净损益'),
          [(label, percent(fmean(r['pnl_in'] for r in records)), percent(fmean(r['pnl_out'] for r in records)),
            split((fmean(r['annual'][y]['top3'] for r in records) for y in YEARS), lambda v: f'{v:.2%}'),
            split((fmean(r['annual'][y]['without_largest'] for r in records) for y in YEARS), percent))
           for label, records in groups])
    out.extend(['段内外多头按逐日成交和收盘归属，除以期初权益。前三笔以按入场年归属的正利润为分母，去最大笔按同口径扣除最大盈利后除以年初权益。', ''])


def main():
    diagnosis = ex1.read(OUT / 'diagnosis.json')
    results = ex1.read(OUT / 'results.json')
    prices = ex1.read(OUT.parent / 'orc1/results.json')['prices']
    baselines = full_baselines(results['u1'], prices)
    n1, u1 = results['n1'], results['u1']
    groups, n1_rows, layer_rows, targets = [], [], [], []
    directions, new_adds, half_gain = [], [], []
    for levy, new in n1.items():
        old = diagnosis['accounts'][levy]
        pair = new['comparisons']['total']
        assert pair['delta'] is None
        directions.append(pair['candidate'] > pair['reference'])
        focus = [k for k in diagnosis['targets'] if new['metrics']['dates'][k]['add'] and not new['baseline_dates'][k]['add']]
        new_adds.append(focus)
        half_gain.append(new['metrics']['half'] - old['metrics']['half'])
        for arm, account, dates, v4 in (('T15n', old, new['baseline_dates'], pair['reference']),
                                         ('S05', new, new['metrics']['dates'], pair['candidate'])):
            m = dict(account['metrics'], score=v4, max_holdings=account['row']['max_holdings'],
                     max_daily=account['row']['max_daily'])
            label = f'N1 {levy} {arm}'
            groups.append((label, [m]))
            n1_rows.append((label, points(v4), *(percent(m['annual'][y]['ret']) for y in YEARS),
                            percent(m['compound']), percent(m['drawdown']), f'{m["money_share"]:.2%}'))
            layer_rows.append((label, 26, signals(account), m['timely_sizing'], m['timely'], m['timely_at_weight'],
                               total_dates(dates, 'add'), sum(bool(v['entry'] or v['add']) for v in dates.values()), m['half']))
        for key in diagnosis['targets']:
            before, after = (account['row']['captures'][key]['capture'] for account in (old, new))
            targets.append((levy, ticker(key), ', '.join(new['baseline_dates'][key]['add']) or '—',
                            ', '.join(new['metrics']['dates'][key]['add']) or '—', f'{before:.2%}', f'{after:.2%}'))

    u1_before, u1_after = list(baselines.values()), [r['metrics'] for r in u1.values()]
    a, b = summarize(u1_before), summarize(u1_after)
    comparisons = [v['comparisons']['total'] for v in u1.values()]
    assert len(comparisons) == 11 and all(p['delta'] is not None for p in comparisons)
    delta = [p['delta'] for p in comparisons]
    losses = sum(r['compound'] < 0 for r in u1_after)
    evidence = all(directions) and all(new_adds) and min(half_gain) >= 0
    if evidence:
        opening = '两档原值、及时加仓与半段达到预登记方向要求'
    elif len(set(directions)) > 1:
        opening = '两档方向相反，维持 T15n'
    else:
        opening = '两档合并判定未满足预登记条件，维持 T15n'
    out = [
        '# NX1 · 给票不给日期的及时成交', '',
        '六段共 24 个及时信号日，四段的 19 天已有同票多仓，两段的 5 天卡在 15 仓上限。',
        f'将持仓后新信号用作 0.5R 的首级加仓证实后，N1 诊断原值 L2.8 为 {n1_rows[1][1]}（底座 {n1_rows[0][1]}），L1 为 {n1_rows[3][1]}（底座 {n1_rows[2][1]}），{opening}。',
        f'全池 11 种子配对 v4 为 {fmean(delta):+.2f} 分，平均最大回撤 {percent(a["drawdown"])} → {percent(b["drawdown"])}，S05 两年亏损 {losses}/11 个种子。', '',
    ]
    diagnose(out, diagnosis)
    out.extend([
        '## 唯一改动的账户结果', '',
        'S05 仅为已持有的盈利试仓增加一条 A1 首级证实路径。在 0.5R 至 1R 之间，同票获准进入收盘队列的新信号可以触发次开首加，既有风险和持有规则按预登记执行。段票和段日期只供诊断与归因。', '',
        'N1 用事后固定 26 票，区间和信号参数属于同段历史拟合。契约两端均为诊断，以下列原值。U1 为 3,433 只冻结全池中 DK2-a ∪ K10 的合并拟合版本，名册可能缺选择期内退市股，仍属训练期副作用读数。', '',
    ])
    for arm, m, records in (('U1 L2.8 底座', a, u1_before), ('U1 L2.8 S05', b, u1_after)):
        groups.append((arm, records))
        annual = averaged_annual(records)
        n1_rows.append((arm, points(m['score']), *(percent(annual[y]['ret']) for y in YEARS),
                        percent(m['compound']), percent(m['drawdown']), f'{m["money_share"]:.2%}'))
        layer_rows.append((arm, 26, '未量', *(points(m[k]) for k in ('timely_sizing', 'timely',
                           'timely_at_weight', 'timely_add', 'timely_buy', 'half'))))
    table(out, ('账户', 'v4', '2024', '2025', '两年复合', '最大回撤', '钱在他段上'), n1_rows)
    table(out, ('账户', '日 K 上限', '及时信号', '及时到定仓', '及时首开', '且段内达 10%',
                '及时加仓', '及时首开或加仓', '吃到半段'), layer_rows)
    out.extend(['时点表分母为 28 段，半段可由起涨前建的仓贡献。全池行是逐种子平均。钱在他段上按多头收盘权重日计。', ''])
    target_labels = ('L2.8', 'L1')
    detail = '、'.join(f'{levy} {len(keys)} 段' + ('（' + '、'.join(map(ticker, keys)) + '）' if keys else '')
                       for levy, keys in zip(target_labels, new_adds, strict=True))
    if all(abs(n1[lev]['comparisons']['total']['candidate'] - n1[lev]['comparisons']['total']['reference']) < 3
           for lev in n1):
        out.extend(['两档 v4 原值的变动幅度均在预登记的 3 分噪声范围内。', ''])
    out.extend([f'原六段新增及时加仓为 {detail}。半段总数变化为 '
                f'L2.8 {half_gain[0]:+d} 段、L1 {half_gain[1]:+d} 段。', ''])
    proof_counts = {lev: Counter(p['status'] for p in value['metrics']['signal_proofs'])
                    for lev, value in n1.items()}
    rivn = [p for p in n1['L2.8']['metrics']['signal_proofs']
            if p['code'] == 'US.RIVN' and p['next_open'] == '2025-12-02' and p['status'] == 'filled']
    if rivn:
        ticket = rivn[0]
        out.extend([f'RIVN 在 {ticket["day"]} 收盘队列因已有仓被拒，'
                    f'次开以 {ticket["price"]:.2f} 加仓。两档原 A1 首加均在 12 月 16 日。', ''])
    out.extend(['额外证实的次开结果，'
                + '、'.join(f'{lev} 成交 {counts["filled"]} 笔，毛敞口不足 {counts["gross_full"]} 笔，'
                           f'开盘不高于保护价 {counts["open_below_protection"]} 笔'
                           for lev, counts in proof_counts.items())
                + '。两个档位的及时首开总数维持 5 段和 6 段，段内资金占比均下降。', ''])
    table(out, ('档', '原目标段', '底座及时加仓日', 'S05 及时加仓日', '底座捕获', 'S05 捕获'), targets)
    table(out, ('账户', '年份', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'),
          [(label, year, points(m['v4']), *(points(m['parts'][k]) for k in PARTS))
           for label, records in groups for year, m in averaged_annual(records).items()])
    out.extend(['2024 公开多空样本不足。胜率 ≤30% 在 v4 得满分，行为硬线为 35%。收益分封顶单独呈现。', ''])
    hard_lines(out, groups)
    out.extend(['## 全池逐种子配对', '',
                f'配对差均值 {fmean(delta):+.2f} ± {stdev(delta) / len(delta)**.5:.2f} 分，正差 '
                f'{sum(d > 0 for d in delta)}/11。11 个种子共享历史窗口，股日掩码配对。', ''])
    table(out, ('种子', '底座 v4', 'S05 v4', '配对差', '底座两年', 'S05 两年', '底座回撤', 'S05 回撤'),
          [(seed, points(x['reference']), points(x['candidate']), f'{x["delta"]:+.2f}',
            percent(baselines[seed]['compound']), percent(u1[seed]['metrics']['compound']),
            percent(baselines[seed]['drawdown']), percent(u1[seed]['metrics']['drawdown']))
           for seed, x in ((seed, r['comparisons']['total']) for seed, r in u1.items())])
    out.extend(['## 复算', '',
                '候选账户逐笔核对模拟账户权益、成交价、加仓证实与次开时点、费用、风险及 v4。诊断两档和 U1 种子 0 的零改动账本摘要与原档一致。使用冻结缓存，核对已退役构建输入以外的有效签名和缓存摘要。所有回放均为单进程 CPU 0、40% 配额、700 MiB 硬上限。数据至 2025 年末。',
                '', '仓库根目录的复算入口为 `studies.martin_luk.flow.rounds.NX1.diagnose`、'
                '`studies.martin_luk.flow.rounds.NX1.run`、`studies.martin_luk.flow.rounds.NX1.report`。'
                '用项目 `.venv/bin/python -B -m` 串行运行，并设置 `RFLOW_SELECTION_ONLY=1`、'
                '`LC_ALL=C.UTF-8`、`OPENBLAS_NUM_THREADS=1`、`OMP_NUM_THREADS=1`、`MKL_NUM_THREADS=1`。'
                '重复候选回放时沿用预登记封存的诊断 JSON，并先保留原回放账本和结果。第一次诊断遇到退役工作树源文件缺失，换用 KN4 冻结缓存读取器。'
                '随后将 NumPy 诊断标量正规化后写入 JSON，两档重新复现原账。',
                '', '[预登记](PREREG_CN.md) · [回放账本](/root/replication-jobs/nx1/ledgers.jsonl.gz) · [成绩与比较凭据](/root/replication-jobs/nx1/results.json) · [回放日志](/root/replication-jobs/nx1/replay.log) · [回归状态](/root/replication-jobs/nx1/tests.log)', ''])
    content = '\n'.join(out)
    for directory in (ROOT, OUT):
        (directory / 'REPORT_CN.md').write_text(content, encoding='utf-8')


if __name__ == '__main__':
    main()
