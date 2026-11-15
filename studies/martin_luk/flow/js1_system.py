"""JS1 opt-in supply, probe sizing and causal retry adapter for the existing engine."""
from collections import Counter
from dataclasses import replace
import gc
import math
import os
from pathlib import Path
import resource
import shutil
import time

import numpy as np

from studies.martin_luk.flow import r041_run as U, js1_scores

Q,F,P,R,L = U.Q,U.F,U.P,U.R,U.L
OUT = P.FLOW/'rounds/JS1'
CAPACITY = Path('/opt/opend-us-options/.claude/worktrees/capacity')
FAMILIES = ('V','H','P','E','EP','I','N')
DEFAULT = dict(enabled=False, scorer='likelihood', supply='union', breadth=20,
    V=True,H=True,P=True,E=True,EP=True,I=True,N=True,n_days=10,ep_adr=1.,ep_volume=1.5,
    pending=True,pending_kind='breakout',pending_n=1,pending_epsilon=0.,pending_gap_adr=1.,
    pending_delta=0.,pending_gap=.10,pending_volume=1.,pending_fraction=.5,
    initial_risk=.0025,initial_cap=.05,target=.30,confirm_r=1.,confirm_days=1,
    confirm_position=.5,add_steps=2,add_spacing_r=1.,budget_mult=2.,trial_pool=.02,
    daily=6,open=25,gross=2.8,stop_mode='e6c',stop_pct=.025,stop_adr=.35,
    retry_days=20,retry_max=3,cooldown=1,retry_trend=True,retry_boost=0.,
    trail='e9',trail_days=1,trims=(3,5),trim_frac=.15,climax=False,position_trim=False,
    short_k=2,short_shape=0,short_risk=.003,short_cap=.20,short_days=5,
    short_trim_day=1,short_trim_frac=.5)


def resources():
    if os.environ.get('RFLOW_SELECTION_ONLY')!='1':
        raise RuntimeError('RFLOW_SELECTION_ONLY=1 is mandatory')
    if shutil.disk_usage(OUT).free < 2*1024**3:
        raise RuntimeError('Disk below 2 GiB; stop')
    size = sum(p.stat().st_size for p in OUT.rglob('*') if p.is_file())
    if size >= 300_000_000:
        raise RuntimeError('JS1 output budget exhausted')
    return dict(bytes=size,rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)


def setup(scoring=True):
    resources(); Q.OUT=OUT; OUT.mkdir(exist_ok=True)
    directory,snap = Q.INPUT.inputs()
    cap = CAPACITY/'studies/martin_luk/flow/rounds'
    Q.guard(directory,tuple(p.resolve() for p in (cap/'CAP1/work',cap/'CAP2/work',OUT/'work')))
    assert snap['end']==max(snap['calendar'])=='2025-12-31'
    pins=Q.read(P.FLOW/'rounds/R036_EXEC/preflight.json')['frozen_inputs']
    for name,value in pins.items():
        assert Q.sha(directory/name)==value,name
    Q.LEDGER_ALLOWED=True
    try: rows,ledger_sha=P.ledger()
    finally: Q.LEDGER_ALLOWED=False
    cfg=R.profile.load(P.FLOW,selection_only=True)
    A=R.E.market(snap)
    context=dict(A=A,snap=snap,cfg=cfg,rows=rows,pins=pins,ledger_sha=ledger_sha,
                 sources=L.books(A,snap,cfg,'L2.8'),flow=P.FLOW)
    context['names']={'US.'+r['ticker'] for r in rows}|{g['code'] for g in snap['legs']}
    if scoring:
        cache=OUT/'work/recognition.npz'
        if cache.exists():
            with np.load(cache) as saved:
                context['recognition']={fold:dict(basic=saved[fold+'-basic'],scores={
                    k:saved[fold+'-'+k] for k in ('likelihood','C063','CAP2_L010')})
                    for fold in ('2024','2025','cluster')}
        else:
            context['recognition']=js1_scores.build(context,CAPACITY,Q.read)
            cache.parent.mkdir(exist_ok=True)
            arrays={fold+'-basic':v['basic'] for fold,v in context['recognition'].items()}
            arrays.update({fold+'-'+k:a for fold,v in context['recognition'].items() for k,a in v['scores'].items()})
            np.savez_compressed(cache,**arrays)
        prepare(context)
    print('setup',resources(),flush=True)
    return context


def prepare(context):
    A=context['A']; n,m=A['close'].shape
    days=list(map(str,A['days'])); context['days']=days
    context['codes']=list(map(str,A['codes'])); context['ci']={c:j for j,c in enumerate(context['codes'])}
    context['di']={d:i for i,d in enumerate(days)}
    for fold in context['recognition'].values():
        fold['ranks']={}
        for name,scores in fold['scores'].items():
            ranks=np.empty(scores.shape,np.uint16)
            for d in range(n):
                ranks[d,np.argsort(-scores[d],kind='stable')]=np.arange(m,dtype=np.uint16)
            fold['ranks'][name]=ranks
    context['native']=[{e[1]:e for e in row if e[2]>0} for row in context['sources']['v5'][0]]
    # All shape data are causal and small: rolling maxima are computed per column block.
    context['highs']={k:np.full((n,m),np.nan,np.float32) for k in (1,2,5,10,20)}
    for k,array in context['highs'].items():
        for start in range(0,m,64):
            part=slice(start,start+64)
            array[k:,part]=R.E.screens.rolling(np.asarray(A['high'][:,part],float),k,'max')[k-1:-1]
    context['v20']=np.full((n,m),np.nan,np.float32)
    for start in range(0,m,64):
        part=slice(start,start+64)
        context['v20'][1:,part]=R.E.screens.rolling(np.asarray(A['_stage_panel']['volume'][:,part],float),20,'mean')[:-1]
    raw=np.load(Path(context['snap']['panel'])/'raw_close.npy',mmap_mode='r')
    # Three preregistered short shape recipes; no per-trial full-panel rebuilding.
    context['shorts']={}
    c,h,l=A['close'],A['high'],A['low']
    to20=np.full((n,m),np.nan,np.float32)
    for start in range(0,m,64):
        part=slice(start,start+64)
        to20[:,part]=R.E.screens.rolling(np.asarray(A['_stage_panel']['turnover'][:,part],float),20,'mean')
    for shape,(line,memory,price,money,adrmin) in enumerate((('e21',40,5.,100e6,4.),('e21',60,2.,50e6,3.),('e50',40,5.,100e6,4.))):
        book=[[] for _ in days]; recent=np.zeros(m,int)
        for d in range(22,n):
            if days[d][:4] not in Q.YEARS: continue
            pool=(raw[d-1]>=price)&(to20[d-1]>=money)&(A['adr'][d-1]>=adrmin)
            momentum=c[d-1]/c[d-22]-1
            good=np.isfinite(momentum)&pool
            if good.any():
                recent[good & (momentum>=np.quantile(momentum[good],.90))]=d-1
            ema=A[line]; level=ema[d-1]
            armed=pool&(recent>0)&(d-recent<=memory)&(c[d-1]<level)&(level<ema[d-2])
            ids=np.flatnonzero(armed & np.isfinite(A['open'][d]) & (l[d]<=level))
            ids=sorted(ids,key=lambda j:(-float(to20[d-1,j]),context['codes'][j]))[:8]
            for rank,j in enumerate(ids):
                fill=min(float(A['open'][d,j]),float(level[j]))
                width=max(.01,min(.05,float(A['adr'][d-1,j])/200))
                stop=fill*(1+width)
                if fill<=0 or not math.isfinite(stop): continue
                book[d].append(((1,rank),int(j),-1,fill,stop,'s_js1',stop if float(h[d,j])>=stop else None))
        context['shorts'][shape]=book
    del raw,to20
    gc.collect()


def policy(base,cfg,lev,t):
    rules=R.capital.candidate_rules(L.X.policy(base,'PE'),cfg['capital'],lev)
    e6c=t['stop_mode']=='e6c'
    short_management={'s_js1':dict(trail='e9',stop_ema_only=False,stop_ema_buffer=-1.,
                                 arm_trail_on_entry=False,max_position=t['short_cap'])}
    return replace(rules,joint_search=True,trial_pool_risk=t['trial_pool'],
        joint_confirm_r=t['confirm_r'],joint_confirm_days=t['confirm_days'],
        joint_confirm_position=t['confirm_position'],joint_add_steps=t['add_steps'],
        joint_add_spacing_r=t['add_spacing_r'],joint_budget_mult=t['budget_mult'],
        risk=t['initial_risk'],risk_scale='',max_position=t['target'],winner_target_weight=t['target'],
        max_new_long=t['daily'],max_new_all=0,max_open=t['open'],max_gross=min(rules.max_gross,t['gross']),
        maintenance=min(rules.maintenance or .3,1/t['gross']),gross_cost=True,
        proof_risk=True,probe_hard_mult=1. if e6c else 0.,confirmed_close_stop=e6c,
        proof_add_signal='',proof_add_max=2,proof_risk_cap=0.,
        trail=t['trail'],trail_confirm_days=t['trail_days'],trims=tuple(t['trims']),trim_frac=t['trim_frac'],
        climax_exit=t['climax'],climax_min_days=10,climax_min_r=0.,position_trim=t['position_trim'],
        rotate_rmax_r=0.,rotate_below=0.,progressive_feedback='',stage_accelerator=False,
        short_max_days=t['short_days'],short_trim_day=t['short_trim_day'],short_trim_day_frac=t['short_trim_frac'],
        management_by_kind=short_management,intraday_kinds=('js1_pending','js1_pending_retry','s_js1'))


class Orders:
    def __init__(self,context,A,rules,t,fold,level,window,targets=None):
        self.x,self.A,self.rules,self.t=context,A,rules,t
        self.fold,self.level,self.window,self.targets=fold,level,window,targets
        self.seen=0;self.watched={};self.chains=Counter();self.resolved={};self.stats=Counter()
        self.scores=context['recognition'][fold]['scores'][t['scorer']]
        self.basic=context['recognition'][fold]['basic']
        self.rank=context['recognition'][fold]['ranks'][t['scorer']]
        self.days=context['days'];self.codes=list(map(str,A['codes']))
        self.ci={c:j for j,c in enumerate(self.codes)}

    def active(self,d):
        return self.window is None or self.window[0]<=self.days[d]<=self.window[1]

    def update(self,trades,d,night):
        while self.seen<len(trades):
            tr=trades[self.seen]
            if night and tr['exit']>=self.days[d]: break
            self.seen+=1
            if tr['side']<0: continue
            j=self.ci[tr['code']]
            self.chains[j]=self.chains[j]+1 if tr['kind'].endswith('retry') else 0
            self.watched.pop(j,None)
            if tr['why'] in L.STOPS|{'stop_day0'}:
                self.watched[j]=self.x['di'][tr['exit']]

    def retries(self,d,positions,night):
        ids=[];t=self.t;k=d-1 if night else d
        for j,stopped in list(self.watched.items()):
            age=d-stopped
            if age>t['retry_days']:
                del self.watched[j];self.chains.pop(j,None);continue
            if j in positions or age<t['cooldown'] or (t['retry_max'] and self.chains[j]>=t['retry_max']): continue
            if t['retry_trend'] and not self.A['e9'][k,j]>self.A['e21'][k,j]: continue
            ids.append(j)
        return ids

    def retry_allowed(self,d,j,night=False):
        if j not in self.watched:return True
        age=d-self.watched[j];t=self.t;k=d-1 if night else d
        if age>t['retry_days']:return True
        return (age>=t['cooldown'] and (not t['retry_max'] or self.chains[j]<t['retry_max']) and
                (not t['retry_trend'] or self.A['e9'][k,j]>self.A['e21'][k,j]))

    def eligible(self,d,night=False):
        k=d-1 if night else d
        if self.targets is not None:
            return list(dict.fromkeys(self.targets.get(d,[])))
        ids=np.flatnonzero(self.basic[k])
        if self.level==1:
            ids=np.array([j for j in ids if self.codes[j] in self.x['names']],int)
        return ids

    def top(self,ids,d,night=False):
        k=d-1 if night else d
        return sorted(set(ids),key=lambda j:(int(self.rank[k,j]) if j<self.rank.shape[1] else 10000,self.codes[j]))

    def size(self,e,retry=False):
        e=list(e);e.extend([None]*max(0,10-len(e)))
        e[8]=self.t['initial_cap'];e[9]=1.
        if retry: e[5]+='_retry'
        return tuple(e)

    def close_order(self,d,j,rank,retry=False):
        A,t=self.A,self.t;fill=float(A['close'][d,j])
        if not math.isfinite(fill) or fill<=0:return None
        if t['stop_mode']=='e6c':
            adr=float(A['adr'][d-1,j]);cap=min(.05,adr/200) if math.isfinite(adr) else .05
            width=max(.01,min(cap,abs(fill-float(A['low'][d,j]))/fill))
            stop=fill*(1-width);day_exit=None
        elif t['stop_mode']=='prior_low':
            stop=max(float(A['low'][d-1,j]),fill*(1-t['stop_pct']));day_exit=stop if float(A['low'][d,j])<=stop else None
        else:
            stop=fill-t['stop_adr']*float(A['close'][d-1,j])*float(A['adr'][d-1,j])/100
            day_exit=stop if float(A['low'][d,j])<=stop else None
        if not 0<stop<fill:return None
        return self.size(((0,(rank,d,self.codes[j])),j,1,fill,stop,'js1_close',day_exit),retry)

    def shape(self,d,ids):
        A,t=self.A,self.t;c=A['close'][d];h=A['high'];l=A['low'];o=A['open'][d]
        mask=np.zeros(len(c),bool)
        if t['P']:mask|=c>h[d-1]
        if t['E']:mask|=((l[d]<=A['e9'][d])&(c>A['e9'][d]))|((l[d]<=A['e21'][d])&(c>A['e21'][d]))
        if t['I'] and d>=2:mask|=(h[d-1]<=h[d-2])&(l[d-1]>=l[d-2])&(c>h[d-1])
        if t['N']:mask|=c>self.x['highs'][t['n_days']][d]
        if t['EP']:
            with np.errstate(all='ignore'):
                mask|=(o/A['close'][d-1]-1>=t['ep_adr']*A['adr'][d-1]/100)&(c>=o)&(
                    A['_stage_panel']['volume'][d]>=t['ep_volume']*self.x['v20'][d])
        if t['H']:
            mask[self.top(ids,d)[:5]]=True
        if t['V']:
            mask[list(self.x['native'][d])]=True
        return [j for j in ids if mask[j]]

    def morning(self,d,orders,positions,trades):
        if not self.active(d):return []
        self.update(trades,d,True);result=[];t=self.t
        if self.level==0:
            result=[e for e in orders if e[2]<0]
        else:
            for e in self.x['shorts'][t['short_shape']][d][:t['short_k']]:
                if self.level==1 and self.codes[e[1]] not in self.x['names']:continue
                fields=list(e);fields.extend([None]*max(0,10-len(fields)))
                fields[8]=t['short_cap'];fields[9]=t['short_risk']/self.rules.risk
                result.append(tuple(fields))
        if not t['pending'] or t['supply']=='close':
            self.resolved.setdefault(d,[]).extend(result)
            return result
        retries=self.retries(d,positions,True)
        ids=[j for j in self.eligible(d,True) if self.retry_allowed(d,j,True)]
        names=self.top(ids,d,True)[:max(1,round(t['breadth']*t['pending_fraction']))]
        names=list(dict.fromkeys(names+retries))
        pol=U.O.OrderPolicy(enabled=True,kind=t['pending_kind'],n=t['pending_n'],epsilon=t['pending_epsilon'],
            gap_adr=t['pending_gap_adr'],delta=t['pending_delta'],gap=t['pending_gap'],volume_ratio=t['pending_volume'],
            stop_mode='adr' if t['stop_mode']=='adr' else 'percent',stop_pct=t['stop_pct'],stop_adr=t['stop_adr'])
        for rank,j in enumerate(names):
            plan=U.O.pending(self.A,d,j,pol)
            if plan is None:continue
            e,reason=U.O.resolve(self.A,d,plan,pol,self.rules,rank)
            self.stats[reason]+=1
            if e is not None:
                e=(*e[:5],'js1_pending',*e[6:])
                result.append(self.size(e,j in self.watched))
        self.resolved.setdefault(d,[]).extend(result)
        return result

    def close(self,d,orders,positions,trades):
        if not self.active(d):return []
        self.update(trades,d,False);t=self.t
        if t['supply']=='pending':return []
        ids=list(self.eligible(d))
        if self.targets is None and t['V']:
            ids=list(set(ids)|{j for j in self.x['native'][d] if self.level!=1 or self.codes[j] in self.x['names']})
        primary=ids if self.targets is not None else self.shape(d,ids)
        retry=set(self.retries(d,positions,False))
        primary=[j for j in primary if self.retry_allowed(d,j) and
                 (j not in self.watched or L.E.D.buy_points(self.A,d,j))]
        # Retries require a fresh P/E; original family signals remain independently eligible.
        retry={j for j in retry if L.E.D.buy_points(self.A,d,j)}
        ranked=self.top(set(primary)|retry,d)
        if t['retry_boost']:
            ranked.sort(key=lambda j:(-(float(self.scores[d,j]) if j<self.scores.shape[1] and math.isfinite(self.scores[d,j]) else -1e9)-t['retry_boost']*(j in retry),self.codes[j]))
        result=[]
        for rank,j in enumerate(ranked[:t['breadth']]):
            e=self.close_order(d,j,rank,j in self.watched)
            if e is not None:result.append(e)
        self.resolved.setdefault(d,[]).extend(result)
        return result


def run(context,t=None,lev='L2.8',level=2,fold='2024',window=None,compact=True):
    resources()
    if t is None or not t['enabled']:
        if level==0:
            return U.run_account(context,None,lev,level,window)[:5]
        ac,rules,book,elapsed=F.run_account(context,lev=lev,level=level,window=window)
        return ac,rules,book,elapsed,context['A']
    A=context['A'];source,meta,base,picks=context['sources']['U']
    rules=policy(base,context['cfg'],lev,t)
    A={k:v for k,v in A.items() if k not in ('_entry_rank','_acceleration_cache')}
    targets=None;book=[[] for _ in A['days']];meta={}
    if level==0:
        A=P.with_etf(A);rules=replace(rules,management_by_kind={**rules.management_by_kind,
            's_r036_close':rules.management_by_kind['s_js1']})
        targets={}
        ci={str(c):j for j,c in enumerate(A['codes'])}
        for g in context['snap']['legs']:targets.setdefault(g['first'],[]).append(ci[g['code']])
        for row in context['rows']:
            if not row['entry_date']:continue
            d=context['di'][row['entry_date']];j=ci.get('US.'+row['ticker'])
            if j is None:continue
            if row['side']=='long':targets.setdefault(d,[]).append(j)
            else:book[d].append(P.forced(A,row['entry_date'],'US.'+row['ticker'],-1))
    gate=Orders(context,A,rules,t,fold,level,window,targets)
    tick=time.perf_counter()
    ac,_=R.E.simulate(A,book,rules,meta,window[1] if window else context['snap']['end'],
        day_book_filter=gate.morning,close_book_filter=gate.close,conservative_close_day0=True,compact_attempts=compact)
    return ac,rules,[gate.resolved.get(d,[]) for d in range(len(book))],time.perf_counter()-tick,A
