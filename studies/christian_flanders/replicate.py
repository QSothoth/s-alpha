"""Christian Flanders through skills/trader-replication: his stages as masks on the research daily panels, the
configuration a round JSON changes, and the generic loop of studies.trader_replication.study.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.christian_flanders.replicate round R1
    $PY -m studies.christian_flanders.replicate diagnose r1.json
    $PY -m studies.christian_flanders.replicate three r1.json

The starting point (DRAFT) is the board's draft (studies/trader_screens/screens.py ChristianFlanders + its book):
the 52-week-high breakout after a 10-day base, bought at the level, stop at the day's low, 0.25% risk, 30% per
name, 100% gross, 2 a day, 8 open, out on a close below the 10-day line.  Everything on day t uses bars up to t;
a fill at the trigger level with the day's low as stop is the draft's daily approximation of his opening-range
entries (entry 'level'); 'level_pess' counts every such day that closes below the fill as stopped at that low the
same day (the pessimistic bound), 'close' buys the close, 'open_pct' buys the open with a fixed stop below it
(both exact on daily bars).  His rules and sources: notes/RULES_CN.md; his trades: notes/trades.csv.
"""
from __future__ import annotations

from dataclasses import replace
import sys
from pathlib import Path

import numpy as np

from studies.trader_replication import panels, study, system as Y
from studies.trader_screens import screens as S

ROOT = Path(__file__).resolve().parents[2]
lag = S.lag

DRAFT = dict(
    setups=['hi52'],                 # screens.ChristianFlanders: break of the 52-week high after a 10-day base
    entry='level',                   # fill at the level (or the open above it), stop at the day's low
    stop_min=.01,                    # the stop is at least 1% below the fill (the board's researcher value)
    stop_cap=0.0,                    # > 0: a stop wider than this is moved up to it
    priority='strength',             # highest 1/3/6-month return percentile as of t-1 (the board's ranking)
    max_new=2,                       # successful new longs a day
    strength='',                     # '' | 'rs<NN>': composite RS percentile >= NN as of t-1 | 'up100': close >= 2x 52-week low
    filter='',                       # '' | 'IDX<n>': pool equal-weight index closed above its EMA n the day before
    rule_opts=dict(risk=.0025, max_position=.30, max_gross=1.0, max_open=8, trail='sma10', arm_trail_on_entry=True,
                   trims=()),
)

EP = dict(gap=.10, rvol=0.0, near=None, far_low=None)   # gap >= 10% (his "ideally 10% or more"); the rest optional
BRKV = dict(rvol=2.0, up_adr=1.0, listing=False)   # "obvious to an 8-year-old": a wide-range up day on huge volume
PP = dict(gain=1.0, flag=10, depth=.25)     # up 100% within 40 days, then a flag of at most 25% (Minervini's power play)

# ----- v5 (skills/trader-replication v5.1): opt-in causal kinds, preference ranking and resting-order reservation.
# A configuration without these keys never reaches the code below, so every legacy round replays bit for bit.
# Causal kinds: the pattern is read on the prior close (row d uses only rows <= d-1), the order rests at a pivot
# known the night before (a buy-stop, filled at max(open, pivot) when the day trades through it), the stop is a
# level known at the fill, and a day whose low reaches that stop counts as stopped the same day (day_exit = stop):
# no close, low, volume or turnover of the entry day decides membership, fill, stop or ranking.  The EP kind is
# decided at the open (the gap is the day's first price) and filled there, with a stop known at the open; with
# ep_orh_adr (v5.2) it is bought through a resting buy-stop that many ADRs (t-1) above the open, filled when the day
# trades through it.  Order within the day (v5.2 gate 1): what fills at the 9:30 open (OPEN_FIRST priority prefix)
# is settled before any order that only touches its level later in the day.
CAUSAL_KINDS = ('vcp_c', 'pp_c', 'brk_c', 'pb_c', 'ep_c')
VCP_C = dict(tight=10.0)                              # the legacy 'vcp' contraction, last 5-day range <= tight %
PP_C = dict(gain=1.0, flag=10, depth=.25)             # the legacy 'pp' power play
BRK_C = dict(near=.10, tight=15.0, pivot_near=None)   # within `near` of the 52-week high, 10-day range <= tight %,
                                                      # (pivot_near) the close within that of the 10-day high pivot
EP_C = dict(gap=.10, near=None, far_low=None, quiet=None, escape=None,   # open gap >= gap; prior-close structure
            escape_on='high')                         # only (escape n: opens over the prior n-day high, or with
                                                      # escape_on 'close' over the highest of the prior n closes)
STOP_REFS = ('l1', 'lo5', 'lo10')                     # prior low, 5- / 10-day low as of the prior close
FEATURES_V5 = ('to20', 'adr', 'rs', 'dist_hi252', 'off_lo252', 'above_sma200', 'above_sma50', 'range10_pct',
               'range10_adr', 'vol10_50', 'ret21', 'ret63', 'ret126', 'dist_ema20_adr')
CLOSE_READS = ('rvol', 'heavy')                       # options of legacy kinds that read the day's own volume
OPEN_FIRST = 1e8       # priority prefix of a causal order filled at the 9:30 open: it dominates the intraday orders'
                       # (priorities are scores of a few units, a kind_order step of 1e7, 1e6 for a missing score), so
                       # the engine's take() settles the open batch before any order that only touches later (v5.2)
TIE_RS = .05           # weight of the prior-close RS percentile (0..1) added to the preference score: it breaks the
                       # coarse five-bin ties and near-ties by relative strength, not by ticker column (v5.2)


def json_digest(value):
    import hashlib
    import json
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def v5_rules(base, **kw):
    """The engine rules: system.Rules unless rule_opts name a field only the workflow schema has (e.g.
    winner_only_leverage), then that schema (system.simulate converts Rules to it anyway, so equal fields run the
    same); legacy configurations always get system.Rules exactly as before."""
    import dataclasses
    own = {f.name for f in dataclasses.fields(Y.Rules)}
    if set(kw) <= own:
        return replace(base, **kw)
    from studies.martin_luk.wf05_engine import Rules as WorkflowRules
    return WorkflowRules(**{**vars(base), **kw})


class Flanders(study.Study):
    id, name = 'christian_flanders', 'Christian Flanders'
    causal_kinds = CAUSAL_KINDS     # a subclass adds its own kinds here and describes them in causal_pattern
    root = ROOT / 'studies' / 'christian_flanders'
    ledger = root / 'notes' / 'trades.csv'
    cutoff = '2025-06-01'           # PREREG_R1: selection = trades whose window starts before this day
    full = ('2024-01-02', '2026-10-16')
    home = ('us',)
    his = {'2024': dict(ret=4.335, win=.308, avg_win=.118, avg_loss=-.0335, days_win=11, days_loss=1.9,
                        per_year=400),
           '2025': dict(ret=1.675, win=.305, avg_win=.1744, avg_loss=-.0455, days_win=17, days_loss=2.1,
                        per_year=489)}
    base = DRAFT

    def arrays(self, market, upto=None, mode=None):
        return panels.arrays(market, upto, mode)

    # ----- named day arrays the engine reads -----
    def pool_dependent(self, name):
        return name == 'sig_all'

    def named(self, A, pool, name):
        F = A['F']
        if name == 'sig_all':
            return A['sig_all']
        if name == 'adr':                                # ADR percent (rules.unit_adr: trims in ADRs)
            return F.adr
        if name.startswith('sma'):
            return F.sma(int(name[3:]))
        if name.startswith('ema'):
            return F.ema(int(name[3:]))
        if name.startswith('idxhalf'):                   # risk x0.5 while the pool index closed below its EMA n
            from studies.trader_screens.scan import index_above
            return np.where(lag(index_above(F, int(name[7:]))), 1.0, .5)
        if name.startswith('atr50x'):                    # his yellow dot: close k ATRs above the 50-day
            k = float(name[6:])
            with np.errstate(invalid='ignore'):
                return (F.c - F.sma(50)) >= k * F.atr14
        if name.startswith('ext200_'):                   # O'Neal: 120% above the 200-day
            k = float(name[7:]) / 100
            with np.errstate(invalid='ignore'):
                return F.c >= (1 + k) * F.sma(200)
        raise KeyError(name)

    # ----- stages -----
    def pool(self, A, cfg):
        """The draft pool: 20-day turnover >= 20M USD and price >= 5 (US), ADR >= 3%, close above the 50-day."""
        F = A['F']
        p = cfg.get('pool', {})
        with np.errstate(invalid='ignore'):
            m = F.liquid(p.get('turnover', 20e6)) & (F.adr >= p.get('adr', 3.0))
            if A['market'] == 'us' and p.get('price', 5.0) != 5.0:
                m = (F.to20 >= p.get('turnover', 20e6)) & (F.raw >= p['price']) & (F.adr >= p.get('adr', 3.0))
            if p.get('above50', True):
                m &= F.c > F.sma(50)
            if p.get('trend200'):                       # v5: above a 200-day line that rose over 20 sessions
                s200 = F.sma(200)
                m &= (F.c > s200) & (s200 > lag(s200, 20))
            for ok in self.pool_screens(A, cfg).values():
                m &= ok
            if cfg.get('pref_min') is not None:         # v5: preference score of this close >= pref_min
                m &= self.pref_raw(A, cfg) >= cfg['pref_min']
        return m

    def pool_screens(self, A, cfg):
        """The opt-in screens of cfg['pool'] (all on that row's close, so a decision on d reads row d-1): above200,
        near (within this of the 52-week or since-listing high), atr50_max (closed less than this many ATRs above
        the 50-day), ext10_max (closed no more than this above the 10 EMA).  Part of the pool, so part of every kind's
        placebo pool."""
        F, p = A['F'], cfg.get('pool', {})
        out = {}
        with np.errstate(invalid='ignore'):
            if p.get('above200'):
                out['above200'] = F.c > F.sma(200)
            if p.get('near') is not None:
                out['near'] = F.c >= (1 - p['near']) * self.high52(F)
            if p.get('atr50_max') is not None:
                out['atr50_max'] = (F.c - F.sma(50)) < p['atr50_max'] * F.atr14
            if p.get('ext10_max') is not None:
                out['ext10_max'] = F.c <= (1 + p['ext10_max']) * F.ema(10)
        return out

    def pool_misses(self, A, cfg):
        """name -> where that condition of pool() fails (as of the row); together they are exactly ~pool(): the
        out-of-pool reasons of twin_kit.audit."""
        F, p = A['F'], cfg.get('pool', {})
        with np.errstate(invalid='ignore'):
            out = dict(turnover=~(F.to20 >= p.get('turnover', 20e6)), adr=~(F.adr >= p.get('adr', 3.0)))
            if A['market'] == 'us':
                out['price'] = ~(F.raw >= p.get('price', 5.0))
            if p.get('above50', True):
                out['above50'] = ~(F.c > F.sma(50))
            if p.get('trend200'):
                s200 = F.sma(200)
                out['trend200'] = ~((F.c > s200) & (s200 > lag(s200, 20)))
            out.update({k: ~ok for k, ok in self.pool_screens(A, cfg).items()})
            if cfg.get('pref_min') is not None:
                out['pref'] = ~(self.pref_raw(A, cfg) >= cfg['pref_min'])
        return out

    # ----- v5 preference (studies/trader_replication/preference.py) -----
    def feature(self, A, name):
        """One v5 preference feature on row d from bars <= d (callers lag it: a decision on d reads row d-1)."""
        F = A['F']

        def f():
            if name == 'to20':
                return F.to20
            if name == 'adr':
                return F.adr
            if name == 'rs':
                return self.rs(A)
            if name == 'dist_hi252':
                return F.c / F.hi(252)
            if name == 'off_lo252':
                return F.c / self.low52(F)
            if name == 'above_sma200':
                return F.c / F.sma(200)
            if name == 'above_sma50':
                return F.c / F.sma(50)
            if name == 'range10_pct':
                return F.range(10)
            if name == 'range10_adr':
                return F.range(10) / F.adr
            if name == 'vol10_50':
                return F.vol(10) / F.vol(50)
            if name.startswith('ret'):
                return F.ret(int(name[3:]))
            if name == 'dist_ema20_adr':
                return (F.c / F.ema(20) - 1) * 100 / F.adr
            raise KeyError(name)
        return F.get(('v5_feature', name), f)

    def pref_model(self, cfg):
        import json
        return json.loads((self.reports / cfg['pref_model']).read_text(encoding='utf-8'))

    def pref_raw(self, A, cfg):
        """The preference score of each (row, name) from bars <= that row (preference.score on the model's columns,
        scored a block of rows at a time); NaN below the model's liquidity floor."""
        from studies.trader_replication import preference as P
        F = A['F']
        model = self.pref_model(cfg)

        def f():
            cols = [self.feature(A, n) for n in model['columns']]
            T, N = cols[0].shape
            out = np.full((T, N), np.nan)
            for a in range(0, T, 64):
                X = np.stack([c[a:a + 64].reshape(-1) for c in cols], axis=1)
                out[a:a + 64] = P.score(X, model).reshape(-1, N)
            return out
        return F.get(('v5_pref', cfg['pref_model'], json_digest(model)), f)

    def strength_ok(self, A, cfg):
        F, s = A['F'], cfg.get('strength', '')
        if not s:
            return np.ones(F.c.shape, bool)
        if s.startswith('rs'):
            return lag(self.rs(A)) >= int(s[2:]) / 100
        if s.startswith('st'):                          # the board's strength (best of 1 / 3 / 6-month percentiles)
            return lag(S.strength(F)) >= int(s[2:]) / 100
        if s == 'up100':
            with np.errstate(invalid='ignore'):
                return lag(F.c >= 2 * F.lo(252))
        raise ValueError(s)

    def kind_strength(self, A, cfg, kind, ok):
        """ok and, for a kind named in cfg['strength_by_kind'] ({kind: [strength, ...]}), every one of its own
        strength rules too (as of t-1, like strength_ok): a narrower 'what is strong' for that setup only."""
        for s in cfg.get('strength_by_kind', {}).get(kind, ()):
            ok = ok & self.strength_ok(A, dict(cfg, strength=s))
        return ok

    def rs(self, A):
        F = A['F']
        return F.rank('rs', .4 * F.ret(63) + .2 * F.ret(126) + .2 * F.ret(189) + .2 * F.ret(252))

    def setups(self, A, cfg):
        """name -> (mask, level or fill, stop) of day-t triggers."""
        F = A['F']
        out = {}
        names = cfg.get('setups', ['hi52'])
        if 'hi52' in names:
            sc = cfg.get('screen', {})                          # F3: the board's researcher floors, by name
            st = [x for x in S.ChristianFlanders().run(F, sc.get('adr', 3), sc.get('above50', True))['setups']
                  if x.kind == 'triggered'][0]
            out['hi52'] = (st.mask, st.price, F.l)
        pool = lag(self.pool(A, cfg))                         # known before the day's trades
        if 'ep' in names:
            o = dict(EP, **cfg.get('ep', {}))
            with np.errstate(invalid='ignore', divide='ignore'):
                m = F.o / lag(F.c) - 1 >= o['gap']
                if o['rvol']:
                    m &= F.turnover >= o['rvol'] * lag(F.to20)      # the whole day's turnover: known at the close
                if o['near'] is not None:
                    m &= F.o >= (1 - o['near']) * lag(F.hi(252))   # gaps into (or near) the 52-week high
                if o['far_low'] is not None:                         # not an EP near the lows
                    m &= F.o >= (1 + o['far_low']) * lag(self.low52(F))
                m &= lag(self.ep_pool(A, cfg))
            out['ep'] = (m, F.o, F.l)
        with np.errstate(invalid='ignore', divide='ignore'):
            if 'brk52' in names:                                    # any break of the prior 52-week high
                prior = lag(F.hi(252))
                m = pool & (F.h > prior)
                out['brk52'] = (m, np.fmax(F.o, prior), F.l)
            if 'brkv' in names:                                     # his breakout: a close over the prior 52-week
                o = dict(BRKV, **cfg.get('brkv', {}))               # high (listing: the high since listing for a
                prior = lag(self.high52(F) if o['listing'] else F.hi(252))   # name listed under a year, his
                base = pool                                         # "all-time high") on an up day of at least
                if o['listing']:                                    # up_adr ADRs and rvol x the 20-day turnover;
                    base = lag(F.liquid(cfg.get('pool', {}).get('turnover', 20e6))       # no base required.  A
                               & (F.adr >= cfg.get('pool', {}).get('adr', 3.0))          # new listing has no
                               & ~(F.c <= F.sma(50)))                                    # 50-day yet: not a fail
                m = (base & (F.c > prior) & (F.c / lag(F.c) - 1 >= o['up_adr'] * lag(F.adr) / 100)
                     & (F.turnover >= o['rvol'] * lag(F.to20)))
                out['brkv'] = (m, np.fmax(F.o, prior), F.l)
            if 'pp' in names:                                       # power play / high tight flag
                o = dict(PP, **cfg.get('pp', {}))
                flag_hi = lag(F.hi(o['flag']))
                m = (pool & lag(F.hi(40) / F.lo(40) >= 1 + o['gain'])
                     & lag(F.range(o['flag']) <= o['depth'] * 100) & lag(F.c >= (1 - o['depth']) * F.hi(40))
                     & (F.h > flag_hi))
                out['pp'] = (m, np.fmax(F.o, flag_hi), F.l)
            if 'pb' in names:                                       # pullback into the 10 / 20 EMA, then its high
                e10, e20 = F.ema(10), F.ema(20)
                ready = (F.l <= e10 * 1.01) & (F.c >= e20) & (e10 > e20)
                if not cfg.get('no50'):
                    ready &= F.c > F.sma(50)
                up = cfg.get('pb', {}).get('up')
                if up is not None:                                  # only names up (1 + up)x from the 52-week low
                    ready &= F.c >= (1 + up) * self.low52(F)
                level = lag(F.h)
                m = pool & lag(ready) & (F.h > level)
                out['pb'] = (m, np.fmax(F.o, level), F.l)
            if 'vcp' in names:                                      # contractions with supply drying up
                pivot = lag(F.hi(10))
                ready = ((F.range(5) < F.range(5, 5)) & (F.range(5, 5) < F.range(10, 10)) & (F.range(5) <= 10)
                         & (F.vol(10) < F.vol(50)) & (F.c >= .95 * F.hi(10)))
                m = pool & lag(ready) & (F.h > pivot)
                out['vcp'] = (m, np.fmax(F.o, pivot), F.l)
        if any(k in names for k in self.causal_kinds):
            out.update(self.causal_setups(A, cfg, [k for k in names if k in self.causal_kinds]))
        return out

    def stop_ref(self, A, cfg, kind):
        """The stop level of a causal kind, known at the prior close: 'l1' the prior day's low, 'lo5' / 'lo10' the
        lowest low of the 5 / 10 sessions to the prior close (the contraction's low)."""
        F = A['F']
        ref = cfg.get('stop_ref_by_kind', {}).get(kind, cfg.get('stop_ref', 'l1'))
        if ref not in STOP_REFS:
            raise ValueError(f'stop_ref {ref!r}: one of {STOP_REFS}')
        return lag({'l1': F.l, 'lo5': F.lo(5), 'lo10': F.lo(10)}[ref])

    def causal_setups(self, A, cfg, names):
        """kind -> (mask, fill level, stop level) of the causal kinds; A['v5'][kind] keeps what the reservation and
        the placebo need: 'armed' (the resting order exists: pattern and pool as of the prior close), 'pivot' (the
        buy-stop) and 'pool' (the names the kind can come from, as of the prior close).  Every array a decision on
        row d reads here is lagged (rows <= d-1), except the day's open (EP: the gap) and high (did the stop trade)."""
        F = A['F']
        for k in CLOSE_READS:                           # the legacy EP's same-day volume reads are not causal
            if cfg.get('ep_c', {}).get(k):
                raise ValueError(f'causal EP cannot read the day\'s {k}')
        base = lag(self.pool(A, cfg))
        out, info = {}, A.setdefault('v5', {})
        stops = {}                                      # one array per stop level, shared by the kinds that use it
        levels = []                                     # and one (pivot, fill level) per distinct pivot
        with np.errstate(invalid='ignore', divide='ignore'):
            for kind in names:
                if kind == 'ep_c':
                    o = dict(EP_C, **cfg.get('ep_c', {}))
                    pool = lag(self.ep_pool(A, cfg))
                    m = pool & (F.o / lag(F.c) - 1 >= o['gap'])
                    if o['near'] is not None:           # gaps into (or near) the prior 52-week high
                        m &= F.o >= (1 - o['near']) * lag(self.high52(F))
                    if o['far_low'] is not None:        # not an EP near the lows
                        m &= F.o >= (1 + o['far_low']) * lag(self.low52(F))
                    if o['quiet'] is not None:          # not up much over the prior 3 months (S01 / S04)
                        m &= lag(F.ret(63)) < o['quiet']
                    if o['escape']:                     # opens out of the range of the n sessions to the prior close
                        if o['escape_on'] not in ('high', 'close'):
                            raise ValueError(f"escape_on {o['escape_on']!r}: 'high' or 'close'")
                        n = o['escape']
                        top = F.hi(n) if o['escape_on'] == 'high' else F.get(
                            ('max_close', n), lambda: S.rolling(F.c, n, 'max'))
                        m &= F.o > lag(top)
                    info[kind] = dict(armed=m, pivot=None, pool=pool)
                    orh = cfg.get('ep_orh_adr')
                    if orh:                             # v5.2 opening-range buffer: the gap is read at the open and a
                        adr = lag(F.adr)                # buy-stop rests `orh` ADRs (t-1) above it; the day trades up
                        trigger = F.o * (1 + orh * adr / 100)   # to it.  No positive buffer (a halted or flat name's
                        buffered = (adr > 0) & (trigger > F.o)  # zero ADR): no entry, never a fill at the open
                        out[kind] = (m & buffered & (F.h >= trigger), trigger, np.full(F.c.shape, np.nan))
                    else:
                        out[kind] = (m, F.o, np.full(F.c.shape, np.nan))
                    continue
                if kind == 'vcp_c':
                    o = dict(VCP_C, **cfg.get('vcp_c', {}))
                    ready = ((F.range(5) < F.range(5, 5)) & (F.range(5, 5) < F.range(10, 10))
                             & (F.range(5) <= o['tight']) & (F.vol(10) < F.vol(50)) & (F.c >= .95 * F.hi(10)))
                    pivot = lag(F.hi(10))
                elif kind == 'pp_c':
                    o = dict(PP_C, **cfg.get('pp_c', {}))
                    ready = ((F.hi(40) / F.lo(40) >= 1 + o['gain']) & (F.range(o['flag']) <= o['depth'] * 100)
                             & (F.c >= (1 - o['depth']) * F.hi(40)))
                    pivot = lag(F.hi(o['flag']))
                elif kind == 'brk_c':
                    o = dict(BRK_C, **cfg.get('brk_c', {}))
                    ready = (F.c >= (1 - o['near']) * self.high52(F)) & (F.range(10) <= o['tight'])
                    if o['pivot_near'] is not None:
                        ready &= F.c >= (1 - o['pivot_near']) * F.hi(10)
                    pivot = lag(F.hi(10))
                elif kind == 'pb_c':
                    e10, e20 = F.ema(10), F.ema(20)
                    ready = (F.l <= e10 * 1.01) & (F.c >= e20) & (e10 > e20) & (F.c > F.sma(50))
                    pivot = lag(F.h)
                else:
                    ready, pivot = self.causal_pattern(A, cfg, kind)
                same = next((x for x in levels if np.array_equal(x[0], pivot, equal_nan=True)), None)
                if same is None:
                    same = pivot, np.fmax(F.o, pivot)
                    levels.append(same)
                pivot, level = same
                pool_k = base                                   # the names this kind's resting orders can come from:
                if kind in cfg.get('strength_by_kind', {}):     # the pool's floors and preference as of t-1 and the
                    pool_k = self.kind_strength(A, cfg, kind, base)   # kind's own strength rule (t-1) (v5.2: the
                armed = pool_k & lag(ready) & np.isfinite(pivot)      # placebo draws from this, not the wider pool)
                info[kind] = dict(armed=armed, pivot=pivot, pool=pool_k)
                # a buy-stop trades at its pivot: an open at or through it fills whatever the high turns out to be
                trig = armed & (np.fmax(F.o, F.h) >= pivot)
                if cfg.get('gap_atr') is not None:      # an open more than gap_atr ATRs (t-1) over the pivot is not
                    runaway = trig & (F.o - pivot > cfg['gap_atr'] * lag(F.atr14))       # chased: known at the open,
                    info[kind]['skipped'] = runaway     # so neither a buy point nor an add signal
                    trig &= ~runaway
                if cfg.get('lod_atr') is not None:      # "not bought more than k ATRs above the day's low": the low so
                    far = trig & (pivot - F.o > cfg['lod_atr'] * lag(F.atr14))      # far is at most the open, so an
                    info[kind]['skipped'] = info[kind].get('skipped', False) | far  # open that far under the pivot
                    trig &= ~far                        # already rules the touch out: known at the open, like gap_atr
                ref = cfg.get('stop_ref_by_kind', {}).get(kind, cfg.get('stop_ref', 'l1'))
                if ref not in stops:
                    stops[ref] = self.stop_ref(A, cfg, kind)
                out[kind] = (trig, level, stops[ref])
        return out

    def causal_pattern(self, A, cfg, kind):
        """(ready, pivot) of a subclass's own causal kind: ready on a row from that row's close (it is lagged before
        it arms), pivot already lagged (the buy-stop known the night before)."""
        raise ValueError(kind)

    def kind_pools(self, A, cfg, kinds):
        """kind -> the names that setup can come from, as of the day before (its own floors, not the day's pattern):
        the placebo draws each entry's random name from its kind's pool.  hi52 runs the board's screen, whose floors
        are fixed there (20M, ADR >= 3%, above the 50-day); an EP comes from ep_pool; the rest use the pool."""
        F = A['F']
        base = lag(self.pool(A, cfg))
        out = {}
        with np.errstate(invalid='ignore'):
            for k in kinds:
                if k == 'hi52':
                    sc = cfg.get('screen', {})
                    m = F.liquid(20e6) & (F.adr >= sc.get('adr', 3))
                    out[k] = lag(m & (F.c > F.sma(50)) if sc.get('above50', True) else m)
                elif k == 'ep':
                    out[k] = lag(self.ep_pool(A, cfg))
                elif k in self.causal_kinds:            # the exact pool the kind's orders were armed from
                    out[k] = A['v5'][k]['pool']
                else:
                    out[k] = base
        return out

    def intraday_kinds(self, cfg, kinds):
        """Kinds whose fill is at a level or the open (entry modes other than 'close')."""
        return tuple(k for k in kinds if cfg.get('entry_by_kind', {}).get(k, cfg.get('entry', 'level')) != 'close')

    @staticmethod
    def low52(F):
        """The 52-week low; a name listed less than a year: its lowest so far."""
        def f():
            low = np.fmin.accumulate(np.where(np.isnan(F.l), np.inf, F.l), axis=0)
            return np.where(np.isfinite(F.lo(252)), F.lo(252), low)
        return F.get('low52_or_listing', f)

    @staticmethod
    def high52(F):
        """The 52-week high; a name listed less than a year: its highest so far (his all-time high)."""
        def f():
            high = np.fmax.accumulate(np.where(np.isnan(F.h), -np.inf, F.h), axis=0)
            return np.where(np.isfinite(F.hi(252)), F.hi(252), np.where(np.isfinite(high), high, np.nan))
        return F.get('high52_or_listing', f)

    def ep_pool(self, A, cfg):
        """Names an EP can come from: the pool's turnover and price floors only (an EP may gap from below its
        50-day; his liquidity worry is the spread, not the trend)."""
        p = cfg.get('ep_pool', cfg.get('pool', {}))
        F = A['F']
        with np.errstate(invalid='ignore'):
            return (F.to20 >= p.get('turnover', 20e6)) & (F.raw >= p.get('price', 5.0)) if A['market'] == 'us' \
                else F.liquid(0)

    def entries(self, A, cfg, masks):
        F = A['F']
        c, l, o = F.c, F.l, F.o
        mode, smin, cap = cfg.get('entry', 'level'), cfg.get('stop_min', .01), cfg.get('stop_cap', 0.0)
        prio = self.priority(A, cfg)
        out = [[] for _ in range(len(c))]
        reserved = self.reserve(A, cfg, masks, prio)
        for kind, (m, level, stop) in masks.items():
            mode = cfg.get('entry_by_kind', {}).get(kind, cfg.get('entry', 'level'))
            if mode in ('causal_stop', 'open_causal'):
                self.causal_entries(A, cfg, kind, mode, m, level, stop, prio, reserved, out)
                continue
            for d, j in zip(*np.nonzero(m)):
                if d == 0 or not np.isfinite(c[d, j]):
                    continue
                pct = cfg.get('open_pct', .06)
                if mode in ('level', 'level_pess'):
                    fill, s = level[d, j], stop[d, j]
                elif mode == 'close':
                    fill, s = c[d, j], l[d, j]
                    if kind != 'ep' and kind not in cfg.get('close_any', ()) and not c[d, j] > level[d, j]:
                        continue                                   # close-confirmed breakout (close_any: any
                                                                   # close on a day the level traded)
                elif mode == 'open_pct':
                    fill = max(o[d, j], level[d, j]) if kind != 'ep' else o[d, j]
                    s = fill * (1 - pct)
                else:
                    raise ValueError(mode)
                if not (np.isfinite(fill) and np.isfinite(s) and fill > 0):
                    continue
                s = min(s, fill * (1 - smin))
                if cap:
                    s = max(s, fill * (1 - cap))
                exit0 = None
                if mode == 'level_pess' and c[d, j] < fill:
                    exit0 = s                                      # assume the low came after the fill
                elif mode == 'open_pct' and l[d, j] <= s:
                    exit0 = s                                      # a fixed stop below the open: exact
                pr = prio[d, j]
                pr = pr if np.isfinite(pr) else 0.0
                order = cfg.get('kind_order')
                if order:                                       # the day's setups in this order, then priority
                    pr = pr + 10.0 * (order.index(kind) if kind in order else len(order))
                if cfg.get('ep_first'):
                    pr = pr - 10.0 * (kind == 'ep')             # the day's EPs before its breakouts
                out[d].append((pr, int(j), 1, float(fill), float(s), kind, exit0))
        return out

    def reserve(self, A, cfg, masks, prio):
        """cfg['orders'] = N: each night the N best-ranked (prior-close priority) armed resting orders of the
        causal buy-stop kinds, one per name; only those can fill the next day (the capital reserved the night
        before, not a ranking of the names that happened to trigger).  None: every armed order rests."""
        n = cfg.get('orders')
        if not n:
            return None
        kinds = [k for k in masks if k in A.get('v5', {}) and A['v5'][k]['pivot'] is not None
                 and cfg.get('entry_by_kind', {}).get(k, cfg.get('entry')) == 'causal_stop']
        if not kinds:
            return None
        armed = np.zeros(prio.shape, bool)
        for k in kinds:
            armed |= A['v5'][k]['armed']
        out = []
        for d in range(len(prio)):
            js = np.flatnonzero(armed[d])
            if len(js) > n:
                p = np.where(np.isfinite(prio[d, js]), prio[d, js], np.inf)
                js = js[np.lexsort((js, p))[:n]]
            out.append(set(int(j) for j in js))
        return out

    def causal_entries(self, A, cfg, kind, mode, m, level, stop, prio, reserved, out):
        """'causal_stop': the resting buy-stop at the pivot (A['v5'][kind]['pivot'], known the night before) fills
        at max(open, pivot) when the open or the high is at or above it; a day that opens more than gap_cap above the pivot is not chased; the stop is the
        kind's prior-close stop level, kept between max_stop (or max_stop_adr[kind] ADRs as of the prior close, the
        tighter) and stop_min below the fill.  'open_causal': bought at the open, the stop min(ep_stop_cap,
        ep_adr_mult ADRs as of the prior close) below it.  Either way the day's low reaching the stop stops it that
        day (day_exit = stop: the stop is known at the fill, so this is exact up to the same-bar order).  cfg
        'pilot': the new position is at most this share of equity (the entry's own cap; adds may take it to the
        rules' max_position)."""
        F = A['F']
        o, l = F.o, F.l
        smin, cap = cfg.get('stop_min', .01), cfg.get('max_stop', .08)
        gap_cap = cfg.get('gap_cap')
        adr = lag(F.adr)
        k_adr = cfg.get('max_stop_adr', {}).get(kind)
        info = A['v5'][kind]
        order = cfg.get('kind_order')
        for d, j in zip(*np.nonzero(m)):
            if d == 0 or not np.isfinite(o[d, j]):
                continue
            if mode == 'causal_stop':
                if info['pivot'] is None:
                    raise ValueError(f'{kind}: a causal stop entry needs a pivot')
                if reserved is not None and int(j) not in reserved[d]:
                    continue
                piv = info['pivot'][d, j]
                if gap_cap is not None and o[d, j] > piv * (1 + gap_cap):
                    continue
                fill, s = level[d, j], stop[d, j]
                w = cap
                if k_adr and np.isfinite(adr[d, j]):
                    w = min(w, k_adr * adr[d, j] / 100)
            elif cfg.get('ep_orh_adr'):
                # v5.2 opening-range buffer: the buy-stop level (the open plus ep_orh_adr ADRs, level[d, j]) is
                # known at the open and the day traded up to it (mask); the stop is known at the fill: the open
                # less min(ep_stop_cap, ep_adr_mult ADRs), no more than ep_stop_cap below the fill
                fill = level[d, j]
                cap_ep = cfg.get('ep_stop_cap', .10)
                w = cap_ep
                mult = cfg.get('ep_adr_mult', 1.0)
                wo = min(cap_ep, mult * adr[d, j] / 100) if mult is not None and np.isfinite(adr[d, j]) else cap_ep
                s = max(o[d, j] * (1 - wo), fill * (1 - cap_ep))
            else:
                fill = o[d, j]
                w = cfg.get('ep_stop_cap', .10)
                mult = cfg.get('ep_adr_mult', 1.0)            # None: the cap alone (a fixed stop below the open)
                if mult is not None and np.isfinite(adr[d, j]):
                    w = min(w, mult * adr[d, j] / 100)
                s = fill * (1 - w)
            if not (np.isfinite(fill) and fill > 0):
                continue
            if not np.isfinite(s):
                s = fill * (1 - w)
            s = min(max(s, fill * (1 - w)), fill * (1 - smin))
            exit0 = float(s) if l[d, j] <= s else None
            pr = prio[d, j]
            pr = pr if np.isfinite(pr) else 1e6
            if order:
                pr = pr + 1e7 * (order.index(kind) if kind in order else len(order))
            # 9:30 open fills (an opening print at or through the pivot, or an EP bought at the open) come
            # strictly before any order that only touches its level later in the day: slots, capital and the
            # daily count go to them first, whatever the day's highs turn out to be (v5.2 gate 1)
            if (mode == 'open_causal' and not cfg.get('ep_orh_adr')) or (mode == 'causal_stop' and o[d, j] >= piv):
                pr -= OPEN_FIRST
            pilot = cfg.get('pilot')
            out[d].append((pr, int(j), 1, float(fill), float(s), kind, exit0) + ((None, float(pilot)) if pilot else ()))

    def priority(self, A, cfg):
        """Lower goes first."""
        p = cfg.get('priority', 'strength')
        if p == 'pref':                                  # v5: best preference score as of t-1 first; equal
            score = lag(self.pref_raw(A, cfg))           # scores (the five-bin sum is coarse) by the tiebreak,
            tie = cfg.get('tiebreak')                    # also as of t-1: 'rs' composite RS percentile
            if tie == 'rs':
                score = score + TIE_RS * np.nan_to_num(lag(self.rs(A)))
            elif tie:
                raise ValueError(tie)
            return -score
        if p == 'strength':
            return -lag(S.strength(A['F']))
        if p == 'rs':
            return -lag(self.rs(A))
        if p == 'rvol':
            return -(A['F'].turnover / lag(A['F'].to20))
        if p == 'turnover':                              # the most liquid first (20-day turnover as of t-1)
            return -lag(A['F'].to20)
        if p == 'off_low':                               # "up the most off the 52-week lows" (8vX@00:23:48), t-1
            F = A['F']
            with np.errstate(invalid='ignore', divide='ignore'):
                return -lag(F.c / self.low52(F))
        raise ValueError(p)

    def market_ok(self, A, cfg):
        f = cfg.get('filter', '')
        if not f:
            return None
        from studies.trader_screens.scan import index_above
        return lag(index_above(A['F'], int(f[3:])))

    def market_gate(self, A, cfg):
        return self.market_ok(A, cfg)

    def build(self, A, cfg, trace=None):
        pool = self.pool(A, cfg)
        ok = self.strength_ok(A, cfg)
        masks = {k: (m & self.kind_strength(A, cfg, k, ok), lv, st)
                 for k, (m, lv, st) in self.setups(A, cfg).items()}                   # each carries its pool
        mask = np.zeros(pool.shape, bool)
        for m, _, _ in masks.values():
            mask |= m
        A['sig_all'] = mask                        # a new buy point on a name already held: his pyramid adds
        entries = self.entries(A, cfg, masks)
        if trace is not None:
            trace.update(pool=pool, strength=ok, **{f'setup_{k}': m for k, (m, _, _) in masks.items()})
            trace['raw'] = entries
        gate = self.market_ok(A, cfg)
        if gate is not None:
            entries = [e if gate[d] else [] for d, e in enumerate(entries)]
        if trace is not None:
            trace['filtered'] = entries
            trace['capped'] = entries              # the daily cap is the engine's (successful opens, as the board)
        costs = study.COSTS[A['market']]
        ro = {k: tuple(v) if isinstance(v, list) else v for k, v in cfg.get('rule_opts', {}).items()}
        kw = {'buy_cost': costs[0], 'sell_cost': costs[1], **ro}    # rule_opts may override the costs (robust)
        rules = v5_rules(Y.Rules(), max_new_long=cfg.get('max_new', 0), **kw)
        rules = replace(rules, intraday_kinds=tuple(rules.intraday_kinds) + self.intraday_kinds(cfg, list(masks)))
        # placebo names: each entry's random name comes from its own kind's pool (kind_pools) as of the day before,
        # the same information time as Martin Luk's pool (docs/TRADER_PROTOCOL_CN.md); never the day's own signals.
        # The returned pool is his pool with every kind's pool added (it holds every name a setup can take).
        kinds = self.kind_pools(A, cfg, list(masks))
        A['kind_pools'] = kinds
        placebo_pool = lag(pool | (self.ep_pool(A, cfg) if 'ep' in masks else False))
        for m in kinds.values():
            placebo_pool = placebo_pool | m
        return entries, rules, mask, placebo_pool

    def short_setups(self, A, sc):
        """His short side (RULES ⑧; 6aOnCK1gv2w@01:24:20-01:26:00, 8vX0kp766aA@00:31:00-00:33:00): "in a bear market
        ... rallies into a declining 200 day moving average, low-risk short points"; Micron shorted "on the gap down
        ... on earnings ... when it gapped away from the 200 day" after the 200-day "rejected it four times".

        r200     a sell-short limit at the 200-day line of the day before, armed when the name closed under a 200-day
                 that is falling (below its value 20 sessions earlier); filled when the day opens under the line and
                 trades up to it (shorts.level_entries)
        gap200   sold at the open of a gap down of at least `gap` (10%: his EP gap turned over) under a falling 200-day
                 that turned back at least `rejections` (1) rally in the last 60 sessions (a high at or above the line,
                 a close under it); the open is the day's first price, so this is decided at the open
        Pool: his long pool's floors (20-day turnover >= 20M USD, price >= 5, ADR >= 2%) as of t-1."""
        F = A['F']
        with np.errstate(invalid='ignore', divide='ignore'):
            pool = lag(F.liquid(sc.get('turnover', 20e6)) & (F.adr >= sc.get('adr', 2.0)))
            s200 = F.sma(200)
            falling = s200 < lag(s200, 20)
            under = lag((F.c < s200) & falling)
            reject = (F.h >= s200) & (F.c < s200)
            n = np.zeros(F.c.shape)
            for k in range(1, 61):
                n += lag(reject, k)
            gap = (F.o / lag(F.c) - 1 <= -sc.get('gap', .10)) & under & (n >= sc.get('rejections', 1))
        out = {}
        names = sc.get('setups', ['r200', 'gap200'])
        if 'r200' in names:                          # r200_rej: the line already turned back this many rallies in
            k = sc.get('r200_rej', 0)                # the last 60 sessions ("rejected four times", Micron)
            out['r200'] = dict(armed=pool & under & (n >= k) if k else pool & under, level=lag(s200))
        if 'gap200' in names:
            out['gap200'] = dict(armed=pool & gap, at_open=True)
            if sc.get('gap_stop') == 'sma150':       # S2: MU "tapped the 150 and got within 20 cents of my stop":
                out['gap200']['stop_line'] = lag(F.sma(150)) * 1.01     # the stop just above yesterday's 150-day
        return out, pool

    def his_entry(self, A, d, j, cfg):
        """His ticker on his day with our execution: the close, stop at the day's low (at least stop_min, at most
        stop_cap below the fill: the same stop rule as entries)."""
        c, l = A['close'][d, j], A['low'][d, j]
        if not (np.isfinite(c) and np.isfinite(l) and c > 0):
            return None
        s = min(l, c * (1 - cfg.get('stop_min', .01)))
        if cfg.get('stop_cap', 0.0):
            s = max(s, c * (1 - cfg['stop_cap']))
        return (0.0, j, 1, c, s, 'his')


STUDY = Flanders()

if __name__ == '__main__':
    study.main(STUDY, sys.argv)
