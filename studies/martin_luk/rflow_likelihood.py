"""Fold-local preference likelihoods and same-close orders for R028."""
import json
import mmap
from pathlib import Path

import numpy as np
from studies.martin_luk import rflow_bands as B
from studies.martin_luk import ie47_e1 as IE
from studies.trader_replication import standard_indicators as SI

INDICATORS = IE.INDICATORS + ('perf1_pct', 'perf21_pct', 'perf63_pct', 'ext_ema9_adr',
    'ext_ema21_adr', 'ext_ema50_adr', 'from_high252_pct', 'from_high20_pct', 'rvol20',
    'close_pos', 'dollar_vol20_M', 'adr20_pct', 'gap_today_adr', 'over_prior_high_adr',
    'contract3_adr', 'range_today_adr', 'lod_stop_pct', 'new_high252')
NAMES = tuple(dict.fromkeys(INDICATORS + ('price', 'adr_prior_pct', 'adr_full_pct',
    'money_prior_M', 'rvol_prior20', 'day_gain_adr', 'ema10_distance_adr',
    'ema21_distance_adr', 'return60_pct', 'best_prior60_gain_pct', 'h4_history',
    'option_volume', 'low20_lift') + tuple(f'drawdown{n}_adr' for n in (5,10,20,60))))

FIELDS = NAMES + ('basic', 'adr_complete', 'money_complete')
FI = {n: i for i, n in enumerate(FIELDS)}
VIEWS = [(n, offset) for offset in (0, -1) for n in NAMES]
MODES = {'L1': (10, 3, False), 'L2': (5, 3, False), 'L3': (10, 3, True),
         'L4': (10, 5, False)}
ALIASES = {'adr_prior_pct': 'adr20_pct', 'adr_full_pct': 'adr20_pct',
           'money_prior_M': 'dollar_vol20_M', 'rvol_prior20': 'rvol20',
           'ema21_distance_adr': 'ext_ema21_adr'}


def average_ranks(x):
    _, inverse, counts = np.unique(x, return_inverse=True, return_counts=True)
    return (np.cumsum(counts)-1-(counts-1)/2)[inverse]


def curve(market, his, bins):
    market = np.asarray(market); his = np.asarray(his)
    market = market[np.isfinite(market)]; his = his[np.isfinite(his)]
    if not len(market) or not len(his):
        return None
    edges = np.unique(np.quantile(market, np.arange(1, bins)/bins, method='inverted_cdf'))
    edges = edges[(edges >= market.min()) & (edges < market.max())]
    # Put a tie on its lower interval, with no empty bins.
    mc = np.bincount(np.searchsorted(edges, market, side='left'), minlength=len(edges)+1)
    hc = np.bincount(np.searchsorted(edges, his, side='left'), minlength=len(edges)+1)
    freq = mc/mc.sum()
    ratio = ((hc+1)/(hc.sum()+len(hc)))/freq
    peak = int(np.argmax(ratio))
    preference = '头部' if peak >= .75*len(ratio) else '尾部' if peak < .25*len(ratio) else '中段'
    return dict(edges=edges.tolist(), market=mc.tolist(), his=hc.tolist(), ratio=ratio.tolist(),
                tv=float(abs(hc/hc.sum()-freq).sum()/2), preference=preference,
                his_n=len(his), market_n=len(market))


def fit(market, his, bins):
    curves = [curve(market[:, i], his[:, i], 10) for i in range(market.shape[1])]
    order = sorted((i for i,c in enumerate(curves) if c), key=lambda i: (-curves[i]['tv'], i))
    chosen, rejected = [], []
    for i in order:
        name, _ = VIEWS[i]
        conflict = None
        for j in chosen:
            other, _ = VIEWS[j]
            if ALIASES.get(name, name) == ALIASES.get(other, other):
                conflict = dict(with_index=j, reason='same_quantity')
                break
            valid = np.isfinite(market[:, i]) & np.isfinite(market[:, j])
            a, b = average_ranks(market[valid, i]), average_ranks(market[valid, j])
            if len(a) > 1 and a.std() > 0 and b.std() > 0:
                rho = float(np.corrcoef(a,b)[0,1])
                if abs(rho) >= .9:
                    conflict = dict(with_index=j, reason='spearman', rho=rho)
                    break
        if conflict:
            rejected.append(dict(index=i, **conflict))
        else:
            chosen.append(i)
        if len(chosen) == 7:
            break
    models = [dict(name=VIEWS[i][0], offset=VIEWS[i][1], index=i,
                   selection_tv=curves[i]['tv'], **curve(market[:, i], his[:, i], bins)) for i in chosen]
    return dict(dimensions=models, rejected=rejected, tv_order=[dict(index=i, tv=curves[i]['tv']) for i in order])


def score_rows(today, prior, model):
    score = np.zeros(len(today))
    for c in model['dimensions']:
        x = (today if c['offset']==0 else prior)[:, FI[c['name']]]
        idx = np.searchsorted(c['edges'], x, side='left')
        score += np.where(np.isfinite(x), np.log(np.asarray(c['ratio'])[idx]), 0.)
    return score


def select(cube, days, codes, fitted, mode, fit_mode='crossfit'):
    bins, k, roster = MODES[mode]
    picks = {}
    for d in range(1,len(days)):
        year = str(days[d])[:4]
        if year not in ('2024','2025'): continue
        today, prior = cube[d], cube[d-1]
        mask = today[:, FI['basic']] == 1
        if roster:
            mask &= ((prior[:, FI['best_prior60_gain_pct']] >= 150) &
                     (prior[:, FI['adr_complete']] >= 4) & (prior[:, FI['money_complete']] >= 50))
        scores = score_rows(today, prior, fitted[fit_mode][year][str(bins)])
        ids = np.flatnonzero(mask)
        chosen = sorted(ids, key=lambda j: (-scores[j], codes[j]))[:k]
        picks[str(d)] = [codes[j] for j in chosen]
    return picks


def entry_book(A, picks, base=None):
    days, codes = list(map(str,A['days'])), list(map(str,A['codes']))
    ci = {c:j for j,c in enumerate(codes)}
    book, metadata = [[] for _ in days], {}
    for d in range(1,len(days)):
        for rank, code in enumerate(picks.get(days[d], [])):
            j=ci[code]
            fill, low, adr = float(A['close'][d,j]), float(A['low'][d,j]), float(A['adr'][d-1,j])
            if not np.isfinite([fill,low,adr]).all() or min(fill,low,adr)<=0: continue
            width=max(.01,(fill-low)/fill); cap=min(.05,adr/200)
            if width > cap+1e-12:
                if cap < .01: continue
                width=cap
            priority=(rank,d,code)
            book[d].append((priority,j,1,fill,fill*(1-width),'ie47_close_pdh',None,None,.30))
            metadata[code,days[d]]=dict(origin=days[d],observed=days[d],attempt=1)
    return book, metadata


def build_features(snapshot, work, reuse=None):
    """Build one stock at a time; only the explicitly pinned R027 cube is reused."""
    work=Path(work); path=work/'likelihood-features.npy'; pin=work/'likelihood-features.json'
    if path.exists():
        saved=json.loads(pin.read_text())
        if saved['code']!=B.sha(__file__) or B.sha(path)!=saved['sha256']:
            raise ValueError('likelihood cache identity differs')
        return np.load(path,mmap_mode='r')
    panel={n:np.load(Path(snapshot['panel'])/f'{n}.npy',mmap_mode='r') for n in
           ('days','codes','open','high','low','close','volume','turnover','raw_close')}
    panel={k:v if k=='codes' else v[:len(snapshot['calendar'])] for k,v in panel.items()}
    if list(map(str,panel['days'])) != snapshot['calendar']: raise ValueError('calendar differs')
    cube=np.lib.format.open_memmap(path,mode='w+',dtype='float32',shape=(*panel['close'].shape,len(FIELDS)))
    option=np.load(work/'band-options.npy',mmap_mode='r')
    reused=None
    if reuse:
        old, digest=reuse
        if B.sha(old)!=digest: raise ValueError('R027 feature hash differs')
        reused=np.load(old,mmap_mode='r')
    for j in range(panel['close'].shape[1]):
        arrays={k:np.asarray(panel[n][:,j],float) for k,n in
                (('o','open'),('h','high'),('l','low'),('c','close'),('v','volume'),('t','turnover'),('raw_c','raw_close'))}
        arrays['days']=snapshot['calendar']
        existing = ({n: np.asarray(reused[:,j,B.FI[n]],float) for n in B.FIELDS}
                    if reused is not None else None)
        values=stock_features(panel,j,np.asarray(snapshot['qqq']),existing)
        for name in FIELDS:
            if reused is not None and name in B.FI and name not in ('basic',):
                cube[:,j,FI[name]]=reused[:,j,B.FI[name]]
            elif name=='option_volume': cube[:,j,FI[name]]=option[:len(snapshot['calendar']),j]
            elif name!='h4_history': cube[:,j,FI[name]]=values[name]
        if j%128==0:
            cube.flush(); cube._mmap.madvise(mmap.MADV_DONTNEED)
            if reused is not None: reused._mmap.madvise(mmap.MADV_DONTNEED)
            print('likelihood features',j,flush=True)
    if reused is None:
        from studies import trader_data as TD
        cube[:,:,FI['h4_history']]=IE.history_panel(panel,TD.FolderDataset(snapshot['daily_support'],'us'))
    cube.flush();del cube
    pin.write_text(json.dumps(dict(code=B.sha(__file__),sha256=B.sha(path),end=snapshot['end'],
                                  reuse=reuse,shape=[len(snapshot['calendar']),len(panel['codes']),len(FIELDS)]))+'\n')
    return np.load(path,mmap_mode='r')


def stock_features(panel, j, qqq, existing=None):
    values=B.stock_features(panel,j,qqq) if existing is None else dict(existing)
    arrays={k:np.asarray(panel[n][:,j],float) for k,n in
            (('o','open'),('h','high'),('l','low'),('c','close'),('v','volume'),('t','turnover'))}
    arrays['days']=list(map(str,panel['days']))
    missing=tuple(n for n in INDICATORS if n not in values)
    if missing: values.update(SI.per_stock(arrays,qqq,names=missing))
    adr=values['adr_complete']; prior=SI.lag(adr); c=arrays['c']; h=arrays['h']
    values.update(adr_prior_pct=prior,adr_full_pct=adr,money_prior_M=SI.lag(values['money_complete']),
        rvol_prior20=SI.divide(arrays['v'],SI.lag(SI.roll(arrays['v'],20))),
        return60_pct=(SI.divide(c,SI.lag(c,60))-1)*100)
    for n in (5,10,20,60):
        values[f'drawdown{n}_adr']=SI.divide((SI.divide(SI.lag(SI.roll(h,n,'max')),c)-1)*100,prior)
    values['basic']=((SI.lag(values['price'])>=2)&(values['money_prior_M']>=10)&
        np.isfinite(c+h+arrays['l']+arrays['o']+arrays['v'])&(arrays['l']>0)&(arrays['v']>0))
    return values
