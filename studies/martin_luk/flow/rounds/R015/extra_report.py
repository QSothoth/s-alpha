"""Append selection-period diagnostics to the generated R15 report."""
from collections import defaultdict
import json
from pathlib import Path
import re

import numpy as np

from studies.martin_luk import rflow_evaluator as E, stage_profile
from studies.trader_replication import stage, standard_indicators as SI
from studies.trader_replication.rflow import profile, rounds, scoring
from studies.trader_screens import screens

HERE = Path('studies/martin_luk/flow/rounds/R015')


def label(c, e21, e50, adr):
    if not np.isfinite((c, e21, e50, adr)).all() or adr <= 0:
        return '缺失'
    return ('上升' if c >= e21 else '松动') if e21 >= e50 else ('修复' if c >= e21 else '下跌')


def adr(h, l):
    with np.errstate(all='ignore'):
        values = np.asarray(h[-20:])/np.asarray(l[-20:])-1
    valid = values[np.isfinite(values)]
    return np.mean(valid) if len(valid) >= 15 else np.nan


def main():
    flow = HERE.parent.parent
    current = rounds.state(flow)['rounds']['R015']
    snapshot = json.loads((rounds.input_path(flow, current)/'selection-inputs.json').read_text())
    A = E.market(snapshot)
    panel = {**A['_stage_panel'], 'days': A['days']}
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    di, ci = {d:i for i,d in enumerate(days)}, {c:i for i,c in enumerate(codes)}
    q = {key: np.array([np.nan if v is None else v for v in snapshot['qqq_ohlcv'][key]]) for key in ('c','h','l')}
    qe21, qe50 = SI.ema(q['c'],21), SI.ema(q['c'],50)
    e50 = screens.ema(A['close'], 50)
    names = ('B1','B2','B3','B4','B5')
    accounts = {n: json.loads((HERE/'work'/f'selection-account-{n}.json').read_text()) for n in names}
    baseline = accounts['B1']['baseline']
    sets = {'v4': baseline, **{n:row['candidate'] for n,row in accounts.items()}}
    pairs = {(di[t['entry']]-1, ci[t['code']]) for account in sets.values() for t in account['trades']
             if t['side'] > 0 and t['entry'] in di and t['code'] in ci}
    tags, pools = {}, {}
    for t,j in sorted(pairs):
        if t < 0:
            tags[t,j] = ('缺失',)*3
            continue
        market = label(q['c'][t], qe21[t], qe50[t], adr(q['h'][:t+1], q['l'][:t+1]))
        own = label(A['close'][t,j], A['e21'][t,j], e50[t,j], adr(A['high'][:t+1,j], A['low'][:t+1,j]))
        if t not in pools:
            a,b = stage_profile.completed_week(days,t)
            if b is None or b < 21:
                pools[t] = np.array([], dtype=int)
            else:
                with np.errstate(all='ignore'):
                    amount = panel['close'][b]*panel['volume'][a:b+1].sum(axis=0)
                    gain = panel['close'][b]/panel['close'][b-21]
                pools[t] = np.flatnonzero((amount > 3e8) & np.isfinite(gain) & np.isfinite(panel['close'][t]) & (panel['close'][t] > 0))
        basket, _ = stage.peer_basket(panel,t,j,pools[t],**stage_profile.PEER)
        peer = '缺失'
        if basket is not None:
            c,h,l = basket['c'],basket['h'],basket['l']
            peer = label(c[-1],SI.ema(c,21)[-1],SI.ema(c,50)[-1],adr(h,l))
        tags[t,j] = (market,peer,own)
    result = json.loads((HERE/'result.json').read_text())
    lines = ['', '## R15：阶段刹车与油门', '',
             '阶段为每笔新多入场前夜的冻结画像；同伴缺失不拦截。盈亏按初始账户权益计，包含费用，未平仓按选择期末估值。不同账户的持仓和名额路径不同，挡单关联盈亏不能直接当作策略增益。', '',
             '计划情境清单 F5 沿用上轮描述，未写出 B5 的单票上限例外；预登记候选配置和 WHY 已明确 B5 的条件、50% 上限及 2.8 总敞口，本轮按该配置运行。', '',
             '| 版本 | 2025 1–4 月 | 5–10 月 | 11–12 月 | 两年最大回撤 | 最高收盘总敞口 |', '|---|---:|---:|---:|---:|---:|']
    for name,account in sets.items():
        dates,equity=account['curve']['days'],account['curve']['equity']
        periods=[]
        for lo,hi in (('2025-01','2025-04'),('2025-05','2025-10'),('2025-11','2025-12')):
            ix=[i for i,d in enumerate(dates) if lo <= d[:7] <= hi]
            periods.append(equity[ix[-1]]/(equity[ix[0]-1] if ix[0] else 1))
        peak,dd=1.,0.
        for value in equity:
            peak=max(peak,value); dd=max(dd,1-value/peak)
        gross = (max(accounts[name]['risk_track']['gross']) if name != 'v4' else
                 max(next(v for v in rounds.state(flow)['versions'] if v['version'] == 'v4')['scorecard']['L2.8'][year]['max_gross'] for year in ('2024', '2025')))
        lines.append(f"| {name} | ×{periods[0]:.2f} | ×{periods[1]:.2f} | ×{periods[2]:.2f} | {dd:.1%} | {f'{gross:.2f}' if gross is not None else '未记录'} |")
    lines += ['', '新增成交受 2.8 总敞口限制；已有仓位的价格和账户净值变化可使收盘总敞口高于 2.8。v4 总敞口取已记账版本分年最高值。v4 的 5–10 月倍数按本次逐日净值计算四舍五入为 ×4.14，任务书参考值为 ×4.15。', '',
              '| 版本 | 年份 | 收益 | 峰前覆盖 | 入场笔数 | 已平仓胜率 | 盈亏比 |', '|---|---:|---:|---:|---:|---:|---:|']
    annuals={'v4':result['candidates']['B1']['reference']['annual'],**{n:result['candidates'][n]['record']['annual'] for n in names}}
    for name,years in annuals.items():
        for year,r in years.items():
            lines.append(f"| {name} | {year} | {r['return']:+.1%} | {r['peak_held']}/{r['segments']} | {r['trades']} | {r['win']:.1%} | {r['payoff']:.2f} |")
    lines += ['', '2025 年另有 3 段待定，不计入 19 段分母。', '',
              '| 候选 | 阶段挡单次数 | 其中匹配 v4 已成交新多的笔数 | 这些 v4 原成交盈亏 |', '|---|---:|---:|---:|']
    base_trades={(t['entry'],t['code'],t['kind']):t for t in baseline['trades'] if t['side'] > 0}
    for n,row in accounts.items():
        blocked=[a for a in row['candidate']['attempts'] if a['reason'] in ('market_stage','peer_stage')]
        keys={(a['day'],a['code'],a['kind']) for a in blocked}
        matched=[base_trades[k] for k in keys if k in base_trades]
        lines.append(f"| {n} | {len(blocked)} | {len(matched)} | {sum(t['pnl'] for t in matched):+.4f} |")
    lines += ['', '挡单次数以候选实际尝试计；匹配 v4 使用相同日期、股票和入场类型。其他挡单在 v4 未必成交。', '',
              '| R013 确认的 v4 名额挡段 | '+' | '.join(names)+' |', '|---|'+'---|'*len(names)]
    report13=(flow/'rounds/R013_DIAGNOSE/REPORT_CN.md').read_text()
    keys=re.findall(r'^\| (US\.[^|]+) \|[^\n]*\| 被名额挡 \|',report13,flags=re.M)
    for key in keys:
        cells=[]
        for n in names:
            lookup={x['key']:x for x in result['candidates'][n]['record']['per_leg_diagnostic']}
            r=lookup.get(key)
            cells.append((f"{r['layer']}：{r['reason']}；峰前{'持有' if r['peak_held'] else '未持有'}" if r else '无记录'))
        lines.append('| '+key+' | '+' | '.join(cells)+' |')
    lines += ['', '七段为 R013 对 v4 的直接原因诊断；候选的峰前持有变化与账户名额、成交及持仓路径共同相关。', '',
              '| 版本 | 前夜层级 | 阶段 | 新多笔数 | 新多盈亏 |', '|---|---|---|---:|---:|']
    for name,account in sets.items():
        groups=defaultdict(list)
        for trade in account['trades']:
            if trade['side'] != 1 or trade['entry'] not in di or trade['code'] not in ci:
                continue
            states=tags.get((di[trade['entry']]-1,ci[trade['code']]),('缺失',)*3)
            for level,state in zip(('大盘','同伴','个股'),states):
                groups[level,state].append(trade['pnl'])
        for (level,state),values in sorted(groups.items()):
            lines.append(f'| {name} | {level} | {state} | {len(values)} | {sum(values):+.4f} |')
    old=json.loads((flow/'rounds/R014/result.json').read_text())
    cfg=profile.load(flow)
    lines += ['', '## 事后换尺：R014 与 v4 按 v3 重算', '', '这些是事后重算，不改变 R014 的原判，也不直接转正。', '',
              '| 版本 | 两年平均 | 2024 | 2025 |', '|---|---:|---:|---:|']
    oldrows={'v4':old['candidates']['A1']['reference'],**{n:x['record'] for n,x in old['candidates'].items()}}
    for name,row in oldrows.items():
        score=scoring.match_score(row,cfg,standard='v3')
        lines.append(f"| {name} | {score['score']:.2f} | {score['annual']['2024']['score']:.2f} | {score['annual']['2025']['score']:.2f} |")
    best=max(names, key=lambda n: result['candidates'][n]['decision']['candidate']['score'])
    decision=result['candidates'][best]['decision']
    b1=annuals['B1']['2025']; b2=annuals['B2']['2025']; base=annuals['v4']['2025']
    lines += ['', f"本轮最高为 {best}，两年平均 {decision['candidate']['score']:.2f} 分，较 v4 高 {decision['gain']:.2f} 分，未达到提高 2 分的转正门槛。B1 只用大盘刹车时，2025 年覆盖从 v4 的 {base['peak_held']}/{base['segments']} 变为 {b1['peak_held']}/{b1['segments']}；因此少开逆风单并没有自动提高总覆盖。B2 保留阶段油门和确认加仓并封顶反馈后，2025 年收益 {b2['return']:+.1%}，覆盖 {b2['peak_held']}/{b2['segments']}。七段逐段结果和挡单匹配只说明账户路径的观察差异，不能证明每次释放名额造成了哪一笔覆盖。本轮没有候选达到增分门槛，故未触发独立 G1，也未运行 2026 留出*。"]
    with (HERE/'REPORT_CN.md').open('a',encoding='utf-8') as f:
        f.write('\n'.join(lines)+'\n')


if __name__ == '__main__':
    main()
