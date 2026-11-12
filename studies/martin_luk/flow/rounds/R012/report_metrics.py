import json, statistics as stats
from pathlib import Path
import numpy as np

root=Path('studies/martin_luk/flow/rounds/R012')
panel=Path('studies/martin_luk/flow/cache/inputs/06572acaaea28043f3edc32c9a9f66c481f0ea89faad2123004329db6f813fc4/selection-panel')
days=list(map(str,np.load(panel/'days.npy',mmap_mode='r')))
codes=list(map(str,np.load(panel/'codes.npy',mmap_mode='r')))
di={d:i for i,d in enumerate(days)}; ci={c:i for i,c in enumerate(codes)}
close=np.load(panel/'close.npy',mmap_mode='r'); high=np.load(panel/'high.npy',mmap_mode='r'); low=np.load(panel/'low.npy',mmap_mode='r')
cache={}
def extension(t):
    j=ci[t['code']]; d=di[t['entry']]; k=d-1
    if j not in cache:
        series=np.asarray(close[:,j],float); ema=np.full(len(series),np.nan); prev=np.nan
        for i,x in enumerate(series):
            if not np.isnan(x): prev=x if np.isnan(prev) else 2/22*x+20/22*prev
            ema[i]=prev
        cache[j]=ema
    if k<19: return None
    with np.errstate(all='ignore'):
        adr=np.mean(np.asarray(high[k-19:k+1,j],float)/np.asarray(low[k-19:k+1,j],float)-1)
    ema=cache[j][k]
    if not np.isfinite(adr) or adr<=0 or not np.isfinite(ema) or ema<=0: return None
    return (t['fill']/ema-1)/adr

def median(xs):
    xs=[float(x) for x in xs if x is not None and np.isfinite(x)]
    return stats.median(xs) if xs else None

def num(x): return '—' if x is None else f'{x:.2f}'
def pct(x): return '—' if x is None else f'{x*100:.2f}%'
def analysis(name,path):
    data=json.load(open(path))['candidate']; trades=data['trades']; c=data['curve']; ds=c['days']; es=c['equity']
    prev={day:es[i-1] if i else 1. for i,day in enumerate(ds)}
    peak=1.; dd=0.
    for v in es:
        peak=max(peak,v); dd=max(dd,1-v/peak)
    print(f'\n{name} 两年整体最大回撤 {pct(dd)}')
    for year in ('2024','2025'):
        a=[t for t in trades if t['side']==1 and t['entry'].startswith(year) and t['why']!='end']
        losses=[t for t in a if t['pnl']<0]; wins=[t for t in a if t['pnl']>0]; same=[t for t in a if t['entry']==t['exit']]
        position=median(t['fill']*t['executions'][0]['shares']/prev[t['entry']] for t in a)
        print(f"{year} 多头 {len(a)} 胜率 {pct(len(wins)/len(a) if a else None)}；亏损中位 {pct(median(t['ret'] for t in losses))} / {num(median(t['r'] for t in losses))}R；赢单平均 {pct(stats.mean(t['ret'] for t in wins) if wins else None)}；首次仓位 {pct(position)}；入场距前夜 EMA21 {num(median(extension(t) for t in a))} ADR；当日退出 {len(same)} 笔、总盈亏 {sum(t['pnl'] for t in same):+.4f} 初始权益")
    for start,end in [('2025-01','2025-04'),('2025-05','2025-10'),('2025-11','2025-12')]:
        ix=[i for i,d in enumerate(ds) if start<=d[:7]<=end]
        print(f'{start}–{end} 净值倍数 {es[ix[-1]]/(es[ix[0]-1] if ix[0] else 1):.4f}')

analysis('v4',Path('studies/martin_luk/flow/rounds/R004_DIAGNOSE/work/original-account.json'))
for name in ('X1','X2','X3','X4','X5'):
    analysis(name,root/'work'/f'selection-account-{name}.json')
