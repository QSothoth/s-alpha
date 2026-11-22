"""Clement Ang through skills/trader-replication, on the same machinery as the Flanders study (entries, stop
modes, pools, the generic loop); only his stages and numbers differ.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.clement_ang.replicate round R1

The starting point (DRAFT) is the board's draft (studies/trader_screens/screens.py ClementAng + its book): the
2026 wide screen (above the 50 / 200-day, 20-day turnover >= 50M, ADR >= 3%), the fine screen (ADR >= 4%, within
10% of the 52-week high, < 4 ATR above the 50-day, 5-day range <= 2 ADR), bought over yesterday's high unless
already 0.6 ATR above the day's low, stop at the day's low, 0.3% risk, 30% per name, 100% gross, 2 a day, 8 open,
out on a close below the 20-day.  His rules and sources: notes/RULES_CN.md; his trades: notes/trades.csv.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

from studies.christian_flanders import replicate as CF
from studies.trader_replication import study
from studies.trader_screens import screens as S

ROOT = Path(__file__).resolve().parents[2]
lag = S.lag

DRAFT = dict(
    setups=['fine'],
    entry='level', stop_min=.01, stop_cap=0.0, priority='strength', max_new=2, strength='', filter='',
    pool=dict(turnover=50e6, adr=3.0, above50=True),
    rule_opts=dict(risk=.003, max_position=.30, max_gross=1.0, max_open=8, trail='sma20', arm_trail_on_entry=True,
                   trims=()),
)
FINE = dict(adr=4.0, near=.10, atr50=4.0, tight=2.0)   # the board's fine screen (CA1 + researcher values)


FINE_C = dict(tight=2.0)     # v5: the fine list's contraction, 5-day range <= tight ADRs (the list's other
                             # conditions are the pool's screens: cfg['pool'] above200 / near / atr50_max)


class Clement(CF.Flanders):
    id, name = 'clement_ang', 'Clement Ang'
    causal_kinds = CF.CAUSAL_KINDS + ('fine_c',)
    root = ROOT / 'studies' / 'clement_ang'
    ledger = root / 'notes' / 'trades.csv'
    cutoff = '2026-01-01'           # PREREG_R1: selection = trades whose window starts before this day
    full = ('2024-01-02', '2026-10-16')
    home = ('us',)
    his = {'2024': dict(ret=.793, win=.30, avg_win=.054, avg_loss=-.021, days_win=3, days_loss=.8, per_year=800),
           '2025': dict(ret=1.404, win=.30, avg_win=.054, avg_loss=-.021, days_win=3, days_loss=.8, per_year=1294)}
    base = DRAFT

    def feature(self, A, name):
        """His preference features (bars <= the row).  rs_phase: how far the relative-strength line is over its own
        21-day EMA (the continuous form of his "RS phase": a yes / no cannot be cut into fifths)."""
        F = A['F']
        if name == 'adr20':
            return super().feature(A, 'adr')
        if name == 'atr50_dist':
            return F.get(('v5_feature', name), lambda: (F.c - F.sma(50)) / F.atr14)
        if name == 'range5_adr':
            return F.get(('v5_feature', name), lambda: F.range(5) / F.adr)
        if name == 'rs_phase':
            def f():
                from studies.trader_screens.scan import pool_index
                line = F.c / pool_index(F)[:, None]
                return line / S.ema(line, 21) - 1
            return F.get(('v5_feature', name), f)
        return super().feature(A, name)

    def causal_pattern(self, A, cfg, kind):
        """fine_c: his fine list's low cheat / VCP: a tight 5 days as of the prior close (the list's trend, ADR,
        near-high and extension screens are the pool's), the buy-stop over the prior day's high."""
        F = A['F']
        if kind == 'fine_c':
            o = dict(FINE_C, **cfg.get('fine_c', {}))
            with np.errstate(invalid='ignore'):
                return F.range(5) <= o['tight'] * F.adr, lag(F.h)
        return super().causal_pattern(A, cfg, kind)

    def setups(self, A, cfg):
        F = A['F']
        out = {k: v for k, v in super().setups(A, dict(cfg, setups=[
            s for s in cfg.get('setups', []) if s in ('ep', 'brk52', 'pp', 'vcp') + self.causal_kinds])).items()}
        names = cfg.get('setups', ['fine'])
        if 'fine' in names and not cfg.get('fine'):
            st = [x for x in S.ClementAng().run(F)['setups'] if x.kind == 'triggered'][0]
            out['fine'] = (st.mask & ~st.skip, st.price, F.l)
        elif 'fine' in names:                                   # the board's fine screen with its researcher values
            o = dict(FINE, **cfg['fine'])                       # replaced (near the high, tightness, extension)
            adr, atr = F.adr, F.atr14
            p = cfg.get('pool', {})
            with np.errstate(invalid='ignore'):
                wide = ((F.c > F.sma(50)) & (F.c > F.sma(200)) & F.liquid(p.get('turnover', 50e6))
                        & (adr >= p.get('adr', 3.0)))
                fine = (wide & (adr >= o['adr']) & (F.c >= (1 - o['near']) * F.hi(252))
                        & ((F.c - F.sma(50)) < o['atr50'] * atr) & (F.range(5) <= o['tight'] * adr))
            trig, entry = S.triggered_from(F, fine, F.h)
            with np.errstate(invalid='ignore'):
                chase = entry - F.l > .6 * lag(atr)
            out['fine'] = (trig & ~chase, entry, F.l)
        if 'pb' in names:                                       # pullback into the 10 / 20 EMA in an up cycle
            e10, e20, s50 = F.ema(10), F.ema(20), F.sma(50)
            with np.errstate(invalid='ignore'):
                ready = (F.l <= e10 * 1.01) & (F.c >= e20) & (e10 > e20) & (F.c > s50)
                o = cfg.get('pb', {})
                if o.get('fine'):                               # only names on his fine list: ADR, near the
                    f = dict(FINE, **cfg.get('fine', {}))       # high, not extended from the 50-day
                    ready &= ((F.c > F.sma(200)) & (F.adr >= f['adr']) & (F.c >= (1 - f['near']) * F.hi(252))
                              & ((F.c - s50) < f['atr50'] * F.atr14))
                if o.get('rs'):                                 # composite RS percentile at least this
                    ready &= self.rs(A) >= o['rs'] / 100
                pool = lag(self.pool(A, cfg))
                level = lag(F.h)
                m = pool & lag(ready) & (F.h > level)
            out['pb'] = (m, np.fmax(F.o, level), F.l)
        if cfg.get('rs_phase'):                                 # his RS phase, as of the day before
            ok = lag(self.rs_phase(F))
            out = {k: (v[0] & ok if k in ('fine', 'pb') else v[0], v[1], v[2]) for k, v in out.items()}
        return out

    def kind_pools(self, A, cfg, kinds):
        """fine: the wide screen's floors (above the 50- and 200-day, the pool's turnover and ADR)."""
        out = super().kind_pools(A, cfg, kinds)
        if 'fine' in kinds:
            F, p = A['F'], cfg.get('pool', {}) if cfg.get('fine') else {}
            with np.errstate(invalid='ignore'):
                out['fine'] = lag((F.c > F.sma(50)) & (F.c > F.sma(200)) & F.liquid(p.get('turnover', 50e6))
                                  & (F.adr >= p.get('adr', 3.0)))
        return out

    def short_setups(self, A, sc):
        """His short side, "100% Gil Morales" (RULES ⑧; zw96qkUn9_g@00:57:46): late-stage failed bases on former
        leaders ("when the market turns negative, the former big stocks", @01:24) -- "watching a stock violate that
        20-day exponential moving average ... a wedging type of price action on low volume into the moving average
        and I'm timing that intraday as it reverses".  Armed for day t on t-1 data: a former leader (the board's
        strength >= `leader` (0.9) on some day of the last 60), a close under the 20 EMA on some day of the last
        `violate` (10) sessions while it is still under it, and the rally into it on low volume (the last 3 sessions'
        average volume under the 50-day's).

        fb20     a sell-short limit at the previous day's 20 EMA (the rally reaches the line; shorts.level_entries)
        fb20c    close-confirmed: the day's high reaches the previous 20 EMA, the day closes red under it (his
                 intraday reversal on daily bars), stop at the day's high
        Pool: his long pool's floors (20-day turnover >= 50M USD, price >= 5, ADR >= 3%) as of t-1."""
        F = A['F']
        with np.errstate(invalid='ignore', divide='ignore'):
            pool = lag(F.liquid(sc.get('turnover', 50e6)) & (F.adr >= sc.get('adr', 3.0)))
            e20 = F.ema(20)
            strong = S.strength(F) >= sc.get('leader', .9)
            under = F.c < e20
            leader = np.zeros(F.c.shape, bool)
            broke = np.zeros(F.c.shape, bool)
            for k in range(1, 61):
                leader |= lag(strong, k)
                if k <= sc.get('violate', 10):
                    broke |= lag(under, k)
            quiet = lag(F.vol(3) < F.vol(50))
            armed = pool & leader & broke & lag(under) & quiet
            if sc.get('run'):                         # late stage: the 3-month high at least (1 + run) x the
                armed &= lag(F.hi(63) >= (1 + sc['run']) * self.low52(F))   # 52-week low (or since listing)
            level = lag(e20)
            red = (F.h >= level) & (F.c < level) & (F.c < F.o)
        out = {}
        names = sc.get('setups', ['fb20'])
        if 'fb20' in names:
            out['fb20'] = dict(armed=armed, level=level)
        if 'fb20c' in names:
            out['fb20c'] = armed & red
        return out, pool

    @staticmethod
    def rs_phase(F):
        """The relative-strength line (close / the pool's equal-weight index) above its own 21-day EMA, and that
        EMA rising (zw96@01:31:01)."""
        def f():
            prev = lag(F.c)
            with np.errstate(invalid='ignore', divide='ignore'):
                r = np.where(F.rank_pool & np.isfinite(prev), F.c / prev - 1, np.nan)
                idx = np.cumprod(1 + np.nan_to_num(np.nanmean(r, axis=1)))[:, None]
                line = F.c / idx
                e = S.ema(line, 21)
                return (line > e) & (e > lag(e))
        return F.get('rs_phase', f)


STUDY = Clement()

if __name__ == '__main__':
    study.main(STUDY, sys.argv)
