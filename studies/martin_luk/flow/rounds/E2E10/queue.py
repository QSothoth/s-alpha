"""Build prior-close preference ranks without changing order eligibility."""

from collections import defaultdict

import numpy as np

from studies.martin_luk.flow.rounds.DK1.structure import completed_week_location, week_ends

BASE = 'E8-c'
CANDIDATES = ('Q-taste', 'Q-mix', 'Q-early')
DIMENSIONS = ('adr20', 'close_vs_ema9', 'compression', 'week_location')


def measures(panel, features, context):
    days = context['days']
    h, low, close, ema = (panel[k] for k in ('high', 'low', 'close', 'e9'))
    train_days = {
        (leg['first'], context['ci'][leg['code']]) for leg in context['snap']['legs']
    }
    columns = defaultdict(list)
    for d, j in sorted(train_days):
        columns[d].append(j)
    fit = {}
    tr = np.maximum(h[1:], close[:-1]) - np.minimum(low[1:], close[:-1])
    early = np.zeros(h.shape, dtype=bool)
    distance = np.full(h.shape, np.inf, dtype=np.float32)
    recent = np.full(h.shape[1], -1, dtype=np.int32)
    with np.errstate(divide='ignore', invalid='ignore'):
        weeks = completed_week_location(close, h, low, week_ends(days))

        def for_day(d):
            p = d-1
            compression = tr[p-5:p].mean(axis=0) / tr[p-20:p].mean(axis=0)
            return np.column_stack((features.adr[p], close[p]/ema[p]-1, compression, weeks[d]))

        for d, ids in columns.items():
            values = for_day(d)
            for j in ids:
                fit[d, j] = values[j]
        sample = np.array([fit[d, j] for d, j in sorted(train_days)], dtype=float)
        sample[~np.isfinite(sample)] = np.nan
        bounds = np.nanquantile(sample, (.1, .5, .9), axis=0)
        p10, center, p90 = bounds
        assert np.isfinite(bounds).all() and (p90 > p10).all()
        first = context['di']['2024-01-02']
        for d in range(61, len(days)):
            p = d-1
            recent[h[p] > h[p-60:p].max(axis=0)] = p
            if d < first:
                continue
            values = for_day(d)
            delta = np.abs((values-center)/(p90-p10)).sum(axis=1)
            distance[d] = np.where(np.isfinite(delta), delta, np.inf)
            base = (values[:, 2] <= .8) & (h[p] == h[p-4:p+1].max(axis=0))
            gap_breaks_base = close[p].astype(float) + 1.5*features.atr[p].astype(float) > h[p]
            early[d] = base & gap_breaks_base & (recent >= 0) & (d-recent >= 20)
    return distance, early, dict(dimensions=DIMENSIONS, counts=np.isfinite(sample).sum(axis=0).tolist(),
                                 p10=p10.tolist(), center=center.tolist(), p90=p90.tolist())



def order(arm, ids, codes, distance, logits, early):
    """Return competing codes in admission order. All arrays are from one signal date."""
    ids = np.asarray(ids, dtype=int)
    taste = distance[ids]
    pf1 = np.where(np.isfinite(logits[ids]), -logits[ids], np.inf)
    if arm == BASE:
        keys = (codes[ids], pf1)
    elif arm == 'Q-taste':
        keys = (codes[ids], taste)
    elif arm == 'Q-mix':
        score = sum(np.searchsorted(np.sort(values), values) for values in (pf1, taste))
        keys = (codes[ids], score)
    elif arm == 'Q-early':
        keys = (codes[ids], taste, ~early[ids])
    else:
        raise ValueError(arm)
    return ids[np.lexsort(keys)].tolist()


class Ranking:
    def __init__(self, arm, codes, distance, logits, early):
        self.arm, self.codes = arm, codes
        self.distance, self.logits, self.early = distance, logits, early

    def sort(self, proposed, signal, positions):
        contenders = [item[0] for item in proposed if item[0] not in positions]
        ordered = order(self.arm, contenders, self.codes, self.distance[signal],
                        self.logits[signal], self.early[signal])
        ranks = {j: i for i, j in enumerate(ordered)}
        proposed.sort(key=lambda item: (ranks.get(item[0], len(ordered)), self.codes[item[0]]))
