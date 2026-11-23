"""Martin Luk v5 on the shared stock base: the board's `martin_luk`, one study of studies.trader_replication.

Everything is read from the trader_data daily panel and nothing else (no ETF, side file or private cache):

    pool       his liquid, volatile watch list as of the prior close: 20-day turnover >= 30M and >= 65M over the 20
               sessions before (the liquidity floor), ADR 4-12%, volume picking up while the stock or its theme is
               not weak (stage.panel_stages, JS1) or a top 55% 60 / 126-day performer
    setup      within -0.8 .. +0.6 ADR of the 9 EMA with an inside day, a 9 / 21 EMA touch or a quiet day in the last
               five sessions; the order rests above the prior high with its stop at the prior low (pdh_break)
    ranking    his preference intervals (preference.py, fitted on his 2024-25 longs, v5_preference.json) with the
               prior close's relative strength breaking ties: the night's orders are funded in that order
    market     two panel indexes (equal weight, and weighted by the prior 20-day turnover) below their 50-day EMA
               set the exposure tier, as QQQ / IWM did
    account    system.AccountRules, as MW-b + SK + WC: 0.5% risk, a 15% first position, 1.0x for new names (1.8x
               with a proven winner and normal feedback), proof adds to 30% up to 2.8x, the stop kept at the plan
               until a 1R close over the 9 EMA, the 9 EMA close trail (21 EMA past 2R), a five-session stale exit,
               3R climax / extension trims, the drawdown defence, every close decision at the next open

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.martin_luk.replicate fit          # reports/v5_preference.json from the panel cut at 2025-12-31
The R74 + S7 research (martin_luk_r74) is studies/martin_luk/legacy.py.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

from studies.trader_replication import ledger as L, panels, preference as P, regime as RG, stage as SG, study, \
    system as Y

ROOT = Path(__file__).resolve().parents[2]
KIND = 'pdh_break'
FEATURES = ('adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr', 'ext_ema50_adr', 'perf21_pct', 'perf63_pct')
FIT = dict(start='2024-01-02', end='2025-12-31')
TIE_RS = .05            # the prior close's RS percentile breaks the coarse preference ties (the v5 convention)
BLOCK = 256
UNIVERSE = dict(turnover=30e6, liquidity=65e6, adr_low=.04, adr_high=.12, strength=.45, near=(-.8, .6),
                volume_pickup=1.2, weak=-.5)


def lag(x):
    return study.lag(x)


class Bars:
    """His daily measures on the float32 panel, each row from bars through that row (E2E1 Features)."""

    def __init__(self, A):
        F = A['F']
        h, l, c, v, t = (np.asarray(x, np.float32) for x in (F.h, F.l, F.c, F.v, F.turnover))
        self.c, self.h, self.l, self.turnover = c, h, l, t
        fast, slow = F.ema(9), F.ema(21)
        shape = c.shape
        self.adr, self.v20, self.tv20, self.v5, self.high20, self.cloc = (
            np.full(shape, np.nan, np.float32) for _ in range(6))
        self.setup = np.zeros(shape, bool)
        self.recent = np.zeros(shape, bool)
        with np.errstate(all='ignore'):
            for d in range(20, len(c)):
                span = h[d-19:d+1].astype(float) / l[d-19:d+1] - 1
                self.adr[d] = span.mean(axis=0)
                self.v20[d] = v[d-19:d+1].mean(axis=0, dtype=np.float64)
                self.tv20[d] = t[d-19:d+1].mean(axis=0, dtype=np.float64)
                self.v5[d] = v[d-4:d+1].mean(axis=0, dtype=np.float64)
                self.high20[d] = h[d-19:d+1].max(axis=0)
                self.cloc[d] = np.divide(c[d] - l[d], h[d] - l[d], where=h[d] > l[d],
                                         out=np.full(shape[1], np.nan, np.float32))
                inside = (h[d] <= h[d-1]) & (l[d] >= l[d-1])
                touch = ((l[d] <= fast[d]) & (c[d] >= fast[d])) | ((l[d] <= slow[d]) & (c[d] >= slow[d]))
                quiet = (span[-1] <= .8 * self.adr[d-1]) & (v[d] <= .8 * self.v20[d-1])
                self.setup[d] = inside | touch | quiet
                self.recent[d] = self.setup[d-4:d+1].any(axis=0)
        self.v, self.fast = v, fast

    def liquid(self, d, floor):
        """The 20 sessions before d all traded and averaged at least floor (the night before d)."""
        window = self.turnover[d-20:d]
        return np.isfinite(window).all(axis=0) & (window.mean(axis=0, dtype=np.float64) >= floor)

    def strong(self, p, quantile):
        out = np.zeros(self.c.shape[1], bool)
        with np.errstate(all='ignore'):
            for n in (60, 126):
                change = self.c[p] / self.c[p-n] - 1
                valid = change[np.isfinite(change)]
                if len(valid):
                    out |= change >= np.quantile(valid, quantile, method='inverted_cdf')
        return out

    def trims(self, volume=3., extension=3.):
        """(climax, extended) at each close, as his E2E5 trims read them."""
        climax, extended = np.zeros(self.c.shape, bool), np.zeros(self.c.shape, bool)
        with np.errstate(all='ignore'):
            for d in range(1, len(self.c)):
                climax[d] = ((self.v[d] >= volume * self.v20[d-1]) & (self.h[d] > self.high20[d-1])
                             & (self.cloc[d] <= .4))
                extended[d] = self.c[d] >= self.fast[d] * (1 + extension * self.adr[d])
        return climax, extended


class Martin(study.Study):
    id, name = 'martin_luk', 'Martin Luk'
    root = ROOT / 'studies' / 'martin_luk'
    ledger = root / 'notes' / 'trades.csv'
    full = ('2024-01-02', '2026-10-16')
    home = ('us',)
    lists_orders = False            # the engine lists the reserved resting orders itself

    def arrays(self, market, upto=None, mode=None, *, bounded=False):
        return panels.arrays(market, upto, mode, bounded=bounded) if bounded else panels.arrays(market, upto, mode)

    # ----- what every decision reads, each cached on the panel's dict
    def bars(self, A):
        if '_martin_bars' not in A:
            A['_martin_bars'] = Bars(A)
        return A['_martin_bars']

    def stages(self, A):
        """(stock, theme) stage scores as of each close (JS1, from the panel alone)."""
        if '_martin_stages' not in A:
            F = A['F']
            panel = dict(days=A['days'], codes=A['codes'], **{k: np.asarray(x, np.float32) for k, x in (
                ('open', F.o), ('high', F.h), ('low', F.l), ('close', F.c), ('volume', F.v),
                ('turnover', F.turnover), ('raw_close', F.raw))})
            got = SG.panel_stages(panel)
            A['_martin_stages'] = got.stock, got.theme
        return A['_martin_stages']

    def index_tier(self, A):
        """How many of the two panel indexes (equal weight; weighted by 20-day turnover as of the prior close)
        closed under their 50-day EMA, at each close."""
        if '_martin_tier' not in A:
            F = A['F']
            spec = RG.spec()
            base = dict(days=A['days'], close=F.c, high=F.h, low=F.l, raw=F.raw, to20=F.to20)
            tier = np.zeros(len(F.c), np.int8)
            for index in (RG.index_prices(base, spec)[0], RG.weighted_index(base, spec)):
                tier += index < RG.ema(index, 50)
            A['_martin_tier'] = tier
        return A['_martin_tier']

    def features(self, A):
        """The preference's measures at each close (bars through that close)."""
        F = A['F']
        adr = F.adr
        with np.errstate(invalid='ignore', divide='ignore'):
            return dict(adr20_pct=adr, dollar_vol20_M=F.to20 / 1e6,
                        ext_ema9_adr=(F.c / F.ema(9) - 1) * 100 / adr, ext_ema50_adr=(F.c / F.ema(50) - 1) * 100 / adr,
                        perf21_pct=F.ret(21) * 100, perf63_pct=F.ret(63) * 100)

    def rs(self, A):
        F = A['F']
        return F.rank('rs', .4 * F.ret(63) + .2 * F.ret(126) + .2 * F.ret(189) + .2 * F.ret(252))

    def ranking(self, A, cfg):
        """(days + 1) x names: the score of each name for session d from the close of d - 1; higher first."""
        spec = cfg['pref_model']
        model = spec if isinstance(spec, dict) else json.loads(P.resolve_pref_path(self.root / 'reports', spec).read_text(encoding='utf-8'))
        values = self.features(A)
        T, m = A['F'].c.shape
        out = np.full((T + 1, m), np.nan)
        for a in range(0, T, 64):
            X = np.stack([values[n][a:a + 64].reshape(-1) for n in model['columns']], axis=1)
            out[a + 1:a + 65] = P.score(X, model).reshape(-1, m)
        if cfg.get('tiebreak') == 'rs':
            rs = self.rs(A)
            out[1:] += TIE_RS * np.nan_to_num(rs)
        return out

    # ----- the night's book
    def book(self, A, cfg):
        """(resting orders for sessions 0 .. days, eligible pool as of each prior close)."""
        o = dict(UNIVERSE, **cfg.get('universe', {}))
        b = self.bars(A)
        stock, theme = self.stages(A)
        score = self.ranking(A, cfg)
        T, m = b.c.shape
        codes = [str(c) for c in A['codes']]
        orders, pool = [[] for _ in range(T + 1)], np.zeros((T, m), bool)
        with np.errstate(all='ignore'):
            for d in range(127, T + 1):
                p = d - 1
                adr, v20 = b.adr[p], b.v20[p]
                active = (b.v5[p] >= o['volume_pickup'] * v20) & (v20 > 0) & ((stock[p] >= o['weak'])
                                                                              | (theme[p] >= o['weak']))
                watch = ((b.tv20[p] >= o['turnover']) & (adr >= o['adr_low']) & (adr <= o['adr_high'])
                         & (active | b.strong(p, o['strength'])) & b.liquid(d, o['liquidity']))
                extension = (b.c[p] / b.fast[p] - 1) / adr
                near = (extension >= o['near'][0]) & (extension <= o['near'][1])
                armed = watch & near & b.recent[p] & (b.l[p] > 0) & (b.h[p] > b.l[p])
                if d < T:
                    pool[d] = watch
                for j in np.flatnonzero(armed):
                    rank = -score[d, j] if np.isfinite(score[d, j]) else np.inf
                    orders[d].append(((rank, codes[j]), int(j), 1, float(b.h[p, j]), float(b.l[p, j]), KIND))
        return orders, pool

    def named(self, A, pool, name):
        F = A['F']
        if name in ('e9', 'e21'):
            return F.ema(int(name[1:]))
        if name in ('climax', 'extended'):
            if '_martin_trims' not in A:
                A['_martin_trims'] = self.bars(A).trims()
            return A['_martin_trims'][name == 'extended']
        if name == 'tier':
            return self.index_tier(A)
        return super().named(A, pool, name)

    def build(self, A, cfg, trace=None):
        orders, pool = self.book(A, cfg)
        A['resting_orders'] = orders
        A['kind_pools'] = {KIND: pool}
        T = len(A['days'])
        mask = np.zeros(pool.shape, bool)
        for d in range(T):
            for e in orders[d]:
                mask[d, e[1]] = True
        if trace is not None:
            trace.update(pool=pool, raw=orders)
        A['climax'], A['extended'] = self.bars(A).trims()     # what the engine reads by name, then the rest goes
        A['tier'] = self.index_tier(A)
        for key in ('_martin_bars', '_martin_stages', '_martin_trims'):
            A.pop(key, None)
        rules = Y.rules_with(Y.Rules(), **{k: tuple(v) if isinstance(v, list) and k != 'proof_targets' else v
                                           for k, v in cfg['rule_opts'].items()})
        return [[] for _ in range(T)], rules, mask, pool

    def market_gate(self, A, cfg):
        """New names are allowed on every session; the tier sets how much (exposure.index_gross)."""
        return None

    # ----- the preference fit (selection period only)
    def fit(self, write=True, unimodal=None, path=None):
        """UnimodalPreference on the bounded dataset cut at FIT['end'] before forward adjustment: his dated longs
        entered inside FIT, measured on the session before, against the other names of the pool those nights."""
        spec = json.loads((self.root / 'reports' / 'v5_chosen.json').read_text(encoding='utf-8'))
        sel = spec.get('selection')
        if isinstance(sel, list) and len(sel) == 2 and FIT['end'] > sel[1]:
            raise ValueError(f'martin_luk: FIT.end ({FIT["end"]}) extends past selection end ({sel[1]})')
        cfg = spec['chosen_config']
        target = P.resolve_pref_path(self.root / 'reports', str(path) if path is not None else cfg['pref_model']) if write else None
        A = self.arrays('us', upto=FIT['end'], mode='frozen', bounded=True)
        if str(A['days'][-1]) > FIT['end']:
            raise AssertionError('the fit panel reaches past FIT end')
        b = self.bars(A)
        days = [str(x) for x in A['days']]
        anchor = self.root.parent.parent if self.root.parent.name == 'studies' else self.root
        ledger_path = P.ensure_no_symlink_under(anchor, self.ledger)
        trades = [t for t in L.load(ledger_path) if t.side == 'long' and t.dated
                  and FIT['start'] <= t.entry_date <= FIT['end']]
        col = {str(c): j for j, c in enumerate(A['codes'])}
        o = dict(UNIVERSE, **cfg.get('universe', {}))
        stock, theme = self.stages(A)
        positives, rows = {}, []
        for t in trades:
            j = col.get('US.' + t.ticker)
            if j is None or t.entry_date not in days:
                continue
            d = days.index(t.entry_date)
            positives.setdefault(d, set()).add(j)
        values = self.features(A)
        X, pos, used = [], [], []
        for d in sorted(positives):
            p = d - 1
            with np.errstate(all='ignore'):
                adr, v20 = b.adr[p], b.v20[p]
                active = (b.v5[p] >= o['volume_pickup'] * v20) & (v20 > 0) & ((stock[p] >= o['weak'])
                                                                              | (theme[p] >= o['weak']))
                watch = ((b.tv20[p] >= o['turnover']) & (adr >= o['adr_low']) & (adr <= o['adr_high'])
                         & (active | b.strong(p, o['strength'])) & b.liquid(d, o['liquidity']))
            js = np.flatnonzero(watch | np.isin(np.arange(len(watch)), list(positives[d])))
            X.append(np.stack([values[n][p, js] for n in FEATURES], axis=1))
            pos.append(np.isin(js, list(positives[d])))
            used += [(t.id) for t in trades if t.entry_date == days[d] and col.get('US.' + t.ticker) in positives[d]]
            rows.append(d)
        X, pos = np.concatenate(X), np.concatenate(pos)
        unimodal = cfg.get('unimodal', True) if unimodal is None else unimodal
        model = P.UnimodalPreference(liquidity=('dollar_vol20_M', o['liquidity'] / 1e6),
                                     unimodal=unimodal).fit(X, pos, list(FEATURES))
        model['fit'] = dict(start=FIT['start'], end=FIT['end'], panel_last_day=days[-1], data=A['digest'],
                            bounded=True, trades=sorted(set(used)), sessions=len(rows), unimodal=unimodal)
        if write:
            target.write_text(json.dumps(model, indent=1, sort_keys=True) + '\n', encoding='utf-8')
            print('wrote', target, target.stat().st_size, 'bytes; positives', model['positives'], 'reference rows',
                  model['reference_rows'])
        return model


STUDY = Martin()

if __name__ == '__main__':
    if sys.argv[1:2] == ['fit']:
        STUDY.fit()
    else:
        raise SystemExit(__doc__)
