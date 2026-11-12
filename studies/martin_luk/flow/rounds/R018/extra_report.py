"""Selection-period ledger diagnostics, reusing the frozen panel and flow results."""
from collections import defaultdict
import json
from pathlib import Path
import numpy as np
from studies.trader_replication.rflow import profile, rounds, scoring
from studies.martin_luk import rflow_evaluator

FLOW = Path('studies/martin_luk/flow')
HERE = FLOW/'rounds/R018'
read = lambda p: json.loads(p.read_text())
result = read(HERE/'result.json')
state = rounds.state(FLOW)
inputs = rounds.input_path(FLOW, state['rounds']['R018'])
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
for n in ('W1','W2','W3','W4','W5'):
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
records={'v4': result['candidates']['W1']['reference'], 'B2':read(FLOW/'rounds/R015/result.json')['candidates']['B2']['record']}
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
            for n in ('W1','W2','W3','W4','W5'):
                match=next((v for v in accounts[n]['trades'] if v['code']==t['code'] and v['entry']==t['entry'] and v['side']==t['side']),None)
                desc=f"{match['exit']} {match['why']} / {match['pnl']:+.4f}" if match else '未成交'
                diff=f"{match['pnl']-t['pnl']:+.4f}" if match else '—'
                L.append(f"|{ref}|{y}|{t['code']} {t['entry']}|{t['exit']} {t['why']} / {t['pnl']:+.4f}|{n}|{desc}|{diff}|")

# Record identifiable sale events only; the ledger does not tag the source of every stop or trim.
L += ['', '### 卖出事件与随后十日', '', '高位放量和单票减仓由成交动作直接识别；确认后止损是候选事件集合，其中可能有原硬止损，不能把全部计为均线新增触发。回撤积极减仓的账本没有标注触发原因；以下用前收权益回撤与 QQQ 条件识别活动日的 trim，仍包含非 3R/5R 的普通减仓，故为上界。十日涨跌以成交价至第十个交易日收盘，缺数据不计；买回指之后同股新交易，不表示该组件导致。', '', '|候选|年|事件|次数|可量十日|十日均涨跌|十日后上涨次数|之后买回次数|', '|---|---:|---|---:|---:|---:|---:|---:|']
qqqflag=rflow_evaluator.market_run60({'_qqq_ohlcv':snap['qqq_ohlcv']})
for n in ('W1','W2','W3','W4','W5'):
    a=accounts[n]; equity=dict(zip(a['curve']['days'],a['curve']['equity'])); previous=peak=1.; active={}
    for day,value in zip(a['curve']['days'],a['curve']['equity']):
        peak=max(peak,previous); active[day]=bool(qqqflag[di[day]] and previous <= .9*peak); previous=value
    groups=defaultdict(list)
    for t in a['trades']:
        if t['side']!=1 or t['code'] not in ci: continue
        for e in t['executions']:
            action=e['action']; day=e['time']; kind=None
            if action=='climax': kind='高位放量'
            elif action=='cap_trim': kind='单票减仓'
            elif action in ('stop','gap_stop') and t.get('confirmed_day') and t['confirmed_day']<day and n!='W5': kind='确认后止损（上界）'
            elif action=='trim' and n!='W5' and active.get(day): kind='回撤活动日减仓（上界）'
            if not kind: continue
            d=di.get(day); j=ci[t['code']]; change=None
            if d is not None and d+10<len(days) and days[d+10]<='2025-12-31' and np.isfinite(px['close'][d+10,j]): change=float(px['close'][d+10,j])/e['price']-1
            rebuy=any(v['code']==t['code'] and v['side']==1 and v['entry']>day for v in a['trades'])
            groups[day[:4],kind].append((change,rebuy))
    kinds = ['高位放量', '单票减仓'] if n == 'W5' else ['高位放量', '单票减仓', '确认后止损（上界）', '回撤活动日减仓（上界）']
    for year in ('2024', '2025'):
      for kind in kinds:
        values = groups[year, kind]
        changes=[v for v,_ in values if v is not None]; mean=f'{np.mean(changes):+.2%}' if changes else '—'
        L.append(f'|{n}|{year}|{kind}|{len(values)}|{len(changes)}|{mean}|{sum(x>0 for x in changes)}|{sum(re for _,re in values)}|')
L += ['', '信号时点：QQQ 连续条件及赢家止损线使用前收；高位放量按当日收盘后判断、默认以该收盘成交，因此不是前收信号，收盘成交依赖收盘执行假设。价格区间检查不能证明盘中先后顺序。止损后重入受候选名额及其它规则共同影响；账本 attempts 的拒绝原因可检查，但缺少未尝试的反事实，不能声称完全由名额挡住。', '']
L += ['', '### 盘中止损后十个交易日内的重入尝试', '', '同股票此前最近一次 stop / gap_stop 后十个交易日内的尝试，按实际记录原因计数；同一尝试只计一次。没有报价尝试的反事实无法识别。', '', '|候选|结果原因|次数|', '|---|---|---:|']
for n in ('W1','W2','W3','W4','W5'):
    a = accounts[n]; stops = defaultdict(list); counts = defaultdict(int)
    for t in a['trades']:
        if t['side'] == 1:
            for e in t['executions']:
                if e['action'] in ('stop','gap_stop') and e['time'] in di:
                    stops[t['code']].append(di[e['time']])
    for attempt in a['attempts']:
        d = di.get(attempt['day'])
        if d is not None and any(0 < d-x <= 10 for x in stops[attempt['code']]):
            counts[attempt['reason']] += 1
    for reason, count in sorted(counts.items()): L.append(f'|{n}|{reason}|{count}|')
with (HERE/'REPORT_CN.md').open('a',encoding='utf-8') as f: f.write('\n'.join(L)+'\n')
