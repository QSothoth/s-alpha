"""Frozen W41 rules and raw-prefix signal emitter. All timestamps are Hong Kong local."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

import numpy as np

import w41_data as w
import w41_signals as s
import w41_r3 as r
from w41_r3 import frozen

STUDY = Path(__file__).resolve().parents[1]
NOTES = STUDY / 'notes'
CONFIG = NOTES / 'W41_FROZEN_DISCOVERY_CONFIG.json'
FINAL = NOTES / 'W41_FINAL_SYSTEM_SUMMARY.json'
PIN = 'e663879b28d53ece3a055933171280b76fae65da94e3c7eb101dde796c659d0b'
def frozen_r2():
    spec = json.loads(CONFIG.read_text(encoding='utf-8'))
    content = {k:v for k,v in spec.items() if k != 'config_sha256'}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    if spec.get('config_sha256') != PIN or hashlib.sha256(encoded).hexdigest() != PIN:
        raise w.StageIsolationError('Discovery config digest mismatch')
    r.verify_sources(spec)
    return spec


def entry_rule(clock):
    if isinstance(clock,dict):
        return {reg:entry_rule(t) for reg,t in clock.items()}
    return clock[:3]+'31:00 open'


def legend(names, spec):
    out = {}
    for family in names:
        config = spec['families'][family]
        for code in config['codes']:
            out[code] = dict(code=code, direction=code[0], family=family, family_name_cn=r.NAMES[family][0],
                             mechanism_cn=r.NAMES[family][1], grade=int(code[2]), checkpoint=config['checkpoint'],
                             entry_rule=entry_rule(config['checkpoint']), horizon_sessions=config['horizon_sessions'],
                             shakeout_stop=config['stop'])
    return out


def final_families():
    final = json.loads(FINAL.read_text(encoding='utf-8'))
    if final.get('round') != 'W41-R3':
        return []
    if final['config_sha256'] != frozen()['config_sha256']:
        raise w.StageIsolationError('Final system fingerprint mismatch')
    return final['surviving_families']


LEGEND = legend(final_families(), frozen()) if FINAL.exists() and r.CONFIG.exists() else {}


@dataclass(frozen=True, slots=True)
class EmittedSignal:
    symbol: str
    code: str
    signal_ts: str
    entry_ts: str | None
    entry_open: float | None
    unfillable_reason: str | None


def active(day):
    return (w.DISCOVERY_SIGNAL_START <= day <= w.DISCOVERY_END or
            w.INTERNAL_VAL_START <= day <= w.INTERNAL_VAL_END)


class MarketInputs:
    """Exchange calendar includes today's observed minute session before today's daily release."""
    def __init__(self, root, stage, cut_ts=None):
        self.kw = dict(root=root, stage=stage, cut_ts=cut_ts)
        self.symbols, indices = w.manifest(root)
        idx = {k:list(w.bars(k,'index_daily', **self.kw)) for k in indices}
        self.stamps = [ts for ts in w.calendar_timestamps('index_minute',**self.kw,
                       min_date=w.DISCOVERY_SIGNAL_START) if w.session(ts) in ('am','pm')]
        self.ticks = {ts:i for i,ts in enumerate(self.stamps)}
        self.spans = {}
        for i,ts in enumerate(self.stamps):
            d = ts[:10]
            if d not in self.spans:
                self.spans[d] = [i,i+1]
            else:
                self.spans[d][1] = i+1
        self.calendar = sorted(set(w.calendar_sessions(**self.kw)) | set(self.spans))
        self.positions = {d:i for i,d in enumerate(self.calendar)}
        self.calendar_set = set(self.calendar)
        self.days = [d for d in self.calendar if active(d) and d in self.spans]
        self.history = {k:list(w.bars(k,'daily', **self.kw)) for k in self.symbols}
        self.regimes = {d:w.market_regime(d,self.calendar,idx,self.history) for d in self.days}
        self.hk = defaultdict(dict)
        for k,d,row in w.records('hkex', **self.kw):
            self.hk[k][d] = row

    def features(self, symbol):
        return {d:r for _,d,r in w.records('features',symbol=symbol, **self.kw)}

    def minute_prices(self, symbol, wanted=None, *, forward_prices=False):
        locations, rows = [], []
        kw = dict(self.kw)
        if wanted is not None:
            kw['max_date'] = max(wanted)
        start = min(wanted) if wanted is not None else w.DISCOVERY_SIGNAL_START
        for ts,payload in w.bar_fields(symbol,'minute',min_date=start,
                                       forward_prices=forward_prices, **kw):
            if wanted is not None and ts[:10] not in wanted:
                continue
            loc = self.ticks.get(ts)
            if loc is not None:
                if locations and locations[-1] >= loc:
                    raise ValueError(f'Duplicate or unordered minute {symbol} {ts}')
                locations.append(loc)
                rows.append(payload)
        values = np.full((len(self.ticks),5),np.nan)
        if rows:
            values[locations] = np.fromstring(b','.join(rows),sep=',').reshape(len(rows),5)
        return values

    def context(self, symbol, day, daily, features):
        i = self.positions[day]
        return r.context(day,self.calendar,i,daily,w.atr14(self.history[symbol],day,self.calendar),
                         features,self.hk[symbol],self.regimes[day])


def fill_at(data, prices, bar, atr, cut_ts=None):
    target = bar.ts[:14]+'31:00'
    if cut_ts is not None and target > cut_ts:
        return None, None, None
    loc = data.ticks.get(target)
    nxt = w.Bar(target,*prices[loc]) if loc is not None and np.isfinite(prices[loc,0]) else None
    fill = w.next_open(bar,nxt,atr)
    if fill.unfillable:
        return None, None, fill.reason
    return target, float(fill.bar.open), None


def emit_signals_as_of(cut_ts: str, *, root: Path = w.ROOT) -> list[EmittedSignal]:
    w.limit('prefix_replay',None,False,cut_ts)
    return _emit_frozen_families_as_of(cut_ts,families=final_families(),root=root)


def _emit_frozen_families_as_of(cut_ts: str, *, families: Sequence[str],
                       root: Path = w.ROOT) -> list[EmittedSignal]:
    """Emit the cumulative ledger, optionally for explicit frozen R3 family keys."""
    w.limit('prefix_replay',None,False,cut_ts)
    spec = frozen()
    names = list(families)
    indices = [r.FAMILIES.index(k) for k in names]
    if not set(names) <= spec['families'].keys():
        raise ValueError('Unknown frozen family')
    if cut_ts < w.DISCOVERY_SIGNAL_START+' 10:30:00' or not names:
        return []
    data = MarketInputs(root,'prefix_replay',cut_ts)
    result = []
    for symbol in data.symbols:
        daily = {b.ts:b for b in data.history[symbol]}
        features = data.features(symbol)
        candidates = {}
        for day in data.days:
            if day+' 10:30:00' > cut_ts:
                continue
            opts,atr,spot = data.context(symbol,day,daily,features)
            if spot and any(opts[f] & 3 for f in indices):
                candidates[day] = (opts,atr,spot)
        if not candidates:
            continue
        values = data.minute_prices(symbol,candidates)
        last = {}
        for day,(opts,atr,spot) in candidates.items():
            start,end = data.spans[day]
            for clock,offset in zip(r.TIMES,(59,239)):
                ts = day+' '+clock
                loc = data.ticks.get(ts)
                if loc is None or loc-start != offset:
                    continue
                # A missing minute propagates to the prefix VWAP, just as in the frozen checkpoint.
                prefix = values[start:loc+1]
                vol = prefix[:,4]
                total = np.cumsum(vol)[-1]
                if not total > 0:
                    continue
                vwap = np.cumsum((prefix[:,1]+prefix[:,2]+prefix[:,3])/3*vol)[-1]/total
                bar = w.Bar(ts,*values[loc])
                masks = r.spot_masks(spot,bar,vwap,data.calendar_set)
                eligible = []
                pos = data.positions[day]
                for f in indices:
                    grade = int(s.grades(masks[f],opts[f]))
                    if spec['families'][r.FAMILIES[f]]['merged']:
                        grade = min(grade,1)
                    previous,level = last.get(r.SIDES[f],(-100,0))
                    if grade and s.cooldown_allowed(pos,previous,grade,level):
                        eligible.append((-grade,r.PRIORITY[f],f))
                if eligible:
                    minus,_,f = min(eligible)
                    last[r.SIDES[f]] = pos,-minus
                    result.append(EmittedSignal(symbol,r.signal_code(r.FAMILIES[f],-minus),ts,
                                                *fill_at(data,values,bar,atr,cut_ts)))
                    break
    return sorted(result,key=lambda e:(e.signal_ts,e.symbol))
