"""Martin Luk v5 on the shared stock base: the board's `martin_luk`, one study of studies.trader_replication.

Everything is read from the unified `studies.trader_data` daily-K stock panel and official daily-K public benchmarks
(no private cache, binary reference tables, or option/IV fields):

    pool       his liquid, volatile watch list as of the prior close: 20-day turnover >= 30M and >= 65M over the 20
               sessions before (the liquidity floor), ADR 4-12%, volume picking up while the stock or its theme is
               not weak (stage.panel_stages, JS1) or a top 55% 60 / 126-day performer
    setup      within -0.8 .. +0.6 ADR of the 9 EMA with an inside day, a 9 / 21 EMA touch or a quiet day in the last
               five sessions; the order rests above the prior high with its stop at the prior low (pdh_break)
    ranking    unified `preference.py` model (`UnimodalPreference` or `RankLogisticPreference`, fitted on bounded
               pre-adjustment 2024-25 data, `<50 KB` JSON) with prior close RS breaking ties
    market     official `studies.trader_data` daily-K US.QQQ and US.IWM (`A['benchmarks']`) below their 50-day EMA set
               the exposure tier (optional `index_source='panel'` retains the M2 two-panel-index baseline)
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
import math
import sys
from pathlib import Path

import numpy as np

from studies.trader_replication import bars as BR, features as FT, watch_study as WL, ledger as L, mainleg, panels, preference as P, regime as RG, \
    shorts, stage as SG, study, system as Y

Bars, _rolling_mean, _rolling_min, lag = BR.Bars, BR._rolling_mean, BR._rolling_min, BR.lag   # moved (P5)
ROOT = Path(__file__).resolve().parents[2]
KIND = 'pdh_break'
FEATURES = ('adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr', 'ext_ema50_adr', 'perf21_pct', 'perf63_pct')
STAGE_FEATURES = ('stock_stage', 'theme_stage', 'market_stage')
NUMERIC_FEATURES = (
    'adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr', 'ext_ema50_adr', 'perf21_pct', 'perf63_pct',
    'ema_stack', 'ema21_slope10_pct', 'sma200_slope10_pct', 'from_high252_pct', 'from_high20_pct',
    'low252_distance_pct', 'best_prior60_gain_pct', 'ibd_rs_percentile', 'contract3_adr',
    'inside_day', 'nr7', 'cloc', 'vol_ratio_5_20', 'gap_pct', 'rs5_vs_qqq_pct', 'theme_stage_score',
)
EXTENDED_FEATURES = NUMERIC_FEATURES + STAGE_FEATURES
FIT = dict(start='2024-01-02', end='2025-12-31')
SCORE_CACHE_BYTES = 96 << 20      # derived arrays kept while the preference columns are computed
TIE_RS = .05            # the prior close's RS percentile breaks the coarse preference ties (the v5 convention)
BLOCK = 256
UNIVERSE = dict(turnover=30e6, liquidity=65e6, adr_low=.04, adr_high=.12, strength=.45, near=(-.8, .6),
                volume_pickup=1.2, weak=-.5)
# the breakout's entry and stop (defaults: the registered resting buy-stop over the prior high, stop at the prior
# low).  stop: 'l1' prior low, 'l2' / 'l3' the lowest low of the last two / three sessions, 'l0' the session's own
# low (close entries only); stop_adr: that many ADRs under it; stop_cap_adr > 0: never wider than that many ADRs
# under the trigger.  mode 'close': bought at the close of a session that closed over the prior high (the armed
# order's level), no more than close_ext ADRs over it (0: no cap) and in the top of its range (close_cloc), ranked
# by the prior close's score (contract CLOSE: signal close, rank prior close, fill close).
ENTRY = dict(mode='resting', stop='l1', stop_adr=0.0, stop_cap_adr=0.0, close_ext=0.0, close_cloc=0.0)
# EP (off at gap 0): a session opening gap or more over the prior close, a name of the prior close's watch list,
# bought through a buy-stop buf ADRs over the open when the session trades there (contract EP_ORH: signal open, rank
# prior close, fill intraday); stop stop_adr ADRs under the open
EP = dict(gap=0.0, buf=.15, stop_adr=1.0)
CLOSE_KIND, EP_KIND = 'pdh_close', 'ep_orh'
SHORT_S7 = dict(open_first=True, trail='e9', trims=(), trim_day=1, trim_day_frac=.5, max_days=5)


class Martin(WL.WatchlistStudy):
    id, name = 'martin_luk', 'Martin Luk'
    root = ROOT / 'studies' / 'martin_luk'
    ledger = root / 'notes' / 'trades.csv'
    full = ('2024-01-02', '2026-10-16')
    home = ('us',)
    lists_orders = False            # the engine lists the reserved resting orders itself
    fit_window, fit_features, fit_extended_features = FIT, FEATURES, EXTENDED_FEATURES     # watch_study.fit
    fit_stage_features, watch_universe = STAGE_FEATURES, UNIVERSE

    def arrays(self, market, upto=None, mode=None, *, bounded=False):
        return panels.arrays(market, upto, mode, bounded=bounded) if bounded else panels.arrays(market, upto, mode)

    def features(self, A, columns=None, cfg=None):
        """Pure daily-K preference measures at each close (bars through that close only; prefix-stable)."""
        need = set(FEATURES if columns is None else columns)
        F = A['F']
        adr = F.adr
        out = {}
        with np.errstate(invalid='ignore', divide='ignore'):
            if 'adr20_pct' in need:
                out['adr20_pct'] = adr
            if 'dollar_vol20_M' in need:
                out['dollar_vol20_M'] = F.to20 / 1e6
            if 'ext_ema9_adr' in need:
                out['ext_ema9_adr'] = (F.c / F.ema(9) - 1) * 100 / adr
            if 'ext_ema50_adr' in need:
                out['ext_ema50_adr'] = (F.c / F.ema(50) - 1) * 100 / adr
            if 'perf21_pct' in need:
                out['perf21_pct'] = F.ret(21) * 100
            if 'perf63_pct' in need:
                out['perf63_pct'] = F.ret(63) * 100
            if 'ema_stack' in need:
                e9, e21, e50, s200 = F.ema(9), F.ema(21), F.ema(50), F.sma(200)
                valid = np.isfinite(e9) & np.isfinite(e21) & np.isfinite(e50) & np.isfinite(s200)
                stack = (e9 > e21).astype(float) + (e21 > e50).astype(float) + (e50 > s200).astype(float)
                out['ema_stack'] = np.where(valid, stack, np.nan)
            if 'ema21_slope10_pct' in need:
                e21 = F.ema(21)
                out['ema21_slope10_pct'] = (e21 / lag(e21, 10) - 1) * 100
            if 'sma200_slope10_pct' in need:
                s200 = F.sma(200)
                out['sma200_slope10_pct'] = (s200 / lag(s200, 10) - 1) * 100
            if 'from_high252_pct' in need:
                out['from_high252_pct'] = (F.c / F.hi(252) - 1) * 100
            if 'from_high20_pct' in need:
                out['from_high20_pct'] = (F.c / F.hi(20) - 1) * 100
            if 'low252_distance_pct' in need:
                out['low252_distance_pct'] = (F.c / F.lo(252) - 1) * 100
            if 'best_prior60_gain_pct' in need:
                out['best_prior60_gain_pct'] = (F.hi(60) / F.lo(60) - 1) * 100
            if 'ibd_rs_percentile' in need:
                out['ibd_rs_percentile'] = self.rs(A) * 100
            if 'contract3_adr' in need or 'nr7' in need:
                day_range = (F.h / F.l - 1) * 100
                if 'contract3_adr' in need:
                    out['contract3_adr'] = _rolling_mean(day_range, 3) / adr
                if 'nr7' in need:
                    min7 = _rolling_min(day_range, 7)
                    out['nr7'] = np.where(np.isfinite(min7) & np.isfinite(day_range),
                                          (day_range <= min7 + 1e-12).astype(float), np.nan)
            if 'inside_day' in need:
                ph, pl = lag(F.h), lag(F.l)
                valid = np.isfinite(F.h) & np.isfinite(F.l) & np.isfinite(ph) & np.isfinite(pl)
                out['inside_day'] = np.where(valid, ((F.h <= ph) & (F.l >= pl)).astype(float), np.nan)
            if 'cloc' in need:
                span = F.h - F.l
                out['cloc'] = np.where(span > 0, (F.c - F.l) / span, np.nan)
            if 'vol_ratio_5_20' in need:
                b = self.bars(A)
                out['vol_ratio_5_20'] = np.where(b.v20 > 0, b.v5 / b.v20, np.nan)
            if 'gap_pct' in need:
                out['gap_pct'] = (F.o / lag(F.c) - 1) * 100
            if 'rs5_vs_qqq_pct' in need:
                source = (cfg or {}).get('index_source', 'benchmark')
                if source == 'panel':
                    spec = RG.spec()
                    base = dict(days=A['days'], close=F.c, high=F.h, low=F.l, raw=F.raw, to20=F.to20)
                    qqq = RG.weighted_index(base, spec)
                else:
                    qqq = RG.benchmark_close(A, 'qqq')
                    if qqq is None:
                        where = A.get('benchmarks_missing') or "A['benchmarks']"
                        raise FileNotFoundError(f'official daily-K US.QQQ missing from {where}')
                qqq_prev = np.full_like(qqq, np.nan)
                if len(qqq) > 5:
                    qqq_prev[5:] = qqq[:-5]
                qqq_ret5 = qqq / qqq_prev - 1
                out['rs5_vs_qqq_pct'] = (F.ret(5) - qqq_ret5[:, None]) * 100
            if need & {'theme_stage_score', 'stock_stage', 'theme_stage'}:
                stock, theme = self.stages(A)
                if 'theme_stage_score' in need:
                    out['theme_stage_score'] = np.asarray(theme, float)
                if 'stock_stage' in need:
                    out['stock_stage'] = np.where(
                        np.isfinite(stock), np.where(stock < -0.5, 0.0, np.where(stock > 0.5, 2.0, 1.0)), np.nan
                    )
                if 'theme_stage' in need:
                    out['theme_stage'] = np.where(
                        np.isfinite(theme), np.where(theme < -0.5, 0.0, np.where(theme > 0.5, 2.0, 1.0)), np.nan
                    )
            if 'market_stage' in need:
                ms = (2.0 - self.index_tier(A, cfg).astype(float))[:, None]
                out['market_stage'] = np.broadcast_to(ms, F.c.shape)
        return out

    def rs(self, A):
        F = A['F']
        return F.rank('rs', .4 * F.ret(63) + .2 * F.ret(126) + .2 * F.ret(189) + .2 * F.ret(252))

    def ranking(self, A, cfg):
        """(days + 1) x names: the score of each name for session d from the close of d - 1; higher first."""
        spec = cfg.get('pref_model')
        model = None
        if spec is not None:
            model = spec if isinstance(spec, dict) else json.loads(
                P.resolve_pref_path(self.root / 'reports', spec).read_text(encoding='utf-8')
            )
        T, m = A['F'].c.shape
        out = np.zeros((T + 1, m), dtype=float)
        if model is not None:
            values = self.features(A, columns=model['columns'], cfg=cfg)
            out = np.full((T + 1, m), np.nan)
            for a in range(0, T, 64):
                X = np.stack([values[n][a:a + 64].reshape(-1) for n in model['columns']], axis=1)
                out[a + 1:a + 65] = P.score(X, model).reshape(-1, m)
        if cfg.get('tiebreak') == 'rs':
            rs = self.rs(A)
            out[1:] += TIE_RS * np.nan_to_num(rs)
        return out

    def cell_scores(self, A, cfg, days, cols):
        """ranking()[days, cols] for those cells alone: each feature is computed, read at the cells' prior close
        and let go before the next one, so the panel never holds every feature at once (same values)."""
        spec = cfg.get('pref_model')
        days, cols = np.asarray(days, np.intp), np.asarray(cols, np.intp)
        out = np.zeros(len(days))
        if spec is not None and len(days):
            model = spec if isinstance(spec, dict) else json.loads(
                P.resolve_pref_path(self.root / 'reports', spec).read_text(encoding='utf-8'))
            X = np.empty((len(days), len(model['columns'])))
            cache = A['F']._c
            limit = getattr(cache, 'limit', None)
            if limit is not None:               # each column builds full panels: keep less while they are alive
                cache.limit = min(limit, SCORE_CACHE_BYTES)
            try:
                for k, name in enumerate(model['columns']):
                    X[:, k] = self.features(A, columns=(name,), cfg=cfg)[name][days - 1, cols]
            finally:
                if limit is not None:
                    cache.limit = limit
            out = P.score(X, model)
        if cfg.get('tiebreak') == 'rs':
            out = out + TIE_RS * np.nan_to_num(self.rs(A)[days - 1, cols])
        return out

    # ----- the night's book
    def book(self, A, cfg):
        orders, pool, _ = self._book(A, cfg)
        return orders, pool

    @staticmethod
    def ep_options(cfg):
        ep = dict(EP, **cfg.get('ep', {}))
        if ep['gap'] > 0:
            for key in ('buf', 'stop_adr'):
                try:
                    valid = math.isfinite(ep[key]) and ep[key] > 0
                except (TypeError, OverflowError):
                    valid = False
                if not valid:
                    raise ValueError(f'ep.{key} must be finite and strictly positive when ep.gap > 0')
        return ep

    def _book(self, A, cfg):
        """(resting orders for sessions 0 .. days, eligible pool as of each prior close, entries of each session:
        the close entries and EPs when the configuration has them)."""
        o = dict(UNIVERSE, **cfg.get('universe', {}))
        en = dict(ENTRY, **cfg.get('entry', {}))
        ep = self.ep_options(cfg)
        if en['mode'] not in ('resting', 'close'):
            raise ValueError(f"entry.mode {en['mode']!r}: 'resting' or 'close'")
        if en['stop'] not in ('l0', 'l1', 'l2', 'l3') or (en['stop'] == 'l0' and en['mode'] != 'close'):
            raise ValueError(f"entry.stop {en['stop']!r}: l1 / l2 / l3, or l0 for close entries")
        b = self.bars(A)
        stock, theme = self.stages(A)
        T, m = b.c.shape
        opens = np.asarray(A['F'].o, np.float32)
        codes = [str(c) for c in A['codes']]
        orders, pool = [[] for _ in range(T + 1)], np.zeros((T, m), bool)
        entries = [[] for _ in range(T)]
        closes, eps = [], []
        beta_range = o.get('beta60')
        beta = A['F'].get('martin_beta60', lambda: FT.beta60(A, include_next=True)) if beta_range is not None else None
        sector_min = o.get('etf_sector_min')
        sector = RG.etf_stages(A, include_next=True)['sector_mean'] if sector_min is not None else None

        def stop_of(d, p, j, trigger):
            k = {'l1': 1, 'l2': 2, 'l3': 3}.get(en['stop'])
            ref = float(b.l[d, j]) if k is None else float(np.min(b.l[p - k + 1:p + 1, j]))
            stop = ref - en['stop_adr'] * float(b.adr[p, j]) * float(b.c[p, j])
            if en['stop_cap_adr'] > 0:
                stop = max(stop, trigger * (1 - en['stop_cap_adr'] * float(b.adr[p, j])))
            return stop

        with np.errstate(all='ignore'):
            for d in range(127, T + 1):
                p = d - 1
                adr, v20 = b.adr[p], b.v20[p]
                active = (b.v5[p] >= o['volume_pickup'] * v20) & (v20 > 0) & ((stock[p] >= o['weak'])
                                                                              | (theme[p] >= o['weak']))
                watch = ((b.tv20[p] >= o['turnover']) & (adr >= o['adr_low']) & (adr <= o['adr_high'])
                         & (active | b.strong(p, o['strength'])) & b.liquid(d, o['liquidity']))
                if beta is not None:
                    value = beta[d]
                    watch &= ~np.isfinite(value) | ((value >= beta_range[0]) & (value <= beta_range[1]))
                if sector is not None and np.isfinite(sector[d]):
                    watch &= sector[d] >= sector_min
                extension = (b.c[p] / b.fast[p] - 1) / adr
                near = (extension >= o['near'][0]) & (extension <= o['near'][1])
                armed = watch & near & b.recent[p] & (b.l[p] > 0) & (b.h[p] > b.l[p])
                if d < T:
                    pool[d] = watch
                for j in np.flatnonzero(armed):
                    trigger = float(b.h[p, j])
                    if en['mode'] == 'resting':
                        stop = stop_of(d, p, j, trigger) if en['stop'] != 'l1' or en['stop_adr'] or en['stop_cap_adr'] \
                            else float(b.l[p, j])
                        orders[d].append((None, int(j), 1, trigger, stop, KIND))
                        continue
                    orders[d].append((None, int(j), 1, trigger, float(b.l[p, j]), KIND))   # armed (the funnel)
                    if d >= T:
                        continue
                    close = float(b.c[d, j])
                    if not (close > trigger and np.isfinite(close)):
                        continue
                    if en['close_ext'] > 0 and close > trigger * (1 + en['close_ext'] * float(adr[j])):
                        continue
                    if en['close_cloc'] > 0 and not float(b.cloc[d, j]) >= en['close_cloc']:
                        continue
                    stop = stop_of(d, p, j, close)
                    if 0 < stop < close:
                        closes.append((d, int(j), close, stop))
                if ep['gap'] > 0 and d < T:
                    gap = opens[d] / b.c[p] - 1
                    for j in np.flatnonzero(watch & (gap >= ep['gap']) & np.isfinite(adr)):
                        opening, width = float(opens[d, j]), float(adr[j])
                        level = opening * (1 + ep['buf'] * width)
                        stop = opening * (1 - ep['stop_adr'] * width)
                        if opening < level <= float(b.h[d, j]) and 0 < stop < level:
                            eps.append((d, int(j), level, stop))
        if en['mode'] == 'close':                # the armed levels stay listed only for the funnel: nothing rests
            armed_cells = [(d, e[1]) for d, row in enumerate(orders) for e in row]
            orders = [[] for _ in range(T + 1)]
        else:
            armed_cells = []
        cells = [(d, e[1]) for d, row in enumerate(orders) for e in row] + [(d, j) for d, j, _, _ in closes + eps]
        scores = self.cell_scores(A, cfg, [c[0] for c in cells], [c[1] for c in cells]) if cells else []
        rank = [((-x if np.isfinite(x) else np.inf),) for x in scores]
        k = 0
        for d, row in enumerate(orders):
            for i, e in enumerate(row):
                row[i] = ((rank[k][0], codes[e[1]]),) + e[1:]
                k += 1
        for (d, j, fill, stop), kind in [(x, CLOSE_KIND) for x in closes] + [(x, EP_KIND) for x in eps]:
            entries[d].append(((rank[k][0], codes[j]), j, 1, fill, stop, kind))
            k += 1
        self._armed_cells = armed_cells
        return orders, pool, entries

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

    def short_setups(self, A):
        """S7's prior-day 21 EMA limit after a former leader breaks below the falling line."""
        F = A['F']
        c, e21 = F.c, F.ema(21)
        pool = lag((F.raw >= 5) & (A['to20'] >= 100e6) & (A['adr'] >= 4))
        last_leading = np.full(c.shape[1], -46)
        armed = np.zeros(c.shape, bool)
        tier = RG.benchmark_tier(A)
        if tier is None:
            return {'Z15': dict(armed=armed, level=lag(e21))}, armed.copy()
        with np.errstate(invalid='ignore', divide='ignore'):
            rank = F.rank('martin_short21', F.ret(21))
            for p in range(1, len(c) - 1):
                move = c[p] / c[p - 1] - 1
                liquid = pool[p] & np.isfinite(move)
                leading = rank[p] >= .9
                if liquid.any():
                    leading |= liquid & (move >= np.quantile(move[liquid], .98))
                last_leading[leading] = p
                if tier[p] == 2:
                    armed[p + 1] = (pool[p + 1] & (p - last_leading < 40)
                                    & (c[p] < e21[p]) & (e21[p] < e21[p - 1]))
        return {'Z15': dict(armed=armed, level=lag(e21))}, pool

    def build(self, A, cfg, trace=None):
        orders, pool, entries = self._book(A, cfg)
        A['resting_orders'] = orders
        kinds = {e[5] for row in entries for e in row}
        A['kind_pools'] = {KIND: pool, **{k: pool for k in kinds}}
        T = len(A['days'])
        mask = np.zeros(pool.shape, bool)
        for d in range(T):
            for e in orders[d]:
                mask[d, e[1]] = True
        for d, j in self._armed_cells:
            if d < T:
                mask[d, j] = True
        self._armed_cells = []
        if trace is not None:
            trace.update(pool=pool, raw=orders)
        A['climax'], A['extended'] = self.bars(A).trims()     # what the engine reads by name, then the rest goes
        A['tier'] = self.index_tier(A, cfg)
        for key in ('_watch_bars', '_stage_pair', '_martin_trims'):
            A.pop(key, None)
        ro = {k: tuple(v) if isinstance(v, list) and k != 'proof_targets' else v for k, v in cfg['rule_opts'].items()}
        if kinds:                               # each new kind's phase, declared as the engine requires
            ro['phase_by_kind'] = {**ro.get('phase_by_kind', {}),
                                   **{k: {CLOSE_KIND: 'close', EP_KIND: 'intraday'}[k] for k in kinds}}
            if EP_KIND in kinds:
                ro['intraday_kinds'] = tuple(ro.get('intraday_kinds', ())) + (EP_KIND,)
        rules = Y.rules_with(Y.Rules(), **ro)
        if cfg.get('short') and A['market'] == 'us':
            if rules.max_new_all != 5 or cfg['short'].get('open_first') is not True:
                raise ValueError('S7 requires max_new_all=5 and open_first=True')
            masks, short_pool = self.short_setups(A)
            short_rows = [row[:1] for row in shorts.short_entries(A, masks, SHORT_S7)]
            kind = 's_Z15'
            # Combine same-phase priorities, leaving open-before-touch to the engine.
            A['resting_orders'] = [[((0, e[0]), *e[1:]) for e in row] for row in orders]
            A['kind_pools'][kind] = short_pool
            entries = shorts.combine(entries, short_rows)
            rules = shorts.short_rules(rules, SHORT_S7, (kind,))
            management = {**rules.management_by_kind, kind: {
                **rules.management_by_kind[kind], 'stop_ema_buffer': -1., 'arm_trail_on_entry': True}}
            rules = Y.rules_with(rules, phase_by_kind={**rules.phase_by_kind, kind: 'resting'},
                                 management_by_kind=management, short_trim_next_open=True, trail_next_open=True)
        return entries, rules, mask, pool

    def market_gate(self, A, cfg):
        """New names are allowed on every session; the tier sets how much (exposure.index_gross)."""
        return None



STUDY = Martin()

if __name__ == '__main__':
    if sys.argv[1:2] == ['fit']:
        STUDY.fit()
    else:
        raise SystemExit(__doc__)
