"""Render the fixed DK5 account results and ten transaction reviews."""
from collections import Counter
import json

from studies.martin_luk.flow.rounds.DN1.report import mark, mean, num, pct, table

from .run import ARMS, BASE, OUT, ROOT, dn, prior_dk4

MODES = {'original': '原版', 'removed': '去单票'}
CANDIDATES = ('DK5-a', 'DK5-b')
REJECTIONS = {'target_full': '目标余量不足', 'gross_full': '敞口余量不足', 'risk_full': '风险余量不足',
              'open_below_protection': '开盘不高于保护', 'missing_open': '缺开盘',
              'position_exit': '仓位已离场', 'margin_call_pending': '保证金处置中'}


def money(rows):
    return mean(rows, lambda r: r['capital']['money_share'])


def half(rows):
    return mean(rows, lambda r: r['capture_count'])


def score(rows):
    return mean(rows, lambda r: r['score']['score'])


def gates(groups, mode, arm):
    rows, base = (groups[mode, key] for key in (arm, BASE))
    return money(rows) > money(base), half(rows) > half(base)


def pair_text(pair):
    return f'{pair["mean"]:+.2f} ± {pair["se"]:.2f}'


def group_report(groups, metrics, results, review, prior, previous):
    a, b = CANDIDATES
    control, wide, narrow = (groups['original', arm] for arm in ARMS)
    pairs = results['comparisons']['original']
    original = 'original'
    wide_metrics = metrics[original, a]
    timely = mean(wide_metrics, lambda m: m['timely'])
    behavior = {arm: all(gates(groups, original, arm)) for arm in CANDIDATES}
    lines = ['# DK5 日 K 证实后加仓', '',
             f'原版 DK5-a 及时买到 **{num(timely)}/28 段**，吃到半段 **{num(half(wide))} 段**，'
             f'段内资金 **{pct(money(wide), 2)}**，DK5-0 对应 **{num(half(control))} 段**和 **{pct(money(control), 2)}**。',
             f'原版 v4 对 DK5-0 的配对差为 DK5-a **{pair_text(pairs[a])} SE**、DK5-b **{pair_text(pairs[b])} SE**，'
             f'分数门槛分别**{mark(pairs[a]["passes"])}／{mark(pairs[b]["passes"])}**。',
             f'段内资金与半段捕获须同时上升，原版 DK5-a **{mark(behavior[a])}**，DK5-b **{mark(behavior[b])}**。', '',
             '## 账户行为']
    behavior_rows, uptake, capacity, coverage = [], [], [], []
    for mode, label in MODES.items():
        for arm in ARMS:
            rows, checks = groups[mode, arm], metrics[mode, arm]
            count = Counter()
            attempts, stages = Counter(), Counter()
            for row, checked in zip(rows, checks, strict=True):
                count.update(checked['counts'])
                stages.update(checked['stages'])
                attempts.update(row['proof_attempts'])
            n = len(rows)
            win = count['win_added']/count['closed_added'] if count['closed_added'] else None
            behavior_rows.append((label, arm, num(mean(checks, lambda r: r['timely'])), num(half(rows)),
                pct(money(rows), 2), pct(mean(checks, lambda r: r['mean_max_weight']), 2),
                num(count['adds']/n, 1), pct(win),
                pct(mean(rows, lambda r: r['daily_behavior']['long']['stop_rates'][3])),
                pct(mean(rows, lambda r: r['mean_gross'])),
                num(mean(rows, lambda r: r['daily_behavior']['long']['holding'][2]))))
            if arm != BASE:
                rejected = '、'.join(f'{REJECTIONS[key]} {value/n:.1f}'
                                    for key, value in attempts.most_common() if key != 'filled')
                uptake.append((label, arm, num(attempts.total()/n, 1),
                               f'{stages["1"]/n:.1f} / {stages["2"]/n:.1f}',
                               num(count['in_segment_add_trades']/n, 1),
                               num(count['closed_added']/n, 1), num(count['miss_target']/n, 1),
                               num(count['gap_past_last_add_budget']/n, 1), rejected or '—'))
            capacity.append((label, arm, max(r['max_daily'] for r in rows), max(r['max_holdings'] for r in rows),
                             sum(r['capital']['close_weight_over_30'] > 0 for r in rows),
                             num(mean(rows, lambda r: r['capital']['close_weight_over_30']), 1),
                             pct(max(r['capital']['max_close_weight'] for r in rows), 2)))
            supported = 'DK4-a' if arm == a else 'DK4-0'
            offered = previous['upstream'][supported]
            heavy = mean(rows, lambda r: sum((v['max_weight'] or 0.) >= .10 for v in r['captures'].values()))
            coverage.append((label, arm, '26/28', offered['raw'], offered['fill'], offered['top'],
                             num(mean(checks, lambda r: r['timely'])), num(mean(checks, lambda r: r['timely_added'])),
                             num(heavy), num(half(rows))))
    table(lines, ('处理', '方案', '及时买到 /28', '吃到半段 /28', '段内资金', '段内平均最大仓位',
                  '加仓次/账户', '加仓后胜率', '三日内止损', '毛敞口', '持有中位天'), behavior_rows)
    lines += ['', '及时成交沿 DK4 的起涨日至交易日中点（含）。半段用冻结 v4，需曾达到 10% 权重。'
              '段内资金按多头收盘权重日，最大仓位按每笔与段首至峰值相交的权重取峰值。'
              '持有天数与三日止损仅计真实闭合多头。加仓后胜率按所有种子发生过加仓的闭合交易合计，使用含费用净损益。'
              '其余指标先算各账户，再对 11 种子等权平均。', '',
              '### 从供单到实际捕获']
    table(lines, ('处理', '方案', '本人日 K 上限', '及时信号', '可提交', '前四', '及时成交', '及时买且峰前加',
                  '曾达 10% 权重', '吃到半段'), coverage)
    dk4_wide = [prior['DK4-a', seed, original, 'L2.8'] for seed in dn.SEEDS]
    lines += ['', '本人日 K 上限沿全景页口径。供单和前四用冻结 DK4 的无账户、无随机扰动诊断。'
              '曾达 10% 为全段内任意日，不限于及时买入的子集，各列分别统计。', '',
              f'冻结 DK4-a 原版使用相同的 2 ADR 限宽和旧加仓，v4 **{num(score(dk4_wide))}**，'
              f'及时 **{num(mean(previous["wide_timely"], float))} 段**，吃到半段 **{num(half(dk4_wide))} 段**，'
              f'段内资金 **{pct(money(dk4_wide), 2)}**，毛敞口 **{pct(mean(dk4_wide, lambda r: r["mean_gross"]))}**。'
              '它说明宽止损路径在更换加仓前的起点。DK5-b 对 DK5-0 直接隔离加仓规则。', '',
              '### 确认、加仓和敞口']
    table(lines, ('处理', '方案', '开盘尝试/账户', '首加／次加', '相交且加过仓的交易',
                  '已闭合加仓交易', '未买足目标', '跌穿末次保护且超末次风险预算', '未成交原因/账户'), uptake)
    lines += ['', '「相交且加过仓」按交易持仓与目标段相交统计。未买足目标计已部分成交。'
              '只有完成收盘破保护线才安排下一有效开盘卖出，因此实际退出仍可能跌穿保护线。']
    lines += ['', f'DK5-a 原版平均有 {num(mean(wide_metrics, lambda r: r["timely_added"]))} 段及时买入并在峰前加过仓。'
              f'全体相交多头的平均最大仓位由 {pct(mean(metrics[original, BASE], lambda r: r["mean_max_weight"]), 2)}'
              f' 升至 {pct(mean(wide_metrics, lambda r: r["mean_max_weight"]), 2)}，半段捕获仍只有 {num(half(wide))} 段。'
              '这批路径的差距已落在加仓后的有效捕获；加仓达到目标的比例见上表。'
              f'DK5-b 原版多头持有中位数为 {num(mean(narrow, lambda r: r["daily_behavior"]["long"]["holding"][2]))} 天，'
              f'三日止损率 {pct(mean(narrow, lambda r: r["daily_behavior"]["long"]["stop_rates"][3]))}。'
              '窄幅臂的开盘确认最常见未成交原因是仓位已接近或达到本阶目标。']
    table(lines, ('处理', '方案', '单日新开峰值', '同时持仓峰值', '收盘超 30% 账户 /11',
                  '超线持仓日/账户', '最高收盘权重'), capacity)
    lines += ['', '所有确认加仓按扣费后开盘权益核验 ≤30%。收盘越线记录价格与账户权益漂移，'
              '仓位随底座常规退出、减仓和保证金规则管理。', '', '## 判据、分数与收益']
    score_rows = []
    hard_rows = []
    for mode, label in MODES.items():
        for arm in ARMS:
            rows = groups[mode, arm]
            pair = results['comparisons'][mode].get(arm)
            comparable = pair is not None and pair['mean'] is not None
            mm, hh = gates(groups, mode, arm)
            excess = min((v, month, r['seed']) for r in rows for month, v in r['periods']['returns']['month'].items())
            score_rows.append((label, arm, num(score(rows)), pair_text(pair) if comparable else '—',
                               mark(pair['passes']) if comparable else '—',
                               f'{mark(mm)} / {mark(hh)} / {mark(mm and hh)}' if arm != BASE else '—',
                               *(pct(mean(rows, lambda r: r['annual'][year]['return'])) for year in dn.YEARS),
                               pct(mean(rows, lambda r: r['periods']['drawdown'])),
                               f'{pct(excess[0])}（{excess[1]}，种子 {excess[2]}）'))
            for y in dn.YEARS:
                vals = [r['daily_behavior']['all']['years'][y] for r in rows]
                hard_rows.append((label, arm, y, num(mean(vals, lambda v: v['entries']), 1),
                                  pct(mean(vals, lambda v: v['win'])),
                                  f'{sum(v["win"] <= .35 and v["entries"] >= 52 for v in vals)}/11'))
    table(lines, ('处理', '方案', 'v4', '对 DK5-0 Δ ± SE', '分数判据', '资金／半段／行为判据',
                  '2024 收益', '2025 收益', '最大回撤均值', '全种子最差月'), score_rows)
    lines += ['', '分数需 Δ 严格大于 +3 和 2SE。11 个种子共享行情，SE 描述候选掩码下的路径差异。'
              '去单票共用 DK2／DK4 已冻结的事后排除名单，比较契约将它标为集中度诊断。'
              '原版三臂的新开仓信号、排序、成交时点和交易费用口径一致，逐笔加仓时点另外核验。']
    table(lines, ('处理', '方案', '年份', '新开笔数', '闭合胜率', '≤35% 且 ≥52 笔路径'), hard_rows)
    breakdown = []
    for row in results['L1']:
        arm = row['arm']
        p = review['attribution'][arm]
        l28 = groups[original, arm][0]
        c = l28['concentration']['trade_profit']
        breakdown.append((arm, *(pct(row['annual'][y]['return']) for y in dn.YEARS),
                          pct(c['top_share']['3']), pct(l28['concentration']['without_top1']['net_return']),
                          *(pct(p[k]) for k in (
                              'long_in_segment', 'long_outside', 'short', 'unassigned_margin'))))
    table(lines, ('原版种子 0', 'L1 2024', 'L1 2025', 'L2.8 前三笔占盈利', '扣最大单笔后两年累计', '段内多头净损益',
                  '段外多头净损益', '空头净损益', '融资'), breakdown)
    lines += ['', 'L2.8 损益按初始权益归一并按持仓日归属，交易费用计入对应交易，融资单列。'
              '冻结 v4 内的胜率和投入盈亏比分项有封顶，真实胜率见年度表。', '',
              '### 年度利润前三笔']
    profit = []
    for (mode, arm), data in metrics.items():
        for y in dn.YEARS:
            top = [v for r in data for v in r['top'][y]]
            first = data[0]['top'][y]
            profit.append((MODES[mode], arm, y, f'{sum(v["archive"] for v in top)}/{len(top)}',
                           f'{sum(v["in_segment"] for v in top)}/{len(top)}',
                           '；'.join(f'{v["code"]} {v["entry"]} {v["pnl"]:+.4f} '
                                    f'{"档案" if v["archive"] else "无档案"}' for v in first)))
    table(lines, ('处理', '方案', '入场年', '本人档案席位', '与段相交席位', '种子 0 前三笔'), profit)
    lines += ['', '利润按单笔入场年归属，年底未平仓含冻结估值。档案身份使用受限台账的对应年份与完整代码，'
              '证明范围限于有记录的股票。逐种子逐笔名单见 review.json。', '', '## 复核',
              f'全池 3,433 只、28 个已完成段、2024–25 选择期，冻结股票池缺期间退市股票。'
              f'独立进程流式复算 {review["accounts"]} 套成交及每日权益，DK5-0 的 23 套逐笔及权益摘要复现 DK2-a。'
              f'现金复算最大误差 {review["max_close_error"]:.2g}，开盘权益或毛敞口最大误差 {review["max_open_error"]:.2g}。'
              f'回放为单进程，CPU 配额 80%，峰值 RSS {max(r["rss_mib"] for rows in groups.values() for r in rows):.0f} MiB。', '',
              '[预登记](PREREG_CN.md) · [十笔自审](SELF_REVIEW_CN.md) · '
              '[逐种子指标](/root/replication-jobs/dk5/runs.jsonl) · [独立复核](/root/replication-jobs/dk5/review.json)']
    return '\n'.join(lines)+'\n'


def trade_report(review):
    lines = ['# DK5 十笔加仓自审', '',
             '固定原版种子 0，每个加仓臂五笔，优先覆盖一阶段、两阶段及不同盈亏结果，同一标的入场只取一次。'
             '价格为冻结行情的复权尺度。保护列为该日收盘检查线及次日启用线。'
             '次日开盘加仓成交前，保护线取原线、确认日结构线与拟成交后的加权成本三者之高。', '']
    for arm, samples in review['samples'].items():
        for sample in samples:
            t = sample['trade']
            lines += [f'## {arm} · {t["code"]} · {t["entry"]}', '',
                      f'首仓 {t["fill"]:.4f}，首仓保护 {t["stop"]:.4f}，1R 为 {t["fill"]-t["stop"]:.4f}。'
                      f'{t["exit"]} 以 {t["why"]} 退出，净损益 {t["pnl"]:+.5f}，'
                      f'按总投入收益 {pct(t["ret_invested"], 2)}。']
            events = []
            for e in t['executions']:
                events.append((e['time'], e['action'], num(e['price'], 4), num(e['shares'], 7), e.get('proof_day', '—'),
                               num(e.get('ema_floor'), 4), num(e.get('stop'), 4), pct(e.get('weight_after'), 2),
                               pct(e['risk_at_stop']/e['equity_after'], 3) if 'proof_day' in e else '—'))
            table(lines, ('日期', '成交', '价格', '股数', '确认日', '确认结构线', '加仓保护', '成交权重',
                          '按线净亏／权益'), events)
            traces = {p['day']: p for p in sample['protection']}
            bars = []
            for day, o, h, l, c, e9, atr in sample['bars']:
                trail = traces.get(day, {})
                bars.append((day, *(num(v, 4) for v in (o, h, l, c, e9, atr)),
                             num(trail.get('active'), 4), num(trail.get('next'), 4),
                             '是' if trail.get('signal') else '—'))
            table(lines, ('日期', '开', '高', '低', '收', '9EMA', 'ATR14', '检查线', '更新后', '破线'), bars)
            lines.append('')
    return '\n'.join(lines).rstrip()+'\n'


def main():
    results = json.loads((OUT/'results.json').read_text())
    review = json.loads((OUT/'review.json').read_text())
    prior = prior_dk4()
    dk4_dir = OUT.parent/'dk4'
    previous = json.loads((dk4_dir/'results.json').read_text())
    dk4_review = json.loads((dk4_dir/'review.json').read_text())
    previous['wide_timely'] = dk4_review['timely_fills']['original/DK4-a']
    with (OUT/'runs.jsonl').open() as file:
        rows = {(r['mode'], r['arm'], r['seed']): r for r in map(json.loads, file) if r['leverage'] == 'L2.8'}
    groups = {(m, a): [rows[m, a, seed] for seed in dn.SEEDS] for m in MODES for a in ARMS}
    metrics = {(m, a): [review['metrics'][f'{m}/{a}/{seed}'] for seed in dn.SEEDS] for m, a in groups}
    report = group_report(groups, metrics, results, review, prior, previous)
    self_review = trade_report(review)
    for directory in (OUT, ROOT):
        (directory/'REPORT_CN.md').write_text(report, encoding='utf-8')
        (directory/'SELF_REVIEW_CN.md').write_text(self_review, encoding='utf-8')


if __name__ == '__main__':
    main()
