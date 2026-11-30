"""Fit on one selection year and measure same-date admission in the other."""
import math
import mmap
import statistics

import numpy as np

from .features import AUDIT, ETF, EXTRAS, NAMES, STANDARD, STAGES, YEARS, likelihood

METHODS = ('AND', 'LR', 'LOG', 'LOG+')
TECHNICAL = STANDARD + EXTRAS
CANDIDATES = set(likelihood.NAMES) & set(TECHNICAL)
PENALTY = .01
ITERATIONS = 45
BLOCK = 4096


def basic_models(features, y):
    curves = {}
    for i, name in enumerate(NAMES):
        if name in CANDIDATES:
            c = likelihood.curve(features[i, ~y], features[i, y], 10)
            if c:
                curves[i] = c
    chosen = []
    for i in sorted(curves, key=lambda j: (-curves[j]['tv'], j)):
        if len(curves[i]['edges']) < 1:
            continue
        for j in chosen:
            valid = ~y & np.isfinite(features[i]) & np.isfinite(features[j])
            a, b = (likelihood.average_ranks(features[k, valid]) for k in (i, j))
            if len(a) > 1 and a.std() > 0 and b.std() > 0 and abs(np.corrcoef(a,b)[0,1]) >= .9:
                break
        else:
            chosen.append(i)
            if len(chosen) == 7:
                break
    assert len(chosen) == 7
    models = {}
    for i in chosen:
        own = features[i, y]
        lo, hi = np.quantile(own[np.isfinite(own)], [.05, .95], method='inverted_cdf')
        market = features[i, ~y]
        scale = float(hi-lo) or float(np.ptp(np.nanquantile(market, [.25, .75]))) or 1.
        models[i] = dict(curves[i], name=NAMES[i], interval=[float(lo), float(hi)], scale=scale)
    return models


def basic_scores(x, models):
    interval = np.full(x.shape[1], np.inf, dtype=np.float32)
    naive = np.zeros(x.shape[1])
    for i, model in models.items():
        row = x[i]
        lo, hi = model['interval']
        margin = np.minimum(row-lo, hi-row)/model['scale']
        interval = np.minimum(interval, np.where(np.isfinite(row), margin, -np.inf))
        bins = np.searchsorted(model['edges'], row, side='left')
        naive += np.where(np.isfinite(row), np.log(model['ratio'])[bins], 0.)
    return {'AND': interval, 'LR': naive}


def design(x, reference):
    """Training-market ranks supply a bounded basis, including for unseen values."""
    p, n = len(reference), x.shape[1]
    base = np.empty((n, 3*p+1), np.float32)
    base[:, 0] = 1.
    for i, train in enumerate(reference):
        row = x[i]
        good = np.isfinite(row)
        left = np.searchsorted(train, row, side='left')
        right = np.searchsorted(train, row, side='right')
        rank = (left+right)/max(1, len(train))-1
        base[:, i+1] = np.where(good, rank, 0.)
        base[:, p+i+1] = np.where(good, rank*rank-1/3, 0.)
        base[:, 2*p+i+1] = ~good
    stage = x[-len(STAGES):].T
    ids = np.where(np.isfinite(stage), stage, 3).astype(np.intp)
    return base, ids + 4*np.arange(len(STAGES))


def logistic_objective(base, states, weights, labels, params, stage, *, scores=None):
    grad = np.zeros_like(params)
    value = 0.
    dim = base.shape[1]
    width = 1 + 2 * ((dim - 1) // 3)
    cast = params.astype(np.float32)
    interactions = cast[dim:].reshape(-1, width)
    backing = base._mmap if isinstance(base, np.memmap) else None
    for start in range(0, len(base), BLOCK):
        if backing is not None and start % (16 * BLOCK) == 0:
            backing.madvise(mmap.MADV_DONTNEED)
        sl = slice(start, start+BLOCK)
        x = base[sl]
        z = x @ cast[:dim]
        if stage:
            basis = x[:, :width]
            ids = states[sl]
            interaction = basis @ interactions.T
            z += np.take_along_axis(interaction, ids, axis=1).sum(axis=1)
        if scores is not None:
            scores[sl] = z
            continue
        z = z.astype(float)
        y = labels[sl]
        w = weights[sl]
        value += w @ np.logaddexp(0., np.where(y, -z, z))
        residual = ((1/(1+np.exp(-z)) - y)*w).astype(np.float32)
        grad[:dim] += x.T @ residual
        if stage:
            weighted = np.zeros_like(interaction)
            np.put_along_axis(weighted, ids, residual[:, None], axis=1)
            grad[dim:] += (weighted.T @ basis).reshape(-1)
    value += .5*PENALTY*(params[1:] @ params[1:])
    grad[1:] += PENALTY*params[1:]
    return value, grad


def fit_logistic(base, states, labels, stage):
    """Limited-memory BFGS with a deterministic Armijo line search."""
    weights = np.where(labels, .5/labels.sum(), .5/(~labels).sum())
    width = 1 + 2 * ((base.shape[1] - 1) // 3)
    params = np.zeros(base.shape[1] + (4*len(STAGES)*width if stage else 0))
    history = []
    value, grad = logistic_objective(base, states, weights, labels, params, stage)
    steps = 0
    for _ in range(ITERATIONS):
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
            direction *= (shift @ delta) / (delta @ delta)
        for (shift, delta, curvature), correction in zip(history, reversed(corrections), strict=True):
            direction += shift*(correction-curvature*(delta @ direction))
        step = 1.
        directional = grad @ direction
        assert directional > 0
        for _ in range(18):
            shift = -step*direction
            proposal = params + shift
            new, next_grad = logistic_objective(base, states, weights, labels, proposal, stage)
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
    assert np.isfinite(params).all()
    return params, dict(steps=steps, loss=float(value), max_gradient=float(np.max(np.abs(grad))))


def auc(p, n):
    assert len(p) and len(n)
    n = np.sort(n)
    wins = np.searchsorted(n, p, side='left') + np.searchsorted(n, p, side='right')
    return float(wins.sum()/(2*len(p)*len(n)))


def threshold(positive, total):
    finite = positive[np.isfinite(positive)]
    needed = math.ceil(.90*total)
    return float(np.partition(finite, -needed)[-needed]) if len(finite) >= needed else None


def admission(scores, y, slices, cut, total):
    if cut is None:
        return dict(cut=None, hits=None, recall=None, mean=None, median=None, min=None,
                    max=None, within4=None, within6=None), None
    passed = np.isfinite(scores) & (scores >= cut)
    counts = [int(passed[s].sum()) for s in slices]
    hits = int(passed[y].sum())
    return dict(cut=cut, hits=hits, recall=hits/total, mean=statistics.fmean(counts),
        median=statistics.median(counts), min=min(counts), max=max(counts),
        within4=sum(n <= 4 for n in counts), within6=sum(n <= 6 for n in counts)), passed


def metric(scores, y, slices, total, fit_cut, name):
    matched = [(int(y[s].sum()), auc(scores[s][y[s]], scores[s][~y[s]]))
               for s in slices if y[s].any()]
    result = dict(auc=statistics.fmean((v for _, v in matched), weights=(n for n, _ in matched)),
                  pooled_auc=auc(scores[y], scores[~y]), finite_positive=int(np.isfinite(scores[y]).sum()))
    result['fixed'], fixed = admission(scores, y, slices, fit_cut, total)
    result['target90'], requested = admission(scores, y, slices, threshold(scores[y], total), total)
    result['market90'], _ = admission(scores, y, slices, threshold(scores[y], int(y.sum())), int(y.sum()))
    result['max_recall'] = result['finite_positive']/total
    if name == 'AND':
        result['hard90'], _ = admission(scores, y, slices, 0., total)
    return result, (fixed, requested)


def describe(x, y):
    descript = {}
    for i, name in enumerate(NAMES):
        market, own = x[i, ~y], x[i, y]
        market, own = market[np.isfinite(market)], own[np.isfinite(own)]
        if not len(own) or not len(market):
            descript[name] = dict(group='缺值', own_n=len(own), market_n=len(market))
            continue
        a = np.quantile(own, [.05, .5, .95], method='inverted_cdf')
        b = np.quantile(market, [.05, .5, .95], method='inverted_cdf')
        c = likelihood.curve(market, own, 10)
        peak = int(np.argmax(c['ratio']))
        counts = np.asarray(c['market'])
        rank = (counts[:peak].sum()+counts[peak]/2)/counts.sum()
        style = '和市场一样' if c['tv'] < .1 else '他在中间' if .25 <= rank <= .75 else '他在极端'
        descript[name] = dict(group=style, own=a.tolist(), market=b.tolist(), tv=c['tv'],
            own_n=len(own), market_n=len(market),
            support=float(((own >= a[0]) & (own <= a[2])).mean()),
            rejects=float(((market < a[0]) | (market > a[2])).mean()), peak_market_percentile=float(rank))
    return descript


def sample_counts(groups):
    return dict(days=sum(bool(codes) for codes in groups.values()), stocks=len(set().union(*groups.values())), rows=sum(map(len, groups.values())))


def evaluate(data, days, codes, union, segments, active, ledger):
    offsets, ixs, lookup, x = (data[k] for k in ('offsets', 'ixs', 'lookup', 'values'))
    by_code = {c: j for j,c in enumerate(codes)}
    y = np.zeros(x.shape[1], bool)
    labelled = []
    universe = {str(days[d]): len(union[d]) for d in ixs}
    for k, d in enumerate(ixs):
        for code in sorted(union[d]):
            j = by_code.get(code)
            row = -1 if j is None else int(lookup[k, j])
            if row >= 0:
                y[row] = True
            labelled.append(dict(day=days[d], idx=k, code=code, row=row,
                                 status='outside_pool' if j is None else 'liquidity' if row == -1 else 'eligible'))
    calendar = list(map(lambda d: days[d], ixs))
    middle = sum(day[:4]=='2024' for day in calendar)
    split = {'2024': (0, middle), '2025': (middle, len(calendar))}
    folds = {}
    for training, evaluation in (YEARS, YEARS[::-1]):
        tr_a, tr_b = split[training]
        te_a, te_b = split[evaluation]
        fit = slice(offsets[tr_a], offsets[tr_b])
        test = slice(offsets[te_a], offsets[te_b])
        assert set(calendar[tr_a:tr_b]).isdisjoint(calendar[te_a:te_b])
        assert all(d.startswith(training) for d in calendar[tr_a:tr_b])
        assert all(d.startswith(evaluation) for d in calendar[te_a:te_b])
        fit_total = sum(universe[d] for d in calendar[tr_a:tr_b])
        test_total = sum(universe[d] for d in calendar[te_a:te_b])
        tr, yt = x[:,fit], y[fit]
        model = basic_models(tr, yt)
        train_scores = basic_scores(tr, model)
        test_scores = basic_scores(x[:,test], model)
        reference = [np.sort(c[~yt & np.isfinite(c)]) for c in tr[:len(TECHNICAL)]]
        train_base, train_stage = design(tr, reference)
        coefficients, fit_checks = {}, {}
        for method, with_stage in (('LOG', False), ('LOG+', True)):
            coefficients[method], fit_checks[method] = fit_logistic(train_base, train_stage, yt, with_stage)
            scores = np.empty(len(train_base))
            logistic_objective(train_base, train_stage, None, None, coefficients[method], with_stage, scores=scores)
            train_scores[method] = scores
            print(training, method, fit_checks[method], flush=True)
        del train_base, train_stage
        frozen = {m: threshold(s[yt], int(yt.sum())) for m, s in train_scores.items()}
        test_base, test_stage = design(x[:,test], reference)
        for method, with_stage in (('LOG', False), ('LOG+', True)):
            scores = np.empty(len(test_base))
            logistic_objective(test_base, test_stage, None, None, coefficients[method], with_stage, scores=scores)
            test_scores[method] = scores
        del test_base, test_stage, reference
        # Outcomes from the evaluation year are read below this boundary.
        test_mask = y[test]
        slices = [slice(offsets[k]-test.start, offsets[k+1]-test.start) for k in range(te_a, te_b)]
        metrics, admitted = {}, {}
        for method, scores in test_scores.items():
            metrics[method], admitted[method] = metric(scores, test_mask, slices, test_total, frozen[method], method)
            metrics[method]['train_hits'] = (int((train_scores[method][yt] >= frozen[method]).sum())
                                             if frozen[method] is not None else None)
        detail = {}
        for r in labelled:
            day, code, row = (r[k] for k in ('day','code','row'))
            if day[:4] != evaluation:
                continue
            i = r['idx']
            rel = row-test.start
            sl = slices[i-te_a]
            choice = int(data['choices'][row]) if row >= 0 else -1
            record = dict(eligible=row >= 0, status=r['status'], cutoff=days[data['p'][i]],
                          week=days[data['completed'][i]], pool=int(sl.stop-sl.start),
                          etf=ETF[choice] if choice >= 0 else None, methods={})
            for m, (fixed, need) in admitted.items():
                s = test_scores[m][rel] if row >= 0 else np.nan
                record['methods'][m] = dict(score=float(s) if np.isfinite(s) else None,
                    fixed=None if fixed is None else bool(row >= 0 and fixed[rel]),
                    pass90=None if need is None else bool(row >= 0 and need[rel]),
                    count_fixed=None if fixed is None else int(fixed[sl].sum()),
                    count90=None if need is None else int(need[sl].sum()))
            if code in AUDIT and row >= 0:
                record['features'] = {n: float(v) if np.isfinite(v) else None
                                      for n, v in zip(NAMES, x[:,row], strict=True)}
            detail.setdefault(day, {})[code] = record
        folds[evaluation] = dict(train=training, train_market=int((~yt).sum()), train_positive=int(yt.sum()),
            train_total=fit_total, positive=int(test_mask.sum()), total=test_total, market=int((~test_mask).sum()),
            sessions=len(slices), market_mean=statistics.fmean(s.stop-s.start for s in slices),
            train_days=[calendar[tr_a], calendar[tr_b-1]], test_days=[calendar[te_a], calendar[te_b-1]],
            model=list(model.values()), fit_checks=fit_checks, metrics=metrics, detail=detail)
    descriptions = describe(x, y)
    missing = [dict(day=r['day'], code=r['code'], status=r['status']) for r in labelled if r['row'] < 0]
    count_by_year = {year: {k: sample_counts({d: names for d,names in g.items() if days[d][:4] == year})
                      for k, g in (('segments',active), ('ledger',ledger), ('union',union))} for year in YEARS}
    return dict(pool=len(codes), features=list(NAMES), excluded=sorted(set(likelihood.NAMES)-CANDIDATES),
        counts={k: sample_counts(v) for k,v in (('segments',active), ('ledger',ledger), ('union',union))},
        by_year=count_by_year, missing=missing, descript=descriptions, folds=folds,
        segments={k: dict(code=g['code'], days=[days[i] for i in g['indices']]) for k,g in segments.items()})
