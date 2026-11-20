"""Summarize CP1's verified per-trade and per-account measurements."""

from collections import Counter
import csv
import gzip
from itertools import product
import json
from math import fsum, isclose
from statistics import fmean, median, quantiles

from studies.martin_luk.flow.rounds.E2E1.report import show, table
from .run import BUCKETS, GROUPS, LEVELS, OUT, ea

SEEDS = 11
CASH = ('close_pnl', 'next_pnl', 'gap_pnl')
FIELDS = {
    'high_break': ('A 当日 High 超前高', 'ADR'),
    'close_above_pdh': ('A 当日 Close 相对前高', 'ADR'),
    'cloc_room': ('CLoc 超最低收盘价', 'ADR'),
    'near_ema9': ('A 前夜贴 EMA9 距最近边界', 'ADR'),
    'shape_room': ('A 五日形态的最大合格价距', '各日前夜 ADR'),
    'quiet_volume': ('A 五日缩量条件最大余量', '量比'),
    'ep_open': ('B 开盘超 1.5 ATR 跳空线', 'ADR'),
    'ep_volume': ('B 当日量超 1.5 倍均量线', '量比'),
    'pool_adr': ('前夜 ADR 区间最近边界', 'ADR'),
    'pool_turnover': ('前夜均额相对 3,000 万下限', '比例'),
    'pool_strength': ('前夜 60／126 日最强路径超分位切点', 'ADR'),
    'pool_active_volume': ('前夜活跃路径超 1.2 倍量比', '量比'),
    'pool_active_stage': ('前夜活跃路径较强个股／同伴超 −0.5', '阶段分'),
    'bear_stage_room': ('前夜 QQQ／SPY 阶段距 −0.5', '阶段分'),
    'qqq_room': ('前夜 QQQ 对 EMA50', 'QQQ ADR'),
    'iwm_room': ('前夜 IWM 对 EMA50', 'IWM ADR'),
    'stop_width': ('收盘至该笔保护价', 'ADR'),
    'slots': ('指数闸门下当日剩余首开名额', '笔'),
}


def read():
    data = ea.reading(OUT/'measurement.json')
    path = OUT/'trades.csv.gz'
    assert ea.Q.sha(path) == data['trades_sha256']
    numeric = {*CASH, *FIELDS, 'gap', 'close_return', 'close_weight', 'next_weight', 'margin'}
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        trades = [{k: (float(v) if v else None) if k in numeric else v for k, v in row.items()}
                  for row in csv.DictReader(stream)]
    return data, trades


def values(rows, key):
    return [r[key] for r in rows if r[key] is not None]


def total(rows, key):
    return fsum(values(rows, key))/SEEDS


def average(rows, key):
    nums = values(rows, key)
    return fmean(nums) if nums else None


def pct(value):
    return show(value, '+.2%')


def pp(value):
    if value is not None and abs(value) < .00005:
        return '0.00'
    return show(None if value is None else value*100, '+.2f')


def div(num, den):
    return num/den if den else None


def percentile(values, n):
    if len(values) > 1:
        return quantiles(values, n=100, method='inclusive')[n-1]
    return values[0] if values else None


def half(accounts, group):
    return fmean(len(a['halves'][group]) for a in accounts)


def baseline(accounts, timing, field):
    return fmean(a[timing][field] for a in accounts)


def gap_delta(rows):
    return total(rows, 'close_pnl')-total(rows, 'next_pnl')


def sums_by_level(accounts, union):
    close_rows = [r for r in union if r['match'] != 'next_only']
    next_rows = [r for r in union if r['match'] != 'close_only']
    close, nxt = (baseline(accounts, key, 'compound') for key in ('close', 'next'))
    financing = fmean(a['next_margin']-a['close_margin'] for a in accounts)
    assert isclose(gap_delta(union)+financing, close-nxt, abs_tol=1e-10)
    assert isclose(total(close_rows, 'close_pnl')-fmean(a['close_margin'] for a in accounts), close, abs_tol=1e-10)
    assert len(close_rows) == sum(sum(y['entries'] for y in a['close']['annual'].values()) for a in accounts)
    assert len(next_rows) == sum(sum(y['entries'] for y in a['next']['annual'].values()) for a in accounts)
    return close_rows, close, nxt, financing


def cohorts(accounts, rows, close):
    result = []
    for group, buckets in GROUPS.items():
        own = [r for r in rows if r['bucket'] in buckets]
        mean_half = half(accounts, group)
        pnl = total(own, 'close_pnl')
        result.append((group, len(own), f'{len(own)/SEEDS:.2f}', show(div(len(own), len(rows)), '.1%'),
                       pct(average(own, 'close_return')), pp(pnl), show(div(pnl, close), '.1%'),
                       f'{mean_half:.2f}', show(mean_half/28, '.1%'), show(div(mean_half, half(accounts, 'all')), '.1%')))
    return table(('余量 ADR', '合计笔数', '平均笔数', '保留笔数', '已平平均盈亏', '交易贡献百分点',
                  '占原两年净收益', '平均半段', '占公开 28 段', '相对原半段'), result)


def margin_table(rows):
    for field, (label, unit) in FIELDS.items():
        own = [r for r in rows if field != 'close_above_pdh' or r['channel'] == 'A']
        samples = values(own, field)
        per_bucket = [values([r for r in own if r['bucket'] == k], field) for k in BUCKETS]
        yield [label, unit, len(samples), show(percentile(samples, 10), '+.3f'),
               show(percentile(samples, 50), '+.3f'), show(percentile(samples, 90), '+.3f'),
               *(show(median(s), '+.3f') if s else '—' for s in per_bucket)]


def gap_table(rows):
    result = []
    for group, inside, outcome in product(BUCKETS, ('True', 'False'), ('win', 'loss', 'flat', 'mark')):
        subset = [r for r in rows if (r['bucket'], r['signal_inside'], r['outcome']) == (group, inside, outcome)]
        if not subset:
            continue
        gaps = values(subset, 'gap')
        label = {'win': '赢', 'loss': '亏', 'flat': '持平', 'mark': '期末盯市'}[outcome]
        result.append((group, '段内' if inside == 'True' else '段外', label, len(subset), len(gaps),
                       pct(fmean(gaps) if gaps else None), pct(percentile(gaps, 10)),
                       pct(percentile(gaps, 50)), pct(percentile(gaps, 90)),
                       show(div(sum(v > 0 for v in gaps), len(gaps)), '.1%'), pp(total(subset, 'gap_pnl'))))
    return table(('余量 ADR', '入场位置', '结局', '笔数', '有次开', '均值', 'P10', '中位', 'P90', '高开率', '首仓跳空百分点'), result)


def pnl_bridge(rows, financing):
    result = []
    for group in (*BUCKETS, 'all'):
        own = [r for r in rows if group == 'all' or group == r['bucket']]
        shared = [r for r in own if r['match'] == 'both']
        only_close = [r for r in own if r['match'] == 'close_only']
        only_next = [r for r in own if r['match'] == 'next_only']
        reject = sum(r['availability'] == 'at_or_below_stop' for r in only_close)
        missing = sum(r['availability'] == 'missing' for r in only_close)
        result.append((group, len(shared), len(only_close), len(only_next), reject, missing,
                       pp(gap_delta(shared)), pp(gap_delta(only_close)), pp(gap_delta(only_next)),
                       pp(gap_delta(own))))
    result.append(('融资差', '—', '—', '—', '—', '—', '—', '—', '—', pp(financing)))
    return table(('余量 ADR', '共同', '仅收盘', '仅次开', '仅收盘且次开≤保护', '仅收盘缺次开',
                  '共同净差百分点', '仅收盘贡献百分点', '仅次开反向贡献百分点', '合计差百分点'), result)


def exclusive_table(rows):
    groups = []
    for match, inside in product(('close_only', 'next_only'), ('True', 'False')):
        own = [r for r in rows if (r['match'], r['signal_inside']) == (match, inside)]
        parts = [gap_delta([r for r in own if r['outcome'] == k]) for k in ('win', 'loss', 'mark')]
        assert isclose(fsum(parts), gap_delta(own), abs_tol=1e-10)
        groups.append(('仅收盘' if match == 'close_only' else '仅次开',
                       '段内' if inside == 'True' else '段外', len(own),
                       *(pp(p) for p in parts), pp(gap_delta(own))))
    return table(('单边成交信号', '首开位置', '笔数', '已平赢家', '已平亏家', '期末盯市', '净差百分点'), groups)


def score_table(accounts):
    rows = []
    for level, timing, year in product(LEVELS, ('close', 'next'), ('2024', '2025')):
        annual = [a[timing]['annual'][year] for a in accounts if a['level'] == level]
        parts = ([a['parts'][k] for a in annual if a['parts'][k] is not None]
                 for k in ('return', 'coverage', 'payoff', 'win', 'short'))
        rows.append((level, '收盘' if timing == 'close' else '次开', year,
                     pct(fmean(a['return_'] for a in annual)), f'{fmean(a["v4"] for a in annual):.2f}',
                     *(f'{fmean(p):.2f}' if p else '—' for p in parts)))
    return table(('档位', '时点', '年度', '收益', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'), rows)


def introduction(high, cash):
    return f"""# CP1 · 收盘代理能否执行

L2.8 收盘 v4 **{high['v4_close']:.2f}**、两年 **{pct(high['close'])}**，次开 **{high['v4_next']:.2f}**、**{pct(high['next'])}**，两年收益差中 **{(high['gap_delta']-high['paired_delta']-high['financing'])/high['gap_delta']:.1%}** 落在只在一边成交的信号上，原股数能直接吃到的净跳空占 **{high['net_gap']/high['gap_delta']:.1%}**。
只保留余量 **≥0.1 ADR**，L2.8 平均剩 **{(high['rows']-high['near_rows'])/SEEDS:.2f} 笔、{pp(high['pnl_point1'])} 个百分点的原账交易贡献、{high['half_point1']:.2f} 个半段**，半段剩 **{high['half_point1']/high['half_all']:.1%}**，L1 对应 **{(cash['rows']-cash['near_rows'])/SEEDS:.2f} 笔、{pp(cash['pnl_point1'])} 个百分点、{cash['half_point1']:.2f} 个半段**。
收盘代理只保留为研究对照，执行底座沿 VR1 的前夜挂单口径，若要验证尾盘版本，就在固定截点用当时已知的行情出单并记录真实成交、漏单和假单。

## 已有证据

- X1 只改多头入场时点，美股较长窗口 Martin 的账户从 +2838% 到 +90%，选择期旧登记版 +1187%，T+1 候选里最好的 X1F 为 +126%。报告把头部赢家高开后保护距离放大、按风险缩仓和入场日止损列为原因。X1 的策略版本和窗口与 CP1 不同。[X1 原报告](/opt/opend-us-options/.claude/worktrees/gap-review/studies/trader_replication/reports/EXEC_RESULTS_CN.md)
- 看板 `scan run --provisional` 在收盘前取一次快照运行七个系统。修复后 V0 小样本美股 6 日，15:45 买入 43/52（83%，假 5、漏 4），15:50 买入 44/50（88%，假 3、漏 3），卖出 60/65（92%）。Martin 15:50 的买入是 6/6。这些数字量的是订单一致率，样本覆盖七套登记系统，E8-c、阈值桶和可成交价格仍待直接测量。[盘中报告第 5 节](/opt/opend-us-options/.claude/worktrees/gap-review/studies/trader_screens/reports/INTRADAY_CN.md#5-本轮收尾代码完成广泛复测已停止) · [尾盘发布说明](/opt/opend-us-options/.claude/worktrees/gap-review/skills/trader-screens/references/PRECLOSE_CN.md)

## 样本与量法

- 2024–25 全池 PF1，L2.8、L1 各 11 种子，收盘账本和次开参考按同档、同种子、同代码、同信号日配对。段内指该信号日在同代码公开锚定日至峰日内。种子共享行情，同一信号可跨种子重复。样本和盈亏为选择期历史诊断。[E2E8](/root/replication-jobs/e2e8/REPORT_CN.md) · [E2E19](/root/replication-jobs/e2e19/REPORT_CN.md) · [预登记](PREREG_CN.md)
- 一单位 ADR 为前收乘前夜 20 日 ADR。A 取当日最高价越过前高与 CLoc 越过最低合格收盘价两者的较小价距，B 取 CLoc 价距。前夜空头时 CLoc 门槛均为 0.75，其余 A 为 0.60、B 为 0.70。最高价一旦突破，当天不会撤销该次触价，但日线无法定位它是否早于尾盘截点。CLoc 会随最新价格、新高或新低变化。0.1 和 0.3 ADR 衡量的是已成交样本的价格余量，尾盘翻转率需要真实截点数据。
- 贴线、形态和名单用前夜已知值。观察池要求 20 日均额至少 3,000 万美元、ADR 4%–12%，另需通过强度或活跃路径。活跃路径同时要求 5/20 日量比至少 1.2、个股或同伴阶段分至少 −0.5。边界表按价差或原生单位计，OR 条件可以经另一条路径通过。QQQ 和 IWM 的前夜收盘低于各自 EMA50 的数量改变敞口上限，两只都低于时首开上限从 5 降到 2。剩余笔数取原账本当日最终用量。仓位、持仓、掩码和 PF1 队列沿用账本。
- 收益切分保留原股数、加仓、退出和其他交易时点，已平平均盈亏按投入成本计算，账户贡献按初始净值计，期末持仓按收盘估值，融资单列。半段用原净值下冻结 v4 的实际捕获规则重算，选择性保留改变了可参与捕获的成交，分桶半段数不可相加。表中的保留额是固定账本近似，无法保证新账户或真实尾盘成交能保住同样收益。次开跳空用实盘日 K 的下一交易日开盘，缺价及期末之后留空。
"""


def conclusion(high, cash):
    return f"""## 判读

- L2.8 与 L1 中，<0.1 ADR 分别占 **{high['near_rows']/high['rows']:.1%}／{cash['near_rows']/cash['rows']:.1%}** 的首开笔数，贡献原两年净收益的 **{high['near_pnl']/high['close']:.1%}／{cash['near_pnl']/cash['close']:.1%}**。小余量组本身单独保留即吃到 {high['half_near']:.2f}／{cash['half_near']:.2f} 个半段。提高到 ≥0.3 ADR 时余下 {pp(high['pnl_point3'])}／{pp(cash['pnl_point3'])} 个百分点，半段降至 {high['half_point3']:.2f}／{cash['half_point3']:.2f}。单用余量硬切会损失主升段覆盖。
- 首仓按原股数取得的净跳空占两档收盘利润 **{high['net_gap']/high['close']:.1%}／{cash['net_gap']/cash['close']:.1%}**。它已经体现在交易盈亏里，单边账本净差与跳空占比不能相加。小余量组的整笔贡献加上其余交易的首仓净跳空，相当于原两年净收益的 **{(high['near_pnl']+high['net_gap']-high['near_gap'])/high['close']:.1%}／{(cash['near_pnl']+cash['net_gap']-cash['near_gap'])/cash['close']:.1%}**。其中有之后才兑现的盈亏，无法据此判断这些信号在 15:45 是否已成立。
- L2.8 仅收盘信号里，首开在公开段内的 {high['only_close_inside']:,} 笔贡献 {pp(high['only_close_inside_pnl'])} 个百分点。{high['only_close']:,} 笔仅收盘信号中，{high['blocked_next']:,} 笔次开不高于保护价，{high['missing_next']:,} 笔缺次开。剩余单边成交涉及可用名额、既有持仓和资金路径，成交仓位与后续退出也可能变化。现有账本只支持净差归因。
- 账户时点和事后冻结名单在合同中均属历史诊断，冻结 v4 保留原值。可执行路径依现有 VR1 决定，L2.8 为 K-pre + C-50，L1 为 K-pre，按原文于成交日收盘后启用保护。AUD7 和 VR1 的成交日保护参考反映另一套订单时序，不能用作收盘代理的执行凭据。尾盘路径若单独验证，先固定快照截点、订单截点、定仓与保护规则，再在前向记录对照正式收盘信号及成交，保留假单、漏单和未成交。[本地轮次记录](/root/replication-jobs/OVERNIGHT_CN.md) · [VR1](/root/replication-jobs/vr1/REPORT_CN.md)
"""


def check_cash_by_case(accounts, trades):
    for account in accounts:
        rows = [r for r in trades if (r['level'], int(r['seed'])) == (account['level'], account['seed'])]
        assert len({(r['day'], r['code']) for r in rows}) == len(rows)
        for label in ('close', 'next'):
            assert isclose(fsum(values(rows, f'{label}_pnl'))-account[f'{label}_margin'],
                           account[label]['compound'], abs_tol=1e-9)
        assert all((r['close_pnl'] is None) == (r['match'] == 'next_only') and
                   (r['next_pnl'] is None) == (r['match'] == 'close_only') for r in rows)


def main():
    data, trades = read()
    check_cash_by_case(data['accounts'], trades)
    blocks, headlines = [], {}
    for level in LEVELS:
        accounts = [a for a in data['accounts'] if a['level'] == level]
        union = [r for r in trades if r['level'] == level]
        rows, close, nxt, financing = sums_by_level(accounts, union)
        bins = {g: [r for r in rows if r['bucket'] == g] for g in BUCKETS}
        gap = total(rows, 'gap_pnl')
        pos_gap = fsum(x for x in values(rows, 'gap_pnl') if x > 0)/SEEDS
        near = bins[BUCKETS[0]]
        paired = [r for r in rows if r['match'] == 'both']
        only_close = [r for r in rows if r['match'] == 'close_only']
        only_close_inside = [r for r in only_close if r['signal_inside'] == 'True']
        outside = [r for r in union if r['signal_inside'] == 'False']
        final_wins = [r for r in rows if r['outcome'] == 'win']
        big_win_share = fmean(
            div(fsum(sorted(values([r for r in final_wins if int(r['seed']) == seed], 'close_pnl'), reverse=True)[:3]),
                fsum(values([r for r in final_wins if int(r['seed']) == seed], 'close_pnl')))
            for seed in range(SEEDS))
        wins_gap = total(final_wins, 'gap_pnl')
        near_gap = total(near, 'gap_pnl')
        totals = Counter(r['binding'] for r in rows)
        day_rows = {r['day'] for r in rows}
        below = Counter(r['gate'] for r in rows)
        stages = Counter(r['phase'] for r in rows)
        a_rows = [r for r in rows if r['channel'] == 'A']
        b_rows = [r for r in rows if r['channel'] == 'B']
        closed_below = sum(r['close_above_pdh'] <= 0 for r in a_rows)
        headline_data = dict(close=close, next=nxt, near_pnl=total(near, 'close_pnl'),
                             rows=len(rows), near_rows=len(near), near_gap=near_gap, net_gap=gap,
                             v4_close=baseline(accounts, 'close', 'v4'), v4_next=baseline(accounts, 'next', 'v4'),
                             gap_delta=close-nxt, paired_delta=gap_delta(paired), financing=financing,
                             half_all=half(accounts, 'all'), half_near=half(accounts, '<0.1'),
                             half_point1=half(accounts, '≥0.1'),
                             half_point3=half(accounts, '≥0.3'),
                             only_close=len(only_close),
                             only_close_inside=len(only_close_inside),
                             only_close_inside_pnl=total(only_close_inside, 'close_pnl'),
                             blocked_next=sum(r['availability'] == 'at_or_below_stop' for r in only_close),
                             missing_next=sum(r['availability'] == 'missing' for r in only_close),
                             pnl_point1=total(rows, 'close_pnl')-total(near, 'close_pnl'),
                             pnl_point3=total(bins[BUCKETS[-1]], 'close_pnl'))
        headlines[level] = headline_data
        block = [f'## {level}',
                 f'收盘 v4 {baseline(accounts, "close", "v4"):.2f}、两年 {pct(close)}、半段 {half(accounts, "all"):.2f}，'
                 f'次开 v4 {baseline(accounts, "next", "v4"):.2f}、两年 {pct(nxt)}、'
                 f'半段 {baseline(accounts, "next", "half"):.2f}。原账户平均回撤为 '
                 f'{pct(baseline(accounts, "close", "drawdown"))}／{pct(baseline(accounts, "next", "drawdown"))}。',
                 '### 余量切分', cohorts(accounts, rows, close),
                 f'首次入场在公开段内／段外的交易分别贡献 {pp(total(rows, "close_pnl")-total(outside, "close_pnl"))}'
                 f'／{pp(total(outside, "close_pnl"))} 个百分点。各账户最大三笔已平赢家占已平总盈利均值 '
                 f'{big_win_share:.1%}。收盘账本融资扣减 {pp(fmean(a["close_margin"] for a in accounts))} 个百分点。',
                 f'A／B 类合计 {len(a_rows):,}／{len(b_rows):,} 笔，最窄的当日条件是 CLoc／High 破前高的各 '
                 f'{totals["cloc"]:,}／{totals["high_break"]:,} 笔。A 中有 {closed_below:,} 笔'
                 f'（{closed_below/len(a_rows):.1%}）收盘没有站到前高之上。'
                 f'这批交易的实际入场日覆盖 {len(day_rows)} 个交易日。'
                 f'前夜市场空头／震荡／多头对应 {stages["0"]:,}／{stages["1"]:,}／{stages["2"]:,} 笔，'
                 f'QQQ、IWM 中 0／1／2 只落在 50EMA 下对应 {below["0"]:,}／{below["1"]:,}／{below["2"]:,} 笔。',
                 table(('条件与阈值', '单位', '笔数', 'P10', '中位', 'P90',
                        '<0.1 桶中位', '[0.1,0.3) 桶中位', '≥0.3 桶中位'), margin_table(rows)),
                 '### 次开跳空', gap_table(rows),
                 f'所有首仓按原股数计算的净跳空为 {pp(gap)} 个百分点，'
                 f'正跳空 {pp(pos_gap)}，负跳空 {pp(gap-pos_gap)}。'
                 f'已平赢家贡献净跳空 {pp(wins_gap)} 个百分点，小余量桶净跳空 {pp(near_gap)} 个百分点，'
                 f'两组有交叠。净跳空相当于收盘净收益的 {show(div(gap, close), ".1%")}、'
                 f'两账本收益差的 {show(div(gap, close-nxt), ".1%")}。',
                 '### 收盘与次开账本对账', pnl_bridge(union, financing),
                 exclusive_table(union),
                 f'按首开信号在段内／段外，交易净损益差贡献 '
                 f'{pp(gap_delta(union)-gap_delta(outside))}／{pp(gap_delta(outside))} 个百分点。'
                 f'共同信号 {len(paired):,} 笔，首仓仓位的收盘／次开中位数为 '
                 f'{show(median(values(paired, "close_weight")), ".2%")}／{show(median(values(paired, "next_weight")), ".2%")}。'
                 f'共同信号首仓本身的净跳空为 {pp(total(paired, "gap_pnl"))} 个百分点。']
        blocks.append('\n\n'.join(block))
        print(level, json.dumps(headline_data, ensure_ascii=False), flush=True)
    head = (headlines['L2.8'], headlines['L1'])
    scores = '\n\n'.join(('## 冻结 v4 分项原值', score_table(data['accounts']),
                            '胜率 ≤30% 的种子该项计满分。2024 缺公开多空基准，2025 的纯多版本该项得零。'))
    link = '[逐笔对账](trades.csv.gz) · [种子、半段与合同](measurement.json) · [自审](SELF_REVIEW_CN.md)'
    sections = (introduction(*head).rstrip(), *blocks, scores, conclusion(*head).rstrip(), link)
    (OUT/'REPORT_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
