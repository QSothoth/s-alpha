"""Selection lab fit with prior-close, daily cross-sectional references."""
import mmap
from pathlib import Path
from tempfile import TemporaryFile
from time import perf_counter

import numpy as np

from . import cache
from .fit import coefficient_check
from .guard import preflight_check, sha256

FLOOR = 65_000_000
RAW = frozenset("""
ema_stack base_length rising_swing_lows theme_peers_scope theme_peers_moving inside_day nr7
days_since_10pct_gap above_ema21_days20 up_days20 new_high252 new_high50 rs_pos_days20
supertrend_flip_days signed_streak high20_days ema21_retest_count darvas_breakout
bullish_engulfing pin_bar upper_pin_bar doji bullish_marubozu morning_star chan_bottom_fractal
chan_buy2 chan_weekly_buy smc_bos smc_choch smc_low_sweep weinstein_stage inside_week weekly_pin_bar
""".split())
HYBRID_STATIC = {'theme_strength_percentile', 'contract3_adr'}


def normalization(name, columns):
    static = HYBRID_STATIC if name == 'X-b' else set()
    return tuple('state' if c in cache.STAGES else 'raw' if c in RAW else
                 'static' if c in static else 'daily' for c in columns)


def daily_design(values, eligible, modes, static, interactions, liquidity_square):
    technical = values.shape[0] - len(cache.STAGES)
    refs = [np.sort(values[i, eligible & np.isfinite(values[i])]) if mode == 'daily'
            else static.get(i, ()) for i, mode in enumerate(modes[:technical])]
    base, states = cache.design(values, refs, interactions, liquidity_square)
    for i, mode in enumerate(modes[:technical]):
        if mode == 'raw' or (mode == 'daily' and not len(refs[i])):
            raw = values[i]
            good = np.isfinite(raw)
            coordinate = raw if mode == 'raw' else 0.
            base[:, 1+i] = np.where(good, coordinate, 0)
            base[:, 1+technical+i] = np.where(good, coordinate*coordinate-1/3, 0)
    return base, states


def check_days(full, turnover, keep):
    """Reconstruct three reference pools and check ties, raw values and t−1."""
    result = []
    for date in ('2024-01-02', '2024-12-31', '2025-12-31'):
        d = full.dates.index(date)
        pos = d - full.index['ixs'][0]
        cutoff, week = (int(full.index[k][pos]) for k in ('p', 'completed'))
        assert cutoff == d-1 and week <= cutoff
        span = full.sessions[d]
        stocks = np.flatnonzero(full.lookup(d) >= 0)
        window = turnover[cutoff-19:cutoff+1, stocks]
        expected = np.isfinite(window).all(axis=0) & (np.mean(window, axis=0, dtype=np.float64) >= FLOOR)
        np.testing.assert_array_equal(expected, keep[span])
        names = ('adr20_pct', 'dollar_vol20_M', 'ema_stack', *cache.STAGES)
        ids = [full.manifest['columns'].index(name) for name in names]
        raw = full.matrix[ids, span]
        modes = normalization('X-a', names)
        base, _ = daily_design(raw, keep[span], modes, {}, True, False)
        for i in (0, 1):
            reference = raw[i, expected & np.isfinite(raw[i])]
            good = np.flatnonzero(np.isfinite(raw[i]))
            assert len(reference) and len(good)
            for j in good[np.linspace(0, len(good)-1, 5, dtype=int)]:
                value = raw[i, j]
                rank = ((np.count_nonzero(reference < value) + np.count_nonzero(reference <= value))
                        / len(reference) - 1)
                np.testing.assert_allclose(base[j, 1+i], rank, rtol=0, atol=6e-8)
        np.testing.assert_array_equal(base[:, 3], np.where(np.isfinite(raw[2]), raw[2], 0))
        result.append(dict(day=date, feature_cutoff=full.dates[cutoff], completed_week=full.dates[week],
                           prior_rows=len(stocks), eligible_65m=int(expected.sum())))
    return result


def empty_reference_days(full, eligible, columns):
    """Count sessions where an eligible reference is empty but S-a can still score a value."""
    names = [c for c, mode in zip(columns, normalization('X-c', columns), strict=True) if mode == 'daily']
    indexes = [full.manifest['columns'].index(name) for name in names]
    counts = np.zeros(len(names), dtype=int)
    for n, span in enumerate(full.sessions.values()):
        finite = np.isfinite(full.matrix[indexes, span])
        counts += finite.any(axis=1) & ~finite[:, eligible[span]].any(axis=1)
        if n % 16 == 0:
            full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return {name: int(count) for name, count in zip(names, counts, strict=True) if count}


def fit_conditioned(design, states, labels, interactions, amplitudes):
    """Precondition L-BFGS coordinates while retaining the frozen objective and penalty."""
    logistic = cache.logistic
    width = 1 + 2*((design.shape[1]-1)//3)
    scale = np.r_[amplitudes, np.tile(amplitudes[:width], 4*len(cache.STAGES))] if interactions else amplitudes
    weights = np.where(labels, .5/labels.sum(), .5/(~labels).sum())

    def objective(scaled):
        value, grad = logistic.logistic_objective(design, states, weights, labels, scaled/scale, interactions)
        return value, grad/scale

    params = np.zeros(len(scale))
    value, grad = objective(params)
    history = []
    steps = 0
    with np.errstate(over='ignore'):
        for _ in range(logistic.ITERATIONS):
            if np.max(np.abs(grad)) < 1e-5:
                break
            direction = grad.copy()
            corrections = []
            for shift, delta, curvature in reversed(history):
                correction = curvature*(shift @ direction)
                corrections.append(correction)
                direction -= correction*delta
            if history:
                shift, delta, _ = history[-1]
                direction *= (shift @ delta)/(delta @ delta)
            for (shift, delta, curvature), correction in zip(history, reversed(corrections), strict=True):
                direction += shift*(correction-curvature*(delta @ direction))
            directional = grad @ direction
            assert directional > 0
            step = 1.
            for _ in range(18):
                shift = -step*direction
                proposal = params + shift
                new, next_grad = objective(proposal)
                if new <= value-.0001*step*directional:
                    break
                step *= .5
            else:
                break
            delta = next_grad-grad
            strength = shift @ delta
            if strength > 1e-12:
                history = (history+[(shift, delta, 1/strength)])[-8:]
            params, value, grad = proposal, new, next_grad
            steps += 1
    params = params/scale
    assert np.isfinite(params).all()
    return params, dict(steps=steps, loss=float(value), max_scaled_gradient=float(np.max(np.abs(grad))),
                        max_gradient=float(np.max(np.abs(grad*scale))))


def fit_one(out, full, context, panel, eligible, name, fold, asset):
    archived = asset['fit']
    names = archived['columns']
    indexes = [full.manifest['columns'].index(c) for c in names]
    modes = normalization(name, names)
    interactions = asset['interaction_design']
    liquidity_square = bool(asset['liquidity_square_option'])
    restricted = name != 'X-c'
    targets, censored = cache.targets_for(fold, full, context, Path(panel))
    ids, labels, label_days = full.rows(targets)
    if restricted:
        ids, labels = ids[eligible[ids]], labels[eligible[ids]]
    years = cache.FOLDS[fold]
    dates = [full.dates[d] for d in label_days]
    expected_censored = archived.get('censored')
    if expected_censored is None:
        history, _ = cache.archived_fits(fold)
        expected_censored = history['censored']
    if (int(labels.sum()), int((~labels).sum()), dates, censored) != (
            archived['positive'], archived['negative'], archived['fit_sessions'], expected_censored):
        raise ValueError(f'Selection-fold labels differ from the archive: {fold}/{name}')
    assert all(d[:4] in years for d in dates)
    static_indexes = [i for i, mode in enumerate(modes) if mode == 'static']
    refs, digest = cache.references(full.matrix, [indexes[i] for i in static_indexes], ids[~labels])
    static = dict(zip(static_indexes, refs, strict=True))
    width = 1 + 3*(len(names)-len(cache.STAGES)) + (0 if interactions else 4*len(cache.STAGES))
    preflight_check(out, (out,), min_free_gib=3 + len(ids)*width*4/1024**3)

    def design(day):
        span = full.sessions[day]
        return daily_design(full.matrix[indexes, span], eligible[span], modes, static, interactions, liquidity_square)

    with TemporaryFile(dir=out) as stream:
        matrix = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(ids), width))
        states = np.empty((len(ids), len(cache.STAGES)), dtype=np.intp)
        amplitudes = np.ones(width)
        for n, d in enumerate(label_days):
            span = full.sessions[d]
            first, last = np.searchsorted(ids, (span.start, span.stop))
            rows = ids[first:last]-span.start
            if len(rows):
                day, tags = design(d)
                selected = day[rows]
                matrix[first:last], states[first:last] = selected, tags[rows]
                amplitudes = np.maximum(amplitudes, np.max(np.abs(selected), axis=0))
            if n % 16 == 0:
                full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
                matrix._mmap.madvise(mmap.MADV_DONTNEED)
        matrix.flush()
        params, fit = fit_conditioned(matrix, states, labels, interactions, amplitudes)
        del matrix
    effective = coefficient_check(names, params, interactions, strict=False)
    print(f'{fold}/{name} fitted nonzero {[(i, float(v)) for i, v in enumerate(params) if abs(v) > 1e-8]}',
          flush=True)
    file = out / f'{fold}-{name}.npy'
    temporary = file.with_suffix('.tmp')
    train_scores = []
    try:
        grid = np.lib.format.open_memmap(temporary, mode='w+', dtype=np.float32,
                                         shape=(len(full.dates), len(full.codes)))
        grid[:] = np.nan
        for n, (d, span) in enumerate(full.sessions.items()):
            day, tags = design(d)
            stocks = np.flatnonzero(full.lookup(d) >= 0)
            if restricted:
                use = eligible[span]
                day, tags, stocks = day[use], tags[use], stocks[use]
            scores = np.empty(len(stocks), dtype=np.float32)
            cache.logistic.logistic_objective(day, tags, None, None, params, interactions, scores=scores)
            if not np.isfinite(scores).all():
                raise ValueError(f'Non-finite score for {full.dates[d]}')
            training = full.dates[d][:4] in years
            if training:
                train_scores.append(scores)
            if fold == 'pooled' or not training:
                grid[d, stocks] = scores
            if n % 16 == 0:
                full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
        n_train = len(train_scores)
        cut, count = cache.capacity_cut(np.concatenate(train_scores, dtype=np.float64), 10*n_train)
        grid.flush()
        del grid
        temporary.replace(file)
    finally:
        temporary.unlink(missing_ok=True)
    return dict(columns=names, normalization=dict(zip(names, modes, strict=True)), params=params.tolist(),
                cut=cut, training_width=count/n_train, fit=fit, effective=effective,
                positive=int(labels.sum()), negative=int((~labels).sum()), reference_sha256=digest,
                file=file.name, sha256=sha256(file), fit_sessions=dates, censored=censored,
                training_years=years, interactions=interactions, liquidity_square=liquidity_square)


def fit_grid(out, full, context, panel, eligible, name, fold, asset):
    started = perf_counter()
    result = fit_one(out, full, context, panel, eligible, name, fold, asset)
    result['seconds'] = perf_counter()-started
    print(f'{fold}/{name} {result["positive"]}/{result["negative"]} fit and grid '
          f'in {result["seconds"]:.2f}s {result["fit"]}', flush=True)
    return result
