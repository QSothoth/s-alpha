"""Selection-only cached JS1 experiments; stdout is one JSON object per config."""
import argparse
import contextlib
import hashlib
import inspect
import json
import math
import multiprocessing as mp
from pathlib import Path
import pickle
import statistics
import sys
import time

import numpy as np

from studies.martin_luk.flow import js1_system as J, js_regime
from studies.trader_replication import funnel, systems
from studies.trader_replication.contract import Manifest, Timing
from studies.trader_replication.rflow.scoring import match_score

CACHE=J.OUT/'work/harness'
CONTEXT=None


def signatures():
    from . import js1_search as S
    paths={str(p) for p in S.input_paths()} | {J.Q.__file__,J.P.__file__,J.L.__file__,
        J.L.X.__file__,J.js1_scores.__file__,J.js1_scores.L.__file__,J.R.E.screens.__file__}
    directory,_=J.Q.INPUT.inputs()
    paths.update(str(p) for p in directory.rglob('*') if p.is_file())
    paths.update(str(J.R.P.ROOT/('data/martin-luk-benchmarks-v1/US.'+code+'.csv')) for code in ('QQQ','IWM'))
    result={str(p):(Path(p).stat().st_size,Path(p).stat().st_mtime_ns) for p in sorted(paths)}
    for obj in (J.setup,J.prepare,J.selection_indexes,js_regime.prepare,js_regime.stage,
                js_regime.RegimeCache,J.R.E.market,J.R.wf05_engine.Rules,build_cache):
        key=str(Path(inspect.getsourcefile(obj)).resolve())+'::'+obj.__qualname__
        result[key]=hashlib.sha256(inspect.getsource(obj).encode()).hexdigest()
    return result


def build_cache():
    """Run once in an isolated child, so its audit guard cannot block the pool."""
    with contextlib.redirect_stdout(sys.stderr):
        x=J.setup()
    CACHE.mkdir(parents=True,exist_ok=True)
    arrays={};identities={}
    class CachePickler(pickle.Pickler):
        def persistent_id(self,v):
            if not isinstance(v,np.ndarray):return None
            if id(v) in identities:return identities[id(v)]
            root=v
            while isinstance(root.base,np.memmap):root=root.base
            if isinstance(root,np.memmap) and v.flags.c_contiguous:
                offset=root.offset+v.__array_interface__['data'][0]-root.__array_interface__['data'][0]
                ref=('mmap',str(root.filename),v.dtype.str,v.shape,offset)
            else:
                key=str(len(arrays));arrays[key]=v;ref=('npz',key)
            identities[id(v)]=ref
            return ref
    with (CACHE/'context.pickle').open('wb') as stream:CachePickler(stream,protocol=5).dump(x)
    # Compressed derived arrays avoid duplicating the much larger frozen raw panel.
    np.savez_compressed(CACHE/'derived.npz',**arrays)
    manifest=dict(protocol=2,selection_end=x['snap']['end'],signatures=signatures(),
        files={p.name:J.Q.sha(p) for p in (CACHE/'context.pickle',CACHE/'derived.npz')},
        frozen_inputs=x['pins'],ledger_sha256=x['ledger_sha'],resources=J.resources())
    (CACHE/'manifest.json').write_text(json.dumps(manifest,sort_keys=True)+'\n')
    print('cache built',manifest['resources'],file=sys.stderr,flush=True)


def cache_manifest():
    manifest=J.Q.read(CACHE/'manifest.json')
    if manifest.get('protocol')!=2 or manifest.get('selection_end')!='2025-12-31':
        raise ValueError('Unsupported or non-selection cache')
    files=manifest.get('files')
    if not isinstance(files,dict) or set(files)!={'context.pickle','derived.npz'}:
        raise ValueError('Incomplete cache manifest')
    for name,digest in files.items():
        if not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid cache checksum')
        if not (CACHE/name).is_file():raise ValueError('Missing cache file: '+name)
    return manifest


def signatures_match(manifest, directory):
    # r040_fit is called at replay time and cannot change the cached features.
    recorded = {key: value for key, value in manifest['signatures'].items() if key != J.F.__file__}
    actual = json.loads(json.dumps(signatures()))
    if actual.keys() != recorded.keys():
        return False
    pins = {str(directory / name): digest for name, digest in manifest['frozen_inputs'].items()}
    return all(value == recorded[key] or (key in pins and J.Q.sha(key) == pins[key])
               for key, value in actual.items())



def cache_valid():
    try:
        manifest=cache_manifest()
        directory,_=J.Q.INPUT.inputs()
        return signatures_match(manifest,directory)
    except (OSError,ValueError,KeyError,TypeError):
        return False


def ensure_cache(force=False):
    J.resources()
    if not force and cache_valid():return
    child=mp.get_context('fork').Process(target=build_cache)
    child.start();child.join()
    if child.exitcode:raise RuntimeError('Selection cache build failed')


def load_context():
    global CONTEXT
    if CONTEXT is not None:return CONTEXT
    J.resources()
    directory,snap=J.Q.INPUT.inputs()
    cap=J.CAPACITY/'studies/martin_luk/flow/rounds'
    J.Q.OUT=J.OUT
    J.Q.guard(directory,tuple(p.resolve() for p in (cap/'CAP1/work',cap/'CAP2/work',J.OUT/'work')))
    manifest=cache_manifest()
    if not signatures_match(manifest,directory):
        raise ValueError('Stale cache; rebuild required')
    if manifest['selection_end']!=snap['end'] or snap['end']!='2025-12-31':
        raise ValueError('Cache must contain selection data only')
    if any(J.Q.sha(CACHE/name)!=digest for name,digest in manifest['files'].items()):
        raise ValueError('Cache integrity mismatch; rebuild required')
    loaded={}
    with np.load(CACHE/'derived.npz',allow_pickle=False) as saved:
        class CacheUnpickler(pickle.Unpickler):
            def persistent_load(self,ref):
                if ref not in loaded:
                    if ref[0]=='mmap':
                        _,path,dtype,shape,offset=ref
                        # Keep the mmap owner alive without memmap's per-index subclass overhead.
                        loaded[ref]=np.asarray(np.memmap(path,dtype=dtype,mode='r',shape=shape,offset=offset))
                    elif ref[0]=='npz':loaded[ref]=saved[ref[1]]
                    else:raise ValueError('Unknown cache reference')
                    loaded[ref].flags.writeable=False
                return loaded[ref]
        with (CACHE/'context.pickle').open('rb') as stream:CONTEXT=CacheUnpickler(stream).load()
    if max(CONTEXT['days'])!='2025-12-31' or any(d>'2025-12-31' for d in CONTEXT['days']):
        CONTEXT=None
        raise ValueError('Cache calendar outside selection years')
    return CONTEXT


def config(raw):
    """Partial config means opt in; explicit enabled=false selects frozen RU."""
    if not isinstance(raw,dict):raise ValueError('Configuration must be an object')
    raw=raw.get('theta',raw)
    defaults=dict(getattr(js_regime,'DEFAULTS',{}),**J.DEFAULT)
    if not isinstance(raw,dict) or set(raw)-set(defaults):raise ValueError('Unknown JS1 configuration key')
    t=dict(defaults,enabled=True);t.update(raw)
    for k,v in t.items():
        default=defaults[k]
        if isinstance(default,bool):ok=isinstance(v,bool)
        elif isinstance(default,int):ok=type(v) is int
        elif isinstance(default,float):ok=type(v) in (float,int) and math.isfinite(v)
        elif isinstance(default,str):ok=isinstance(v,str)
        elif isinstance(default,tuple):
            ok=isinstance(v,(list,tuple)) and all(type(n) in (int,float) and math.isfinite(n) for n in v)
            if ok:t[k]=tuple(v)
        else:ok=False
        if not ok:raise ValueError('Invalid configuration value: '+k)
    if t['enabled']:
        if not 1<=t['open']<=15 or t['position_trim']:raise ValueError('At most 15 positions; position_trim must be false')
        if t['scorer'] not in ('likelihood','C063','CAP2_L010') or t['supply'] not in ('close','union','pending'):
            raise ValueError('Unknown scorer or supply')
        if t['n_days'] not in (1,2,5,10,20) or t['short_shape'] not in (0,1,2):raise ValueError('Unsupported cached window/shape')
        if t['stop_mode'] not in ('e6c','prior_low','adr') or t['pending_kind'] not in ('breakout','ema9','ema21','ep') or t['trail'] not in ('e9','e21'):
            raise ValueError('Unsupported stop, pending order or trail')
        if not 1<=t['add_steps']<=3 or min(t['confirm_days'],t['trail_days'])<1 or not 0<=t['confirm_position']<=1:
            raise ValueError('Invalid confirmation or staged add')
        if min(t['confirm_r'],t['add_spacing_r'],t['retry_days'],t['retry_max'],t['short_k'],t['short_days'])<0 or t['pending_n']<1:
            raise ValueError('Negative threshold or retry limit')
        if t['regime_states'] not in (2,3,5) or min(t['regime_threshold'],t['regime_extension'],t['regime_strength'])<=0 or not 0<=t['regime_shrinkage']<=1:
            raise ValueError('Invalid regime partition or shrinkage')
        for key in js_regime.SPACE:
            if key.split('_')[1].isdigit() and not -1<=t[key]<=1:
                raise ValueError('State adjustment must be between -1 and 1: '+key)
        for k in ('initial_risk','initial_cap','target','trial_pool','short_risk','short_cap','stop_pct'):
            if not 0<t[k]<=1:raise ValueError('Fraction out of range: '+k)
        if not 1<=t['gross']<=2.8 or t['breadth']<1 or t['daily']<1 or t['cooldown']<1:
            raise ValueError('Invalid capital or admission limit')
    return t


# level 0: his tickets on his dates; 1: only his tickets (names from his whole ledger); 2: the frozen US universe
POOLS={0:(dict(id='his-ledger-tickets-and-dates',kind='hindsight'),dict(tickets=True,dates=True)),
       1:(dict(id='his-ledger-tickets',kind='hindsight'),dict(tickets=True,dates=False)),
       2:(dict(id='trader-data-v1/us',kind='frozen_universe'),dict(tickets=False,dates=False))}


def manifest(level,lev,years,x,theta,rules):
    """Declare each executable order path and the actual capital policy of the run."""
    pin=json.loads((Path(funnel.__file__).with_name('DATA_PIN.json')).read_text(encoding='utf-8'))
    pool,hints=POOLS[level]
    paths=[]
    if not theta['enabled']:
        # The frozen RU adapter predates the JS1 ranking contract.
        timing=Timing(signal_inputs='close',fill='close',proxy='preclose')
    else:
        if theta['supply']!='pending' or level==0:
            paths.append(Timing(**systems.CLOSE))
        if level>0 or (theta['pending'] and theta['supply']!='close'):
            paths.extend((Timing(**systems.OPEN),Timing(**systems.RESTING)))
        timing=paths[0] if len(paths)==1 else Timing(paths=tuple(paths))
    costs=systems.stock_costs(rules.buy_cost,rules.sell_cost,rules.margin_rate,rules.borrow_rate,rules.max_gross)
    sources=Path(J.__file__).read_bytes()+Path(J.R.wf05_engine.simulate.__code__.co_filename).read_bytes()
    return Manifest(trader='martin_luk',tool='js_harness',instrument='stock',pool=pool,hints=hints,
        data=dict(tag='trader-data-v1',digest=pin['trader-data-v1']['us']),
        period=(min(years)+'-01-01',max(years)+'-12-31'),timing=timing,
        ledger='selection-trades.csv@'+x['ledger_sha'][:16],costs=costs,
        code=hashlib.sha256(sources).hexdigest()[:16]).to_dict()


def summary(x,t,level=2,lev='L2.8',years=('2024','2025'),fold='2024'):
    start=time.perf_counter()
    window=None if tuple(years)==('2024','2025') else (min(years)+'-01-01',max(years)+'-12-31')
    ac,rules,book,seconds,A=J.run(x,t,lev,level,fold,window)
    legs=[g for g in x['snap']['legs'] if g['first_date'][:4] in years and
          (window is None or g['peak_date']<=window[1])]
    coverage=funnel.effective_coverage(A,ac,legs)
    bykey={r['key']:r for r in coverage}
    annual={};behavior={};eq=dict(zip(ac['curve']['days'],ac['curve']['equity']))
    for y in years:
        own=[tr for tr in ac['trades'] if tr['entry'].startswith(y)]
        stats=funnel.trade_stats(own,invested=True)
        before=[d for d in eq if d<y+'-01-01']
        initial=eq[max(before)] if before else 1.
        ending=eq[max(d for d in eq if d.startswith(y))]
        rows=[bykey[g['key']] for g in legs if g['first_date'].startswith(y)]
        annual[y]=dict(return_=ending/initial-1,segments=len(rows),
            effective_coverage=statistics.fmean(r['score'] for r in rows) if rows else None,
            payoff_invested=stats['payoff_invested'],win=stats['win'],
            short_share=sum(tr['side']<0 for tr in own)/len(own) if own else None)
        annual[y]['return']=annual[y].pop('return_')
        behavior[y]=dict(J.Q.behavior(A,ac,y),short_share=annual[y]['short_share'],holding_mean=stats['days'])
    score=match_score(dict(annual=annual),x['cfg'],years,standard='v4')
    report=ac.get('regime_report')
    if report:
        for s,row in report['behavior'].items():
            selected=[g for g in report['segments'] if str(g['state'])==s and g['key'] in bykey]
            row['segments']=len(selected)
            row['capture_count']=sum((bykey[g['key']]['capture'] or 0.)>=.5 for g in selected)
    return dict(score=score,capture_count=sum(r['capture'] is not None and r['capture']>=.5 for r in coverage),
        segment_count=len(legs),behavior=behavior,captures=bykey,account_sha256=J.Q.digest(ac),
        annual=annual,regime_report=report,manifest=manifest(level,lev,years,x,t,rules),
        replay_seconds=seconds,seconds=time.perf_counter()-start)


def evaluate(job):
    raw,levels,years,leverages,fold=job
    started=time.perf_counter();x=load_context();loaded=time.perf_counter()
    t=config(raw)
    profiles={lev:{str(k):summary(x,t,k,lev,years,fold) for k in levels} for lev in leverages}
    return dict(id=raw.get('id'),config=t,years=years,model_fold=fold,profiles=profiles,
        cache_load_seconds=loaded-started,seconds=time.perf_counter()-started,resources=J.resources())


def main():
    p=argparse.ArgumentParser(description=__doc__)
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument('--config',type=Path);group.add_argument('--batch',type=Path);group.add_argument('--build-cache',action='store_true')
    p.add_argument('--workers',type=int,choices=(1,2),default=1)
    p.add_argument('--levels',default='0,1,2');p.add_argument('--years',default='2024,2025')
    p.add_argument('--leverages',default='L2.8');p.add_argument('--model-fold',choices=('2024','2025','cluster'),default='2024')
    a=p.parse_args();J.resources()
    levels=tuple(map(int,a.levels.split(',')));years=tuple(a.years.split(','));levs=tuple(a.leverages.split(','))
    if not levels or set(levels)-{0,1,2}:p.error('levels must be 0,1,2')
    if years not in (('2024',),('2025',),('2024','2025')):p.error('only 2024 and 2025 are allowed')
    if set(levs)-{'L1','L2','L2.8'}:p.error('unknown leverage')
    # Read external configs before the data guard; computation remains offline and selection-only.
    stream=a.batch.open() if a.batch else None
    raw=json.loads(a.config.read_text()) if a.config else None
    if raw is not None:config(raw)
    ensure_cache(force=a.build_cache)
    if a.build_cache:
        print(json.dumps(dict(cache=str(CACHE),valid=cache_valid())));return
    def jobs():
        for row in (json.loads(line) for line in stream if line.strip()) if stream else (raw,):
            yield (row,levels,years,levs,a.model_fold)
    if a.workers==2:
        with mp.get_context('fork').Pool(2) as pool:
            for result in pool.imap(evaluate,jobs(),chunksize=1):print(json.dumps(result,allow_nan=False,separators=(',',':')),flush=True)
    else:
        for job in jobs():print(json.dumps(evaluate(job),allow_nan=False,separators=(',',':')),flush=True)
    if stream:stream.close()


if __name__=='__main__':main()
