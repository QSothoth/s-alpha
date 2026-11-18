"""Render the DK3 preregistered tables and the ten audited trades."""
from collections import defaultdict
import json

from studies.martin_luk.flow.rounds.DN1.report import mark, mean, num, pct, table

from .upstream import ARMS, BASE, OUT, ROOT, STAGES

MODES = {'original': '原版', 'removed': '去单票'}
ALTS = tuple(ARMS)[1:]
YEARS = ('2024', '2025')
TARGET = .15


def ep_share(rows):
    return mean(rows, lambda r: r['ep']['n']/sum(r['setup_mix'].values()))


def money(rows):
    return mean(rows, lambda r: r['capital']['money_share'])


def label_changes(base, group, stage):
    old, new = ({k for k, row in choice['cases'].items() if stage in row['first']}
                for choice in (base, group))
    return f'{len(new)}（+{len(new-old)} / −{len(old-new)}）'


def per_path_quantiles(rows, key, indexes):
    return ' / '.join(num(mean(rows, lambda r: r['ep'][key][i] if r['ep'][key] else None), 1 if key == 'holding'
                          else 2) for i in indexes)


def render(u, result, groups, audit):
    choices, ceilings = u['arms'], u['ceiling']
    original = {arm: groups['original', arm] for arm in ARMS}
    paired = result['comparisons']['original']

    def behavior(mode, arm):
        base, trial = (groups[mode, a] for a in (BASE, arm))
        return abs(ep_share(trial)-TARGET) < abs(ep_share(base)-TARGET) and money(trial) >= money(base)

    lines = ['# DK3 日 K EP 的结构止损', '',
             f'收盘确认后改用信号日低点作止损，排序前可成交的 EP 股日从 **0** 增至 **{ceilings["DK3-a"]} / '
             f'{ceilings["DK3-b"]}**，沿用原候选名额后可提交 **{choices["DK3-a"]["totals"]["ep"]} / '
             f'{choices["DK3-b"]["totals"]["ep"]}**。',
             '原版 v4 对 DK3-0 的配对差为 ' + '、'.join(
                 f'{a} **{paired[a]["mean"]:+.2f} ± {paired[a]["se"]:.2f} SE**（{mark(paired[a]["passes"])}）'
                 for a in ALTS) + '。',
             '原版实际 EP 占比为 ' + '、'.join(f'{a} **{pct(ep_share(original[a]), 2)}**' for a in ALTS) +
             '，都比对照的 0% 更接近任务书约 15% 的参照。两组段内资金分别为 ' +
             '、'.join(f'{pct(money(original[a]), 2)}（{mark(behavior("original", a))}）' for a in ALTS) +
             f'，对照为 {pct(money(original[BASE]), 2)}。', '', '## 上游供单']
    lines += ['', f'DK1 EP 资格在冻结池内命中 {ceilings["qualified"]} 股日，过 DK2-a 的 R 筛选后剩 '
              f'{ceilings["structure"]} 股日。表内第一层对这些股日核开盘价与宽度，第二层沿用每天至多 20 只的普通收盘供单，'
              '按前夜 likelihood 排序并保留原同分规则。']
    table(lines, ('方案', '排序前可成交 EP 股日', 'EP 次开队列', 'EP 可提交股日', '开盘无效或穿低', '限宽拒单',
                  '多头候选', '空头候选', 'EP / 多头', 'EP / 多空'), [
        (a, ceilings[a], r['funnel'].get('queued', 0), r['totals']['ep'],
         r['funnel'].get('missing_open', 0)+r['funnel'].get('open_at_or_below_stop', 0),
         r['funnel'].get('width', 0), r['totals']['long'], r['totals']['short'],
         pct(r['totals']['ep']/r['totals']['long'], 2),
         pct(r['totals']['ep']/(r['totals']['long']+r['totals']['short']), 2))
        for a, r in choices.items()])
    table(lines, ('方案', '及时 /28', '可成交 /28', '前四 /28', 'EP 及时 / 可成交 / 前四'), [
        (a, *(label_changes(choices[BASE], r, s) for s in STAGES),
         ' / '.join(str(sum(s in row['ep'] for row in r['cases'].values())) for s in STAGES))
        for a, r in choices.items()])
    lines += ['', '括号内为相对 DK3-0 的新增和丢失段数。及时以信号日计，可成交和前四以拟成交日计，段窗从起涨日到段内时间中点。'
              '前四按执行顺序取去重多头候选。上游及各账户的覆盖统计使用同一批 28 个已完成段。',
              '', f'{ceilings["structure"]} 个过结构筛选的 EP 股日中，仅 '
              f'{choices["DK3-b"]["funnel"]["queued"]} 个进入原供单的次开队列。放宽 2 ADR 上限多留下 '
              f'{choices["DK3-b"]["totals"]["ep"]-choices["DK3-a"]["totals"]["ep"]} 个可提交股日。']
    for stage, label in (('raw', '及时'), ('fill', '可成交'), ('top', '前四')):
        for arm in ALTS:
            pairs = choices[arm]['cases']
            added = [k for k, row in pairs.items() if stage in row['first'] and
                     stage not in choices[BASE]['cases'][k]['first']]
            lost = [k for k, row in pairs.items() if stage not in row['first'] and
                    stage in choices[BASE]['cases'][k]['first']]
            if added or lost:
                lines.append(f'{arm} {label}新增 ' + ('、'.join(f'{k}（{pairs[k]["first"][stage]}）' for k in added)
                                                  or '0 段') + '，丢失 ' + ('、'.join(lost) or '0 段') + '。')
    lines += ['', '## 账户行为']
    table(lines, ('处理', '方案', 'EP 开仓 / 闭合', 'EP 占比', '离 15%（百分点）', 'EP 胜率',
                  'EP 持有日 p25 / 中位 / p75', 'EP 三日内止损', 'EP ≥5R 笔数'), [
        (MODES[mode], arm,
         ' / '.join(num(mean(rows, lambda r: r['ep'][k]), 1) for k in ('n', 'closed')),
         pct(ep_share(rows), 2), num(100*abs(TARGET-ep_share(rows))),
         pct(mean(rows, lambda r: r['ep']['win'])),
         per_path_quantiles(rows, 'holding', (1, 2, 3)),
         pct(mean(rows, lambda r: r['ep']['stop_3d']/r['ep']['closed'] if r['ep']['closed'] else None)),
         num(mean(rows, lambda r: r['ep']['gte5']), 1))
        for (mode, arm), rows in groups.items()])
    table(lines, ('处理', '方案', 'EP R 最小 / p25 / 中位 / p75 / p90 / 最大', 'EP 成交日止损笔数',
                  'EP 净损益 / 期初权益'), [
        (MODES[mode], arm, per_path_quantiles(rows, 'r', range(6)),
         num(mean(rows, lambda r: r['ep']['exits'].get('stop_day0', 0)), 1),
         pct(mean(rows, lambda r: r['ep']['pnl']), 2))
        for (mode, arm), rows in groups.items() if arm != BASE])
    table(lines, ('处理', '方案', '吃到半段 /28', '钱在他段上', '多头三日内止损', '平均毛敞口',
                  '仓数均值 / 峰值', '行为门槛'), [
        (MODES[mode], arm, num(mean(rows, lambda r: r['capture_count'])), pct(money(rows), 2),
         pct(mean(rows, lambda r: r['daily_behavior']['long']['stop_rates'][3])),
         pct(mean(rows, lambda r: r['mean_gross'])), f'{num(mean(rows, lambda r: r["mean_holdings"]))}'
         f' / {max(r["max_holdings"] for r in rows)}', '—' if arm == BASE else mark(behavior(mode, arm)))
        for (mode, arm), rows in groups.items()])
    lines += ['', '各指标先逐路径计算再平均。EP 分母为真实多空开仓，胜率、持有日、R 与三日止损率只用已闭合交易。'
              'R 为含费净盈亏除以初始成交股数乘初始止损价差。段内资金按收盘多头权重日计算，吃到半段沿用 v4 的 10% 持仓权重门槛。'
              '毛敞口为收盘多空绝对市值合计占权益的均值。行为门槛要求 EP 占比更靠近 15% 且段内资金比例不下降。']
    table(lines, ('处理', '方案', '开盘尝试 / 路径', '已成交', '满仓', '同票已持', '风险或敞口', '其它'), [
        (MODES[mode], arm, num(mean(rows, lambda r: sum(r['ep_attempts'].values())), 1),
         *(num(mean(rows, lambda r: r['ep_attempts'].get(k, 0)), 1) for k in
           ('filled', 'max_open', 'same_code', 'risk_or_gross')),
         num(mean(rows, lambda r: sum(n for k, n in r['ep_attempts'].items()
                                      if k not in ('filled', 'max_open', 'same_code', 'risk_or_gross'))), 1))
        for (mode, arm), rows in groups.items() if arm != BASE])
    lines += ['', '## v4 与收益']
    scores = []
    for (mode, arm), rows in groups.items():
        pair = paired.get(arm) if mode == 'original' else None
        worst, month, seed = min((v, m, r['seed']) for r in rows for m, v in r['periods']['returns']['month'].items())
        scores.append((MODES[mode], arm, num(mean(rows, lambda r: r['score']['score'])),
                       f'{pair["mean"]:+.2f} ± {pair["se"]:.2f}' if pair else '—',
                       mark(pair['passes']) if pair else '—',
                       *(pct(mean(rows, lambda r: r['periods']['returns']['year'][y])) for y in YEARS),
                       pct(mean(rows, lambda r: r['periods']['drawdown'])),
                       f'{pct(worst)}（{month}，种子 {seed}）'))
    table(lines, ('处理', '方案', 'v4', '配对 Δ ± SE', '分数门槛', '2024', '2025', '最大回撤均值',
                  '全种子最差月'), scores)
    table(lines, ('方案', '年度闭合胜率 24 / 25', '年度开仓 24 / 25', 'L1 种子 0 的 2024 / 2025',
                  '前三笔占正利润', '段内多头损益', '段外多头损益', '空头损益', '融资成本'), [
        (a, ' / '.join(pct(mean(original[a], lambda r: r['daily_behavior']['all']['years'][y]['win'])) for y in YEARS),
         ' / '.join(num(mean(original[a], lambda r: r['daily_behavior']['all']['years'][y]['entries']), 1) for y in YEARS),
         ' / '.join(pct(r['periods']['returns']['year'][y]) for y in YEARS),
         pct(original[a][0]['concentration']['trade_profit']['top_share']['3']),
         *(pct(audit['attribution'][a].get(k, 0)) for k in
           ('long_in_segment', 'long_outside', 'short', 'unassigned_margin')))
        for a, r in zip(ARMS, result['L1'], strict=True)])
    lines += ['', '前三笔与账户损益归因取 L2.8 原版种子 0，损益以期初权益计。分数门槛为 Δ 必须同时超过 +3 和 2SE。'
              'SE 是 11 路配对差的样本标准差除以 √11。胜率分项沿用 v4 封顶，表中胜率来自闭合成交。'
              '去单票使用 DK2-a 复算结果中的同一事后排除表，仅作压力诊断。', '',
              '## 时点与复核',
              '', 'd 收盘用完整的信号日 OHLCV 确认 EP，并锁定日低。d+1 只用开盘价核触发资格和宽度。'
              '成交后同根日低触及止损按保守路径结算，后续仍用 DN-b 收盘确认、次开离场的日 K 管理。'
              '0.5% 是按初始止损价计算的计划风险，后续收盘破线至离场开盘之间的跳空会改变实际亏损。'
              '普通多头继续使用 DK2-a 的同收近似，EP 放弃事件日进场。'
              '三个账户使用同一套按订单种类定义的执行时点，对照的 EP 路径空置。', '',
              f'样本为冻结全池 {u["pool"]:,} 只、已用的 2024–25 选择期，面板缺期间退市股票。'
              f'账户共 {result["accounts"]} 套 L2.8 与 3 套 L1，对照 {len(result["parity"])} 套逐笔成交和净值哈希等于 DK2-a。'
              f'独立核对全部 {audit["checks"]["accounts"]} 套账本、{audit["checks"]["ep_entries"]} 笔 EP，'
              f'复算净值最大绝对误差 {audit["max_equity_error"]:.2e}。'
              f'运行峰值 RSS {max(r["rss_mib"] for rows in groups.values() for r in rows):.0f} MiB，单进程 CPU 配额 80%。',
              '', '初版在信号日撤销同票旧收盘单。正式重跑将信号日完整量的影响限定在次开 EP 队列。'
              '三组上游旧供单逐日哈希一致。 [中止记录](/root/replication-jobs/dk3/initial-same-close-routing/)',
              '', '[预登记](PREREG_CN.md) · [十笔自审](SELF_REVIEW_CN.md) · '
              '[上游快照](/root/replication-jobs/dk3/upstream.json) · [配置与配对](/root/replication-jobs/dk3/results.json) · '
              '[逐种子指标](/root/replication-jobs/dk3/runs.jsonl) · [逐笔复核数据](/root/replication-jobs/dk3/review.json)', '']
    return '\n'.join(lines)


def render_review(audit):
    checks = audit['checks']
    lines = ['# DK3 十笔 EP 自审', '',
             f'独立进程从账本复算 {checks["accounts"]} 套账户净值、覆盖和 v4，逐笔检查 {checks["ep_entries"]} 笔 EP 的'
             f'信号、开盘成交和含费仓位。查到 {checks["ep_day0_stops"]} 笔成交日止损。'
             f'另外复算原版种子 0 的 {checks["line_decisions"]} 条日 K 收盘保护记录。', '',
             '样本按预登记顺序选取原版实际成交。OHLC 依次为开、高、低、收。'
             '仓位为开仓金额占扣除该笔开仓费后权益的比例，风险含双边费用。']
    bar = lambda values: ' / '.join(num(v, 4) for v in values)
    table(lines, ('方案 / 种子', '代码', '信号日与 OHLC', '昨收 / 前夜 ATR', '成交日与 OHLC', '初始止损',
                  '宽度 / ADR', '首仓 / 风险', '离场 / 持有 / R'), [
        (f'{item["arm"]} / {item["seed"]}', t['code'], f'{p["signal"]} · {bar(item["signal_bar"])}',
         bar((item['previous'], item['atr'])), f'{t["entry"]} · {bar(item["entry_bar"])}',
         num(t['stop'], 4), num(item['adr_width']), f'{pct(item["weight"], 2)} / {pct(item["risk"], 3)}',
         f'{t["exit"]} @ {t["executions"][-1]["price"]:.4f}（{t["why"]}） · {t["days"]} 日 · {t["r"]:+.2f}R')
        for item in audit['samples'] for t, p in ((item['trade'], item['order']),)])
    lines += ['', '逐笔的分批、加仓、触发收盘与离场日 K 见核验数据。'
              '开盘入场单测包含截断信号日之后数据、固定低点、同价开收仍记作开盘和同根触及保护线。'
              '首笔记录可以在修改成交日盘中低点后保持一致，离场在触线情形才变为当天止损。', '',
              '[逐笔核验数据](/root/replication-jobs/dk3/review.json) · '
              '[测试日志](/root/replication-jobs/dk3/test-timing.log)', '']
    return '\n'.join(lines)


def main():
    u, result, audit = (json.loads((OUT/name).read_text()) for name in ('upstream.json', 'results.json', 'review.json'))
    groups = defaultdict(list)
    with (OUT/'runs.jsonl').open() as runs:
        for line in runs:
            row = json.loads(line)
            if row['leverage'] == 'L2.8':
                groups[row['mode'], row['arm']].append(row)
    files = {'REPORT_CN.md': render(u, result, groups, audit), 'SELF_REVIEW_CN.md': render_review(audit)}
    for directory in (ROOT, OUT):
        for name, content in files.items():
            (directory/name).write_text(content)


if __name__ == '__main__':
    main()
