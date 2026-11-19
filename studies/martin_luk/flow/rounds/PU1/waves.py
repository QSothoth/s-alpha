"""Mine daily price paths and leave ambiguous outcomes unlabelled."""
from collections import Counter, defaultdict
from math import ceil, floor
import resource

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from .data import FOLDS, NAMES, OUT, Q, frozen, read, selection, write

PT1_TURNOVER = 1070
METRICS = ('sessions', 'gain', 'drawdown', 'efficiency', 'two_day_share', 'adr', 'turnover')


def profile(path):
    log = np.log(np.asarray(path, dtype=float))
    steps = np.diff(log)
    gain = log[-1] - log[0]
    two_day = np.max(log[2:] - log[:-2]) if len(log) > 2 else gain
    return dict(sessions=len(steps), gain=float(np.expm1(gain)),
                drawdown=float(-np.expm1((log - np.maximum.accumulate(log)).min())),
                efficiency=float(gain / np.abs(steps).sum()), two_day_share=float(two_day / gain))


def prototype(public):
    rows = [r for r in public if r['sessions'] > 3]
    bands = {name: np.quantile([r[name] for r in rows if r[name] is not None], [.1, .2, .5, .8, .9]).tolist()
             for name in METRICS}
    duration, gain, dd, eff, pulse, adr, liq = (bands[name] for name in METRICS)
    limits = dict(sessions=(max(5, 5 * floor(duration[0] / 5)), min(65, 5 * ceil(duration[-1] / 5))),
                  gain=(max(.25, floor(gain[0] * 10) / 10), ceil(gain[-1] * 2) / 2),
                  drawdown=min(.30, ceil(dd[3] * 20) / 20),
                  efficiency=max(.20, floor(eff[1] * 20) / 20),
                  two_day_share=min(.80, max(.50, ceil(pulse[3] * 10) / 10)),
                  adr=(max(3, floor(adr[0])), ceil(adr[-1])),
                  turnover=(max(100, 100 * floor(liq[0] / 100)), 1000 * ceil(liq[-1] / 1000)))
    return dict(included=len(rows), excluded=[r['key'] for r in public if r['sessions'] <= 3],
                bands=bands, limits=limits, public=public)


def public_profiles(legs, closes, columns, features, first, days):
    public = []
    for key, leg in legs.items():
        j = columns[leg['code']]
        d, e = leg['first'], leg['peak']
        adr, liq = features[d - first, j, :2]
        public.append(dict(key=key, code=leg['code'], start=days[d], end=days[e],
                           **profile(closes[d - 1:e + 1, j]),
                           adr=float(adr) if np.isfinite(adr) else None,
                           turnover=float(liq) if np.isfinite(liq) else None))
    return public


def overlaps(blocked, start, end):
    prefix = np.r_[0, blocked.cumsum()]
    return prefix[end + 1] > prefix[start]


def scan(close, eligible, adr, turnover, blocked, limits):
    """One stock and one fold, with a fixed horizon on the second axis."""
    lo, hi = limits['sessions']
    n = len(eligible)
    with np.errstate(invalid='ignore', divide='ignore'):
        log = np.where(close > 0, np.log(close.astype(float)), np.nan)
        window = sliding_window_view(np.pad(log, (0, hi - 1), constant_values=np.nan), hi + 1)
        relative = window[:, 1:] - window[:, :1]
        peak = np.maximum.accumulate(np.column_stack((np.zeros(n), relative)), axis=1)[:, 1:]
        excursion = np.minimum.accumulate(np.column_stack((np.zeros(n), relative)), axis=1)[:, 1:]
        relative_terminal = relative[:, -1]
        all_known = np.isfinite(peak[:, -1])
        bad = all_known & (peak[:, -1] <= np.log1p(.10)) & (relative_terminal <= np.log1p(-.10))
        flat = all_known & (peak[:, -1] - excursion[:, -1] <= np.log1p(.10)) & (
            relative_terminal >= np.log1p(-.05)) & (relative_terminal <= np.log1p(.05))
        shape = (relative == peak) & (relative[:, :1] > 0) & eligible[:, None]
        shape[:, :lo - 1] = False
        starts = np.arange(n)[:, None]
        lengths = np.arange(1, hi + 1)[None, :]
        end = np.minimum(starts + lengths - 1, n - 1)
        shape &= ~overlaps(blocked, starts, end)
        gain = shape & (relative >= np.log1p(limits['gain'][0])) & (relative <= np.log1p(limits['gain'][1]))
        if not gain.any():
            return [], None, (bad, flat), (int(shape.sum()), 0, 0, 0, 0)
        prior_drawdown = np.maximum.accumulate(peak - relative, axis=1)
        travel = np.abs(np.diff(window, axis=1)).cumsum(axis=1)
        efficiency = relative / travel
        two_day = np.column_stack((relative[:, 0], window[:, 2:] - window[:, :-2]))
        two_day[:, 0] = -np.inf
        pulse = np.maximum.accumulate(two_day, axis=1) / relative
        clean = gain & (prior_drawdown <= -np.log1p(-limits['drawdown'])) & (
            efficiency >= limits['efficiency']) & (pulse <= limits['two_day_share'])
    range_ok = ((limits['adr'][0] <= adr) & (adr <= limits['adr'][1]) &
                (limits['turnover'][0] <= turnover) & (turnover <= limits['turnover'][1]))
    in_range = clean & range_ok[:, None]
    liquid = sliding_window_view(np.pad(np.where(eligible & np.isfinite(turnover), turnover, -np.inf),
                                        (0, hi - 1), constant_values=-np.inf), hi)
    timely_turnover = np.maximum.accumulate(liquid, axis=1)[:, (lengths[0] - 1) // 2]
    accepted = in_range & (timely_turnover > PT1_TURNOVER)
    i, k = np.nonzero(accepted)
    rejected = np.argwhere(gain & ~clean & range_ok[:, None] & (timely_turnover > PT1_TURNOVER))
    example = None
    if len(rejected):
        d, h = rejected[np.argmax(relative[tuple(rejected.T)])]
        failures = [name for name, failed in (
            ('drawdown', prior_drawdown[d, h] > -np.log1p(-limits['drawdown'])),
            ('efficiency', efficiency[d, h] < limits['efficiency']),
            ('two_day_share', pulse[d, h] > limits['two_day_share'])) if failed]
        example = (int(d), int(d + h), float(timely_turnover[d, h]), failures)
    chosen = []
    occupied = np.zeros(n, bool)
    for pos in np.lexsort((k, i, -relative[i, k])):
        d, e = int(i[pos]), int(i[pos] + k[pos])
        if not occupied[d:e + 1].any():
            chosen.append((d, e, float(timely_turnover[d, k[pos]])))
            occupied[max(0, d - 4):e + 5] = True
    return chosen, example, (bad, flat), tuple(int(v.sum()) for v in (shape, gain, clean, in_range, accepted))


def describe(choice, close, tape, days, code):
    d, e, turnover = choice
    return dict(code=code, start=days[d], end=days[e], **profile(close[d:e + 2]),
                adr=float(tape[d, 0]), turnover=float(tape[d, 1]), timely_turnover=turnover)


def sampling(waves, years, n):
    chosen = []
    for year in years:
        rows = sorted((r for r in waves if r['start'].startswith(year)), key=lambda r: (r['gain'], r['start'], r['code']))
        for ix in np.linspace(0, len(rows) - 1, min(n, len(rows)), dtype=int):
            nearest = sorted(range(len(rows)), key=lambda j: (abs(j - ix), j))
            found = next((rows[j] for j in nearest if rows[j]['code'] not in {r['code'] for r in chosen}), None)
            if found is not None:
                chosen.append(found)
    return chosen


def mine(fold, period, first, features, eligible, panel, meta):
    days, codes, legs = (meta[k] for k in ('days', 'codes', 'legs'))
    columns = {code: j for j, code in enumerate(codes)}
    public = {k: g for k, g in legs.items() if period.start <= g['first'] and g['peak'] < period.stop}
    reference = prototype(public_profiles(public, panel['c'], columns, features, first, days))
    scope = slice(period.start - first, period.stop - first)
    close_by_col = panel['c'][period.start - 1:period.stop]
    fold_days = days[period]
    included = defaultdict(list)
    for leg in legs.values():
        if period.start <= leg['first'] < period.stop:
            included[leg['code']].append(leg)
    weak = np.zeros(eligible[scope].shape, np.float32)
    positive = np.zeros_like(weak)
    negative = np.zeros(weak.shape, np.uint8)
    waves, misses = [], []
    totals = Counter()
    for j, code in enumerate(codes):
        qualified = eligible[scope, j]
        if not qualified.any():
            continue
        blocked = np.zeros(len(fold_days), bool)
        for leg in included[code]:
            d, e = leg['first'] - period.start, leg['peak'] - period.start
            blocked[d:e + 1] = True
            if e < len(fold_days):
                labels = d + np.flatnonzero(qualified[d:(d + e) // 2 + 1])
                if len(labels):
                    positive[labels, j] += 1 / len(labels)
                    totals['public_scored'] += 1
        close = close_by_col[:, j]
        tape = features[scope, j, :2]
        chosen, rejected, (bad, flat), counts = scan(close, qualified, tape[:, 0], tape[:, 1],
                                                      blocked, reference['limits'])
        totals.update(dict(zip(('peak_pairs', 'gain_pairs', 'clean_pairs', 'range_pairs', 'pt1_pairs'), counts, strict=True)))
        for d, e, dollar in chosen:
            blocked[d:e + 1] = True
            mid_log = (np.log(float(close[d])) + np.log(float(close[e + 1]))) / 2
            head = slice(d, min(d + 5, e + 1))
            labels = d + np.flatnonzero(qualified[head] & (close[:-1][head] <= np.exp(mid_log)))
            assert len(labels) > 0
            weak[labels, j] += 1 / len(labels)
            waves.append(dict(describe((d, e, dollar), close, tape, fold_days, code),
                              training_days=[fold_days[i] for i in labels]))
        if rejected is not None:
            misses.append(dict(describe(rejected[:3], close, tape, fold_days, code), failures=rejected[3]))
        d = np.arange(len(fold_days))
        outside = ~overlaps(blocked, d, np.minimum(d + reference['limits']['sessions'][1] - 1, len(d) - 1))
        negative[qualified & bad & outside, j] = 1
        negative[qualified & flat & outside, j] = 2
    assert not ((negative > 0) & ((weak > 0) | (positive > 0))).any()
    assert not ((weak > 0) & (positive > 0)).any()
    totals.update(waves=len(waves), stocks=len({r['code'] for r in waves}), weak_days=int((weak > 0).sum()),
                  public_days=int((positive > 0).sum()), down=int((negative == 1).sum()),
                  flat=int((negative == 2).sum()))
    totals['unknown'] = int(eligible[scope].sum()) - sum(totals[k] for k in ('weak_days', 'public_days', 'down', 'flat'))
    waves.sort(key=lambda r: (r['start'], r['code']))
    years = ('2024', '2025') if fold == 'pooled' else (fold,)
    report = dict(reference=reference, counts=dict(totals), waves=waves,
                  audit=sampling(waves, years, 5), rejected=sampling(misses, years, 2))
    np.savez_compressed(OUT / f'labels-{fold}.npz', weak=weak, public=positive, negative=negative)
    print(fold, dict(totals), flush=True)
    return report


def main():
    panel, source = frozen()
    meta = read(OUT / 'inputs.json')
    assert all(meta[k] == v for k, v in source.items())
    assert meta['features_sha256'] == Q.sha(OUT / 'features.npy')
    features = np.load(OUT / 'features.npy', mmap_mode='r')
    eligible = np.load(OUT / 'eligible.npy', mmap_mode='r')
    periods = selection(meta['days'])
    first = periods['pooled'].start
    summary = {fold: mine(fold, periods[fold], first, features, eligible, panel, meta) for fold in FOLDS}
    summary['rss_mib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    summary['feature_sha256'] = meta['features_sha256']
    summary['label_sha256'] = {fold: Q.sha(OUT / f'labels-{fold}.npz') for fold in FOLDS}
    write(OUT / 'waves.json', summary)


if __name__ == '__main__':
    main()
