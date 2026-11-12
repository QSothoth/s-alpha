"""Selection-period ledger diagnostics, reusing the frozen panel and flow results."""
from collections import defaultdict
import json
from pathlib import Path
import numpy as np
from studies.trader_replication.rflow import profile, rounds, scoring
from studies.martin_luk import rflow_evaluator

FLOW = Path('studies/martin_luk/flow')
HERE = FLOW/'rounds/R019'
read = lambda p: json.loads(p.read_text())
result = read(HERE/'result.json')
state = rounds.state(FLOW)
inputs = rounds.input_path(FLOW, state['rounds']['R019'])
snap = read(inputs/'selection-inputs.json')
panel = inputs/'selection-panel'
days = list(map(str, np.load(panel/'days.npy', mmap_mode='r')))
codes = list(map(str, np.load(panel/'codes.npy', mmap_mode='r')))
di, ci = {v:i for i,v in enumerate(days)}, {v:i for i,v in enumerate(codes)}
px = {k: np.load(panel/(k+'.npy'), mmap_mode='r') for k in ('open','high','low','close')}
rules = read(FLOW/'frozen/merge/R003_S1.json')['rules']
cfg = profile.load(FLOW, selection_only=True)
basefile = read(FLOW/'rounds/R015/work/selection-account-B2.json')
accounts = {'v4':basefile['baseline'], 'B2':basefile['candidate']}
for n in ('M1','M2','M3','M4','M5'):
    accounts[n] = read(HERE/'work'/f'selection-account-{n}.json')['candidate']

def detail(account):
    curve = account['curve']; equity = dict(zip(curve['days'],curve['equity']))
    contributions = defaultdict(lambda: [0.,0.]); exposure = defaultdict(lambda:defaultdict(float))
    bad = []; count = 0
    for t in account['trades']:
        if t['entry'] not in di or t['exit'] not in di or t['code'] not in ci: continue
        j, side = ci[t['code']],t['side']; byday=defaultdict(list)
        for e in t['executions']:
            if e['action'] != 'end':
                byday[e['time']].append(e)
                d=di.get(e['time']); count += 1
                if d is not None and np.isfinite((px['low'][d,j],px['high'][d,j])).all() and not px['low'][d,j]-1e-5 <= e['price'] <= px['high'][d,j]+1e-5:
                    bad.append((e['time'],t['code'],e['action'],e['price'],float(px['low'][d,j]),float(px['high'][d,j])))
        size=last=0.
        for d in range(di[t['entry']],di[t['exit']]+1):
            day=days[d]
            if day not in equity: continue
            cash=0.
            for e in byday[day]:
                opening=e['action'] in ('entry','add'); n=e['shares']; p=e['price']; size += n if opening else -n
                cost=rules['buy_cost' if (side>0)==opening else 'sell_cost']
                cash += (-side if opening else side)*n*p-n*p*cost
            if abs(size)<1e-10: size=0.
            k=d
            while k>=0 and not np.isfinite(px['close'][k,j]): k-=1
            if size and k<0: continue
            mark=side*size*float(px['close'][k,j]) if size else 0.
            contributions[day][0 if t['entry']==day else 1] += cash+mark-last
            exposure[day][t['code']] += abs(mark); last=mark
    rows=[]; prev=1.; peak=1.; dd=0.
    for day,value in zip(curve['days'],curve['equity']):
        new,carried=contributions[day]; ret=value/prev-1
        peak=max(peak,value); dd=max(dd,1-value/peak)
        rows.append(dict(day=day, ret=ret,new=new/prev,carried=carried/prev,residual=ret-(new+carried)/prev,
                         maxpos=max(exposure[day].values(),default=0.)/value if value else 0.))
        prev=value
    return rows,dd,bad,count

info={k:detail(a) for k,a in accounts.items()}
L=['','## 选择期逐账本补充','', '2024、2025 为选择期；每日损益拆分按全景页 B 节，以前收权益为分母，含成交费用，融资及误差列余项。单票占比为收盘值，不代表盘中峰值。', '', '|版本|年|收益|峰前覆盖|入场 / 已平|胜率|盈亏比|', '|---|---:|---:|---:|---:|---:|---:|']
records={'v4': result['candidates']['M1']['reference'], 'B2':read(FLOW/'rounds/R015/result.json')['candidates']['B2']['record']}
records.update({k:v['record'] for k,v in result['candidates'].items()})
records.update({k:v['result']['record'] for k,v in result['ablations'].items()})
reference=scoring.match_score(records['v4'],cfg)['score']
for name,record in records.items():
    score=scoring.match_score(record,cfg)['score']
    for year,r in record['annual'].items():
        L.append(f"|{name}|{year}|{r['return']:+.2%}|{r['peak_held']}/{r['segments']}|{r['trades']} / {r['closed']}|{r['win']:.2%}|{r['payoff']:.2f}|")
L += ['', '|版本或消融|两年匹配度|相对 v4|', '|---|---:|---:|']
for name,record in records.items():
    s=scoring.match_score(record,cfg)['score']; L.append(f'|{name}|{s:.2f}|{s-reference:+.2f}|')
L += ['', '|版本或消融|两年复利倍数|', '|---|---:|']
for name,record in records.items():
    annual=record['annual']; factor=(1+annual['2024']['return'])*(1+annual['2025']['return'])
    L.append(f'|{name}|{factor:.2f}|')
L += ['', '2025 有 3 段待定，不进入覆盖分母。消融名对应 result.json 的 without；等价项沿用流程结果。', '', '|账户|两年最大回撤|最大单票占比（收盘）|成交价越界 / 已核对|', '|---|---:|---:|---:|']
for name,(rows,dd,bad,count) in info.items(): L.append(f'|{name}|{dd:.2%}|{max(r["maxpos"] for r in rows):.2%}|{len(bad)} / {count}|')
for name, item in result['ablations'].items():
    source = item.get('reused_from', name)
    if item.get('equivalent_to_reference'):
        rows, dd, bad, count = info['v4']
    elif source in info:
        rows, dd, bad, count = info[source]
    else:
        path = HERE/'work'/f'selection-account-{source}.json'
        if not path.exists():
            L.append(f'|{name}|未记录|未记录|未记录|')
            continue
        rows, dd, bad, count = detail(read(path)['candidate'])
    L.append(f'|{name}|{dd:.2%}|{max(r["maxpos"] for r in rows):.2%}|{len(bad)} / {count}|')
L += ['', '成交价仅核对有真实日线且账本记录的成交（期末虚拟 end 不算成交）；价格越界的逐笔例子另见下表。', '', '|账户|日期|股票|动作|成交|最低|最高|', '|---|---|---|---|---:|---:|---:|']
for n,(_,_,bad,_) in info.items():
    for d,c,a,p,lo,hi in bad: L.append(f'|{n}|{d}|{c}|{a}|{p:.4f}|{lo:.4f}|{hi:.4f}|')
worst=[]
for year in ('2024','2025'): worst += sorted((r for r in info['v4'][0] if r['day'].startswith(year)),key=lambda x:x['ret'])[:10]
L += ['', '### v4 各年最差十日的各账户收益', '', '|日期|'+'|'.join(accounts)+'|', '|---|'+'---:|'*len(accounts)]
indexes={n:{r['day']:r for r in x[0]} for n,x in info.items()}
for r in worst: L.append('|'+r['day']+'|'+'|'.join(f"{indexes[n][r['day']]['ret']:+.2%}" for n in accounts)+'|')
L += ['', '### 各账户自己的最差十日', '', '|账户|日期|账户涨跌|', '|---|---|---:|']
for n,(rows,*_) in info.items():
    for r in sorted(rows,key=lambda x:x['ret'])[:10]: L.append(f"|{n}|{r['day']}|{r['ret']:+.2%}|")
L += ['', '### 亏损日归因', '', '|账户|年|带入持仓|新仓|余项|', '|---|---:|---:|---:|---:|']
for n,(rows,*_) in info.items():
    for y in ('2024','2025'):
        selected=[r for r in rows if r['day'].startswith(y) and r['ret']<0]
        L.append(f"|{n}|{y}|{sum(r['carried'] for r in selected):+.2%}|{sum(r['new'] for r in selected):+.2%}|{sum(r['residual'] for r in selected):+.2%}|")
L += ['', '### 利润集中度', '', '按离场年及账本初始权益单位排序；占比以前五笔盈利之和 / 当年全部正盈利之和计，期末估值不视为已平仓。', '', '|账户|年|前五利润合计|占所有盈利交易利润|', '|---|---:|---:|---:|']
for n,a in accounts.items():
    for y in ('2024','2025'):
        profits=sorted((t['pnl'] for t in a['trades'] if t['exit'].startswith(y) and t['why']!='end' and t['pnl']>0),reverse=True)
        L.append(f'|{n}|{y}|{sum(profits[:5]):+.4f}|{sum(profits[:5])/sum(profits):.1%}|')
L += ['', '### v4 和 B2 利润前十的对应交易', '', '以股票和入场日匹配；未成交记录为未买到，同股票后续重入另列，盈亏差含仓位及路径变化，不是卖点单独贡献。', '', '|来源|年|股票 / 入场|来源离场 / 盈亏|候选|对应离场 / 盈亏|差额|', '|---|---|---|---|---|---|---:|']
for ref in ('v4','B2'):
    for y in ('2024','2025'):
        ts=sorted((t for t in accounts[ref]['trades'] if t['exit'].startswith(y) and t['why']!='end'),key=lambda t:t['pnl'],reverse=True)[:10]
        for t in ts:
            for n in ('M1','M2','M3','M4','M5'):
                match=next((v for v in accounts[n]['trades'] if v['code']==t['code'] and v['entry']==t['entry'] and v['side']==t['side']),None)
                desc=f"{match['exit']} {match['why']} / {match['pnl']:+.4f}" if match else '未成交'
                diff=f"{match['pnl']-t['pnl']:+.4f}" if match else '—'
                L.append(f"|{ref}|{y}|{t['code']} {t['entry']}|{t['exit']} {t['why']} / {t['pnl']:+.4f}|{n}|{desc}|{diff}|")

L += ['', '### 与 O2 事后卖点的逐笔距离', '', '按 O2 的 B2 多头分年利润前十，在原持仓期间最高收盘作为事后卖日；对应候选可能因路径变化未买入或提前离场，差异不是独立因果贡献。', '', '|年|股票 / 入场|O2 事后卖日 / 收盘|候选|候选离场 / 原始权益盈亏|', '|---|---|---|---|---|']
for y in ('2024','2025'):
    top=sorted((t for t in accounts['B2']['trades'] if t['side']==1 and t['code'] in ci and t['exit'].startswith(y) and t['why']!='end'), key=lambda t:t['pnl'], reverse=True)[:10]
    for t in top:
        start,end=di[t['entry']],di[t['exit']]; vals=px['close'][start:end+1,ci[t['code']]]
        if not np.isfinite(vals).any(): continue
        peak=start+int(np.nanargmax(vals))
        for n in ('M1','M2','M3','M4','M5'):
            match=next((v for v in accounts[n]['trades'] if v['code']==t['code'] and v['entry']==t['entry'] and v['side']==1),None)
            desc=f"{match['exit']} {match['why']} / {match['pnl']:+.4f}" if match else '未成交'
            L.append(f"|{y}|{t['code']} {t['entry']}|{days[peak]} / {float(vals[peak-start]):.2f}|{n}|{desc}|")

# Record identifiable executions and their subsequent closes.
L += ['', '### 放量全卖及单票减仓逐笔', '', '价格 R =（当日收盘 − 入场价）/ 初始价格风险；后续涨跌从成交价算至相应交易日收盘。10 日内买回仅统计实际新开仓。缺少后续数据时记为 —。', '', '|候选|动作|日期|股票|入场|持有交易日|价格 R|后 10 日|后 20 日|10 日内买回|', '|---|---|---|---|---|---:|---:|---:|---:|---|']
from collections import Counter
for n in ('M1','M2','M3','M4','M5'):
    a=accounts[n]; counts=defaultdict(Counter)
    for t in a['trades']:
        if t['side'] != 1 or t['code'] not in ci or t['entry'] not in di: continue
        j=ci[t['code']]
        for e in t['executions']:
            if e['action'] not in ('climax','cap_trim') or e['time'] not in di: continue
            day=e['time']; d=di[day]; changes=[]
            for lag in (10,20):
                val=float(px['close'][d+lag,j]) if d+lag<len(days) and days[d+lag]<='2025-12-31' else float('nan')
                changes.append(val/e['price']-1 if np.isfinite(val) else None)
            rep=lambda x: f'{x:+.2%}' if x is not None else '—'
            rebuy=any(v['code']==t['code'] and v['side']==1 and v['entry'] in di and 0 < di[v['entry']]-d <= 10 for v in a['trades'])
            rr=(float(px['close'][d,j])-t['fill'])/abs(t['fill']-t['stop']) if t['fill']!=t['stop'] else float('nan')
            L.append(f"|{n}|{e['action']}|{day}|{t['code']}|{t['entry']}|{d-di[t['entry']]}|{rr:.2f}|{rep(changes[0])}|{rep(changes[1])}|{'是' if rebuy else '否'}|")
            c=counts[(day[:4],e['action'])]; c['总数']+=1
            if changes[0] is not None: c['十日不涨']+=changes[0]<=0; c['十日上涨']+=changes[0]>0
    for (y,kind),c in sorted(counts.items()): L.append(f"\n{n} {y} {kind}：{c['总数']} 次，十日不涨 {c['十日不涨']} 次、上涨 {c['十日上涨']} 次；缺后续数据不计入两类。")
L += ['', '放量信号使用当日收盘价和当日成交额，并假设可按当日收盘成交；次日开盘回放另报。价格区间核对无法证明日内先后。', '', '### 放量卖后十日内再次入场尝试', '', '|候选|记录原因|次数|', '|---|---|---:|']
for n in ('M1','M2','M3','M4','M5'):
    a=accounts[n]; exits=defaultdict(list); counts=Counter()
    for t in a['trades']:
        for e in t['executions']:
            if e['action']=='climax' and e['time'] in di: exits[t['code']].append(di[e['time']])
    for attempt in a['attempts']:
        d=di.get(attempt['day'])
        if d is not None and any(0 < d-x <= 10 for x in exits[attempt['code']]): counts[attempt['reason']]+=1
    for reason,count in sorted(counts.items()): L.append(f'|{n}|{reason}|{count}|')
L += ['', '仅统计有记录的尝试；未出现尝试的原因无法从账本完整归因。', '']
with (HERE/'REPORT_CN.md').open('a',encoding='utf-8') as f: f.write('\n'.join(L)+'\n')
