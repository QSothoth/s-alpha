"""Fit interval preferences without changing the frozen static-rank input."""
from itertools import product
import mmap
from tempfile import TemporaryFile
from time import perf_counter

import numpy as np

from . import cache
from .guard import preflight_check, sha256

INTERVAL = ('adr20_pct', 'dollar_vol20_M', 'ext_ema9_adr', 'ext_ema50_adr', 'perf21_pct', 'perf63_pct')
EDGES = np.linspace(-1., 1., 6)
LOGISTIC = cache.logistic
BIN_BOUNDARIES = 'integer-midrank'


def static_rank(values, reference):
    left = np.searchsorted(reference, values, side='left')
    right = np.searchsorted(reference, values, side='right')
    return (left + right) / len(reference) - 1.


def bins(rank, reference_size):
    # Recover the integer midrank numerator so exact fifths go into the right bin.
    numerator = np.rint((rank+1)*reference_size).astype(np.int64)
    return np.minimum(numerator*5//(2*reference_size), 4)


def center_squares(design, technical, selected, centers):
    for i, center in zip(selected, centers, strict=True):
        finite = design[:, 1 + 2*technical + i] == 0
        design[:, 1 + technical + i] = np.where(finite, (design[:, 1+i] - center)**2, 0.)


def bounded_squares(technical, selected):
    base = 1 + 3*technical
    width = 1 + 2*technical
    squares = 1 + technical + np.asarray(selected)
    constrained = np.zeros(base + 4*len(cache.STAGES)*width, dtype=bool)
    constrained[squares] = True
    for start in range(base, len(constrained), width):
        constrained[start+squares] = True
    return constrained


def bounded_fit(objective, constrained):
    params = np.zeros(len(constrained))
    value, grad = objective(params)
    history = []
    steps = 0
    for _ in range(LOGISTIC.ITERATIONS):
        active = constrained & (params == 0) & (grad < 0)
        projected = np.where(active, 0., grad)
        if np.max(np.abs(projected)) < 1e-5:
            break
        direction = projected.copy()
        corrections = []
        for shift, delta, inverse in reversed(history):
            correction = inverse * (shift @ direction)
            corrections.append(correction)
            direction -= correction * delta
        if history:
            shift, delta, _ = history[-1]
            direction *= (shift @ delta) / (delta @ delta)
        for (shift, delta, inverse), correction in zip(history, reversed(corrections), strict=True):
            direction += shift * (correction - inverse * (delta @ direction))
        direction[active | (constrained & (params == 0) & (direction < 0))] = 0.
        if grad @ direction <= 0:
            direction = projected
        step = 1.
        for _ in range(18):
            proposal = params - step * direction
            proposal[constrained] = np.minimum(proposal[constrained], 0.)
            shift = proposal - params
            slope = grad @ shift
            if slope < 0:
                new, next_grad = objective(proposal)
                if new <= value + .0001 * slope:
                    break
            step *= .5
        else:
            if history:
                history.clear()
                continue
            break
        delta = next_grad - grad
        strength = shift @ delta
        if strength > 1e-12:
            history = (history + [(shift, delta, 1/strength)])[-8:]
        params, value, grad = proposal, new, next_grad
        steps += 1
    projected = np.where(constrained & (params == 0) & (grad < 0), 0., grad)
    assert np.isfinite(params).all() and np.all(params[constrained] <= 0.)
    return params, dict(steps=steps, loss=float(value), projected_gradient=float(np.max(np.abs(projected))),
                        active_bounds=int(np.count_nonzero(constrained & (params == 0))))


def q_peaks(params, technical, selected, centers, states):
    base = 1 + 3*technical
    interactions = params[base:].reshape(-1, 1+2*technical)
    combinations = np.array(list(product(*(range(4) for _ in cache.STAGES)))) + 4*np.arange(len(cache.STAGES))
    stage = interactions[combinations].sum(axis=1)
    observed = interactions[states].sum(axis=1)

    def mode(linear, square, center):
        if square < -1e-10:
            return float(np.clip(center - linear/(2*square), -1., 1.))
        return float(np.sign(linear)) if abs(linear) > 1e-10 else None

    result = []
    for i, center in zip(selected, centers, strict=True):
        j, k = 1+i, 1+technical+i
        conditional = [mode(params[j] + row[j], params[k] + row[k], center) for row in observed]
        all_states = [mode(params[j] + row[j], params[k] + row[k], center) for row in stage]
        assert np.max(params[k] + stage[:, k]) <= 0.
        result.append(dict(peak=mode(params[j], params[k], center), quadratic=float(params[k]),
                           observed_peaks=quantiles([p for p in conditional if p is not None]),
                           conditional_peaks=all_states))
    return result


def quantiles(values):
    return np.quantile(values, [.25, .50, .75]).tolist() if len(values) else None


def public_rank(full, context, years, keep, index, reference):
    by_day = {day: d for d, day in enumerate(full.dates)}
    ranks = []
    for row in context['rows']:
        day = row['entry_date']
        if row['side'] != 'long' or not day or day[:4] not in years:
            continue
        code = cache.pf0.match(row['ticker'], full.columns)
        d = by_day[day]
        if code is None or d not in full.sessions:
            continue
        position = full.lookup(d)[full.columns[code]]
        if position >= 0 and (keep is None or keep[position]):
            value = full.matrix[index, position]
            if np.isfinite(value):
                ranks.append(static_rank(value, reference))
    return dict(n=len(ranks), q=quantiles(ranks))


def train_data(full, context, panel, fold, model, keep, asset):
    archived = asset['fit']
    years = cache.FOLDS[fold]
    names = archived['columns']
    indexes = [full.manifest['columns'].index(c) for c in names]
    assert asset['training_years'] == list(years) and asset['interaction_design']
    assert names[-len(cache.STAGES):] == list(cache.STAGES)
    targets, censored = cache.targets_for(fold, full, context, panel)
    days = {d: span for d, span in full.sessions.items() if full.dates[d][:4] in years}
    ids, labels, label_days = full.rows(targets)
    assert set(label_days) <= days.keys()
    if keep is not None:
        ids, labels = ids[keep[ids]], labels[keep[ids]]
    dates = [full.dates[d] for d in label_days]
    expected_censored = archived.get('censored')
    if expected_censored is None:
        history, _ = cache.archived_fits(fold)
        expected_censored = history['censored']
    technical = len(names) - len(cache.STAGES)
    references, digest = cache.references(full.matrix, indexes[:technical], ids[~labels])
    assert (int(labels.sum()), int((~labels).sum()), dates, censored, digest) == (
        archived['positive'], archived['negative'], archived['fit_sessions'],
        expected_censored, archived['reference_sha256']), (fold, model)
    selected = [names.index(name) for name in INTERVAL if name in names]
    positives = []
    distribution = {}
    for i in selected:
        ref = references[i]
        raw = full.matrix[indexes[i], ids[labels]]
        ranks = static_rank(raw[np.isfinite(raw)], ref)
        assert len(ranks) and len(ref)
        positives.append(ranks)
        distribution[names[i]] = dict(positive_n=len(ranks), positive_q=quantiles(ranks),
                                      public=public_rank(full, context, years, keep, indexes[i], ref))
    return names, indexes, references, digest, days, ids, labels, dates, censored, selected, positives, distribution


def fit_q(out, full, indexes, refs, ids, labels, selected, centers, liq_sq):
    technical = len(refs)
    width = 1 + 3*technical
    required = len(ids)*width*np.dtype(np.float32).itemsize / 1024**3
    preflight_check(out, (out,), min_free_gib=3. + required)
    with TemporaryFile(dir=out) as stream:
        design = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(ids), width))
        states = np.empty((len(ids), len(cache.STAGES)), dtype=np.intp)
        for start in range(0, len(ids), LOGISTIC.BLOCK):
            sl = slice(start, start + LOGISTIC.BLOCK)
            block, states[sl] = cache.design(full.matrix[np.ix_(indexes, ids[sl])], refs, True, liq_sq)
            center_squares(block, technical, selected, centers)
            design[sl] = block
            if start % (16 * LOGISTIC.BLOCK) == 0:
                full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
                design._mmap.madvise(mmap.MADV_DONTNEED)
        design.flush()
        weights = np.where(labels, .5/labels.sum(), .5/(~labels).sum())

        def objective(params):
            return LOGISTIC.logistic_objective(design, states, weights, labels, params, True)

        params, fit = bounded_fit(objective, bounded_squares(technical, selected))
        peaks = q_peaks(params, technical, selected, centers, states[labels])
        del design
    return params, fit, peaks


def fit_nb(full, indexes, refs, days, selected, positives, keep):
    pool = np.zeros((len(selected), 5), dtype=np.int64)
    for n, span in enumerate(days.values()):
        rows = full.matrix[[indexes[i] for i in selected], span]
        if keep is not None:
            rows = rows[:, keep[span]]
        for p, i, raw in zip(pool, selected, rows, strict=True):
            rank = static_rank(raw[np.isfinite(raw)], refs[i])
            p += np.bincount(bins(rank, len(refs[i])), minlength=5)
        if n % 16 == 0:
            full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    out = []
    for p, i, values in zip(pool, selected, positives, strict=True):
        positive = np.bincount(bins(values, len(refs[i])), minlength=5)
        ratios = np.log(((positive + 1)/(positive.sum() + 5)) / ((p + 1)/(p.sum() + 5)))
        j = int(np.argmax(ratios))
        out.append(dict(pool=p.tolist(), positives=positive.tolist(), log_ratio=ratios.tolist(),
                        peak_bin=j+1, peak=float((EDGES[j]+EDGES[j+1])/2)))
    return out


def score_grid(out, full, fold, name, days, indexes, refs, params, selected, centers, ratios, keep, liq_sq):
    path = out / f'{fold}-{name}.npy'
    temporary = path.with_suffix('.tmp')
    technical = len(refs)
    training_scores = []
    try:
        grid = np.lib.format.open_memmap(temporary, mode='w+', dtype=np.float32,
                                         shape=(len(full.dates), len(full.codes)))
        grid[:] = np.nan
        for n, (d, span) in enumerate(full.sessions.items()):
            stocks = np.flatnonzero(full.lookup(d) >= 0)
            values = full.matrix[indexes, span]
            if keep is not None:
                use = keep[span]
                stocks, values = stocks[use], values[:, use]
            block, states = cache.design(values, refs, True, liq_sq)
            if centers is not None:
                center_squares(block, technical, selected, centers)
            scores = np.empty(len(stocks), dtype=np.float32)
            LOGISTIC.logistic_objective(block, states, None, None, params, True, scores=scores)
            if ratios is not None:
                for i, ratio in zip(selected, ratios, strict=True):
                    raw = values[i]
                    finite = np.isfinite(raw)
                    scores[finite] += ratio[bins(static_rank(raw[finite], refs[i]), len(refs[i]))]
            assert np.isfinite(scores).all()
            if d in days:
                training_scores.append(scores)
            if fold == 'pooled' or d not in days:
                grid[d, stocks] = scores
            if n % 16 == 0:
                full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
        assert len(training_scores) == len(days)
        cut, count = cache.capacity_cut(np.concatenate(training_scores, dtype=np.float64), 10*len(days))
        grid.flush()
        del grid
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path.name, sha256(path), cut, count/len(days)


def fit_model(out, full, context, panel, fold, model, name, keep, asset):
    started = perf_counter()
    names, indexes, refs, digest, days, ids, labels, dates, censored, selected, positive, distributions = train_data(
        full, context, panel, fold, model, keep, asset)
    liq_sq = bool(asset['liquidity_square_option'])
    technical = len(refs)
    centers, ratios, fit = None, None, None
    if name == 'U-nb':
        peaks = fit_nb(full, indexes, refs, days, selected, positive, keep)
        params = np.array(asset['fit']['params'])
        params[1 + np.asarray(selected)] = 0.
        params[1 + technical + np.asarray(selected)] = 0.
        ratios = [np.asarray(p['log_ratio']) for p in peaks]
    else:
        centers = np.array([np.median(values) for values in positive])
        params, fit, peaks = fit_q(out, full, indexes, refs, ids, labels, selected, centers, liq_sq)
    for i, peak in zip(selected, peaks, strict=True):
        ref = refs[i]
        peak['peak_raw'] = (float(np.quantile(ref, (peak['peak']+1)/2)) if peak['peak'] is not None else None)
        distributions[names[i]].update(peak)
    file, checksum, cut, width = score_grid(out, full, fold, name, days, indexes, refs, params, selected,
                                             centers, ratios, keep, liq_sq)
    print(f'{fold}/{name}: {sum(labels)} positives, {len(labels)-sum(labels)} negatives, fit={fit}', flush=True)
    return dict(columns=names, params=params.tolist(), cut=cut, training_width=width, fit=fit,
                reference_sha256=digest, peaks=distributions, censored=censored, file=file, sha256=checksum,
                bin_boundaries=BIN_BOUNDARIES if ratios is not None else None,
                interactions=True, liquidity_square=liq_sq, training_years=list(cache.FOLDS[fold]),
                fit_sessions=dates, positive=int(labels.sum()), negative=int((~labels).sum()),
                seconds=perf_counter()-started)


def check_shapes():
    reference = np.arange(5.)
    ranks = static_rank(np.array([-1., .5, 1.5, 2.5, 3.5, 5.]), reference)
    np.testing.assert_array_equal(bins(ranks, len(reference)), [0, 1, 2, 3, 4, 4])
    design = np.array([[1., -.5, 0., 0.], [1., 0., 0., 1.]])
    center_squares(design, 1, [0], [.25])
    np.testing.assert_array_equal(design[:, 2], [.5625, 0.])

    def objective(p):
        a, b, c = p[0] + p[1] - 1., p[1] - 2., p[2] + 3.
        return a*a + b*b + c*c, 2*np.array([a, a+b, c])

    params, fit = bounded_fit(objective, np.array([False, True, True]))
    np.testing.assert_allclose(params, [1., 0., -3.], atol=1e-5, rtol=0.)
    assert fit['projected_gradient'] < 1e-5
