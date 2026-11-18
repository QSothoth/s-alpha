"""Render DK1's recorded funnel, behavior, scores and ten execution checks."""
from collections import defaultdict
import json
import statistics

from studies.martin_luk.flow.rounds.DN1.report import num, pct, table

from .run import ARMS, CONTEXT, OUT


def avg(rows, get):
    return statistics.fmean(get(row) for row in rows)


def ratio(numerator, denominator):
    return numerator/denominator if denominator else 0.


def top_share(row):
    return pct(ratio(row['top_owned_days'], row['filled_owned_days'])) if row['filled_owned_days'] else '—'


def upstream_table(lines, u):
    table(lines, ('选股/信号/排序', '及时 /28', '可成交 /28', '截断前候选/日', '可成交候选均值 / 中位',
                  '本人段进前四 /28', '可成交本人股日进前四', '前四名额内本人股日'),
          [(key, r['raw'], r['fill'], f'{r["raw_average"]:.1f}', f'{r["avg"]:.2f} / {r["med"]:g}', r['top'],
            top_share(r), pct(ratio(r['top_owned'], r['top_total']))) for key, r in u['choices'].items()])
    lines.extend(['', '每位 1 表示启用适配，顺序为选股／信号／排序。每天按实际供单去重，前四只取可提交的多头意图。'
                  '可成交以两日结构线和过宽限额核验，已包含候选宽度和现有批次，尚未扣已占仓位、空头和账户风险。',
                  '', *['- ' + s for s in u['decision']], ''])
    base = u['choices']['000']
    for stage, key, column, message in (
        ('选股', '100', 'raw', '前夜 ADR≥5% 与完整流动性门槛失去及时信号，且去掉了 V 的资格旁路。'),
        ('信号', '010', 'fill', '强收盘、支撑/压缩、1 ATR 不追共同拒单，可成交下降，显示旧 H/V 的供单宽度贡献了上限。'),
        ('排序', '001', 'top', '单换排序时及时信号数仍为 27；新分仅有五档，区间宽且同分按固定列序。排序在结构拒单前截 20，及时票可能在通过宽度检查之前已被挤掉。'),
    ):
        old, new = base['cases'], u['choices'][key]['cases']
        lost = [old[k]['code'] for k in old if old[k][column] and not new[k][column]]
        gained = [new[k]['code'] for k in new if new[k][column] and not old[k][column]]
        explain = '失去 ' + '、'.join(lost) if lost else '失去 0 段'
        if gained:
            explain += '；新增 ' + '、'.join(gained)
        lines.append(f'- **{stage}**。{message}{explain}。')
    lines.append('')
    table(lines, ('排名因子', '中央区间', '本人覆盖 / N', '同日合格池平均覆盖', '池日期数'), [
        (name, f'{v["lo"]:.3f}～{v["hi"]:.3f}', f'{pct(v["own"])} / {v["n"]}', pct(v['pool']), v['pool_days'])
        for name, v in u['bands'].items()])
    lines.extend(['', '相对强度次数的偏好带跨过 0–3 的全部档位，任何有完整历史的同池股票都得此分。周线趋势带与支撑距离也覆盖近九成同池。'
                  '该证据定位到区间的辨识力和排队截断。压缩带最窄但仍覆盖约四分之三同池。', ''])


def render(u, result, groups, audit):
    base, a, b = (groups['original', arm] for arm in ARMS)
    money = lambda rows: avg(rows, lambda r: r['capital']['money_share'])
    gross = lambda rows: avg(rows, lambda r: r['mean_gross'])
    held = lambda rows: avg(rows, lambda r: r['mean_holdings'])
    chosen = u['choices'][result['chosen']]
    comparison = result['comparisons']['original']['DK-b']
    lead = (f'全适配的及时信号／不追价可成交／每日前四覆盖从 DN-b 的 '
            f'{u["choices"]["000"]["raw"]}／{u["choices"]["000"]["fill"]}／{u["choices"]["000"]["top"]} 段变为 '
            f'{u["choices"]["111"]["raw"]}／{u["choices"]["111"]["fill"]}／{u["choices"]["111"]["top"]} 段，'
            '按预登记回退全部上游改动，DK-a 与 DK0 逐笔相同。')
    score_line = (f'DK-b 的 v4 为 {avg(b, lambda r: r["score"]["score"]):.2f}，'
                  f'对 DK0 的配对差 {comparison["mean"]:+.2f} ± {comparison["se"]:.2f} SE，'
                  f'{"通过" if comparison["passes"] else "未过"} +3 且 >2SE 的分数门槛。')
    behavior_line = (f'日 K 仓位把平均收盘持仓从 {held(base):.2f} 压到 {held(b):.2f} 只、平均毛敞口从 '
                     f'{pct(gross(base))} 降到 {pct(gross(b))}，段内资金占比从 {pct(money(base))} 升至 {pct(money(b))}，'
                     f'吃到半段从 {avg(base, lambda r: r["capture_count"]):.2f} 降至 '
                     f'{avg(b, lambda r: r["capture_count"]):.2f}，行为方向未达标。')
    lines = ['# DK1 日 K 全链路适配', '', '\n\n'.join((lead, score_line, behavior_line)), '', '## 行为与本人对照', '']
    body = [('公开资料', 'Martin', '28 个目标段', '未公开', '未公开', '见上游窗口', '7（7 笔）', '未公开',
             '24.6% / 22.2%', '423 / 940', '3–4 / 11', '未公开')]
    for (mode, arm), rows in groups.items():
        years = [tuple(avg(rows, lambda r: r['daily_behavior']['all']['years'][y][k]) for y in ('2024', '2025'))
                 for k in ('entries', 'win')]
        funnel = u['choices']['000'] if arm == 'DK0' else chosen
        body.append(('原版' if mode == 'original' else '去票', arm, f'{avg(rows, lambda r: r["capture_count"]):.2f} / 28',
                     pct(money(rows)), f'{funnel["top"]}/28', top_share(funnel), f'{avg(rows, lambda r: r["daily_behavior"]["long"]["holding"][2]):.2f}',
                     pct(avg(rows, lambda r: r['daily_behavior']['long']['stop_rates'][3])), ' / '.join(map(pct, years[1])),
                     ' / '.join(f'{v:.1f}' for v in years[0]),
                     f'{held(rows):.2f} / {max(r["max_holdings"] for r in rows)}', pct(gross(rows))))
    table(lines, ('处理', '方案', '吃到半段', '资金在他段上', '前四覆盖', '可达本人股日进前四',
                  '多头持有中位日', '三日内止损', '胜率 24/25', '开仓 24/25', '收盘持仓均值 / 峰值', '平均毛敞口'), body)
    lines.extend(['', '种子内先算指标，再对种子等权。段内资金为段内的多头收盘权重日／全体多头收盘权重日。吃到半段沿用 DN1 的 10% 权重门槛及冻结覆盖算法。'
                  '前四两列是上游共同 K=4 的多头可达性，原版和去票行都列相同事前供单对照。三日内止损按成交日、真实闭合多头。胜率及笔数含多空，笔数按新开仓，公开年度统计的分批计数未知。',
                  '', '### Setup 占比', ''])
    setups = audit['real_setups']
    real_total = sum(setups.values())
    labels = ('breakout', 'pullback', 'ep', 'short')
    observed = [setups.get(label, 0) for label in labels[:-1]]
    observed.append(sum(v for k, v in setups.items() if 'short' in k))
    behavior_rows = [('公开台账', f'{real_total} 条', *(pct(v/real_total) for v in observed),
                     pct((real_total-sum(observed))/real_total))]
    for (mode, arm), rows in groups.items():
        def setup_share(row, kind):
            setup = row['setups']
            choices = dict(breakout=setup.get('pending_breakout', 0)+setup.get('breakout', 0),
                           pullback=setup.get('pullback', 0), ep=setup.get('EP', 0),
                           short=row['short_count'], other=setup.get('V', 0)+setup.get('H/retry', 0))
            return choices[kind] / row['daily_behavior']['all']['n']
        behavior_rows.append(('原版' if mode == 'original' else '去票', arm,
                              *(pct(avg(rows, lambda r: setup_share(r, k))) for k in (*labels, 'other'))))
    table(lines, ('处理', '方案', '突破', '回调', 'EP', '空头', '其他'), behavior_rows)
    lines.extend(['', '本人是公开精选标签，模拟以实际供单渠道及当日形态归类。挂单后转收盘并入突破，同时满足多类时先 EP、内包突破、回调、其他突破，最后 V/H/重试。',
                  '', '### 方向判定', ''])
    weights = lambda rows, k: avg(rows, lambda r: r['capital'][k])
    lines.extend([f'DK-a 和 DK0 行为一致。DK-b 的峰值持仓回到本人公开的上限 11，只数均值仍远高于典型的 3–4。'
                  '胜率和 2024 笔数更接近本人，2025 笔数差距扩大，三日内止损略升。',
                  '',
                  f'段内资金比例升高，但段内权益权重日由 {weights(base, "segment_weight_days"):.2f} 降至 '
                  f'{weights(b, "segment_weight_days"):.2f}，全体多头权重日由 {weights(base, "weight_days"):.2f} 降至 '
                  f'{weights(b, "weight_days"):.2f}。吃到半段由 {avg(base, lambda r: r["capture_count"]):.2f} 降至 '
                  f'{avg(b, lambda r: r["capture_count"]):.2f}。固定 10% 权重门槛使小首仓必须加够才能计入。'
                  '行为证据分化，段内实际投入和半段覆盖退后，未判方向通过。',
                  '', '## 冻结 v4 与账户收益', ''])
    performance = []
    for (mode, arm), rows in groups.items():
        diff = result['comparisons'][mode].get(arm)
        gap = f'{diff["mean"]:+.2f} ± {diff["se"]:.2f}' if diff and diff['mean'] is not None else '—'
        worst = min((r['periods']['returns']['month'][m], m, r['seed'])
                    for r in rows for m in r['periods']['returns']['month'])
        performance.append(['原版' if mode == 'original' else '去票', arm, num(avg(rows, lambda r: r['score']['score'])), gap,
                            '通过' if diff and diff['passes'] else '未过' if diff and gap != '—' else '—',
                            *(pct(avg(rows, lambda r: r['periods']['returns']['year'][y])) for y in ('2024', '2025')),
                            pct(avg(rows, lambda r: r['periods']['drawdown'])),
                            pct(avg(rows, lambda r: ratio(sum(v > 0 for v in r['periods']['returns']['month'].values()),
                                                         len(r['periods']['returns']['month'])))),
                            f'{pct(worst[0])}（{worst[1]}，种子 {worst[2]}）'])
    table(lines, ('处理', '方案', 'v4', '配对 Δ ± SE', '分数门槛', '2024', '2025', '最大回撤均值',
                  '正收益月', '全种子最差月'), performance)
    lines.extend(['', '去票按每个种子的 DK0 各入场年最高盈利非台账代码屏蔽，三组共用同一名单。事后名单使比较契约返回诊断，配对 Δ 留空。'
                  '原版的 SE 是 11 个配对差的样本标准差除以 √11，反映扰动路径敏感性。2024–25 是既有拟合期。',
                  '', '### 原版分项与收益来源', ''])
    def contribution(row, name):
        annual = row['score']['annual'].values()
        return statistics.fmean((y['parts'][name]['score'] or 0.) * y['parts'][name]['weight'] / y['included_weight']
                                for y in annual)
    parts = ('return', 'coverage', 'payoff', 'win', 'short')
    table(lines, ('方案', '收益', '覆盖', '盈亏比', '胜率', '空头'), [
        (arm, *(num(avg(groups['original', arm], lambda r: contribution(r, part))) for part in parts))
        for arm in ARMS])
    details = {(k[0], k[1]): v['pnl'] for v in audit['attribution']
               if (k := v['key'])[2] == 'original' and k[3] != 'L1'}
    capital_rows = []
    for arm, cash in zip(ARMS, result['L1'], strict=True):
        runs = groups['original', arm]
        capital_rows.append([arm, *(pct(cash['periods']['returns']['year'][y]) for y in ('2024', '2025')),
                             pct(avg(runs, lambda r: r['concentration']['trade_profit']['top_share']['3'])),
                             *(pct(avg(runs, lambda r: details[arm, r['seed']].get(k, 0.)))
                               for k in ('long_in_segment', 'long_outside', 'short', 'unassigned_margin'))])
    table(lines, ('方案', 'L1 2024', 'L1 2025', '前三笔占盈利', '段内多头损益', '段外多头损益',
                  '空头损益', '融资成本'), capital_rows)
    lines.extend(['', 'L1 均为相同种子 0。损益拆分以起始权益为分母，按每日持仓估值、实际资金流和已知段窗归属。'
                  '胜率 v4 分项存在封顶，行为表用实际闭合胜率。', '',
                  '## 上游可达性拆解', ''])
    upstream_table(lines, u)
    lines.extend(['## 日 K 固有代价', ''])
    table(lines, ('种子 0 原版', '盘中成交且同根路径未知', 'preclose 决策', '收盘破线止损净亏 >2R',
                  '结构过宽等拒单', '证实后实际加仓笔数'), [
              (arm, r['execution']['paths_unknown'], r['execution']['preclose'], r['stop_over_2r'],
               r['rejected'].get('stop_rejected', 0), r['adds']['positions']) for arm in ARMS
              for r in groups['original', arm] if r['seed'] == 0])
    lines.extend(['', '同根歧义采用保守路径。完成收盘用于多头形态，以该收盘价近似可提交价。初始保护次日起，收盘破线后按下一可成交开盘价退出。'
                  '次开落价按实际模拟成交记账。加仓后净损益仍按首仓 R 归一，>2R 笔数也受首仓和后续加仓幅度影响。'
                  '1.5% 是首仓目标上限，试仓池和有效保护可将实际开仓额压得更低。'
                  '适配信号的强收盘位置至少为日振幅的 2/3，落在上三分之一。适配信号同时检查 1 ATR 和 DN-b 的 1 ADR，账户实际沿用 1 ADR。',
                  '', '## 比较口径与复核', '',
                  f'现有冻结全池 {result["panel_codes"]:,} 只，标的名册来自 2026-10 快照，缺期间退市股。'
                  f'输入行情截至 2025-12-31，{result["ledger_codes_mapped"]}/{result["ledger_codes"]} 个公开代码可匹配，'
                  f'{result["reachable_segments"]}/28 段有行情，分属 26 个代码。上游预登记把代码数和段数的差误写成两段不可达，'
                  '实际从始至终用同一批 28 段。未读取 2026 成交、行情或留出账户。',
                  '',
                  f'DK0 与 DN-b 核验 {result["DK0_DNb_parity"]} 个成交及权益摘要（11 个原版和 1 个 L1），'
                  f'独立进程复算 {audit["checks"]["accounts"]} 套账，逐日权益最大绝对误差 {audit["max_cash_error"]:.2e}。'
                  f'账户运行单进程、CPU 配额 80%，实测最大 RSS {max(r["rss_mib"] for rows in groups.values() for r in rows):.0f} MiB。',
                  '', '[适配表](ADAPTATION_CN.md) · [上游预登记](UPSTREAM_CN.md) · [账户预登记](PREREG_CN.md) · '
                  '[十笔自审](SELF_REVIEW_CN.md)',
                  '',
                  '供单逐段、账户及复核数据。'
                  '[上游原始表](/root/replication-jobs/dk1/upstream.json) · '
                  '[逐账户指标](/root/replication-jobs/dk1/runs.jsonl) · '
                  '[配对和输入摘要](/root/replication-jobs/dk1/results.json) · '
                  '[独立复核](/root/replication-jobs/dk1/review.json)'])
    return '\n'.join(lines) + '\n'


def self_review(audit):
    checks = audit['checks']
    tests = []
    for name in ('timing', 'watch', 'martin', 'replication', 'custody'):
        text = (OUT/f'test-{name}.log').read_text()
        summary = [line for line in text.splitlines() if line.startswith(('Ran ', 'OK'))]
        assert len(summary) == 2, (name, summary)
        if name == 'watch':
            summary.extend(line for line in text.splitlines() if line.endswith(' passed'))
        tests.append((name, '。'.join(summary)))
    lines = ['# DK1 自审与十笔日 K', '',
             f'独立复核共 {checks["accounts"]} 套账户、{checks["pairs"]} 个比较契约、'
             f'{checks["completed_close_decisions"]} 条种子 0 多头收盘保护判断。逐日净值重算最大差 '
             f'{audit["max_cash_error"]:.2e}。DK-b 逐笔核验 {checks["dkb_long_probes"]} 个多头试仓及 '
             f'{checks["dkb_adds"]} 次加仓，核对 1.5% 首仓、建仓后至少两日、首仓 1R/2R 与费用后风险约束。',
             '',
             '### 适配值的出处与时点', '',
             '每个旋钮的出处、单位、有效及删除状态见 [适配表](ADAPTATION_CN.md)。三层适配的测量与回退规则在'
             ' [上游预登记](UPSTREAM_CN.md)，实际账户选项和上游完整文件校验在 [账户预登记](PREREG_CN.md)。',
             '',
             f'回放冻结行情输入范围 {audit["earliest"]} 至 {audit["latest"]}（含预热），决策区间自 2024-01-02 起。'
             '全部用 RFLOW_SELECTION_ONLY=1，R036 行界读取器只返回选择期台账。2026-10 是名册快照日期。'
             '行情、报告、台账行和账户检查均未打开 2026 留出。',
             '',
             '新增时点测试对筛选、ATR、形态和四项结构特征做全前缀截断比较。'
             '对同日 OHLCV 和指数冲击验证前夜筛选和排序不变。未结束周包括周五当天的周特征，统一到下一周可用。'
             'DN1 原有四项时点检查同时运行。',
             '']
    table(lines, ('测试', '结果'), tests)
    lines.extend(['', '### 原版种子 0 的十笔', '',
                  '多头排名是实际来源批次内的名次。空头排名是 JS1 前夜成交额队列在当日触发集中的名次，分数为 20 日均额（美元）。'
                  '原始开仓日和成交/减仓/离场都来自账本。保护判定以当时锁定的线为准。',
                  ''])
    for i, sample in enumerate(audit['audit_samples'], 1):
        t, note = sample['trade'], sample['note']
        lines.extend([f'#### {i}. {sample["arm"]} {t["code"]} · {sample["label"]}', '',
                      f'{note["reason"]}。形态 {note["setup"]}，排名日 {sample["rank_at"]}，'
                      f'分数 {num(note["score"], 6)}，组内第 {note["rank"]}。信号日 {sample["signal_at"]}。',
                      f'入场 {t["entry"]} @ {t["fill"]:.5f}，初始止损 {t["stop"]:.5f}，'
                      f'初始仓位 {pct(sample["weight"], 3)}（有可复建入场权益时），最终 {t["exit"]} / {t["why"]} / {t["r"]:+.2f}R。', ''])
        if sample['stop_check']:
            check = sample['stop_check']
            lines.extend([f'{check["day"]} 收盘跌破前夜锁定保护 {check["active"]:.5f}，移交下一可成交开盘退出。', ''])
        action_rows = []
        for e in t['executions']:
            action_rows.append((e['time'], e['action'], num(e['price'], 5), num(e['shares'], 7), num(e.get('stop'), 5)))
        table(lines, ('日期', '动作', '成交价', '股数（始末权益归一）', '加仓保护'), action_rows)
        table(lines, ('日期', '开', '高', '低', '收', 'EMA9'),
              [[day, *(num(v, 5) for v in values)] for day, *values in sample['bars']])
    return '\n'.join(lines)+'\n'


def main():
    u, result, audit = [json.loads((OUT/name).read_text()) for name in ('upstream.json', 'results.json', 'review.json')]
    groups = defaultdict(list)
    with (OUT/'runs.jsonl').open() as stream:
        for line in stream:
            row = json.loads(line)
            if row['leverage'] != 'L1':
                groups[row['mode'], row['arm']].append(row)
    assert len(groups) == 6 and all(len(rows) == 11 for rows in groups.values())
    for name, rendered in (('REPORT_CN.md', render(u, result, groups, audit)),
                           ('SELF_REVIEW_CN.md', self_review(audit))):
        for folder in (CONTEXT, OUT):
            (folder/name).write_text(rendered)


if __name__ == '__main__':
    main()
