"""Render DK2 results and the 10-trade audit from frozen artifacts."""
from collections import defaultdict
import json

from studies.martin_luk.flow.rounds.DK1.structure import FACTORS
from studies.martin_luk.flow.rounds.DN1.report import mark, mean, num, pct, share_positive, table

from .orders import SETUPS
from .run import BASE, TARGETS
from .upstream import OUT, ROOT, STAGES

SETUP_NAMES = ('EP', '回调', '突破', '空头', '其他')
FACTORS_CN = ('周线趋势', '压缩', '相对强度', '距支撑 ATR')
MODES = {'original': '原版', 'removed': '去单票'}
YEARS = ('2024', '2025')


def setup_mix(rows):
    return [mean(rows, lambda r: r['setups'].get(k, 0)/sum(r['setups'].values())) for k in SETUPS]


def distance(mix):
    return 100*sum(abs(p-TARGETS[k]) for k, p in zip(SETUPS, mix) if k in TARGETS)


def behavior(rows):
    return dict(money=mean(rows, lambda r: r['capital']['money_share']),
                distance=distance(setup_mix(rows)))


def render(u, result, groups, audit):
    active = result['active']
    choices, ruling = u['choices'], u['filter']
    original = result['comparisons']['original']
    triples = ['／'.join(str(r[s]) for s in STAGES) for r in choices.values()]
    base = groups['original', BASE]
    anchor = behavior(base)
    signs = {arm: behavior(groups['original', arm]) for arm in active}
    score_lines = [f'{arm} {c["mean"]:+.2f} ± {c["se"]:.2f} SE（{mark(c["passes"])}）' for arm, c in original.items()]
    behavior_lines = [f'{arm} 段内资金 {pct(signs[arm]["money"])}、形态距离 {signs[arm]["distance"]:.2f} 个百分点'
                      f'（{mark(signs[arm]["money"] > anchor["money"] and signs[arm]["distance"] < anchor["distance"])}）'
                      for arm in active[1:]]
    lines = ['# DK2 结构筛选与信号并集', '',
             f'及时信号／不追价可成交／每日前四覆盖为 DN-b **{triples[0]}**、R **{triples[1]}**、R+U **{triples[2]}** 段。',
             f'原版 DN-b 的 v4 为 **{mean(base, lambda r: r["score"]["score"]):.2f}**'
             + ('，对照差为 ' + '、'.join(score_lines) if score_lines else '，其余版本按上游门槛跳过') + '。',
             f'DN-b 段内资金为 **{pct(anchor["money"])}**、形态距离为 **{anchor["distance"]:.2f}** 个百分点'
             + ('，' + '、'.join(behavior_lines) if behavior_lines else '') + '。', '', '## 上游供单']
    funnel = []
    for arm, r in choices.items():
        t = r['totals']
        funnel.append((arm, *(r[s] for s in STAGES),
                       num(t['raw']/t['sessions'], 1), num(t['fill']/t['sessions']),
                       f'{t["own_top"]}/{t["top"]}（{pct(t["own_top"]/t["top"])}）',
                       f'{t["own_top"]}/{t["own_fill"]}（{pct(t["own_top"]/t["own_fill"])}）',
                       '运行' if arm in active else '跳过'))
    table(lines, ('方案', '及时 /28', '可成交 /28', '前四 /28', '截断前候选/日', '可提交多头/日',
                  '前四中本人股日', '可成交本人股日进前四', '账户'), funnel)
    lines += ['', '及时窗口从起涨日至前半段中点。可成交使用原批次、供单上限与 DN-b 两日结构限宽。前四取当天去重多头可提交队列，'
                  '账户风险、在仓股票及已占用的空头名额会继续影响实际成交。', '']
    table(lines, ('方案', *SETUP_NAMES, '候选股票日'), [
        (arm, *(pct(r['setups'].get(k, 0)/sum(r['setups'].values())) for k in SETUPS), sum(r['setups'].values()))
        for arm, r in choices.items()])
    lines += ['', '候选形态按通过限宽的同向股票日计。预置突破转收盘归入突破，空头按原供单计。', '']
    for arm in list(choices)[1:]:
        comparisons = []
        for s, label in (('fill', '可成交'), ('top', '前四')):
            before, after = choices[BASE]['cases'], choices[arm]['cases']
            lost = [r['code'] for key, r in before.items() if s in r['first'] and s not in after[key]['first']]
            gained = [r['code'] for key, r in after.items() if s in r['first'] and s not in before[key]['first']]
            comparisons.append(f'{label}失去 {"、".join(lost) or "0 段"}，新增 {"、".join(gained) or "0 段"}')
        lines.append(f'- {arm} 相对 DN-b，' + '。'.join(comparisons) + '。')
    lines += ['', '### 结构筛选']
    table(lines, ('区间', '全池合资格股日淘汰', '全期从未通过的合资格股票', '本人训练股日淘汰', '本人训练股票曾被淘汰'), [
        (level+'%', f'{r["pool_rejected"]:,}/{r["pool_pairs"]:,}（{pct(r["pool_rejected"]/r["pool_pairs"])}）',
         f'{r["pool_codes_never_passed"]}/{r["pool_codes"]}', f'{r["own_rejected"]}/{r["own_pairs"]}'
         f'（{pct(r["own_rejected"]/r["own_pairs"])}）', f'{r["own_codes_rejected"]}/{r["own_codes"]}')
        for level, r in ruling['levels'].items()])
    table(lines, ('前夜因子', *(f'{level}% 区间' for level in ruling['levels'])), [
        (label, *(' ～ '.join(f'{v:.6g}' for v in r['bands'][name]) for r in ruling['levels'].values()))
        for name, label in zip(FACTORS, FACTORS_CN, strict=True)])
    lines += ['', f'采用 {ruling["chosen"]}% 的四项联合门槛。本人分母为 DK1 的 31 个多头日期×代码对。'
                  '用于排队的原始分值仍取前夜 likelihood，真实同分用固定 BLAKE2b 摘要破同分。', '',
                  '### 新形态与已有信号的重叠']
    table(lines, ('DK1 形态', '满足原资格', '通过 R', '通过 DN-b 限宽', '通过 R 且落在旧形态之外'), [
        (label, r['raw'], r['after_filter'], r['within_dnb_width'], r['outside_legacy_shape'])
        for label, r in zip(('EP', '支撑收回'), audit['signal_ceiling'].values(), strict=True)])
    lines += ['', '这张表在排序截断前逐股日检测。EP 开盘在昨收上方至少 1.5 ATR，昨收离 20 日高至多 1 ATR，'
                  '所以收盘确认时已越前高，DN-b 的 P 会命中。支撑收回满足昨夜 EMA 在当日低点和收盘之间，'
                  '更新后的 EMA 仍落在这两个价格之间，DN-b 的 E 也会命中。回调重叠时，U 的标注可以改变。', '',
                  '## 实际账户行为']
    table(lines, ('处理', '方案', '吃到半段 /28', '段内资金', '前四 /28', '多头持有中位日', '三日内止损',
                  '胜率 24 / 25', '开仓 24 / 25', '收盘持仓均值 / 峰值', '毛敞口均值'), [
        ('公开', 'Martin', '28 个目标段', '—', '—', '7（7 笔）', '—', '24.6% / 22.2%', '423 / 940', '3–4 / 11', '—'),
        *((MODES[mode], arm, num(mean(rows, lambda r: r['capture_count'])),
           pct(mean(rows, lambda r: r['capital']['money_share'])), choices[arm]['top'],
           num(mean(rows, lambda r: r['daily_behavior']['long']['holding'][2])),
           pct(mean(rows, lambda r: r['daily_behavior']['long']['stop_rates'][3])),
           ' / '.join(pct(mean(rows, lambda r: r['daily_behavior']['all']['years'][y]['win'])) for y in YEARS),
           ' / '.join(num(mean(rows, lambda r: r['daily_behavior']['all']['years'][y]['entries']), 1) for y in YEARS),
           f'{num(mean(rows, lambda r: r["mean_holdings"]))} / {max(r["max_holdings"] for r in rows)}',
           pct(mean(rows, lambda r: r['mean_gross']))) for (mode, arm), rows in groups.items())])
    table(lines, ('处理', '方案', *SETUP_NAMES, '距离（百分点）', '段内权重日', '全部多头权重日', '行为门槛'), [
        ('公开', 'Martin 约数', '15%', '28%', '35%', '20%', '2%', '0.00', '—', '—', '—'),
        *((MODES[mode], arm, *map(pct, setup_mix(rows)), num(behavior(rows)['distance']),
           num(mean(rows, lambda r: r['capital']['segment_weight_days'])),
           num(mean(rows, lambda r: r['capital']['weight_days'])),
           '—' if arm == BASE else mark(
               behavior(rows)['money'] > behavior(groups[mode, BASE])['money'] and
               behavior(rows)['distance'] < behavior(groups[mode, BASE])['distance']))
          for (mode, arm), rows in groups.items())])
    lines += ['', '形态距离为 EP、回调、突破、空头的绝对百分点差之和。段内资金为段窗内多头收盘权重日占比。'
                  '半段沿用 DN-b 的 v4 计算，达到过 10% 权重才计。开仓与胜率统计多空，三日内止损按真实闭合多头及成交日。'
                  '先逐种子算指标，再做等权平均。去单票行沿用原版事前供单的前四覆盖。', '', '## 冻结 v4 与收益']
    scores = []
    for (mode, arm), rows in groups.items():
        pair = original.get(arm) if mode == 'original' else None
        worst, month, seed = min((value, month, r['seed']) for r in rows
                                 for month, value in r['periods']['returns']['month'].items())
        scores.append((MODES[mode], arm, num(mean(rows, lambda r: r['score']['score'])),
                       f'{pair["mean"]:+.2f} ± {pair["se"]:.2f}' if pair else '—',
                       mark(pair['passes']) if pair else '—',
                       *(pct(mean(rows, lambda r: r['periods']['returns']['year'][y])) for y in YEARS),
                       pct(mean(rows, lambda r: r['periods']['drawdown'])),
                       pct(mean(rows, lambda r: share_positive(r['periods']['returns']['month']))),
                       f'{pct(worst)}（{month}，种子 {seed}）'))
    table(lines, ('处理', '方案', 'v4', '配对 Δ ± SE', '分数门槛', '2024', '2025', '最大回撤均值', '正收益月',
                  '全种子最差月'), scores)
    lines += ['', '配对差只取允许比较的原版，SE 为 11 路配对差样本标准差除以 √11。去单票逐种子屏蔽 DK2-0 各年最赚钱的'
                  '一只非台账股票，三版共用。名单来自事后盈利，去单票成绩用于集中度诊断。', '']
    if {'DK2-a', 'DK2-b'} <= set(active):
        matched = sum(a['ledger_sha256'] == b['ledger_sha256'] for mode in MODES
                      for a, b in zip(groups[mode, 'DK2-a'], groups[mode, 'DK2-b'], strict=True))
        lines += [f'R+U 与 R 的 L2.8 成交和权益摘要有 {matched}/{2*len(base)} 个相同。'
                  f'上游 R+U 标为新增独有的可提交股日有 {choices["DK2-b"]["sources"].get("added", 0)} 个，'
                  f'标为重叠的有 {choices["DK2-b"]["sources"].get("overlap", 0)} 个。'
                  'R+U 的形态距离变化来自同一批成交的回调标注。', '']
    table(lines, ('原版种子 0', 'L1 2024 / 2025', '前三笔占盈利', '段内多头损益', '段外多头损益', '空头损益', '融资成本'), [
        (r['arm'], ' / '.join(pct(r['periods']['returns']['year'][y]) for y in YEARS),
         pct(groups['original', r['arm']][0]['concentration']['trade_profit']['top_share']['3']),
         *(pct(audit['attribution'][r['arm']].get(k, 0)) for k in ('long_in_segment', 'long_outside', 'short', 'unassigned_margin')))
        for r in result['L1']])
    lines += ['', '损益以起始权益为分母。v4 的胜率和盈亏比分项带封顶，实际胜率见行为表。', '', '## 日 K 代价与复核']
    table(lines, ('原版种子 0', '同根路径未知', '收盘代理决策', '结构过宽等拒单', '止损净亏 >2R'), [
        (arm, r['execution']['paths_unknown'], r['execution']['preclose'], r['rejected'].get('stop_rejected', 0),
         r['stop_over_2r']) for arm in active for r in groups['original', arm] if r['seed'] == 0])
    lines += ['', '多头使用完成日 K 的同收成交代理，从次日起保护。收盘破线后在下一可成交开盘退出。'
                  '开盘或盘中成交的同根止损歧义按 DN-b 的保守路径结算。',
              '', f'全池 {u["pool"]:,} 只，来自既有快照，缺期间退市股票。只加载 2025-12-31 及此前的选择期输入。'
                  f'台账代码匹配 {result["mapped_codes"]}/{result["ledger_codes"]}，比较在既有拟合期内。'
                  f'DK2-0 与 DN-b 核对 {len(result["parity"])} 套账本摘要，另复算 {audit["checks"]["accounts"]} 套冻结账本。'
                  f'单进程 CPU 配额 80%，回放峰值 RSS {max(r["rss_mib"] for g in groups.values() for r in g):.0f} MiB。',
              '', '第一次预登记误带了 DK1 的 1 ATR 限宽，使新增 EP 按定义无法成交。正式回放按 DN-b 的限宽重跑，'
              '保留第一轮上游与中止的账户记录。逐笔复核又发现预置重试单绕过同批排序，补上该路径后重新运行，保留先前快照。'
              ' [预登记](PREREG_CN.md) · [账户运行名单](ACCOUNT_RUN_CN.md) · [十笔自审](SELF_REVIEW_CN.md) · '
              '[排序修正前快照](/root/replication-jobs/dk2/preliminary-pending-retry/)',
              '', '原始结果。 [上游数据](/root/replication-jobs/dk2/upstream.json) · [配对及输入摘要](/root/replication-jobs/dk2/results.json) · '
                  '[逐种子指标](/root/replication-jobs/dk2/runs.jsonl) · [独立复核](/root/replication-jobs/dk2/review.json)', '']
    return '\n'.join(lines)


def render_review(u, audit):
    checks = audit['checks']
    lines = ['# DK2 十笔自审', '',
             'DK2、DK1、DN1 共 **12 项时点及供单单测通过**。截断 d 日后的输入重算时，d 日的名单区间、前夜指标和收盘信号一致。'
             '扰动当日价格、量和指数可改变收盘 EP，前夜筛选保持一致。另验支撑收回、共用收盘队列和 DN-b 限宽，'
             '以及预置重试单并入其所在批次的前夜排序。 '
             '[测试输出](/root/replication-jobs/dk2/test-timing.log)', '',
             'R 与 R+U 的排序先用前夜原始分，完全同分用 BLAKE2b 摘要。单测改变输入列序，输出按分值与摘要保持一致。'
             f'上游实测 R、R+U 的排序分别有 {u["choices"]["DK2-a"]["tied_rank_calls"]}、'
             f'{u["choices"]["DK2-b"]["tied_rank_calls"]} 次返回结果含并列原始分，均走同一排序器。'
             f'独立检查了实际成交批次里的 {checks.get("rank_pairs", 0)} 对相邻名次，'
             f'其中 {checks.get("exact_score_pairs", 0)} 对原始分相同。', '',
             f'独立进程复算 {checks["accounts"]} 套账本，权益最大绝对误差 {audit["max_cash_error"]:.3g}，'
             f'逐条重算 {checks["line_decisions"]:,} 条多头收盘保护决定，'
             f'核对 {checks["long_entry_notes"]:,} 条原版种子 0 入场标注。', '',
             '以下均为实际成交。因子列依次为周线趋势、压缩、相对强度及距支撑 ATR。✓ 为命中采用区间，× 为未命中。'
             '底座和空头的区间列仅用于观察。名次为批次内原供单名次。空头分数为前夜 20 日均成交额，'
             '多头为前夜 likelihood。同日、同票、同方向只取一笔。预先指定的 U 类别缺少成交时，按预登记顺序选其他实际开仓。']
    rows = []
    for sample in audit['samples']:
        t, n, signal = (sample[k] for k in ('trade', 'note', 'signal'))
        factors = ' / '.join(f'{num(n["factors"][k], 4)}{"✓" if n["hits"][k] else "×"}' for k in FACTORS)
        setup = dict(zip(SETUPS, SETUP_NAMES, strict=True))[n['setup']]
        extra = '、'.join({'EP': 'EP', 'pullback': '支撑收回'}[s] for s in n['added_shapes'])
        source = {'added': 'U 独有', 'overlap': 'U 与旧信号重叠', 'pending': '预置突破',
                  'EMA21': 'EMA21 反抽', 'pullback': '旧形态', 'breakout': '旧形态'}.get(n['source'], n['source'])
        entry = f'{t["entry"]} @ {num(t["fill"], 4)}'
        stop = num(t['stop'], 4)
        if signal:
            stop += f'，{signal["day"]} 收盘 {num(signal["close"], 4)} 跌破 {num(signal["active"], 4)}'
        tail = t['executions'][-1]
        rows.append((sample['arm'], t['code'], factors, f'{sample["prior"]} / {num(n["score"], 5)} / {n["rank"]}',
                     f'{setup}（{source}'+(f'，{extra}' if extra else '')+'）', entry, stop,
                     f'{t["exit"]} @ {num(tail["price"], 4)}，{t["why"]}，{t["r"]:+.2f}R'))
    table(lines, ('方案', '股票', '四项结构', '分数日期 / 分值 / 名次', '信号', '入场', '初始保护与触发', '离场'), rows)
    return '\n'.join([*lines, '', '逐笔价格、当日 OHLC 和加减仓记录。 [核验数据](/root/replication-jobs/dk2/review.json)', ''])


def main():
    upstream, result, audit = (json.loads((OUT/f'{name}.json').read_text())
                               for name in ('upstream', 'results', 'review'))
    groups = defaultdict(list)
    with (OUT/'runs.jsonl').open() as file:
        for row in map(json.loads, file):
            if row['leverage'] == 'L2.8':
                groups[row['mode'], row['arm']].append(row)
    groups = {(mode, arm): groups[mode, arm] for mode in MODES for arm in result['active']}
    for name, text in (('REPORT_CN.md', render(upstream, result, groups, audit)),
                       ('SELF_REVIEW_CN.md', render_review(upstream, audit))):
        for dest in (OUT, ROOT):
            (dest/name).write_text(text)


if __name__ == '__main__':
    main()
