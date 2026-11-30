"""Causal three-level stage cache and shrunk state-dependent JS1 behavior."""
from collections import Counter
from dataclasses import dataclass

import numpy as np

FAMILIES = ('V', 'H', 'P', 'E', 'EP', 'I', 'N')
BEHAVIOR_KEYS = ('long', 'short', 'daily', 'open', 'gross', 'initial_risk',
    'initial_cap', 'target', 'stop_pct', 'stop_adr', 'confirm_r', 'confirm_days',
    'confirm_position', 'trail_days', 'trail_step', 'trims_r', 'trim_frac', 'pending_level',
    *('family_'+k for k in FAMILIES))
DEFAULTS = dict(regime_states=3, regime_threshold=.5, regime_extension=2.,
    regime_market_weight=1., regime_theme_weight=1., regime_stock_weight=1.,
    regime_relative_weight=0., regime_shrinkage=1., regime_strength=50.)
DEFAULTS.update({f'regime_{s}_{k}': 0. for s in range(5) for k in BEHAVIOR_KEYS})
SPACE = dict(regime_states=(2, 3, 5), regime_threshold=(.25, .5, 1.),
    regime_extension=(1., 2., 3.), regime_market_weight=(.5, 1., 2.),
    regime_theme_weight=(0., .5, 1., 2.), regime_stock_weight=(.5, 1., 2.),
    regime_relative_weight=(0., .5, 1.), regime_strength=(20., 50., 100.),
    regime_shrinkage=(.25, .5, 1.))
SPACE.update({key: (-1., 0., 1.) for key in DEFAULTS if key.startswith('regime_')
              and key.split('_')[1].isdigit()})
# Numeric deltas are relative changes; gate deltas alter an enabled base gate.



def stage(close, high, low, adr, e9=None, e21=None, e50=None, cap_state=None):
    """One completed-close series; confirmed prior-five-bar breaks are causal.

    Features are independent of search thresholds, so trials never recompute OHLC.
    Missing observations retain NaNs rather than pretending to be a neutral market.
    """
    c, h, l, a = (np.asarray(v, dtype=float) for v in (close, high, low, adr))
    if any(v.shape != c.shape for v in (h, l, a)) or c.ndim != 1:
        raise ValueError('stage requires equally sized one-dimensional series')
    def ema(n):
        out = np.full(len(c), np.nan); value = np.nan
        for d, x in enumerate(c):
            if np.isfinite(x):
                value = x if not np.isfinite(value) else value + 2/(n+1)*(x-value)
                out[d] = value
        return out
    fast, mid, slow = [ema(n) if v is None else np.asarray(v, float)
                        for n, v in ((9, e9), (21, e21), (50, e50))]
    unit = c*a/100
    with np.errstate(all='ignore'):
        distance = (c-fast)/unit
        score = ((fast-mid)/unit + (mid-slow)/unit + (c-mid)/unit)/3
    bias = 0
    smc = np.zeros(len(c), np.float32)
    for d in range(5, len(c)):
        if np.isfinite(c[d]) and np.isfinite(h[d-5:d]).all() and np.isfinite(l[d-5:d]).all():
            change = 1 if c[d] > max(h[d-5:d]) else -1 if c[d] < min(l[d-5:d]) else 0
            if change:
                # Opposite breaks (CHoCH) update the same persistent structure bias.
                bias = change
            smc[d] = bias
    score = score + .5*smc
    if cap_state is not None:
        cap = np.asarray(cap_state)
        if cap.shape != c.shape:
            raise ValueError('CAP1 state shape mismatch')
        lookup = np.array([0., 1., .5, .25, -1.])
        valid = np.isfinite(cap) & (cap >= 0) & (cap < 5)
        score[valid] += .5*lookup[cap[valid].astype(int)]
    valid = np.isfinite(c+h+l+a+fast+mid+slow) & (c > 0) & (a > 0)
    score[~valid] = np.nan; distance[~valid] = np.nan
    return score.astype(np.float32), distance.astype(np.float32)


def states(score, extension, count=3, threshold=.5, stretch=2.):
    """Ordered states: bearish / neutral / bullish, with transition/extended in five."""
    if count not in (2, 3, 5) or threshold <= 0 or stretch <= 0:
        raise ValueError('Invalid regime partition')
    x = np.asarray(score)
    if count == 2:
        out = (x >= 0).astype(np.uint8)
    elif count == 3:
        out = np.where(x < -threshold, 0, np.where(x > threshold, 2, 1)).astype(np.uint8)
    else:
        out = np.where(x < -threshold, 0, np.where(x < 0, 1,
              np.where(x <= threshold, 2, np.where(np.asarray(extension) > stretch, 4, 3)))).astype(np.uint8)
    out[~np.isfinite(x)] = 255
    return out


@dataclass
class RegimeCache:
    market_score: np.ndarray
    market_extension: np.ndarray
    relative: np.ndarray
    stock_score: np.ndarray
    stock_extension: np.ndarray
    theme_score: np.ndarray
    theme_extension: np.ndarray

    def bind(self, params, train_mask=None):
        return BoundRegime(self, params, train_mask)


def prepare(A, cap_features=None, membership=None, indexes=None):
    """Prepare once from existing arrays; no data access or pairwise matrices.

    Membership is a causal day-by-stock CAP1 id array. Basket OHLC use median
    member daily relatives; they are rebased each day, avoiding membership jumps.
    """
    c, h, l, a = (A[k] for k in ('close', 'high', 'low', 'adr'))
    n, m = c.shape
    features = cap_features or {}
    ss = np.empty((n, m), np.float32); se = np.empty_like(ss)
    for j in range(m):
        ss[:, j], se[:, j] = stage(c[:, j], h[:, j], l[:, j], a[:, j],
            *(A[k][:, j] if k in A else None for k in ('e9', 'e21', 'e50')),
            cap_state=features['cap_state'][:, j] if 'cap_state' in features else None)
    codes = [str(v) for v in A['codes']]
    columns = [codes.index(k) for k in ('US.QQQ', 'US.IWM') if k in codes]
    if indexes:
        values=[stage(*(indexes[k][v] for v in ('close','high','low','adr'))) for k in ('QQQ','IWM')]
        ms=np.mean([v[0] for v in values],axis=0);me=np.mean([v[1] for v in values],axis=0)
    elif columns:
        ms = np.nanmean(ss[:, columns], axis=1); me = np.nanmean(se[:, columns], axis=1)
    else:
        raise ValueError('Regime cache requires QQQ or IWM')
    relative = np.zeros(n, np.float32)
    if indexes:
        q,i=indexes['QQQ']['close'],indexes['IWM']['close']
        with np.errstate(all='ignore'):
            relative[5:]=(i[5:]/i[:-5]-q[5:]/q[:-5])*20
    elif 'US.QQQ' in codes and 'US.IWM' in codes:
        q, i = codes.index('US.QQQ'), codes.index('US.IWM')
        with np.errstate(all='ignore'):
            relative[5:] = (c[5:, i]/c[:-5, i]-c[5:, q]/c[:-5, q])*20
    ts = np.zeros_like(ss); te = np.zeros_like(ss)
    if membership is not None:
        if membership.shape != c.shape:
            raise ValueError('Membership shape mismatch')
        ts[:] = ss; te[:] = se
        histories = {}
        def finish(key, record):
            days, values = record
            scores, extension = stage(*values)
            for d, score, ext in zip(days, scores, extension):
                ts[d, list(key)] = score; te[d, list(key)] = ext
        for d in range(n):
            active = set()
            order = np.argsort(membership[d], kind='stable')
            boundaries = np.r_[0, np.flatnonzero(np.diff(membership[d, order]))+1, m]
            for start, end in zip(boundaries[:-1], boundaries[1:]):
                if end-start < 2: continue
                ids = np.sort(order[start:end])
                key = tuple(ids.tolist()); active.add(key)
                days, values = histories.setdefault(key, ([], ([], [], [], [])))
                prev = c[d-1, ids] if d else c[d, ids]
                with np.errstate(all='ignore'):
                    ratios = [np.nanmedian(v[d, ids]/prev) for v in (c, h, l)]
                base = values[0][-1] if values[0] else 100.
                days.append(d)
                for seq, ratio in zip(values[:3], ratios): seq.append(base*ratio)
                values[3].append(float(np.nanmedian(a[d, ids])))
            for key in list(histories):
                if key not in active: finish(key, histories.pop(key))
        for key, record in histories.items(): finish(key, record)
    else:
        if 'cap_cluster_strength' in features:
            ts[:] = np.asarray(features['cap_cluster_strength'])*20
        # Strength fallback is explicit; absence means neutral themes.
    if 'cap_cluster_days' in features:
        ts += np.clip(np.nan_to_num(np.asarray(features['cap_cluster_days']), nan=0.), 0, 10)*.025
    return RegimeCache(ms, me, relative, ss, se, ts, te)


class BoundRegime:
    def __init__(self, cache, params, train_mask=None):
        self.cache, self.params = cache, params
        self.count = int(params.get('regime_states', 3))
        self.threshold = float(params.get('regime_threshold', .5))
        self.stretch = float(params.get('regime_extension', 2.))
        self.shrink = float(params.get('regime_shrinkage', 0.))
        if not 0 <= self.shrink <= 1:
            raise ValueError('Shrinkage must be in [0, 1]')
        self.market_score = cache.market_score + params.get('regime_relative_weight', 0.)*cache.relative
        self.market_states = states(self.market_score, cache.market_extension, self.count, self.threshold, self.stretch)
        if train_mask is None:
            train_mask = params.get('regime_train_mask')
        if train_mask is None:
            raise ValueError('Explicit training-only regime mask is required')
        train_mask = np.asarray(train_mask, bool)
        if train_mask.shape != self.market_states.shape:
            raise ValueError('Training mask shape mismatch')
        self.train_mask = train_mask
        self.train_counts = np.bincount(self.market_states[train_mask & (self.market_states != 255)], minlength=self.count)
        strength = float(params.get('regime_strength', 50.))
        if strength < 0: raise ValueError('Negative shrinkage strength')
        self.lambdas = self.shrink*self.train_counts/np.maximum(self.train_counts+strength, 1.)
        self.table = [self._behavior(s) for s in range(self.count)]
        # Match the old scalar float32 sum in market/theme/stock order. Only
        # Python weight sums use float64, then scalar NumPy division casts to f32.
        n, m = cache.stock_score.shape
        self.stock_states = np.empty((n, m), np.uint8)
        weights = [params.get('regime_market_weight', 1.), params.get('regime_theme_weight', 1.),
                   params.get('regime_stock_weight', 1.)]
        for start in range(0, m, 64):
            part = slice(start, start+64)
            shape = cache.stock_score[:, part].shape
            numerator = np.zeros(shape, np.float32)
            denominator = np.zeros(shape, np.float64)
            values = (self.market_score[:, None], cache.theme_score[:, part], cache.stock_score[:, part])
            for weight, value in zip(weights, values):
                if weight <= 0: continue
                valid = np.isfinite(value)
                numerator += np.where(valid, value, 0)*weight
                denominator += np.where(valid, weight, 0.)
            with np.errstate(all='ignore'):
                score = numerator/denominator.astype(np.float32)
            if self.count == 2:
                result = (score >= 0).astype(np.uint8)
            elif self.count == 3:
                result = np.where(score < -self.threshold, 0, np.where(score > self.threshold, 2, 1)).astype(np.uint8)
            else:
                result = np.where(score < -self.threshold, 0, np.where(score < 0, 1,
                    np.where(score <= self.threshold, 2,
                    np.where(cache.stock_extension[:, part] > self.stretch, 4, 3)))).astype(np.uint8)
            result[denominator == 0] = 255
            self.stock_states[:, part] = result


    def _behavior(self, state):
        p = self.params
        out = dict(p, long=p.get('long', True), short=p.get('short', True),
                   family_bias={k: 0. for k in FAMILIES}, pending_level=p.get('pending_level', 0.))
        shrink = float(self.lambdas[state])
        for key in BEHAVIOR_KEYS:
            delta = shrink*float(p.get(f'regime_{state}_{key}', 0.))
            if key.startswith('family_'):
                out['family_bias'][key[7:]] = delta
            elif key in ('long', 'short'):
                out[key] = float(out[key])+delta > .5
            elif key == 'trail_step':
                choices = ('e9', 'e21')
                current = choices.index(p.get('trail', 'e9')) if p.get('trail', 'e9') in choices else 0
                out['trail'] = choices[min(1, max(0, current+round(delta)))]
            elif key == 'trims_r':
                out['trims'] = tuple(max(.1, v*(1+delta)) for v in p.get('trims', ()))
            elif key == 'pending_level':
                out[key] += delta
            elif key in out:
                out[key] = float(out[key])*(1+delta)
        adjustments = p.get('regime_adjustments', {})
        adjust = adjustments.get(state, adjustments.get(str(state), {}))
        for key, value in adjust.items():
            if key == 'family_bias':
                out[key] = {k: shrink*float(value.get(k, 0.)) for k in FAMILIES}
            elif isinstance(value, bool) or isinstance(value, str) or isinstance(value, (tuple, list)):
                if shrink >= .5: out[key] = value
            else:
                base = float(out.get(key, 0.))
                out[key] = base + shrink*(float(value)-base)
        for key in ('confirm_days', 'trail_days'):
            if key in out: out[key] = max(1, round(out[key]))
        for key in ('initial_risk', 'initial_cap', 'target', 'stop_pct', 'stop_adr', 'confirm_r', 'trim_frac'):
            if key in out: out[key] = max(0., out[key])
        for key in ('initial_risk', 'initial_cap', 'target', 'trim_frac', 'confirm_position'):
            if key in out: out[key] = min(1., max(0., float(out[key])))
        for key in ('daily', 'open'):
            if key in out: out[key] = min(15, max(0, round(out[key])))
        if 'gross' in out: out['gross'] = max(0., min(2.8, float(out['gross'])))
        return out

    def market(self, d, night=False):
        k = d-int(night)
        return int(self.market_states[k]) if k >= 0 else 255

    def state(self, d, j=None, night=False):
        k = d-int(night)
        if k < 0: return 255
        if j is None: return self.market(d, night)
        return int(self.stock_states[k, j])

    def behavior(self, d, j=None, night=False):
        state = self.state(d, j, night)
        # Unknown observations block both sides; never borrow future valid data.
        return self.table[state] if state != 255 else dict(self.params, long=False, short=False)

    def rank_bias(self, d, ids, night=False):
        k = d-int(night)
        if k < 0: return np.zeros(len(ids), np.float32)
        c, p = self.cache, self.params
        return (p.get('regime_market_weight', 1.)*self.market_score[k] +
                p.get('regime_theme_weight', 1.)*c.theme_score[k, ids] +
                p.get('regime_stock_weight', 1.)*c.stock_score[k, ids])

    def summary(self):
        counts = Counter(map(int, self.market_states))
        segments = []
        for d, s in enumerate(self.market_states):
            if not segments or segments[-1]['state'] != int(s):
                segments.append(dict(state=int(s), start=d, end=d))
            else: segments[-1]['end'] = d
        combined = np.zeros(self.count, np.int64)
        for d in np.flatnonzero(self.train_mask):
            state = self.stock_states[d]
            combined += np.bincount(state[state != 255], minlength=self.count)
        return dict(counts=dict(counts), train_counts=self.train_counts.tolist(),
                    combined_train_stock_days=combined.tolist(), shrinkage=self.lambdas.tolist(),
                    shrinkage_count_unit='market_days', segments=segments)
