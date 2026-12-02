"""One-shot W41 validation, deterministic pruning and raw prefix audit."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import os
import fcntl
import re
from pathlib import Path
import resource
import time

import numpy as np

import w41_data as w
import w41_signals as s
import w41_system as system
import w41_r3 as r
from signal_verify_v2 import adjusted_wilson_z
import w41_discovery_proto as proto
from heavy_compute_lock import heavy_compute_lock

LEDGER = system.NOTES/'W41_VALIDATION_LEDGER.jsonl'
MAX_VAL_TRIALS = 2
REPORT = system.NOTES/'W41_INTERNAL_VALIDATION.md'
PERMS = 1000
SEED = 41
PERIODS = ('discovery','internal_val','full_train')


R2_TRIAL = dict(trial=1, round='W41-R2', config_sha256=system.PIN, surviving_families=[])


def claim_trial(path, fingerprint, families=()):
    """Reserve the trial durably before reading any validation observations."""
    with path.open('a+',encoding='utf-8') as out:
        fcntl.flock(out,fcntl.LOCK_EX)
        out.seek(0)
        try:
            entries = [json.loads(line) for line in out]
            if entries and entries[0] != R2_TRIAL:
                raise ValueError('Invalid legacy entry')
            if len(entries)>MAX_VAL_TRIALS or (len(entries)==2 and (
                    entries[1]['round']!='W41-R3' or entries[1]['trial']!=2 or
                    not re.fullmatch('[0-9a-f]{64}',entries[1]['config_sha256']) or
                    entries[1]['config_sha256']==system.PIN)):
                raise ValueError('Invalid trial history')
        except (ValueError,KeyError,TypeError) as exc:
            raise w.StageIsolationError('Invalid validation ledger') from exc
        if fingerprint in [e['config_sha256'] for e in entries]:
            return
        if len(entries)>=MAX_VAL_TRIALS:
            raise w.StageIsolationError('Validation trial budget exhausted: max_trials=2')
        if not entries and fingerprint!=system.PIN:
            raise w.StageIsolationError('Missing R2 validation history')
        if not re.fullmatch('[0-9a-f]{64}',fingerprint):
            raise w.StageIsolationError('Invalid config digest')
        record = R2_TRIAL if not entries else dict(trial=2,round='W41-R3',
                     config_sha256=fingerprint,admitted_families=list(families))
        out.write(json.dumps(record,separators=(',',':'))+'\n')
        out.flush()
        os.fsync(out.fileno())


def migrate():
    system.frozen_r2()
    archived = system.NOTES/'W41_R2_FINAL_SUMMARY.json'
    historical = json.loads(archived.read_text(encoding='utf-8'))
    if historical['config_sha256']!=system.PIN or historical['surviving_families']!=[]:
        raise w.StageIsolationError('Invalid R2 archive')
    old = system.NOTES/'W41_INTERNAL_VAL_LOCK.json'
    if old.exists():
        if (json.loads(old.read_text(encoding='utf-8'))['config_sha256']!=system.PIN or
            archived.read_bytes()!=system.FINAL.read_bytes() or
            (system.NOTES/'W41_R2_INTERNAL_VALIDATION.md').read_bytes()!=REPORT.read_bytes()):
            raise w.StageIsolationError('R2 archive or lock mismatch')
    elif not LEDGER.exists():
        raise w.StageIsolationError('Missing validation ledger')
    claim_trial(LEDGER,system.PIN)
    old.unlink(missing_ok=True)


@dataclass(slots=True)
class Attempt:
    day: str
    symbol: str
    family: int
    signal_ts: str
    entry_ts: str | None
    entry: float | None
    reason: str | None
    exit_ts: str | None = None
    exit_price: float | None = None
    exit_kind: str | None = None
    evidence: dict | None = None


def label(event, matrix, data, atr, days, closes, iv, initial, horizon, stop, side):
    """Use the frozen return/MFE/IV implementation, reconstruct exact exit and trade MAE."""
    start = data.ticks[event.entry_ts]
    ends = [data.spans[d][1] for d in days]
    labels = s.stop_paths(event.entry,side,atr,matrix[:,:3].T,start,ends,closes,iv,initial,round_two=True)
    net,mfe,delta,mfe_pct = labels[stop,horizon-1]
    end = ends[horizon-1]
    prices = matrix[start:end]
    adverse = prices[:,2] if side == 1 else prices[:,1]
    limit = (None,event.entry*(1-side*.025),event.entry-side*atr,event.entry-side*1.2*atr)[stop]
    touches = np.array([],int) if limit is None else np.flatnonzero(side*(adverse-limit) <= 0)
    mae = np.nan
    if np.isfinite(net):
        if len(touches):
            t = touches[0]
            px = prices[t,0] if side*(prices[t,0]-limit) <= 0 else limit
            event.exit_ts, event.exit_price = data.stamps[start+t], float(px)
            event.exit_kind = 'stop_open' if px == prices[t,0] else 'stop_intrabar'
            mae = max(0.,side*(event.entry-px),np.max(side*(event.entry-adverse[:t]),initial=0.))/atr
        else:
            event.exit_ts, event.exit_price = data.stamps[end-1], closes[horizon-1]
            event.exit_kind = 'official_close'
            if np.isfinite(adverse).all():
                mae = max(0.,side*(event.entry-event.exit_price),np.max(side*(event.entry-adverse)))/atr
        observed = side*(event.exit_price/event.entry-1)*10000-w.HK_COST_BP
        if not np.isclose(net,observed,atol=1e-8,rtol=0):
            raise AssertionError('Exit reconstruction disagrees with frozen label')
    return net,mfe,mfe_pct,mae,delta


@dataclass
class Run:
    panel: s.CheckpointPanel
    days: list
    market: dict
    attempts: list
    values: np.ndarray
    block: dict
    merged: tuple


def prepare(spec,stage):
    if stage not in ('discovery','internal_val'):
        raise ValueError('Invalid analysis stage')
    if stage=='internal_val':
        if spec!=r.frozen() or not LEDGER.exists():
            raise w.StageIsolationError('Unregistered validation configuration')
        claim_trial(LEDGER,spec['config_sha256'],spec['families'])
    data = system.MarketInputs(w.ROOT,stage)
    days = [d for d in data.calendar if w.DISCOVERY_SIGNAL_START <= d <= (w.DISCOVERY_END if stage=='discovery' else w.INTERNAL_VAL_END)]
    families = {r.FAMILIES.index(k):v for k,v in spec['families'].items()}
    shape = (1,len(days),len(data.symbols),5,1)
    masks = np.zeros(shape,'B')
    clocks = np.zeros(shape,'B')
    ids = np.zeros(shape,'i')
    opts = np.zeros(shape[1:4],'B')
    attempts, values = [None], [[np.nan]*5]
    block = {d:k for k,(a,b) in w.BLOCKS.items() for d in days if a <= d <= b}
    for j,symbol in enumerate(data.symbols):
        daily = {b.ts:b for b in data.history[symbol]}
        closes = {b.ts:b.close for b in w.bars(symbol,'daily',stage=stage,forward_prices=True)}
        feat = data.features(symbol)
        inputs = data.minute_prices(symbol)
        matrix = data.minute_prices(symbol,forward_prices=True)
        for i,d in enumerate(days):
            if d not in block:
                continue
            options,atr,spot = data.context(symbol,d,daily,feat)
            opts[i,j] = options
            if not spot:
                continue
            a,b = data.spans[d]
            ci = data.positions[d]
            forward = data.calendar[ci:ci+5]
            price_cap = w.INTERNAL_PURGE_END if d<=w.DISCOVERY_END else w.EXTERNAL_PURGE_END
            if len(forward) != 5 or forward[-1]>price_cap:
                raise AssertionError('Truncated horizon')
            hi = w.DISCOVERY_END if d <= w.DISCOVERY_END else w.INTERNAL_VAL_END
            exit_iv = [proto.day_iv(feat.get(t,{})) if t <= hi else np.nan for t in forward]
            exit_close = [closes.get(t,np.nan) for t in forward]
            prior = spot.prior
            session = inputs[a:b]
            vol = np.cumsum(session[:,4])
            weighted = np.cumsum((session[:,1]+session[:,2]+session[:,3])/3*session[:,4])
            for clock,(t,offset) in enumerate(zip(r.TIMES,(59,239))):
                ts = d+' '+t
                if offset>=len(session) or data.stamps[a+offset]!=ts or not vol[offset]>0:
                    continue
                bar = w.Bar(ts,*session[offset])
                vwap = weighted[offset]/vol[offset]
                votes = r.spot_masks(spot,bar,vwap,data.calendar_set)
                for f,c in families.items():
                    if not votes[f]:
                        continue
                    event = Attempt(d,symbol,f,ts,*system.fill_at(data,inputs,bar,atr))
                    clocks[0,i,j,f,0] = clock
                    masks[0,i,j,f,0] = votes[f]
                    ids[0,i,j,f,0] = len(attempts)
                    attempts.append(event)
                    if s.grades(votes[f],options[f]):
                        row = data.hk[symbol].get(prior,{})
                        prev = data.hk[symbol].get(data.calendar[ci-2],{})
                        obs = feat.get(prior,{})
                        event.evidence = dict(source_day=prior, atr14=atr, checkpoint_close=bar.close, vwap=vwap,
                            prior_close=spot.close, ma20=spot.ma20, breadth=spot.breadth,
                            **{k:row.get(k) for k in ('otm_cv','otm_pv','has_1dte','iv_c5','iv_p5','tot_oi_c')},
                            delta_call_oi=s.difference(row.get('tot_oi_c'),prev.get('tot_oi_c')),
                            **{k:obs.get(k) for k in ('iv','hv','main_in_flow','super_in_flow')})
                    values.append([np.nan]*5 if event.entry is None else
                                  label(event,matrix,data,atr,forward,exit_close,exit_iv,proto.day_iv(feat.get(prior,{})),
                                        c['horizon_sessions'],s.R2_STOPS.index(c['stop']),c['side']))
    if stage=='internal_val' and data.calendar[data.positions[w.INTERNAL_VAL_END]:][:5] != [w.INTERNAL_VAL_END,'2026-08-11','2026-08-12','2026-08-13',w.EXTERNAL_PURGE_END]:
        raise AssertionError('Unexpected last five-session path')
    return Run(s.CheckpointPanel(masks,clocks,ids,opts),days,data.regimes,
               attempts,np.asarray(values),block,tuple(f for f,c in families.items() if c['merged']))


def calendar_days(run, period):
    return [d for d in run.days if d in run.block and
            (period == 'full_train' or (d <= w.DISCOVERY_END) == (period == 'discovery'))]


def replay(run, families, *, period='full_train', ablated=(), shuffle=False, draws=PERMS):
    dates = calendar_days(run,period)
    if period == 'full_train':
        dates = run.days  # Count the five silent purge sessions in elapsed cooldown time.
    a,b = run.days.index(dates[0]),run.days.index(dates[-1])+1
    p = run.panel
    panel = s.CheckpointPanel(p.masks[:,a:b],p.clocks[:,a:b],p.events[:,a:b],p.options[a:b])
    draws = draws if shuffle else 1
    rng = np.random.default_rng(SEED)
    chunks = []
    for first in range(0,draws,32):
        n = min(32,draws-first)
        donors = None
        if shuffle:
            ns = panel.options.shape[1]
            donors = rng.permuted(np.broadcast_to(np.arange(ns,dtype=np.int16),(n,len(dates),ns)),axis=2)
        for events,fs,grade,_ in s.replay(panel,0,families,ablated=ablated,permutations=donors,
                                          sides=r.SIDES,priority=r.PRIORITY,merged=run.merged):
            trial,col = np.nonzero(events)
            if len(col):
                chunks.append(np.column_stack((trial+first,events[trial,col],fs[trial,col],grade[trial,col])).astype('i'))
    return np.concatenate(chunks) if chunks else np.empty((0,4),'i')


def signal(run, row):
    _,idx,f,g = row
    e = run.attempts[idx]
    return system.EmittedSignal(e.symbol,r.signal_code(r.FAMILIES[f],g),e.signal_ts,
                                e.entry_ts,e.entry,e.reason)


def q(values, percentiles):
    good = values[np.isfinite(values)]
    return np.percentile(good,percentiles).tolist() if len(good) else [None]*len(percentiles)


def stats(run, rows, dates):
    ids = rows[:,1]
    events = [run.attempts[idx] for idx in ids]
    ds = np.array([e.day for e in events],dtype='U10')
    net,mfe,pct,mae,iv = run.values[ids].T
    vals = net[np.isfinite(net)]
    n = len(vals)
    hit = float((vals>0).mean()) if n else None
    def lower(z):
        return ((hit+z*z/(2*n)-z*np.sqrt(hit*(1-hit)/n+z*z/(4*n*n)))/(1+z*z/n)) if n else None
    wins,losses = vals[vals>0],vals[vals<0]
    filled = sum(e.entry is not None for e in events)
    active = len(set(ds))
    def group(which):
        mask = np.isin(ds,which) & np.isfinite(net)
        v = net[mask]
        return [len(which),int(mask.sum()),float((v>0).mean()) if len(v) else None,proto.mean(v)]
    peaks = mfe[np.isfinite(mfe)]
    return dict(attempts=len(ids),filled=filled,n=n,unfillable_rate=1-filled/len(ids) if len(ids) else None,
                active_signal_days=active,zero_signal_days=len(dates)-active,weekly_freq=filled*5/len(dates),
                hit=hit,wilson95_lower=lower(1.645),wilson_adj_lower=lower(adjusted_wilson_z(MAX_VAL_TRIALS)),mean_bp=proto.mean(vals),median_bp=q(vals,[50])[0],
                payoff=float(wins.mean()/-losses.mean()) if len(wins) and len(losses) else None,
                mfe_pct_p50_p75_p90=q(pct,[50,75,90]),mfe_atr_p50_p75_p90=q(mfe,[50,75,90]),
                mae_atr_p50_p90=q(mae,[50,90]),burst20=float((peaks>=2).mean()) if len(peaks) else None,
                burst25=float((peaks>=2.5).mean()) if len(peaks) else None,n_mfe=len(peaks),
                mean_delta_iv=proto.mean(iv),median_delta_iv=q(iv,[50])[0],p75_delta_iv=q(iv,[75])[0],
                n_iv=int(np.isfinite(iv).sum()),
                blocks={k:group(sub) for k in w.BLOCKS if (sub:=[d for d in dates if run.block[d]==k])},
                regimes={k:group([d for d in dates if run.market[d].label==k]) for k in proto.REGIMES}
                | ({'UNAVAILABLE':group([d for d in dates if run.market[d].label is None])}
                   if any(run.market[d].label is None for d in dates) else {}))


def permutation(run, ledger, m, draws=PERMS):
    draw,ids = ledger[:,:2].T
    values = run.values[ids,0]
    ok = np.isfinite(values)
    draw,values = draw[ok],values[ok]
    counts = np.bincount(draw,minlength=draws)
    valid = counts>0
    def tail(weights,obs):
        if not valid.any() or obs is None:
            return None
        means = np.bincount(draw,weights=weights,minlength=draws)[valid]/counts[valid]
        return (1+int((means>=obs-1e-10).sum()))/(1+int(valid.sum()))
    return dict(valid=int(valid.sum()),p_mean=tail(values,m['mean_bp']),p_hit=tail(values>0,m['hit']))


def survival(m,b):
    return [m['filled']>=5,s.ge(m['hit'],.50) and s.gt(m['mean_bp'],0),
            s.gt(m['mean_bp'],b['mean_bp']) or s.gt(m['hit'],b['hit'])]


def brief(m):
    return {k:m[k] for k in ('attempts','filled','n','hit','mean_bp')}


def measure(run,families,period,draws=PERMS):
    dates = calendar_days(run,period)
    def rows(**kw):
        return replay(run,families,period=period,**kw)
    actual = rows()
    random = rows(shuffle=True,draws=draws) if families else np.empty((0,4),'i')
    def compare(real,base,perms):
        m = stats(run,real,dates)
        b = brief(stats(run,base,dates))
        return dict(**m, baseline=b, permutation=permutation(run,perms,m,draws))
    groups = {'portfolio':compare(actual,rows(ablated=families),random)}
    for f in families:
        selected = actual[actual[:,2]==f]
        base = replay(run,[f],period=period,ablated=[f])
        perm = random[random[:,2]==f]
        groups[r.FAMILIES[f]] = compare(selected,base,perm)
        for g in ((1,) if f in run.merged else (1,2)):
            groups[r.signal_code(r.FAMILIES[f],g)] = compare(selected[selected[:,3]==g],base,perm[perm[:,3]==g])
    return groups,actual


def prefix_cuts(run, ledger):
    plan = [('10:29:00','10:30:00','10:31:00','12:00:00'),
            ('14:29:00','14:30:00','14:31:00','16:00:00'),
            ('10:30:00','10:31:00','20:29:59','20:30:00'),
            ('10:29:00','10:30:00','10:31:00','20:30:00'),
            ('14:29:00','14:30:00','14:31:00','12:00:00')]
    traded = {e.signal_ts[:10] for e in ledger}
    for block,times in zip(w.BLOCKS,plan):
        days = [d for d in run.days if run.block.get(d)==block]
        for i,t in enumerate(times):
            clock = r.TIMES[int(t>='14:00:00')]
            pool = ([d for d in days if d not in traded] if i==3 else
                    sorted({e.signal_ts[:10] for e in ledger if e.signal_ts[11:]==clock and e.signal_ts[:10] in days}))
            pool = pool or [d for d in days if d in traded] or days
            if block=='D3' and t.startswith('20:'):
                pool=[d for d in days if d not in traded] or days
            yield block,pool[len(pool)//2]+' '+t


def audit_prefixes(run,rows,families):
    ref = sorted((signal(run,r) for r in rows),key=lambda e:(e.signal_ts,e.symbol))
    results = []
    for block,ts in prefix_cuts(run,ref):
        expected = [replace(e,entry_ts=None,entry_open=None,unfillable_reason=None)
                    if e.signal_ts[:14]+'31:00' > ts else e for e in ref if e.signal_ts <= ts]
        print(f'[prefix {len(results)+1}/20] {ts}',flush=True)
        actual = system._emit_frozen_families_as_of(ts,families=[r.FAMILIES[f] for f in families])
        errors = abs(len(expected)-len(actual))+sum(a!=b for a,b in zip(expected,actual))
        results.append(dict(block=block,cut_ts=ts,n=len(actual),mismatches=errors))
        if errors:
            raise AssertionError(f'Prefix mismatch {ts}: {len(expected)} expected, {len(actual)} emitted')
    return results


def examples(run,rows):
    pool = [(r,signal(run,r)) for r in rows if run.attempts[r[1]].exit_ts and np.isfinite(run.values[r[1],:4]).all()]
    selected = []
    for phase in (False,True):
        seen = set()
        for r,e in pool:
            if (e.signal_ts[:10]>=w.INTERNAL_VAL_START)==phase and e.code not in seen:
                seen.add(e.code)
                selected.append((r,e))
    # One per code first, then fill both periods up to nine distinct trades.
    ordered = []
    codes = set()
    for pair in selected:
        if pair[1].code not in codes:
            ordered.append(pair)
            codes.add(pair[1].code)
    seen = {e for _,e in ordered}
    for r,e in sorted(selected,key=lambda p:p[1].signal_ts < w.INTERNAL_VAL_START)+pool:
        if len(ordered)>=9:
            break
        if e not in seen:
            ordered.append((r,e))
            seen.add(e)
    out = []
    for r,e in ordered:
        a = run.attempts[r[1]]
        net,mfe,pct,mae,iv = run.values[r[1]]
        out.append(dict(**asdict(e),regime=run.market[a.day].label,inputs=a.evidence,
                        exit_ts=a.exit_ts,exit_kind=a.exit_kind,exit_price=a.exit_price,
                        net_bp=net,mfe_pct=pct,mfe_atr=mfe,mae_atr=mae,delta_iv=iv if np.isfinite(iv) else None))
    return out


def publish(path,text):
    temp = path.with_suffix(path.suffix+'.tmp')
    temp.write_text(text,encoding='utf-8')
    os.replace(temp,path)


def encoded(value,limit):
    data = json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False)+'\n'
    if len(data.encode('utf-8'))>=limit:
        raise ValueError(f'Report exceeds {limit} bytes')
    return data


def rss():
    mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
    if mb>=450:
        raise MemoryError(f'Peak RSS {mb:.1f} MiB')
    return mb


def admission(m):
    b = m['baseline']
    return dict(fills=15<=m['filled']<=90, unfillable=s.ge(.15,m['unfillable_rate']),
                win=s.ge(m['hit'],.55), mean=s.ge(m['mean_bp'],35),
                option_lift=s.ge(s.difference(m['mean_bp'],b['mean_bp']),20) and s.gt(m['hit'],b['hit']),
                blocks=sum(s.gt(v[3],0) for v in m['blocks'].values())>=2)


def discover(*, verify_existing=False):
    with heavy_compute_lock('w41-discovery-r3'):
        if r.CONFIG.exists():
            r.frozen()
            if not verify_existing:
                return
        if not verify_existing and LEDGER.exists() and len(LEDGER.read_text(encoding='utf-8').splitlines())>1:
            raise w.StageIsolationError('Discovery freeze missing after validation')
        all_f = list(range(len(r.FAMILIES)))
        run = prepare({'families':r.configuration()},'discovery')
        if len(calendar_days(run,'discovery'))!=97:
            raise AssertionError('Discovery calendar')
        groups,_ = measure(run,all_f,'discovery',500)
        kept,merged,decisions = [],[],{}
        for f,name in enumerate(r.FAMILIES):
            low,high = (groups[name+g] for g in '12')
            inverted = low['n']>0 and all(not s.gt(high[k],low[k]) for k in ('hit','mean_bp','burst20','burst25'))
            flat = high['filled']<5 or inverted
            gates = admission(groups[name])
            if all(gates.values()):
                kept.append(f)
            if flat:
                merged.append(f)
            decisions[name] = dict(gates=gates,admit=all(gates.values()),merged=flat)
        run.merged = tuple(merged)
        final,_ = measure(run,kept,'discovery',500)
        if verify_existing:
            saved=json.loads((system.NOTES/'W41_DISCOVERY_R3_SUMMARY.json').read_text(encoding='utf-8'))
            for key,recomputed in [('admission',decisions),('joint_all',groups),('admitted_joint',final)]:
                if proto.rounded(recomputed)!=saved[key]:
                    raise AssertionError(f'Discovery {key} differs from the frozen R3 summary')
            print('Discovery reproduced: joint_all, admitted_joint, admission, 500 permutations',flush=True)
            return
        settings = r.configuration(merged)
        spec = dict(round='W41-R3',stage='discovery',signal_end=w.DISCOVERY_END,
                    price_cap=w.INTERNAL_PURGE_END, source_sha256=r.sources(),
                    families={r.FAMILIES[f]:settings[r.FAMILIES[f]] for f in kept},
                    priority=['SX','SW','SF','BW','BF'], cooldown_sessions=s.COOLDOWN_SESSIONS,
                    cost_bp=w.HK_COST_BP, grade_merge_rule='N2 < 5 or no improvement in hit / mean / burst20 / burst25',
                    permutation_rule='min(p_mean,p_hit) <= 0.05, reported separately for each period')
        spec['config_sha256'] = r.digest(spec)
        result = dict(round=spec['round'],config_sha256=spec['config_sha256'],draws=500,seed=SEED,
                      admission=decisions,joint_all=groups,admitted_joint=final,ru_maxrss_mb=rss())
        md = ['# W41 R3 探索段准入','','97 个信号交易日，五家族按预登记时钟联合竞争，成交收益扣除双边 12 bp。每个家族另跑单独的无期权消融，保留现货、资金与市况条件。','',
              '|家族|成交|净胜率 %|平均净 bp|消融胜率 % / 净 bp|正收益块|置换 p 均值 / 胜率|准入|分档|',
              '|---|---:|---:|---:|---:|---:|---|---|---|']
        fmt = proto.fmt
        for name,m in ((n,groups[n]) for n in r.FAMILIES):
            d,b,p = decisions[name],m['baseline'],m['permutation']
            failed = '、'.join(k for k,v in d['gates'].items() if not v)
            md.append(f"|{name}|{m['filled']}|{fmt(m['hit'],1,100)}|{fmt(m['mean_bp'])}|"
                      f"{fmt(b['hit'],1,100)} / {fmt(b['mean_bp'])}|{sum(s.gt(v[3],0) for v in m['blocks'].values())}|"
                      f"{fmt(p['p_mean'],3)} / {fmt(p['p_hit'],3)}|{failed or '通过'}|{'合档' if d['merged'] else '两档'}|")
        m = final['portfolio']
        md += ['',f"准入家族为 {'、'.join(spec['families']) or '无'}。应用冷却与合档后，组合成交 {m['filled']} 笔，净胜率 {fmt(m['hit'],1,100)}%，平均净收益 {fmt(m['mean_bp'])} bp。五百次同日截面置换使用种子 41。",'',
               f"配置指纹为 `{spec['config_sha256']}`。"]
        publish(system.NOTES/'W41_DISCOVERY_R3_SUMMARY.json',encoded(proto.rounded(result),40000))
        publish(system.NOTES/'W41_DISCOVERY_R3.md','\n'.join(md)+'\n')
        publish(r.CONFIG,encoded(spec,15000))
        print('Discovery frozen',list(spec['families']),spec['config_sha256'],rss(),flush=True)


def report(result):
    fmt = proto.fmt
    lines = ['# W41 R3 第二次内部验证','',
             '本次在原第 2 次试验的冻结参数下复算。五个内部隔离交易日仅计入日历与前向价格闭合。缺失的交易日使依赖该窗口的指标不可用，直至重新积满。下界采用标准单侧 95% Wilson 及两次试验惩罚，两者均按有完整离场标签的成交计算。','',
             '|家族|成交|胜率 %|平均净 bp|无期权基线胜率 % / 净 bp|处置|',
             '|---|---:|---:|---:|---:|---|']
    for name,m in result['validation_decisions'].items():
        b=m['baseline']
        failures = [k for k,v in zip(('成交不足五笔','胜率或均值不足','消融无增益'),m['gates']) if not v]
        lines.append(f"|{name}|{m['filled']}|{fmt(m['hit'],1,100)}|{fmt(m['mean_bp'])}|"
                     f"{fmt(b['hit'],1,100)} / {fmt(b['mean_bp'])}|{'、'.join(failures) or '保留'}|")
    lines += ['', '## 冻结四家族与裁剪后的组合','',
              '|区间|成交 / 尝试|净胜率 %|Wilson / 惩罚下界 %|平均净 bp|消融净 bp|均值 / 胜率置换 p|',
              '|---|---:|---:|---:|---:|---:|---:|']
    for name,groups in result['periods'].items():
        for label,m in [('四家族',result['frozen_periods'][name]),('留存组合',groups['portfolio'])]:
            p=m['permutation']
            lines.append(f"|{name} {label}|{m['filled']} / {m['attempts']}|{fmt(m['hit'],1,100)}|"
                     f"{fmt(m['wilson95_lower'],1,100)} / {fmt(m['wilson_adj_lower'],1,100)}|"
                     f"{fmt(m['mean_bp'])}|{fmt(m['baseline']['mean_bp'])}|{fmt(p['p_mean'],3)} / {fmt(p['p_hit'],3)}|")
    lines += ['',f"最终家族为 {'、'.join(result['surviving_families']) or '无'}。"
              f"内部验证与全训练组合的置换门槛分别为 {result['permutation_pass']['internal_val']}、{result['permutation_pass']['full_train']}。"
              '同日交换整组期权条件及缺失状态，接收股票的市况、资金、价格、未来路径均保持原位。每次置换完整重放优先级、分档和冷却。全训练包含探索段及裁剪使用过的验证段。','',
              '|时间块 / 市况（全训练）|交易日|有效成交|净胜率 %|均值 bp|','|---|---:|---:|---:|---:|']
    full=result['periods']['full_train']['portfolio']
    for name,(days,n,hit,bp) in (full['blocks']|full['regimes']).items():
        lines.append(f'|{name}|{days}|{n}|{fmt(hit,1,100)}|{fmt(bp)}|')
    lines += ['', '## 保留代码的内部验证表现','',
              '|代码|成交|胜率 %|Wilson / 惩罚下界 %|MFE / MAE 中位 ATR|每周成交|',
              '|---|---:|---:|---:|---:|---:|']
    for code in result['legend']:
        group=result['periods']['internal_val']
        m=dict(zip(result['code_metric_columns'],group['codes'][code]))
        lines.append(f"|{code}|{m['filled']}|{fmt(m['hit'],1,100)}|{fmt(m['wilson95_lower'],1,100)} / "
                     f"{fmt(m['wilson_adj_lower'],1,100)}|{fmt(m['mfe_atr_p50_p75_p90'][0],2)} / "
                     f"{fmt(m['mae_atr_p50_p90'][0],2)}|{fmt(m['weekly_freq'],2)}|")
    lines += ['', '## 原始压缩流逐笔核对','',
              '每个截点从原始压缩流重新生成此前全部信号，逐笔比较代码、标的、确认时间、成交时间、价格和未成交原因。两次检查点均在下一连续分钟开盘后才确认成交。','',
              '|时间块|截点|累计信号|差异|','|---|---|---:|---:|']
    for c in result['prefix_audit']:
        lines.append(f"|{c['block']}|{c['cut_ts']}|{c['n']}|{c['mismatches']}|")
    lines += ['', '## 真实成交示例','',
              '|代码 / 标的|入场时间 / 价|退出时间 / 价|市况|净 bp|MFE / MAE（ATR）|ΔIV|',
              '|---|---|---|---|---:|---:|---:|']
    for e in result['examples']:
        lines.append(f"|{e['code']} {e['symbol']}|{e['entry_ts']} / {e['entry_open']}|{e['exit_ts']} / "
                     f"{e['exit_price']}|{e['regime']}|{fmt(e['net_bp'])}|{fmt(e['mfe_atr'],2)} / "
                     f"{fmt(e['mae_atr'],2)}|{fmt(e['delta_iv'],2)}|")
    lines += ['', '收益为标的方向收益扣 12 bp。冲击与收益统计见同名 JSON，其中包含分位数、期权及现货资金读数、未成交率和各项有效样本数。ΔIV 取退出日收盘相对信号前日的变化，价格闭合期不读取 IV。']
    return '\n'.join(lines)+'\n'


def validate():
    with heavy_compute_lock('w41-validate'):
        start = time.monotonic()
        spec=r.frozen()
        migrate()
        claim_trial(LEDGER,spec['config_sha256'],spec['families'])
        prior=json.loads(system.FINAL.read_text(encoding='utf-8'))
        if prior['config_sha256']==spec['config_sha256'] and prior.get('audit_revision')=='purgefix-1':
            if not REPORT.exists():
                publish(REPORT,report(prior))
            return
        if prior['config_sha256']!=spec['config_sha256'] or (
                (system.NOTES/'W41_R3_PRE_PURGEFIX_SUMMARY.json').read_bytes()!=system.FINAL.read_bytes() or
                (system.NOTES/'W41_R3_PRE_PURGEFIX_VALIDATION.md').read_bytes()!=REPORT.read_bytes()):
            raise w.StageIsolationError('Unexpected final fingerprint')
        families=[r.FAMILIES.index(k) for k in spec['families']]
        run=prepare(spec,'internal_val')
        ds,vs=(calendar_days(run,k) for k in PERIODS[:2])
        purge=[d for d in run.days if d not in run.block]
        if (len(ds),len(vs),len(purge))!=(97,55,s.COOLDOWN_SESSIONS):
            raise AssertionError('Unexpected calendar')
        discovery=json.loads((system.NOTES/'W41_DISCOVERY_R3_SUMMARY.json').read_text(encoding='utf-8'))
        raw_discovery=stats(run,replay(run,families,period='discovery'),ds)
        if proto.rounded(raw_discovery)!= {k:discovery['admitted_joint']['portfolio'][k] for k in raw_discovery}:
            raise AssertionError('Discovery reproduction mismatch')
        raw_val,fresh=measure(run,families,'internal_val')
        full=replay(run,families)
        continuous=full[np.array([run.attempts[i].day in vs for i in full[:,1]],dtype=bool)]
        if not np.array_equal(continuous,fresh):
            raise AssertionError('Cooldown continuity mismatch')
        decisions,kept={},[]
        for f in families:
            name=r.FAMILIES[f]
            m=raw_val[name]
            gates=survival(m,m['baseline'])
            decisions[name]=dict(**brief(m),wilson95_lower=m['wilson95_lower'],wilson_adj_lower=m['wilson_adj_lower'],baseline=m['baseline'],permutation=m['permutation'],gates=gates)
            if all(gates):
                kept.append(f)
        names=[r.FAMILIES[f] for f in kept]
        periods={k:(raw_val if k=='internal_val' and kept==families else measure(run,kept,k)[0])
                 for k in PERIODS}
        final_rows=replay(run,kept)
        audit_families=kept or families
        audited=final_rows if kept else full
        cuts=audit_prefixes(run,audited,audit_families)
        gates={k:any(s.ge(.05,v) for v in (periods[k]['portfolio']['permutation'][p] for p in ('p_mean','p_hit')))
               for k in ('internal_val','full_train')}
        before={k:(raw_val['portfolio'] if k=='internal_val' else
                   measure(run,families,k)[0]['portfolio']) for k in PERIODS}
        result=dict(round='W41-R3',trial=2,audit_revision='purgefix-1',frozen_periods=before,config_sha256=spec['config_sha256'],surviving_families=names,
                    legend=system.legend(names,spec),validation_decisions=decisions,permutation_pass=gates,
                    system_qualified=bool(kept) and all(gates.values()),periods=periods,
                    frozen_validation=raw_val['portfolio'],permutation_draws=PERMS,seed=SEED,
                    wilson_z=1.645,wilson_adj_z=adjusted_wilson_z(2),cost_bp=w.HK_COST_BP,
                    breakdown_columns=['exchange_days','scored_n','hit','mean_bp'],
                    cooldown=dict(silent_days=purge,validation_attempts=len(fresh),mismatches=0),
                    prefix_families=[r.FAMILIES[f] for f in audit_families],prefix_audit=cuts,
                    examples=examples(run,audited),example_population='surviving' if kept else 'before_pruning',
                    seconds=time.monotonic()-start,ru_maxrss_mb=rss())
        if set(result['legend'])-{e['code'] for e in result['examples']}:
            raise AssertionError('Missing trade example')
        columns=list(periods['full_train']['portfolio'])
        result['code_metric_columns']=columns
        for groups in periods.values():
            groups['codes']={}
            for code in result['legend']:
                metrics=groups.pop(code)
                groups['codes'][code]=[metrics[k] for k in columns]
        text=encoded(proto.rounded(result),48000)
        publish(REPORT,report(result))
        publish(system.FINAL,text)
        system.LEGEND.clear()
        system.LEGEND.update(result['legend'])
        print('Validation',names,gates,rss(),flush=True)


if __name__=='__main__':
    if not json.loads(system.FINAL.read_text(encoding='utf-8')).get('audit_revision'):
        discover(verify_existing=True)
    validate()
