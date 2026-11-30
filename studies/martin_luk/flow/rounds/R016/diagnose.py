"""Describe the R015 baseline and B2 ledgers using selection-period daily bars."""
from collections import defaultdict
import json
from pathlib import Path
import numpy as np
from studies.trader_replication.rflow import rounds
from studies.trader_screens import screens

ROOT = Path('studies/martin_luk/flow')
HERE = ROOT / 'rounds/R016'
r = rounds.state(ROOT)['rounds']['R015']
p = rounds.input_path(ROOT, r) / 'selection-panel'
days = list(map(str, np.load(p/'days.npy', mmap_mode='r')))
codes = list(map(str, np.load(p/'codes.npy', mmap_mode='r')))
di = {v:i for i,v in enumerate(days)}
ci = {v:i for i,v in enumerate(codes)}
a = {k:np.load(p/(k+'.npy'), mmap_mode='r') for k in ('open','high','low','close')}
ledger = json.loads((ROOT/'rounds/R015/work/selection-account-B2.json').read_text())
rules = json.loads((ROOT/'frozen/merge/R003_S1.json').read_text())
from functools import lru_cache
@lru_cache(maxsize=512)
def emas(j):
    c = np.asarray(a['close'][:, j], dtype=float)[:, None]
    return screens.ema(c, 9)[:, 0], screens.ema(c, 21)[:, 0]

def account_detail(account):
    eq = dict(zip(account['curve']['days'], account['curve']['equity']))
    changes = defaultdict(lambda: defaultdict(float))
    exposures = defaultdict(lambda: defaultdict(float))
    for t in account['trades']:
        if t['entry'] not in di or t['exit'] not in di or t['code'] not in ci:
            continue
        j = ci[t['code']]; side=t['side']; size=last=0.
        byday=defaultdict(list)
        for e in t['executions']:
            if e['action'] != 'end': byday[e['time']].append(e)
        for d in range(di[t['entry']],di[t['exit']]+1):
            date=days[d]
            if date not in eq: continue
            cash=0.
            for e in byday[date]:
                opening=e['action'] in ('entry','add'); n=e['shares']; price=e['price']
                size += n if opening else -n
                cost=rules['rules']['buy_cost' if (side>0)==opening else 'sell_cost']
                cash += (-side if opening else side)*n*price-n*price*cost
            if abs(size)<1e-10: size=0.
            k=d
            while k>=0 and not np.isfinite(a['close'][k,j]): k-=1
            if size and k<0: continue
            mark=side*size*float(a['close'][k,j]) if size else 0.
            changes[date][t['code']]+=cash+mark-last
            exposures[date][t['code']]+=abs(mark)
            last=mark
    curve=account['curve']; rows=[]; prev=1.; prior={}
    for date,value in zip(curve['days'],curve['equity']):
        code,change=min(changes[date].items(),key=lambda x:x[1],default=('',0))
        rows.append((date,value/prev-1,code,change/prev,prior.get(code,0)/prev))
        prev=value; prior=exposures[date]
    return rows

sets={'v4':ledger['baseline'],'B2':ledger['candidate']}
rows={k:account_detail(v) for k,v in sets.items()}
worst=[]
for year in ('2024','2025'):
    worst += sorted((x for x in rows['v4'] if x[0].startswith(year)),key=lambda x:x[1])[:10]
lines=['# 第 0 步：选择期账本诊断','', '最差日按 v4 各年净值跌幅最差十日确定；B2 在相同日期另列其最大亏损票。比重取前收市值 / 前收权益，均线取前收；跳空分类以开盘是否低于前收 EMA9 × 0.99 为界，仅为价格路径判断，不推定原仓实际存在该订单。','', '|版本|日期|账户日收益|最大亏损票及贡献|入场类型|确认 / 切 EMA21|前收占比|前收距 EMA9 / EMA21|跳空|最低 / 收盘|实际离场 / 原因|路径|','|---|---|---:|---|---|---|---:|---|---:|---|---|---|']
for version, account in sets.items():
    index={r[0]:r for r in rows[version]}
    for day,*_ in worst:
        date,ret,code,loss,share=index[day]; d=di[day]; j=ci.get(code)
        candidates=[t for t in account['trades'] if t['code']==code and t['entry']<=day<=t['exit']]
        if j is None or not candidates: continue
        t=max(candidates,key=lambda x:x['entry']); e9,e21=emas(j); prev=float(a['close'][d-1,j]); op=float(a['open'][d,j]); low=float(a['low'][d,j]); close=float(a['close'][d,j]); level=e9[d-1]*.99
        typ='跳空低于止损线' if op<=level else ('盘中跌穿止损线' if low<=level else '未触及止损线')
        confirmed=bool(t.get('confirmed_day') and t['confirmed_day']<day); proof=bool(t.get('proof_trail_day') and t['proof_trail_day']<day)
        lines.append(f"|{version}|{day}|{ret:+.2%}|{code} {loss:+.2%}|{t['kind']}|{confirmed} / {proof}|{share:.1%}|{prev/e9[d-1]-1:+.1%} / {prev/e21[d-1]-1:+.1%}|{op/prev-1:+.1%}|{low:.2f} / {close:.2f}|{t['exit']} / {t['why']}|{typ}|")
lines += ['', '账本中 2025 年入场、最终以 close_stop 离场的全部交易（含盈利交易）；确认只计离场日前已经确认，故与任务书的 140 笔统计口径一致。下表触及 EMA9 指前收 EMA9 × 0.99，硬止损指入场初始 stop；最低价无法证明触及发生在盘中先后顺序。','', '|版本|全部笔数 / 盈亏|已确认笔数 / 盈亏|已确认且最低触及初始硬止损|已确认且最低触及 EMA9 线|','|---|---:|---:|---:|---:|']
for name,account in sets.items():
    ts=[t for t in account['trades'] if t['entry'].startswith('2025') and t['why']=='close_stop']
    cs=[t for t in ts if t.get('confirmed_day') and t['confirmed_day']<t['exit']]
    hard=sum(float(a['low'][di[t['exit']],ci[t['code']]])<=t['stop'] for t in cs)
    ma=sum(float(a['low'][di[t['exit']],ci[t['code']]])<=emas(ci[t['code']])[0][di[t['exit']]-1]*.99 for t in cs)
    lines.append(f"|{name}|{len(ts)} / {sum(t['pnl'] for t in ts):+.3f}|{len(cs)} / {sum(t['pnl'] for t in cs):+.3f}|{hard}|{ma}|")
lines += ['', '盈利前十按离场年份和账本绝对盈亏排序；峰值按每日收盘复原现金流与仓位，含已实现减仓、费用，回吐为峰值减最终盈亏，以初始账户净值为单位。','', '|版本|离场年|代码|入场|离场|峰值盈亏|回吐|最终盈亏|原因|','|---|---|---|---|---|---:|---:|---:|---|']
def peak_profit(t):
    j=ci[t['code']]; side=t['side']; n=0.; cash=0.; peak=0.
    byday=defaultdict(list)
    for e in t['executions']:
        if e['action'] != 'end': byday[e['time']].append(e)
    for d in range(di[t['entry']],di[t['exit']]+1):
        for e in byday[days[d]]:
            opening=e['action'] in ('entry','add'); shares=e['shares']; price=e['price']
            n += shares if opening else -shares
            cost=rules['rules']['buy_cost' if (side>0)==opening else 'sell_cost']
            cash += (-side if opening else side)*shares*price-shares*price*cost
        close=float(a['close'][d,j])
        if np.isfinite(close): peak=max(peak,cash+side*n*close)
    return peak

for name,account in sets.items():
    for year in ('2024','2025'):
        ts=sorted((t for t in account['trades'] if t['exit'].startswith(year)),key=lambda t:t['pnl'],reverse=True)[:10]
        for t in ts:
            peak=peak_profit(t)
            lines.append(f"|{name}|{year}|{t['code']}|{t['entry']}|{t['exit']}|{peak:+.4f}|{peak-t['pnl']:+.4f}|{t['pnl']:+.4f}|{t['why']}|")
(HERE/'DIAGNOSIS_CN.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
