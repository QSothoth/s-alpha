"""Append R14 selection-only exposure and causal-stage diagnostics to the generated report."""
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from studies.martin_luk import rflow_evaluator as E, stage_profile
from studies.trader_replication import stage, standard_indicators as SI
from studies.trader_screens import screens

HERE = Path('studies/martin_luk/flow/rounds/R014')


def label(c, e21, e50, adr):
    if not np.isfinite((c, e21, e50, adr)).all() or adr <= 0:
        return '缺失'
    return ('上升' if c >= e21 else '松动') if e21 >= e50 else ('修复' if c >= e21 else '下跌')


def adr20(high, low):
    with np.errstate(all='ignore'):
        spread = high/low-1
    out = np.full(len(spread), np.nan)
    for t in range(len(spread)):
        values = spread[max(0, t-19):t+1]
        values = values[np.isfinite(values)]
        if len(values) >= 15:
            out[t] = np.mean(values)
    return out


def main():
    from studies.trader_replication.rflow import rounds
    flow = HERE.parent.parent
    current = rounds.state(flow)['rounds']['R014']
    snapshot = json.loads((rounds.input_path(flow, current)/'selection-inputs.json').read_text())
    A = E.market(snapshot)
    panel = {**A['_stage_panel'], 'days': A['days']}
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    di, ci = {d:i for i,d in enumerate(days)}, {c:i for i,c in enumerate(codes)}
    e50 = screens.ema(A['close'], 50)
    ohlcv = snapshot['qqq_ohlcv']
    q = np.array([np.nan if v is None else v for v in ohlcv['c']], dtype=float)
    qhigh = np.array([np.nan if v is None else v for v in ohlcv['h']], dtype=float)
    qlow = np.array([np.nan if v is None else v for v in ohlcv['l']], dtype=float)
    qe21, qe50 = SI.ema(q, 21), SI.ema(q, 50)
    qadr = adr20(qhigh, qlow)
    accounts = {name: json.loads((HERE/'work'/f'selection-account-{name}.json').read_text())
                for name in ('A1','A2','A3','A4','A5')}
    pairs = {(di[t['entry']]-1, ci[t['code']]) for row in accounts.values()
             for t in row['candidate']['trades'] if t['side'] > 0 and t['entry'] in di and t['code'] in ci}
    tags, pools = {}, {}
    for t,j in sorted(pairs):
        if t < 0:
            tags[t,j] = ('缺失','缺失','缺失')
            continue
        qstate = label(q[t], qe21[t], qe50[t], qadr[t])
        with np.errstate(all='ignore'):
            ranges = A['high'][max(0,t-19):t+1,j]/A['low'][max(0,t-19):t+1,j]-1
        valid = ranges[np.isfinite(ranges)]
        adr = np.mean(valid) if len(valid) >= 15 else np.nan
        own = label(A['close'][t,j], A['e21'][t,j], e50[t,j], adr)
        if t not in pools:
            start, end = stage_profile.completed_week(days, t)
            if end is None or end < 21:
                pools[t] = np.array([], dtype=int)
            else:
                with np.errstate(all='ignore'):
                    amount = panel['close'][end] * panel['volume'][start:end+1].sum(axis=0)
                    gain = panel['close'][end] / panel['close'][end-21]
                pools[t] = np.flatnonzero((amount > 3e8) & np.isfinite(gain) &
                                          np.isfinite(panel['close'][t]) & (panel['close'][t] > 0))
        basket, count = stage.peer_basket(panel, t, j, pools[t], **stage_profile.PEER)
        peer = '缺失'
        if basket is not None:
            c, h, l = basket['c'], basket['h'], basket['l']
            peer = label(c[-1], SI.ema(c,21)[-1], SI.ema(c,50)[-1], adr20(h, l)[-1])
        tags[t,j] = (qstate,peer,own)
    lines = ['','## R14：账户级风险、阶段与顺风月份','','下列风险倍数以基础风险 0.5% 为 1；盈亏为各笔含交易费盈亏之和，以初始账户权益为单位，持仓至选择期末的仓位按期末估值。阶段使用前一晚；同伴阶段是冻结画像的等权相关篮子，油门另要求同伴成员多数上升。引擎的旧 risk_defense 诊断字段在启用新反馈时也可能标记旧止损状态，并不代表该状态参与了本轮仓位；本报告使用 progressive_tier 和实际新仓记录。','','| 候选 | 2025 1–4 月 | 5–10 月 | 11–12 月 | 两年最大回撤 | 最大收盘总敞口 |','|---|---:|---:|---:|---:|---:|']
    for name,row in accounts.items():
        account, track = row['candidate'], row['risk_track']
        dates, equity = account['curve']['days'], account['curve']['equity']
        periods = []
        for lo,hi in (('2025-01','2025-04'),('2025-05','2025-10'),('2025-11','2025-12')):
            ix = [i for i,d in enumerate(dates) if lo <= d[:7] <= hi]
            periods.append(equity[ix[-1]]/(equity[ix[0]-1] if ix[0] else 1))
        peak, dd = 1.,0.
        for value in equity:
            peak=max(peak,value); dd=max(dd,1-value/peak)
        gross=track.get('gross',[])
        lines.append(f"| {name} | ×{periods[0]:.2f} | ×{periods[1]:.2f} | ×{periods[2]:.2f} | {dd:.1%} | {max(gross):.2f} |")
    lines += ['', 'v4 的任务书参考区间分别为 ×0.53、×4.15、×0.75。总敞口上限约束新增成交；已有仓位市值与权益变化可能让收盘实测敞口高于 2.8。', '', '| 版本 | 年份 | 收益 | 峰前覆盖 | 入场笔数 | 平仓胜率 | 盈亏比 |', '|---|---:|---:|---:|---:|---:|---:|']
    result = json.loads((HERE/'result.json').read_text())
    annuals = {'v4': result['candidates']['A1']['reference']['annual']}
    annuals.update({name:item['record']['annual'] for name,item in result['candidates'].items()})
    for name, years in annuals.items():
        for year,r in years.items():
            lines.append(f"| {name} | {year} | {r['return']:+.1%} | {r['peak_held']}/{r['segments']} | {r['trades']} | {r['win']:.1%} | {r['payoff']:.2f} |")
    lines += ['', '2025 年有 3 段待定，不计入 19 段分母。', '', '| 候选 | 档位（最高新仓倍数） | 天数 / 占交易日 | 新多头笔数 | 新仓盈亏 |','|---|---:|---:|---:|---:|']
    for name,row in accounts.items():
        account, track = row['candidate'], row['risk_track']
        risks = track['long_risks']
        lookup={(x['day'],x['code']):x for x in risks}
        maxima={d:0. for d in account['curve']['days']}
        for x in risks: maxima[x['day']]=max(maxima.get(x['day'],0.), x['multiplier'])
        counts=Counter(maxima.values())
        groups=defaultdict(list)
        for trade in account['trades']:
            if trade['side'] > 0 and (trade['entry'],trade['code']) in lookup:
                groups[lookup[trade['entry'],trade['code']]['multiplier']].append(trade)
        for tier in sorted(set(counts)|set(groups)):
            trades=groups[tier]
            lines.append(f"| {name} | {'无新仓' if tier == 0 else f'×{tier:g}'} | {counts[tier]} / {counts[tier]/len(maxima):.1%} | {len(trades)} | {sum(t['pnl'] for t in trades):+.4f} |")
    lines += ['', '档位天数按当天实际新多头中最高的联动倍数计；同一天可以开出其他档的新仓。没有新仓的交易日单列；阶段档按股票而异，不能给全账户指定唯一阶段档。', '', '| 候选 | 前夜反馈档 | 交易日 | 占比 |', '|---|---:|---:|---:|']
    for name,row in accounts.items():
        tiers=Counter(x['feedback'] for x in row['risk_track']['progressive_tier'])
        for tier, count in sorted(tiers.items()):
            lines.append(f'| {name} | ×{tier:g} | {count} | {count/sum(tiers.values()):.1%} |')
    lines += ['', '下表按每笔新仓所属前夜阶段分别计数；分组盈亏是关联统计，不能单独归因于该层级。', '', '| 候选 | 层级 | 前夜阶段 | 新多头笔数 | 平均风险倍数 | 新仓盈亏 |','|---|---|---|---:|---:|---:|']
    for name,row in accounts.items():
        risks={(x['day'],x['code']):x for x in row['risk_track']['long_risks']}
        groups=defaultdict(list)
        for trade in row['candidate']['trades']:
            key=(trade['entry'],trade['code'])
            if trade['side'] != 1 or key not in risks: continue
            r=risks[key]
            states=tags.get((di[trade['entry']]-1,ci[trade['code']]),('缺失',)*3)
            for level,state in zip(('大盘','同伴篮子','个股'),states):
                groups[level,state].append((r['requested_risk']/.005,trade['pnl']))
        for (level,state), values in sorted(groups.items()):
            lines.append(f"| {name} | {level} | {state} | {len(values)} | {np.mean([x[0] for x in values]):.2f} | {sum(x[1] for x in values):+.4f} |")
    lines += ['', '| 月份 | ' + ' | '.join(accounts) + ' |','|---|'+'---:|'*len(accounts)]
    for month in (f'2025-{i:02}' for i in range(1,13)):
        cells=[]
        for row in accounts.values():
            values=[x['requested_risk']/.005 for x in row['risk_track']['long_risks'] if x['day'].startswith(month)]
            cells.append(f"{np.mean(values):.2f}（{len(values)} 笔）" if values else '无新仓')
        lines.append('| '+month+' | '+' | '.join(cells)+' |')
    lines += ['', '月份表为每笔新多头名义风险相对基础风险的均值，已包含 QQQ、池宽、反馈和阶段乘数；实际投入会受单票、总敞口和资金约束。', '', '| 候选 | 倍数高于 1 的新仓 | 落在系统盈利月 | 落在系统亏损月 |', '|---|---:|---:|---:|']
    for name,row in accounts.items():
        curve=row['candidate']['curve']; ends={}
        for day,value in zip(curve['days'],curve['equity']):
            ends[day[:7]]=value
        previous=1.; returns={}
        for month,end in sorted(ends.items()):
            returns[month]=end/previous-1; previous=end
        boosted=[x for x in row['risk_track']['long_risks'] if x['day'].startswith('2025') and x['multiplier'] > 1]
        positive=sum(returns[x['day'][:7]] > 0 for x in boosted)
        negative=sum(returns[x['day'][:7]] < 0 for x in boosted)
        lines.append(f'| {name} | {len(boosted)} | {positive} | {negative} |')
    lines += ['', '这里的盈利月按系统净值事后划分，并非交易时可知；本人同期月度收益缺少出处，因此不能断言油门对应本人赚钱月份。']
    d0=json.loads((HERE/'d0-result.json').read_text())
    lines += ['', '## D0：事后诊断', '', f"R013 的 O3 指定逆风月停止新多，其余月份新多风险 ×2；此项用了事后信息，不能转正。两年平均匹配度 {d0['score']['score']:.2f}，两年最大回撤 {d0['max_drawdown']:.1%}，最高收盘总敞口 {d0['max_gross']:.2f}。"]
    for year,r in d0['record']['annual'].items():
        lines.append(f"{year}：收益 {r['return']:+.1%}，覆盖 {r['peak_held']}/{r['segments']}，{r['trades']} 笔，胜率 {r['win']:.1%}，盈亏比 {r['payoff']:.2f}。")
    report=HERE/'REPORT_CN.md'
    with report.open('a',encoding='utf-8') as stream:
        stream.write('\n'.join(lines)+'\n')


if __name__ == '__main__':
    main()
