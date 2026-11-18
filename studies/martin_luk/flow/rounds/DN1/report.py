"""Render the preregistered tables and the 10-trade audit from saved DN1 results."""
from pathlib import Path
import json
import statistics

from .run import ARMS, OUT, SEEDS, YEARS


def mean(rows, metric):
    values = [value for row in rows if (value := metric(row)) is not None]
    return statistics.fmean(values) if values else None


def pct(x, digits=1):
    return '—' if x is None else f'{x:.{digits}%}'


def num(x, digits=2):
    return '—' if x is None else f'{x:.{digits}f}'


def mark(value):
    return '通过' if value else '未通过'


def table(lines, headers, rows):
    lines.extend(('', '| ' + ' | '.join(headers) + ' |',
                  '| ' + ' | '.join(['---'] * len(headers)) + ' |'))
    lines.extend('| ' + ' | '.join(map(str, row)) + ' |' for row in rows)


def share_positive(values):
    return sum(x > 0 for x in values.values()) / len(values)


def render(results, groups, accounting):
    def stop3(rows):
        return mean(rows, lambda r: r['daily_behavior']['long']['stop_rates'][3])

    def median(rows):
        return mean(rows, lambda r: r['daily_behavior']['long']['holding'][2])

    def score(rows):
        return mean(rows, lambda r: r['score']['score'])

    def behavior_pass(mode, arm):
        base, rows = (groups[mode, key] for key in ('DN0', arm))
        return abs(median(rows)-7) < abs(median(base)-7) and stop3(rows) < stop3(base)

    def hard_pass(row, year):
        values = row['daily_behavior']['all']['years'][year]
        return values['win'] is not None and values['win'] <= .35 and values['entries'] >= 52 and row['max_holdings'] <= 15

    base, a, b = (groups['original', arm] for arm in ARMS)
    paired = results['comparisons']['original']
    score_gate = ('两组都超过 +3 和 2SE' if all(item['passes'] for item in paired.values()) else
                  f'DN-a {mark(paired["DN-a"]["passes"])}，DN-b {mark(paired["DN-b"]["passes"])}')
    lines = ['# DN1 日 K 原生止损与离场', '',
        f'原版多头持有中位数从 DN0 的 **{num(median(base))} 天**，变为 DN-a 的 **{num(median(a))} 天**和 DN-b 的 **{num(median(b))} 天**，三日内止损率从 **{pct(stop3(base))}** 变为 **{pct(stop3(a))}** 和 **{pct(stop3(b))}**。',
        f'原版 v4 对 DN0 的配对差为 DN-a **{paired["DN-a"]["mean"]:+.2f} ± {paired["DN-a"]["se"]:.2f}**、DN-b **{paired["DN-b"]["mean"]:+.2f} ± {paired["DN-b"]["se"]:.2f}**，{score_gate}。',
        '在 28 个已完成段中，DN0、DN-a、DN-b 原版平均分别吃到 **' +
        ' / '.join(num(mean(rows, lambda r: r["capture_count"])) for rows in (base, a, b)) +
        '** 段，钱在他段上的比例分别为 **' +
        ' / '.join(pct(mean(rows, lambda r: r["capital"]["money_share"])) for rows in (base, a, b)) + '**。', '',
        '## 行为', '',
        '下表先逐种子计算再等权平均。持有以交易日差计，持有和止损分母为实际闭合多头，样本末虚拟估值单独计。Martin 的 7 天中位只来自 7 笔完整公开离场。宽度按开仓平均，ATR14 使用入场前一完整交易日。3 日内止损率按实际成交，包含跳空。统计收盘破线时，DN-b 的次日执行会把部分案例移到窗外，另列信号日比例。']
    body = []
    for (mode, arm), rows in groups.items():
        g = lambda key: mean(rows, lambda r: r['daily_behavior']['long'][key])
        au = accounting[mode, arm]
        body.append([mode, arm, num(g('closed'), 1), num(g('censored'), 1), num(median(rows)),
            num(mean(rows, lambda r: r['daily_behavior']['all']['holding'][2])),
            *(pct(mean(rows, lambda r: r['daily_behavior']['long']['stop_rates'][i])) for i in (1, 2, 3)),
            pct(mean(au, lambda r: r['stop_signal_3'])), pct(g('early_with_ema')),
            pct(g('width'), 2), num(g('width_atr')), num(g('winners_5r'), 1)])
    table(lines, ('处理', '版本', '闭合多头', '期末未平', '多头中位天', '全账户中位天', '≤1日止损',
                  '≤2日', '≤3日', '信号≤3日', '含EMA早退≤3日', '初始宽度', '宽度/ATR', '≥5R多头'), body)
    body = []
    for (mode, arm), rows in groups.items():
        g = lambda index: mean(rows, lambda r: r['daily_behavior']['long']['holding'][index])
        freq = [mean(rows, lambda r: r['daily_behavior']['long']['holding_hist'][i] /
                                    r['daily_behavior']['long']['closed']) for i in range(6)]
        body.append([mode, arm, ' / '.join(num(g(i), 1) for i in (1, 3, 4)),
                     ' / '.join(map(pct, freq)), '—' if arm == 'DN0' else mark(behavior_pass(mode, arm))])
    table(lines, ('处理', '版本', '持有日 p25 / p75 / p90', '持有 0 / 1 / 2–3 / 4–7 / 8–14 / ≥15 日占比', '行为门槛'), body)
    body = []
    for (mode, arm), rows in groups.items():
        for year in YEARS:
            values = lambda k: mean(rows, lambda r: r['daily_behavior']['all']['years'][year][k])
            body.append([mode, arm, year, num(values('entries'), 1), pct(values('win')),
                num(mean(rows, lambda r: r['annual'][year]['payoff_invested'])),
                pct(mean(rows, lambda r: r['annual'][year]['short_share'])),
                sum(hard_pass(r, year) for r in rows), max(r['max_holdings'] for r in rows)])
    table(lines, ('处理', '版本', '年份', '全账户开仓', '闭合胜率', '投入盈亏比', '空头笔数占比', '通过硬线/11', '峰值收盘仓数'), body)
    lines.extend(('', 'Martin 的公开汇总为 2024 年 423 笔、胜率 24.6%，2025 年 940 笔、胜率 22.2%。硬线逐种子按真实闭合胜率 ≤35%、年开仓 ≥52 和收盘最多 15 仓验收。[公开汇总](../../../notes/SOURCES.md)'))
    body = []
    for (mode, arm), rows in groups.items():
        au = accounting[mode, arm]
        body.append([mode, arm, num(mean(rows, lambda r: r['capture_count'])), pct(mean(rows, lambda r: r['capital']['money_share'])),
            num(mean(rows, lambda r: r['daily_behavior']['all']['winners_5r']), 1),
            num(mean(rows, lambda r: r['rejected'].get('stop_rejected', 0)), 1),
            num(mean(au, lambda r: r['adds']), 1), num(mean(au, lambda r: r['trims']), 1),
            num(mean(au, lambda r: r['loss_r_under_2']), 1)])
    table(lines, ('处理', '版本', '吃到≥半段 /28', '钱在他段上', '全账户≥5R', '结构过宽等拒单',
                  '多头加仓次数', '多头分批次数', '多头止损净亏>2R'), body)
    lines.extend(('', '吃到半段沿冻结 v4 覆盖算法，以段内曾达到 10% 权重的实际成交计算，资金占比按段窗内多头权重日除以全部多头权重日。各方案的首仓初始 R 不同，≥5R 按各自首仓单位评估。30% 是主动定仓约束，持有后的价格和权益变化会使收盘权重越线。', '',
                  '## 账户分数和收益', ''))
    body = []
    for (mode, arm), rows in groups.items():
        comparison = results['comparisons'][mode].get(arm)
        delta = '—' if comparison is None else f'{comparison["mean"]:+.2f} ± {comparison["se"]:.2f}'
        margin = '—' if comparison is None else (
            mark(comparison['passes']) if mode == 'original' else
            ('数值达线，仅诊断' if comparison['mean'] > 3 and comparison['mean'] > 2*comparison['se'] else '数值未达线，仅诊断'))
        body.append([mode, arm, num(score(rows)), delta, margin,
            *(pct(mean(rows, lambda r: r['periods']['returns']['year'][year])) for year in YEARS),
            pct(mean(rows, lambda r: r['periods']['cumulative'])),
            pct(mean(rows, lambda r: r['periods']['drawdown']))])
    table(lines, ('处理', '版本', 'v4', '配对差 ± SE', '分数门槛', '2024', '2025', '两年累计', '最大回撤'), body)
    def contribution(row, key):
        annual = row['score']['annual']
        return sum((y['parts'][key]['score'] or 0) * y['parts'][key]['weight'] / y['included_weight']
                   for y in annual.values()) / len(annual)

    table(lines, ('原版', '收益贡献', '覆盖贡献', '盈亏比贡献', '胜率贡献', '空头贡献'),
          ([arm, *(num(mean(groups['original', arm], lambda r: contribution(r, key)))
                   for key in ('return', 'coverage', 'payoff', 'win', 'short'))] for arm in ARMS))
    body = []
    for (mode, arm), rows in groups.items():
        intervals = lambda r, key: r['periods']['returns'][key]
        worst = lambda key: min((ret, period, r['seed']) for r in rows for period, ret in intervals(r, key).items())
        w, m = worst('week'), worst('month')
        body.append([mode, arm,
            pct(mean(rows, lambda r: share_positive(intervals(r, 'week')))),
            f'{w[1]} {pct(w[0])}（种子{w[2]}）',
            pct(mean(rows, lambda r: share_positive(intervals(r, 'month')))),
            pct(mean(rows, lambda r: min(intervals(r, 'month').values()))),
            f'{m[1]} {pct(m[0])}（种子{m[2]}）'])
    table(lines, ('处理', '版本', '正收益周占比', '全种子最差周', '正收益月占比', '各路径最差月均值', '全种子最差月'), body)
    lines.extend(('', '年度和周月收益为各自期末权益相对上期末，最大回撤为逐日收盘相对历史峰值。配对 SE 为差值样本标准差除 √11，反映 2% 候选扰动下的路径敏感性。去票每个种子从 DN0 各年净利润最大的非台账股票中各取一只，禁止当年新开该票，三组共用名单。名单取自事后利润，所以契约返回诊断，表内差从接口的两边分数相减。', ''))
    body = []
    for seed in SEEDS:
        body.append([seed, *(num(groups[mode, arm][seed]['score']['score']) for arm in ARMS for mode in ('original', 'removed')),
                     ' / '.join(groups['removed','DN0'][seed]['excluded'][y] for y in YEARS)])
    table(lines, ('种子', 'DN0原', 'DN0去', 'DN-a原', 'DN-a去', 'DN-b原', 'DN-b去', '各年排除代码'), body)
    lines.extend(('', '## 收益来源与不加杠杆参照', ''))
    body = []
    for arm in ARMS:
        rows = groups['original', arm]
        au = accounting['original', arm]
        cash = next(r for r in results['L1'] if r['arm'] == arm)
        body.append([arm, *(pct(cash['annual'][y]['return']) for y in YEARS), pct(cash['periods']['cumulative']),
                     pct(mean(rows, lambda r: r['concentration']['trade_profit']['top_share']['3'])),
                     pct(mean(rows, lambda r: r['concentration']['without_top1']['net_return'])),
                     *(pct(mean(au, lambda r: r['pnl'].get(k, 0.))) for k in
                       ('long_in_segment', 'long_outside', 'short', 'unassigned_margin'))])
    table(lines, ('版本', 'L1 2024', 'L1 2025', 'L1两年', '前三笔/正利润', '原版直接扣最大笔后收益',
                  '段内多头损益', '段外多头损益', '空头损益', '融资成本'), body)
    lines.extend(('', '损益按期初权益计，按实际每日资金流、隔夜估值和段窗归属，加总等于两年累计收益。扣最大笔为静态集中度检查。上表年度 L1 各跑一次，均为种子 0。胜率在冻结 v4 有上限得分，本轮使用真实闭合胜率检验 35% 硬线。', '',
        f'DN-b 的多头三日止损减少，止损净亏超过 2R 的次数仍平均为 {num(mean(accounting["original", "DN-b"], lambda r: r["loss_r_under_2"]), 1)}。DN-b 原版平均最大回撤 {pct(mean(b, lambda r: r["periods"]["drawdown"]))}，其 L1 种子 0 在 2025 年亏 7.9%。'
        'DN-a 和 DN-b 登记的是止损、退出与风险定仓的组合效果。DN-b 原版离 80 分仍有 40.67 分，下一轮入口差距按预登记顺序先查 EP、支撑收回和预置价格触发。',
        '',
                  '## 可比性和适用范围', '',
        f'现有冻结全池共 {results["panel_codes"]:,} 个代码（2026-10 快照，缺期间退市股），54 条选择期台账的 {results["ledger_codes"]} 个代码里 {results["ledger_codes_mapped"]} 个匹配；段表的可达代码为 {results["reachable_segment_codes"]} 个。只评估 2024–25。C2 的历史 L0 分数保留为旧诊断，本轮 DN0 将其买点和管理路线迁到全池并删除过宽止损夹断。三组共同使用前夜排序、收盘建仓近似、同一空头代理和费用。DN-b 的全仓保护收盘判定并在次开执行，3R/5R 分批仍是预挂限价。', '',
        '日 K 固有代价包括两类。多头在收盘才建仓，无法重现分时更早的成交。空头有同一日成交和触损，按最坏路径保留。下表为种子 0 原版的时点审计。'))
    table(lines, ('版本', '开盘/盘中/收盘入场意图', '同根路径未知', 'preclose决定', '总决定'),
          ([arm, '/'.join(str(row['execution']['phases'].get(phase, 0)) for phase in ('open', 'intraday', 'close')),
           row['execution']['paths_unknown'], row['execution']['preclose'], row['execution']['decisions']]
           for arm in ARMS for row in groups['original', arm][:1]))
    lines.extend(('', '收盘代理使用完成日 K 的日低和成交价。改成次开入场会改变成交价和风险资格。所有成绩来自已用的 2024–25 选择期。', '',
        '[分时→日 K 对照](DAILY_TRANSLATION_CN.md) · [预登记](PREREG_CN.md) · [逐笔自审](/root/replication-jobs/dn1/SELF_REVIEW_CN.md) · [逐种子指标](/root/replication-jobs/dn1/runs.jsonl) · [Manifest 与配对](/root/replication-jobs/dn1/results.json)', ''))
    return '\n'.join(lines)


def self_review(data, results, tests):
    lines = ['# DN1 独立复核与十笔日 K', '',
        f'独立进程核对 {data["accounts"]} 套账户，逐日权益最大绝对误差 **{data["max_cash_error"]:.3g}**（初始净值=1）。',
        f'核对 {data["trace_count"]:,} 条种子 0 多头收盘判断：原始保护、1R 武装、ATR14、隔日生效和下一有效开盘成交。窗口截至 {data["selection_end"]}。', '',
        '每套账户逐条验收成交文件 SHA256，按股数和费用复原现金、持仓、日收益和每笔净 R。冻结 v4 使用相同的 28 段、同一时期和相同账本。所有配对重新调用比较契约。独立复核曾把同票同日平掉的空头与收盘新开的多头连到同一条保护记录，复核关联已按方向修正，复核重读相同成交档。', '',
        '| 报告各项 | 原始出处与计算 |', '| --- | --- |',
        '| 持有分布、止损、胜率、笔数、5R | ledger 中成交日差、终结标签、净盈亏、首仓股数×初始止损差，剔除期末模拟估值事件后再算闭合样本。 |',
        '| 止损百分比和 ATR | 首笔成交、订单保护价和前夜 14 根真实波幅，ATR 用连续前收。 |',
        '| 捕获、资金占比和段内损益 | 完成段起点至峰值 + 实际成交及逐日权益。权重与日损益逐条复建。 |',
        '| v4 与差值 | 共用 rflow 冻结 v4、每种子 Manifest 和 contract.compare，配对差的样本标准差/√11。 |',
        '| 年、周、月和回撤 | ledger 中逐日最终权益，周用 ISO 周、月年用日历月年。 |',
        '| 手续费、融资和敞口 | 每套账户 settings，股数和价格出自实际成交事件，终值对账不计人工估值平仓费。 |',
        '| 原话及本人持有 | RULES_CN 第⑥、⑦、⑧，MH1 七笔完整离场中位 7 个交易日。 |', '',
        '时点单测覆盖截断后的入场保护、收盘持仓从下一日管理、结构盘中保护、收盘后锁定 EMA 线、穿线次开及未确认阶段保护。自动执行审计在每个账户退出前校验全部订单时点。', '']
    for label, value in tests.items():
        lines.append(f'- {label} {value}')
    lines.extend(('', '下表为种子 0 原版。裁取结构前一日、首次持有日、信号日、成交日和分批／加仓日。O/H/L/C 为冻结复权日 K，表内 ADR 为当日值，入场资格用上一行交易日的 ADR。DN-a 的「判定线」为收盘 9EMA，盘中仍以初始结构为保护。DN-b 的「判定线」从上一收盘锁定。', ''))
    for i, s in enumerate(data['samples'], 1):
        t = s['trade']
        lines.extend((f'### {i}. {s["arm"]} {t["code"]} {s["label"]}', '',
            f'入场 {t["entry"]} @ {t["fill"]:.4f}，初始保护 {t["stop"]:.4f}（宽 {t["risk_pct"]:.2%}）。'
            f'离场 {t["exit"]} @ {t["executions"][-1]["price"]:.4f}（{t["why"]}），'
            f'净 {t["r"]:+.2f}R，持有 {t["days"]} 个交易日。'
            + (f' 收盘退出信号日为 {t["trail_signal"]}。' if 'trail_signal' in t else '')))
        trace = {r['day']:r for r in s['trace']}
        rows = []
        for d, *values in s['bars']:
            r = trace.get(d, {})
            fills = [e for e in t['executions'] if e['time'] == d]
            actions = [f'{e["action"]}@{e["price"]:.4f}' for e in fills]
            stop_update = next((e['stop'] for e in reversed(fills) if 'stop' in e), r.get('next'))
            rows.append([d, *(num(v, 4) for v in values), num(r.get('active'), 4), num(stop_update, 4),
                         '是' if r.get('signal') else '—', '、'.join(actions) or '—'])
        table(lines, ('日', '开', '高', '低', '收', '9EMA', 'ADR%', 'ATR14', '判定线', '写入保护', '出场信号', '实际成交'), rows)
        lines.append('')
    lines.extend(('复核原始文件 [逐笔成交](ledgers.jsonl.gz) · [逐日与逐种子汇总](runs.jsonl) · [独立复核 JSON](review.json) · [时点单测](unit.log)。', ''))
    return '\n'.join(lines)


def main():
    results = json.loads((OUT/'results.json').read_text())
    review = json.loads((OUT/'review.json').read_text())
    with (OUT/'runs.jsonl').open() as stream:
        rows = list(map(json.loads, stream))
    keys = [(mode, arm) for mode in ('original', 'removed') for arm in ARMS]
    groups = {k:[r for r in rows if (r['mode'], r['arm']) == k and r['leverage'] == 'L2.8'] for k in keys}
    accounting = {k:[r for r in review['accounting'] if (r['mode'], r['arm']) == k and r['leverage'] == 'L2.8'] for k in keys}
    tests = json.loads((OUT/'tests.json').read_text())
    report = render(results, groups, accounting)
    source = Path(__file__).parent
    (source/'REPORT_CN.md').write_text(report)
    external = report.replace('../../../notes/SOURCES.md', str((source/'../../../notes/SOURCES.md').resolve()))
    (OUT/'REPORT_CN.md').write_text(external)
    (OUT/'SELF_REVIEW_CN.md').write_text(self_review(review, results, tests))


if __name__ == '__main__':
    main()
