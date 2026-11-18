"""Completed-bar features and the DK1 order adapter."""
from collections import Counter
from datetime import date
import math
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_data.symbols import match
from studies.trader_screens.screens import rolling

FACTORS = ('trend_week', 'compression', 'relative_strength', 'support_atr')
SETUPS = ('', 'pullback', 'breakout', 'EP')
DAILY_LIMIT = 4


def lag(array, days=1):
    result = np.full(array.shape, np.nan)
    result[days:] = array[:-days]
    return result


def week_ends(days):
    """Indices of complete ISO-week ends, available on the following week."""
    week = [date.fromisoformat(day).isocalendar()[:2] for day in days]
    return np.flatnonzero([a != b for a, b in zip(week, week[1:])])


def completed_week_location(c, h, low, ends):
    result = np.full_like(c, np.nan)
    for i in range(3, len(ends)):
        start = 0 if i == 3 else ends[i-4]+1
        stop = ends[i]+1
        upper = h[start:stop].max(axis=0)
        lower = low[start:stop].min(axis=0)
        available = slice(stop, ends[i+1]+1 if i+1 < len(ends) else len(c))
        result[available] = (c[stop-1]-lower)/(upper-lower)
    return result


def features(A, raw, qqq, days, *, union=False):
    """Decision-indexed arrays; only signal codes use row d OHLCV."""
    n, m = raw.shape
    result = dict(eligible=np.empty((n, m), bool), atr=np.empty((n, m), np.float32),
                  setups=np.empty((n, m), np.uint8),
                  factors=np.empty((len(FACTORS), n, m), np.float32))
    if union:
        result.update(ep=np.empty((n, m), bool), pullback=np.empty((n, m), bool))
    ends = week_ends(days)
    panel = A['_stage_panel']
    for start in range(0, m, 64):
        part = slice(start, start+64)
        with np.errstate(invalid='ignore', divide='ignore'):
            c, h, low, o, e9, e21, e50, adr = (
                np.asarray(A[k][:, part], dtype=float)
                for k in ('close', 'high', 'low', 'open', 'e9', 'e21', 'e50', 'adr'))
            price = np.asarray(raw[:, part], dtype=float)
            vol = np.asarray(panel['volume'][:, part], dtype=float)
            money = np.asarray(panel['turnover'][:, part], dtype=float)
            pc, ph, pl = lag(c), lag(h), lag(low)
            tr = np.maximum(h, pc) - np.minimum(low, pc)
            atr = rolling(tr, 14, 'mean')
            prior_atr = lag(atr)
            result['atr'][:, part] = prior_atr

            valid = np.isfinite(c+h+low+o+vol) & (low > 0) & (vol > 0)
            liquid = (price >= 2) & (rolling(money, 20, 'mean') >= 10e6) & (adr >= 5) & (
                rolling(np.where(valid, 1., np.nan), 20, 'mean') == 1)
            result['eligible'][:, part] = lag(liquid) == 1

            trend = ((e9 > e21) & (e21 > e50) & (e9 > lag(e9, 5)) &
                     (e21 > lag(e21, 5)) & (e50 > lag(e50, 5)))
            trend = lag(rolling(np.where(np.isfinite(e50+lag(e50, 5)), trend, np.nan), 5, 'mean'))
            compression = lag(rolling(tr, 5, 'mean') / rolling(tr, 20, 'mean'))
            strength = np.zeros_like(c)
            strength_valid = np.ones_like(c, dtype=bool)
            for horizon in (5, 20, 60):
                premium = c/lag(c, horizon) - (qqq/lag(qqq, horizon))[:, None]
                strength += premium > 0
                strength_valid &= np.isfinite(premium)
            strength = lag(np.where(strength_valid, strength, np.nan))
            support = lag(rolling(np.minimum(abs(c-e9), abs(c-e21))/atr, 5, 'mean'))
            weekly = completed_week_location(c, h, low, ends)
            result['factors'][:, :, part] = (trend*weekly, compression, strength, support)

            strong = valid & (h > low) & ((c-low) >= (h-low)*2/3)
            narrow = lag(rolling(tr, 3, 'mean')) <= .8*prior_atr
            inside = (ph <= lag(h, 2)) & (pl >= lag(low, 2))
            breakout = strong & (((narrow | inside) & (c > ph)) |
                                  (narrow & (c > lag(rolling(h, 5, 'max')))))
            support9, support21 = lag(e9), lag(e21)
            reclaim = ((low <= support9) & (c > support9)) | ((low <= support21) & (c > support21))
            pullback = strong & reclaim & (support9 > support21) & (support21 >= lag(e21, 6)) & (
                lag(e50) >= lag(e50, 6))
            ep = strong & (o-pc >= 1.5*prior_atr) & (c >= o) & (
                lag(rolling(h, 20, 'max'))-pc <= prior_atr) & (
                    rolling(vol, 3, 'mean') >= lag(rolling(vol, 20, 'mean'), 3))
            result['setups'][:, part] = np.select((ep, breakout, pullback), (3, 2, 1)).astype(np.uint8)
            if union:
                result['ep'][:, part], result['pullback'][:, part] = ep, pullback
    return result


def training_pairs(context):
    pairs = set()
    for row in context['rows']:
        day = row['entry_date']
        if row['side'] != 'long' or not day or day[:4] not in dn.YEARS or day not in context['di']:
            continue
        code = match(row['ticker'], context['codes'])
        if code is not None:
            pairs.add((context['di'][day], context['ci'][code]))
    if not pairs:
        raise ValueError('Missing public selection-period training trades')
    return tuple(zip(*sorted(pairs)))


def calibrate(f, context):
    """Use only aggregate interval endpoints from matched public selection trades."""
    days, tickers = training_pairs(context)
    scores = np.zeros(f['eligible'].shape, dtype=np.int8)
    stats = {}
    for name, factor in zip(FACTORS, f['factors'], strict=True):
        own = factor[days, tickers]
        own = np.sort(own[np.isfinite(own)])
        if len(own) < 20:
            raise ValueError(f'Insufficient coverage for {name}')
        tail = int(len(own)*.05)
        lo, hi = own[tail], own[len(own)-tail-1]
        within = (lo <= factor) & (factor <= hi)
        scores += within
        pool_days = []
        for d in sorted(set(days)):
            pool = f['eligible'][d] & np.isfinite(factor[d])
            if pool.any():
                pool_days.append(float(within[d, pool].mean()))
        stats[name] = dict(lo=float(lo), hi=float(hi), n=len(own), pairs=len(pairs),
                           own=float(((lo <= own) & (own <= hi)).mean()),
                           pool=float(np.mean(pool_days)), pool_days=len(pool_days))
    return scores, stats


def legacy_setup(gate, d, j):
    A, t, x = gate.A, gate.t, gate.x
    c, low, opening = (A[key][d, j] for key in ('close', 'low', 'open'))
    h1 = A['high'][d-1, j]
    if (opening >= A['close'][d-1, j]*(1+t['ep_adr']*A['adr'][d-1, j]/100) and
            c >= opening and A['_stage_panel']['volume'][d, j] >= t['ep_volume']*x['v20'][d, j]):
        return 'EP'
    if c > h1 and d >= 2 and h1 <= A['high'][d-2, j] and A['low'][d-1, j] >= A['low'][d-2, j]:
        return 'breakout'
    if any(low <= A[key][d, j] < c for key in ('e9', 'e21')):
        return 'pullback'
    if c > h1 or c > x['highs'][t['n_days']][d, j]:
        return 'breakout'
    return 'V' if j in x['native'][d] else 'H/retry'


class Orders:
    """Adapt layers independently; the OFF path calls the original DN-b adapter."""
    def __init__(self, gate, f, scores, layers, mask=None, excluded=None, small=False,
                 diagnostic=False, trace=False):
        self.gate, self.f, self.scores = gate, f, scores
        self.selection, self.signal, self.rank = layers
        self.small, self.diagnostic, self.trace = small, diagnostic, trace
        self.raw = set()
        self.entry_notes = {}
        self.setups = {}
        self.mask = mask
        self.excluded = {year: gate.ci[code] for year, code in (excluded or {}).items()}
        self.rejected = Counter()
        if self.selection:
            gate.eligible = lambda d, night=False: np.flatnonzero(f['eligible'][d])
            gate.x = {**gate.x, 'native': [{j: order for j, order in row.items() if f['eligible'][d, j]}
                                          for d, row in enumerate(gate.x['native'])]}
        self.legacy_top = gate.top
        self.legacy_shape = gate.shape
        if self.rank or self.diagnostic:
            gate.top = self.top
        if self.rank:
            gate.shape = self.shape
        if not self.signal:
            self.base_morning, self.base_close, self.rejected = dn.order_filters(
                gate.A, gate, 'ema', mask, excluded or {})

    def allowed(self, d, j):
        return j != self.excluded.get(self.gate.days[d][:4]) and (self.mask is None or not self.mask[d, j])

    def top(self, ids, d, limit=None):
        if self.diagnostic and limit is None:
            self.raw.update(ids)
        if not self.rank:
            return self.legacy_top(ids, d, limit)
        ids = np.asarray(list(ids), dtype=int)
        return ids[np.lexsort((ids, -self.scores[d, ids]))][:limit].tolist()

    def shape(self, d, ids):
        # Keep H's trigger identity fixed when only the ranking stage is replaced.
        with patch.object(self.gate, 'top', self.legacy_top):
            return self.legacy_shape(d, ids)

    def morning(self, d, orders, positions, trades):
        self.raw.clear()
        if not self.signal:
            short_orders = self.base_morning(d, orders, positions, trades)
            if self.diagnostic:
                self.raw.update(e[1] for e in self.gate.resolved.get(d, []) if e[2] > 0)
            return short_orders
        # The short book is shared. Disable the legacy long pending generator.
        with patch.dict(self.gate.t, pending=False):
            return [e for e in self.gate.morning(d, orders, positions, trades) if self.allowed(d, e[1])]

    def native_close(self, d, trades):
        gate = self.gate
        exited = set()
        for trade in reversed(trades):
            if trade['exit'] != gate.days[d]:
                break
            exited.add(gate.ci[trade['code']])
        setups = self.f['setups'][d]
        if self.selection:
            eligible = set(np.flatnonzero(self.f['eligible'][d]))
        else:
            eligible = set(gate.eligible(d, True)) | gate.x['native'][d].keys()
        ids = {j for j in eligible if setups[j] and j not in exited and self.allowed(d, j)}
        ranked = self.top(ids, d)
        proposals = []
        for rank, j in enumerate(ranked[:gate.t['breadth']]):
            kind = 'js1_close'  # shared matching/management type; setup kept in trace
            order = ((0, (rank, d, gate.codes[j])), j, 1, None, None, kind, None, None, .30, 1.)
            entry = dn.long_order(gate.A, d, order, 'ema', 0)
            if entry is None or not entry[3]-entry[4] <= self.f['atr'][d, j]:
                self.rejected['stop_rejected'] += 1
                continue
            proposals.append(entry)
        return proposals

    def close(self, d, orders, positions, trades):
        gate = self.gate
        result = (self.native_close(d, trades) if self.signal
                  else self.base_close(d, orders, positions, trades))
        if not self.diagnostic:
            for e in result:
                j = e[1]
                setup = (SETUPS[self.f['setups'][d, j]] if self.signal else
                         'pending_breakout' if e[5].startswith('js1_pending') else legacy_setup(gate, d, j))
                self.setups.setdefault((gate.days[d], gate.codes[j]), setup)
                if not self.trace:
                    continue
                factor_values = [float(v) if math.isfinite(v) else None for v in self.f['factors'][:, d, j]]
                rank_score = float(self.scores[d, j] if self.rank else gate.scores[d-1, j])
                reason = ('ADR20≥5%、昨收≥$2、20日日均额≥$10M、20根有效K线' if self.selection
                          else '前夜 JS1 basic' if gate.basic[d-1, j] else '当日 v5 资格旁路')
                self.entry_notes.setdefault((gate.days[d], gate.codes[j]), dict(
                    setup=setup, score=rank_score if math.isfinite(rank_score) else None,
                    batch=e[0][1][0], rank=e[0][1][1]+1, factors=dict(zip(FACTORS, factor_values)), reason=reason))
        if self.small:
            # cap_adds_entry is OFF: the order cap affects only the initial fill.
            return [(*e[:8], .015, *e[9:]) for e in result]
        return result
