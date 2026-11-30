"""JS1 opt-in supply, probe sizing and causal retry adapter for the existing engine."""
from collections import Counter
from dataclasses import replace
import gc
import math
import csv
import mmap
import os
import re
from pathlib import Path
import resource
import shutil
import time

import numpy as np

from studies.martin_luk.flow import r041_run as U, js1_scores, js_regime
from studies.trader_replication.execution import prior_close_row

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
    daily=6,open=15,gross=2.8,stop_mode='e6c',stop_pct=.025,stop_adr=.35,
    retry_days=20,retry_max=3,cooldown=1,retry_trend=True,retry_boost=0.,
    trail='e9',trail_days=1,trims=(3,5),trim_frac=.15,climax=False,position_trim=False,
    short_k=2,short_shape=0,short_risk=.003,short_cap=.20,short_days=5,
    short_trim_day=1,short_trim_frac=.5)
DEFAULT.update(js_regime.DEFAULTS)
DEFAULT['regime_enabled']=False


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
    index=selection_indexes(snap)
    Q.write('work/selection-index-info.json',dict(end=snap['end'],indexes={code:dict(
        selection_sha256=Q.digest({k:np.asarray(v).tolist() for k,v in values.items()}),
        finite_close_rows=int(np.isfinite(values['close']).sum())) for code,values in index.items()}))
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
        cap1=CAPACITY/'studies/martin_luk/flow/rounds/CAP1'
        extra=np.load(cap1/'work/features.npy',mmap_mode='r')
        names=Q.read(cap1/'inputs.json')['extra_names']
        features={k:extra[names.index(k)] for k in ('cap_state','cap_cluster_strength','cap_cluster_days')}
        membership=np.load(cap1/'work/membership.npy',mmap_mode='r')
        context['regime_cache']=js_regime.prepare(A,features,membership,indexes=index)
    print('setup',resources(),flush=True)
    return context


def selection_indexes(snap):
    """Use the R036 byte-range approach; decode only 2023--2025 benchmark rows."""
    result={};days=snap['calendar']
    for code in ('QQQ','IWM'):
        path=R.P.ROOT/('data/martin-luk-benchmarks-v1/US.'+code+'.csv')
        rows=[]
        with path.open('rb') as stream,mmap.mmap(stream.fileno(),0,access=mmap.ACCESS_READ) as data:
            header=data[:data.find(b'\n')].decode().strip().split(',')
            for match in re.finditer(rb'(?m)^[^\n]*?202[345]-\d\d-\d\d',data):
                end=data.find(b'\n',match.start())
                row=dict(zip(header,next(csv.reader([data[match.start():end if end>=0 else len(data)].decode()]))))
                if row['time_key'][:10] in days:rows.append(row)
        byday={r['time_key'][:10]:r for r in rows}
        result[code]={k:np.array([float(byday[d][k]) if d in byday else np.nan for d in days])
                      for k in ('close','high','low')}
        high,low=result[code]['high'],result[code]['low']
        with np.errstate(all='ignore'):
            result[code]['adr']=R.E.screens.rolling((high/low-1)[:,None],20,'mean')[:,0]*100
    return result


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
        max_new_long=t['daily'],max_new_all=t['daily'],max_open=t['open'],max_gross=min(rules.max_gross,t['gross']),
        maintenance=min(rules.maintenance or .3,1/t['gross']),gross_cost=True,
        proof_risk=True,probe_hard_mult=1. if e6c else 0.,confirmed_close_stop=e6c,
        proof_add_signal='',proof_add_max=2,proof_risk_cap=0.,
        trail=t['trail'],trail_confirm_days=t['trail_days'],trims=tuple(t['trims']),trim_frac=t['trim_frac'],
        climax_exit=t['climax'],climax_min_days=10,climax_min_r=0.,position_trim=t['position_trim'],
        rotate_rmax_r=0.,rotate_below=0.,progressive_feedback='',stage_accelerator=False,
        short_max_days=t['short_days'],short_trim_day=t['short_trim_day'],short_trim_day_frac=t['short_trim_frac'],
        management_by_kind=short_management,intraday_kinds=('js1_pending','js1_pending_retry','s_js1'))


def ranked_names(previous, ids, bias, limit):
    ranks = np.full(len(ids), 10000, int)
    valid = ids < len(previous)
    ranks[valid] = previous[ids[valid]]
    ranks = ranks - np.nan_to_num(bias, nan=0., posinf=0., neginf=0.)
    if limit is not None and len(ids) > limit:
        if limit <= 0:
            return []
        cutoff = np.partition(ranks, limit-1)[limit-1]
        keep = ranks <= cutoff
        ids, ranks = ids[keep], ranks[keep]
    return ids[np.lexsort((ids, ranks))][:limit].tolist()


class Orders:
    def __init__(self,context,A,rules,t,fold,level,window,targets=None,regime=None):
        self.x,self.A,self.rules,self.t=context,A,rules,t
        self.fold,self.level,self.window,self.targets=fold,level,window,targets
        self.seen=0;self.watched={};self.chains=Counter();self.resolved={};self.stats=Counter()
        self.scores=context['recognition'][fold]['scores'][t['scorer']]
        self.basic=context['recognition'][fold]['basic']
        self.rank=context['recognition'][fold]['ranks'][t['scorer']]
        self.days=context['days'];self.codes=list(map(str,A['codes']))
        self.ci={c:j for j,c in enumerate(self.codes)}
        self.regime=regime
        self.current_day=0

    def theta(self,d,j=None):
        return self.regime.behavior(d,j,night=True) if self.regime else self.t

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

    def top(self,ids,d,limit=None):
        ids=np.asarray(list(ids) if isinstance(ids,set) else ids,dtype=int)
        bias=self.regime.rank_bias(d,ids,night=True) if self.regime else 0.
        return ranked_names(prior_close_row(self.rank,d),ids,bias,limit)

    def size(self,e,retry=False):
        e=list(e);e.extend([None]*max(0,10-len(e)))
        t=self.theta(self.current_day,e[1]);market=self.theta(self.current_day)
        e[8]=t['initial_cap'];e[9]=t['initial_risk']/market['initial_risk']
        if retry: e[5]+='_retry'
        return tuple(e)

    def close_order(self,d,j,rank,retry=False):
        A,t=self.A,self.theta(d,j);fill=float(A['close'][d,j])
        market=self.theta(d)
        if not t.get('long',True) or market.get('daily',1)<=0 or market.get('open',1)<=0:return None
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
            mask[self.top(ids,d,limit=5)]=True
        if t['V']:
            mask[list(self.x['native'][d])]=True
        ids=np.asarray(ids,dtype=int)
        return ids[mask[ids]].tolist()

    def pending(self,d,j,policy):
        if policy.kind=='ep':return U.O.pending(self.A,d,j,policy)
        if not policy.enabled or d<max(21,policy.n):return None
        previous,low,adr=(float(self.A[k][d-1,j]) for k in ('close','low','adr'))
        if not all(math.isfinite(v) and v>0 for v in (previous,low,adr)):return None
        if policy.kind=='breakout':
            if policy.n==1:level=float(self.A['high'][d-1,j])*(1+policy.epsilon)
            else:
                highs=np.asarray(self.A['high'][d-policy.n:d,j])
                if not np.isfinite(highs).all() or np.any(highs<=0):return None
                level=float(np.max(highs))*(1+policy.epsilon)
        else:
            level=float(self.A['e9' if policy.kind=='ema9' else 'e21'][d-1,j])*(1+policy.delta)
        if not math.isfinite(level) or level<=0:return None
        # Only EP resolution consumes volume_ok; other order kinds need no volume scan.
        return U.O.Pending(j,policy.kind,level,low,previous*adr/100,False)

    def morning(self,d,orders,positions,trades):
        if not self.active(d):return []
        self.current_day=d
        market=self.theta(d)
        if market.get('daily',1)<=0 or market.get('open',1)<=0:return []
        self.update(trades,d,True);result=[];t=self.t
        if self.level==0:
            for e in orders:
                if e[2]>=0:continue
                st=self.theta(d,e[1])
                if not st.get('short',True):continue
                fields=list(e);fields.extend([None]*max(0,10-len(fields)))
                fields[8]=t['short_cap'];fields[9]=t['short_risk']*st['initial_risk']/t['initial_risk']/self.theta(d)['initial_risk']
                result.append(tuple(fields))
        else:
            for e in self.x['shorts'][t['short_shape']][d][:t['short_k']]:
                if self.level==1 and self.codes[e[1]] not in self.x['names']:continue
                st=self.theta(d,e[1])
                if not st.get('short',True):continue
                fields=list(e);fields.extend([None]*max(0,10-len(fields)))
                fields[8]=t['short_cap'];fields[9]=t['short_risk']*st['initial_risk']/t['initial_risk']/self.theta(d)['initial_risk']
                result.append(tuple(fields))
        if not t['pending'] or t['supply']=='close':
            self.resolved.setdefault(d,[]).extend(result)
            return result
        retries=self.retries(d,positions,True)
        ids=[j for j in self.eligible(d,True) if self.retry_allowed(d,j,True)]
        names=self.top(ids,d,limit=max(1,round(t['breadth']*t['pending_fraction'])))
        names=list(dict.fromkeys(names+retries))
        pol=U.O.OrderPolicy(enabled=True,kind=t['pending_kind'],n=t['pending_n'],epsilon=t['pending_epsilon'],
            gap_adr=t['pending_gap_adr'],delta=t['pending_delta'],gap=t['pending_gap'],volume_ratio=t['pending_volume'],
            stop_mode='adr' if t['stop_mode']=='adr' else 'percent',stop_pct=t['stop_pct'],stop_adr=t['stop_adr'])
        for rank,j in enumerate(names):
            st=self.theta(d,j)
            if not st.get('long',True) or self.theta(d).get('daily',1)<=0:continue
            local=replace(pol,delta=pol.delta+st.get('pending_level',0.)*.01,
                          epsilon=max(0.,pol.epsilon+st.get('pending_level',0.)*.001),
                          stop_pct=st['stop_pct'],stop_adr=st['stop_adr'])
            plan=self.pending(d,j,local)
            if plan is None:continue
            e,reason=U.O.resolve(self.A,d,plan,local,self.rules,rank)
            self.stats[reason]+=1
            if e is not None:
                e=(*e[:5],'js1_pending',*e[6:])
                result.append(self.size(e,j in self.watched))
        self.resolved.setdefault(d,[]).extend(result)
        return result

    def close(self,d,orders,positions,trades):
        if not self.active(d):return []
        self.current_day=d
        # An exit that has already happened can block re-entry. Ranking still reads only the prior close.
        self.update(trades,d,False);t=self.t
        if t['supply']=='pending' or d==0:return []
        ids=list(self.eligible(d,True))
        if self.targets is None and t['V']:
            ids=list(set(ids)|{j for j in self.x['native'][d] if self.level!=1 or self.codes[j] in self.x['names']})
        primary=ids if self.targets is not None else self.shape(d,ids)
        retry=set(self.retries(d,positions,True))
        primary=[j for j in primary if self.retry_allowed(d,j,True) and
                 (j not in self.watched or L.E.D.buy_points(self.A,d,j))]
        # Retries require a fresh P/E; original family signals remain independently eligible.
        retry={j for j in retry if L.E.D.buy_points(self.A,d,j)}
        ranked=self.top(set(primary)|retry,d,limit=t['breadth']+13 if self.regime else None)
        if self.regime:
            # Bounded family and retry bonuses cannot move a name more than 13 ranks.
            ranked=ranked[:t['breadth']+13]
            yesterday=d-1
            A=self.A
            ranks=prior_close_row(self.rank,d)
            def family_priority(j):
                st=self.theta(d,j);bias=st.get('family_bias',{})
                if yesterday<1:return 0.
                k=yesterday
                c=float(A['close'][k,j])
                active={'P':c>A['high'][k-1,j],
                        'E':(A['low'][k,j]<=A['e9'][k,j]<c or A['low'][k,j]<=A['e21'][k,j]<c),
                        'EP':A['open'][k,j]>A['close'][k-1,j]*(1+self.t['ep_adr']*A['adr'][k-1,j]/100),
                        'V':j in self.x['native'][k],
                        'H':j<len(ranks) and ranks[j]<5,
                        'I':k>=2 and A['high'][k-1,j]<=A['high'][k-2,j] and A['low'][k-1,j]>=A['low'][k-2,j] and c>A['high'][k-1,j],
                        'N':c>self.x['highs'][self.t['n_days']][k,j]}
                return max((bias.get(family,0.) for family,v in active.items() if v and self.t[family]),default=0.)
            indexes={j:i for i,j in enumerate(ranked)}
            ranked.sort(key=lambda j:indexes[j]-5*family_priority(j)-t['retry_boost']*(j in retry))
        elif t['retry_boost']:
            scores=prior_close_row(self.scores,d)
            ranked.sort(key=lambda j:(-(float(scores[j]) if j<len(scores) and math.isfinite(scores[j]) else -1e9)
                                      -t['retry_boost']*(j in retry),self.codes[j]))
        result=[]
        for rank,j in enumerate(ranked[:t['breadth']]):
            e=self.close_order(d,j,rank,j in self.watched)
            if e is not None:result.append(e)
        self.resolved.setdefault(d,[]).extend(result)
        return result


def run(context,t=None,lev='L2.8',level=2,fold='2024',window=None,compact=True,train_mask=None):
    resources()
    if t is None or not t['enabled']:
        if level==0:
            return U.run_account(context,None,lev,level,window)[:5]
        ac,rules,book,elapsed=F.run_account(context,lev=lev,level=level,window=window)
        return ac,rules,book,elapsed,context['A']
    tick=time.perf_counter()
    ac,rules,gate,A,regime=R.E.evaluate_js1(context,t,lev,level,fold,window,compact,train_mask)
    if regime:
        ac['regime_report']=regime_report(context,A,ac,regime)
    return ac,rules,[gate.resolved.get(d,[]) for d in range(len(A['days']))],time.perf_counter()-tick,A



def execution_inputs(context,t,lev,level,fold,window,train_mask=None):
    if type(t['open']) is not int or not 1 <= t['open'] <= 15 or t['position_trim']:
        raise ValueError('JS1 requires at most 15 positions and no mechanical rebalancing')
    A=context['A'];source,meta,base,picks=context['sources']['U']
    rules=policy(base,context['cfg'],lev,t)
    A={k:v for k,v in A.items() if k not in ('_entry_rank','_acceleration_cache')}
    targets=None;book=[[] for _ in A['days']];meta={}
    if level==0:
        context=level_zero(context);A=context['A']
        rules=replace(rules,management_by_kind={**rules.management_by_kind,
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
    regime=None;dynamic=None
    if t.get('regime_enabled'):
        if train_mask is None:
            from .r041_search import windows
            spans=windows(fold)
            train_mask=np.array([any(lo<=day<=hi for lo,hi in spans) for day in context['days']])
        regime=context['regime_cache'].bind(t,train_mask)
        if '_regime_fit' in context:
            fit=context['_regime_fit']
            regime.train_counts=fit['train_counts'];regime.lambdas=fit['lambdas'];regime.table=fit['table']
        bystate=[policy(base,context['cfg'],lev,dict(st,open=max(1,st['open']),gross=max(1e-8,st['gross']))) for st in regime.table]
        def dynamic(d,j,kind):
            state=regime.state(d,j,night=True)
            current=bystate[state] if state!=255 else rules
            if kind and kind.startswith('s_'):
                return replace(current,**current.management_by_kind.get(kind,current.management_by_kind['s_js1']))
            return current
    gate=Orders(context,A,rules,t,fold,level,window,targets,regime)
    return A,book,rules,meta,gate,regime,dynamic

def regime_report(context,A,ac,regime):
    bystate={str(s):[] for s in range(regime.count)}
    ci={str(c):j for j,c in enumerate(A['codes'])}
    for trade in ac['trades']:
        s=str(regime.state(context['di'][trade['entry']],ci[trade['code']],night=True))
        if s in bystate:bystate[s].append(trade)
    result={};annual={}
    def summarize(trades):
        closed=[tr for tr in trades if tr['why']!='end']
        values=[tr['ret_invested'] for tr in closed]
        wins=[v for v in values if v>0];losses=[v for v in values if v<=0]
        return dict(entries=len(trades),closed=len(closed),win_rate=len(wins)/len(values) if values else None,
            mean_win=sum(wins)/len(wins) if wins else None,mean_loss=sum(losses)/len(losses) if losses else None)
    for s,trades in bystate.items():
        result[s]=summarize(trades)
        annual[s]={y:summarize([tr for tr in trades if tr['entry'].startswith(y)]) for y in Q.YEARS}
    return dict(behavior=result,train_counts=regime.train_counts.tolist(),shrinkage=regime.lambdas.tolist(),
        annual=annual,
        parameters=[{k:v for k,v in st.items() if not k.startswith('regime_')} for st in regime.table],
        segments=[dict(key=g['key'],state=regime.state(g['first'],ci[g['code']],night=True))
                  for g in context['snap']['legs'] if g['code'] in ci])


def level_zero(context):
    """Prune columns by the diagnostic pool only; level 2 never calls this."""
    if '_level_zero' in context:return context['_level_zero']
    A=context['A'];m=len(A['codes'])
    ids=np.array([j for j,c in enumerate(A['codes']) if str(c) in context['names']],int)
    def columns(v):
        if isinstance(v,np.ndarray) and v.ndim==2 and v.shape[1]==m:return v[:,ids]
        if isinstance(v,dict):return {k:columns(a) for k,a in v.items()}
        return v
    small=columns(A);small['codes']=A['codes'][ids]
    small=P.with_etf(small)
    local=dict(context,A=small,recognition=columns(context['recognition']))
    mapping={old:new for new,old in enumerate(ids)}
    local['native']=[{mapping[j]:e for j,e in row.items() if j in mapping} for row in context['native']]
    local['highs']={k:v[:,ids] for k,v in context['highs'].items()}
    local['v20']=context['v20'][:,ids]
    if len(small['codes'])>len(ids):
        for k,array in local['highs'].items():
            extra=np.full((len(array),1),np.nan,np.float32)
            extra[k:]=R.E.screens.rolling(small['high'][:,-1:],k,'max')[k-1:-1]
            local['highs'][k]=np.column_stack((array,extra))
        volume=small['_stage_panel']['volume'][:,-1:]
        extra=np.full((len(volume),1),np.nan,np.float32)
        extra[1:]=R.E.screens.rolling(volume,20,'mean')[:-1]
        local['v20']=np.column_stack((local['v20'],extra))
    if 'regime_cache' in context:
        raw=context['regime_cache'];values={}
        for key,array in vars(raw).items():
            if array.ndim!=2:values[key]=array;continue
            part=array[:,ids]
            if len(small['codes'])>len(ids):
                j=len(ids);score,extension=js_regime.stage(*(small[k][:,j] for k in ('close','high','low','adr')),
                    *(small[k][:,j] for k in ('e9','e21','e50')))
                part=np.column_stack((part,extension if key.endswith('extension') else score))
            values[key]=part
        local['regime_cache']=js_regime.RegimeCache(**values)
    # TQQQ has no recognition score in the frozen equity pool, as in the full route.
    context['_level_zero']=local
    return local
