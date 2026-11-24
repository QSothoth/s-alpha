"""Marios Stamatoudis through skills/trader-replication, on the Qullamaggie study (the board's leader breakout and EP,
his parabolic short), with his own numbers: EPs gapping >= 5% out of a range of months, a stop at the day's low no
wider than 1 ADR, 0.3% risk, 25% per name, no margin, at most 15 names, 3 a day, a quarter sold at 3R (his 2.5-3
ADR) with the stop then at cost, the rest out on a close below the 10-day line.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.marios_stamatoudis.replicate round R1

Rounds choose on the selection segment only (2024-01-02 -> 2025-12-31, PREREG_R0); `validate` runs the carried
configuration once on 2026-01-02 -> 2026-10-16.  His rules and sources: notes/RULES_CN.md; his trades:
notes/trades.csv (all but one dated trade are 2023, so diagnose / three move the period back to 2023-02).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from studies.trader_replication import study
from studies.trader_screens import screens as S

ROOT = Path(__file__).resolve().parents[2]
lag = S.lag

SELECT = ('2024-01-02', '2025-12-31')
VALIDATE = ('2026-01-02', '2026-10-16')
WINDOW = ('2024-01-02', '2026-10-16')

DRAFT = dict(
    setups=['brk', 'ep'],
    entry='close', stop_min=.01, stop_cap=0.0, priority='strength', max_new=3, strength='', filter='',
    stop_adr={'brk': 1.0, 'ep': 1.0},
    pool=dict(turnover=20e6, adr=4.0, above50=False),
    ep=dict(min_gap=.05, heavy=3.0, liquid=20e6, escape=63),
    rule_opts=dict(risk=.003, max_position=.25, max_gross=1.0, max_open=15, trail='sma10', arm_trail_on_entry=True,
                   trims=(3,), trim_frac=.25, breakeven_r=3.0, trim_day=0),
)


FLAG_C = dict(tight=3.0)     # v5: the right side within `tight` ADRs over 10 days (the board's value)
VOL_RANK = (40, 252, 20)     # v5 vol40_rank252: his scan's "40-day average volume in the top of the last year"
                             # (window, look-back, the fewest earlier values ranked against: the panel starts 2023-01)


class Marios(study.BurstStudy):
    id, name = 'marios_stamatoudis', 'Marios Stamatoudis'
    causal_kinds = study.CAUSAL_KINDS + ('flag_c',)
    root = ROOT / 'studies' / 'marios_stamatoudis'
    ledger = root / 'notes' / 'trades.csv'
    cutoff = '2024-01-01'           # PREREG_R0: the 2023 trades are the selection side; SMCI 2024-01-19 validation
    full = SELECT
    home = ('us',)
    his = {}                        # his USIC year (2023) is before the window
    his_behaviour = dict(win=.32, per_year=500)
    starts = ('2024-01-02', '2024-02-01', '2024-03-01', '2024-04-01', '2024-07-01', '2025-01-02')
    base = DRAFT

    def feature(self, A, name):
        """His scan's measures (bars <= the row).  vol40_rank252: the share of the previous up to 252 sessions' 40-day
        average volumes at or below this one; NaN (no contribution) until there are VOL_RANK[2] of them."""
        F = A['F']
        if name == 'adr20':
            return super().feature(A, 'adr')
        if name == 'vol40_rank252':
            def f():
                window, back, least = VOL_RANK
                x = F.vol(window)
                out = np.full(x.shape, np.nan)
                for t in range(window - 1 + least, len(x)):
                    prev = x[max(window - 1, t - back):t]
                    n = np.isfinite(prev).sum(0)
                    ok = np.isfinite(x[t]) & (n >= least)
                    out[t, ok] = (prev <= x[t]).sum(0)[ok] / n[ok]
                return out
            return F.get(('v5_feature', name), f)
        return super().feature(A, name)

    def causal_pattern(self, A, cfg, kind):
        """flag_c: a leader's right side as of the prior close -- 10 days within `tight` ADRs and closed within 1 ADR
        of their high, either tightening with higher lows (the board's breakout base) or an inside day; the
        buy-stop at the 10-day high. With inside_high, an inside day uses its own high instead.
        The leader rule itself is strength_by_kind, so it is in the kind's pool."""
        F = A['F']
        if kind == 'flag_c':
            o = dict(FLAG_C, **cfg.get('flag_c', {}))
            adr = F.adr
            with np.errstate(invalid='ignore'):
                base = (F.range(5) < F.range(5, 5)) & (F.lo(5) > lag(F.lo(5), 5))
                inside = (F.h <= lag(F.h)) & (F.l >= lag(F.l))
                ready = (F.range(10) <= o['tight'] * adr) & (F.c >= F.hi(10) * (1 - adr / 100)) & (base | inside)
            pivot = o.get('pivot')
            if pivot not in (None, 'inside_high'):
                raise ValueError(f'unknown flag_c pivot {pivot!r}')
            return ready, lag(np.where(inside, F.h, F.hi(10)) if pivot else F.hi(10))
        return super().causal_pattern(A, cfg, kind)

    def setups(self, A, cfg):
        """The Qullamaggie setups with his liquidity floors as options.
        ep['escape'] n     the open above the prior n-day high ("escaping a range they have been in for many months")
        ep['price']        a price floor for the EP instead of the board's 5 USD (with ep['liquid'] as turnover)
        brk = {turnover, price, adr, top}   the board's leader breakout on these floors instead of 20M / 5 USD /
                           ADR 4 / top 2% (his own scan: price > 1, ADR > 5, dollar volume >= 1M a day)"""
        bo = cfg.get('brk')
        names = cfg.get('setups', ['brk', 'ep'])
        out = super().setups(A, dict(cfg, setups=[s for s in names if s != 'brk' or not bo]))
        F = A['F']
        o = cfg.get('ep', {})
        with np.errstate(invalid='ignore', divide='ignore'):
            if 'ep' in out and 'price' in o:
                m = ((F.to20 >= o.get('liquid', 20e6)) & (F.raw >= o['price'])
                     & (F.o / lag(F.c) - 1 >= o.get('min_gap', .10)) & (F.v >= o.get('heavy', 3.0) * lag(F.vol(20))))
                out['ep'] = (m, F.o, F.l)
            if 'ep' in out and o.get('escape'):
                m, lv, st = out['ep']
                out['ep'] = (m & (F.o > lag(F.hi(o['escape']))), lv, st)
            if 'brk' in names and bo:
                out['brk'] = self.leader_breakout(F, bo)
        return out

    def kind_pools(self, A, cfg, kinds):
        """His own floors where the configuration sets them: the EP's price / turnover, the breakout's bo floors."""
        out = super().kind_pools(A, cfg, kinds)
        F, o, bo = A['F'], cfg.get('ep', {}), cfg.get('brk')
        with np.errstate(invalid='ignore'):
            if 'ep' in kinds and 'price' in o:
                out['ep'] = lag((F.to20 >= o.get('liquid', 20e6)) & (F.raw >= o['price']))
            if 'brk' in kinds and bo:
                out['brk'] = lag((F.to20 >= bo.get('turnover', 20e6)) & (F.raw >= bo.get('price', 5.0))
                                 & (F.adr >= bo.get('adr', 4.0)))
        return out

    @staticmethod
    def leader_breakout(F, bo):
        """screens.Qullamaggie's breakout (10-day tightening within 3 ADR, narrowing, higher lows, within 1 ADR of
        the base high; bought over the base high) on other floors."""
        adr = F.adr
        with np.errstate(invalid='ignore'):
            pool = (F.to20 >= bo.get('turnover', 20e6)) & (F.raw >= bo.get('price', 5.0)) & (adr >= bo.get('adr', 4.0))
            watch = pool & (S.strength(F) >= 1 - bo.get('top', .02))
            base = ((F.range(10) <= 3 * adr) & (F.range(5) < F.range(5, 5)) & (F.lo(5) > lag(F.lo(5), 5))
                    & (F.c >= F.hi(10) * (1 - adr / 100)))
        m, entry = S.triggered_from(F, watch & base, F.hi(10))
        return m, entry, F.l

    def validate(self, report, key='chosen', short_report=''):
        """The chosen configuration (with the short side carried by `short_report`, an S round) on the validation
        segment and the whole window, reported only."""
        from studies.trader_replication import shorts
        cfg = self.config(report, key)
        if short_report:
            sc = json.loads((self.reports / short_report).read_text(encoding='utf-8'))['chosen_short']
            if sc:
                cfg = dict(cfg, short=sc)
        A = self.arrays('us')
        entries, rules, mask, pool = shorts.wrap(self).build(A, cfg)
        out = {'report': report, 'short_report': short_report, 'config': cfg}
        for name, seg in (('validate', VALIDATE), ('window', WINDOW)):
            st, tr = self.run(A, entries, seg, pool, rules, audit=True)
            st.pop('_curve', None)
            st['ew_hold_pool'] = study.ew_hold(A, pool, seg, lagged=True)
            out[name] = st
            print('VALIDATE', name, f"total {st['total']:+.3f} dd {st['maxdd']:.2f} placebo median "
                  f"{st['placebo']['median']:+.3f} rank {st['placebo']['rank']:.2f} ew {st['ew_hold_pool']:+.3f}",
                  {a: round(b, 3) for a, b in st['by_year'].items()}, 'n', st['trades'], 'win', st['win'], flush=True)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f'validate_{self.tag(report, key)}.json').write_text(json.dumps(out, indent=1, default=float),
                                                                       encoding='utf-8')
        return out


STUDY = Marios()

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'validate':
        STUDY.validate(sys.argv[2] if len(sys.argv) > 2 else '', sys.argv[3] if len(sys.argv) > 3 else 'chosen',
                       sys.argv[4] if len(sys.argv) > 4 else '')
    elif len(sys.argv) > 1 and sys.argv[1] in ('diagnose', 'three'):
        STUDY.full = ('2023-02-01', SELECT[1])          # his dated trades are 2023 (data from 2023-01-03)
        study.main(STUDY, sys.argv)
    elif len(sys.argv) > 1 and sys.argv[1] == 'window':  # after the validation: three markets over the window
        STUDY.full = WINDOW
        STUDY.final(sys.argv[2])
    else:
        study.main(STUDY, sys.argv)
