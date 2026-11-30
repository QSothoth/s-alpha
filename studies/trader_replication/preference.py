"""A trader's preference intervals as a five-bin, unimodal naive-Bayes score (v5 standard component).

The math is the one fitted for Martin Luk in studies/martin_luk/flow/lab/sl6_fit.py and sl7.py (U-nb-11):

- each feature is binned into fifths of the market's distribution on the same sessions (the reference rows: the
  eligible stocks that are not the trader's picks), so a bin means "where among that day's market" a stock sits;
- the positives are the trader's real entries, measured on the session before the entry (d-1), never on d;
- per feature, the log ratio of the trader's share in a bin to the market's share (add-one smoothing);
- the five ratios are projected onto the closest rise-then-fall sequence (weighted pool-adjacent-violators on both
  sides of the best peak), so his sweet-spot interval carries the weight and a lone extreme bin cannot turn the
  feature into "more is better";
- an optional liquidity floor (a minimum on one feature, no upper cap) removes the rows below it before the fit and
  scores them NaN.

Differences from the frozen U-nb-11 (disclosed, not hidden): its six interval ratios are the raw smoothed ratios,
not projected (perf63_pct is [-0.25, -1.52, -1.48, -0.68, 1.42], not unimodal) -- `unimodal=False` is that fit;
its bins are integer-midrank ranks against the full sorted reference array, here quantile cut points of the same
reference rows, which agree except on ties at a cut point; and U-nb-11 adds these ratios to a frozen logistic
term over 37 features, which this component does not include.

A fitted model is a plain JSON dict: the four inner cut points of each feature in its own units, the five weights,
the counts behind them.  Missing values add 0.  Martin's frozen twin keeps the exact integer-midrank reference
arrays for bit parity (studies/martin_luk/twin_v5.py); this component stores value cut points so any trader's
model fits in a few kilobytes.

    model = UnimodalPreference(liquidity=('dollar_vol20_M', 65.)).fit(X, pos, names)
    s = score(X_today, model)
    pass_rate(score(X, model), pos, threshold)
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math

import numpy as np

BINS = 5
VERSION = 'unimodal-nb-5bin-v1'
QUOTE_VERSION = 'quote-intervals-v1'
RANK_LOGISTIC_VERSION = 'rank-logistic-v1'
_LOGISTIC_BLOCK = 4096


def prior_session_rows(values, entry_days, entry_cols):
    """values[d-1, j] for entries on session d in column j: the only row a preference may use for an entry on d."""
    d = np.asarray(entry_days, dtype=np.int64)
    if np.any(d < 1):
        raise ValueError('An entry on the first session has no prior session')
    return np.asarray(values)[d - 1, np.asarray(entry_cols, dtype=np.int64)]


def _monotone(y, w):
    """Weighted pool-adjacent-violators: the closest non-decreasing sequence."""
    blocks = []
    for value, weight in zip(y, w):
        blocks.append([value * weight, weight, 1])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            a, b = blocks.pop(), blocks.pop()
            blocks.append([a[0] + b[0], a[1] + b[1], a[2] + b[2]])
    if not blocks:
        return np.zeros(0)
    return np.concatenate([np.full(n, total / weight) for total, weight, n in blocks])


def unimodal(y, w):
    """Closest rise-then-fall sequence to y under weights w (an end bin may be the peak)."""
    y = np.asarray(y, float)
    w = np.maximum(np.asarray(w, float), 1e-12)
    best = None
    for k in range(len(y) + 1):
        z = np.concatenate([_monotone(y[:k], w[:k]), _monotone(y[k:][::-1], w[k:][::-1])[::-1]])
        err = float(np.sum(w * (z - y) ** 2))
        if best is None or err < best[0] - 1e-12:
            best = (err, z)
    return best[1]


def is_unimodal(z, tol=1e-12):
    z = np.asarray(z, float)
    k = int(np.argmax(z))
    return bool(np.all(np.diff(z[:k + 1]) >= -tol) and np.all(np.diff(z[k:]) <= tol))


def _bins(values, cuts, n_bins=BINS):
    return np.minimum(np.searchsorted(np.asarray(cuts, float), values, side='right'), n_bins - 1)


@dataclass(frozen=True)
class UnimodalPreference:
    smoothing: float = 1.
    unimodal: bool = True
    liquidity: tuple | None = None        # (feature name, minimum); no upper cap

    def _liquid(self, X, names):
        if self.liquidity is None:
            return np.ones(len(X), dtype=bool)
        name, floor = self.liquidity
        col = np.asarray(X[:, list(names).index(name)], float)
        with np.errstate(invalid='ignore'):
            return np.isfinite(col) & (col >= float(floor))

    def fit(self, feature_matrix, pos_mask, feature_names, *, pool_mask=None):
        """feature_matrix: rows x features, each row a (session, stock) already measured on d-1; pos_mask: the rows
        that are the trader's entries; pool_mask: the eligible market rows (default all rows)."""
        X = np.asarray(feature_matrix, float)
        names = [str(n) for n in feature_names]
        pos = np.asarray(pos_mask, dtype=bool)
        if X.ndim != 2 or X.shape[1] != len(names) or pos.shape != (len(X),):
            raise ValueError('feature_matrix must be rows x features, matching feature_names and pos_mask')
        pool = np.ones(len(X), dtype=bool) if pool_mask is None else np.asarray(pool_mask, dtype=bool)
        keep = pool & self._liquid(X, names)
        if not (keep & pos).any() or not (keep & ~pos).any():
            raise ValueError('Need both positive and reference rows above the liquidity floor')
        s = float(self.smoothing)
        features = {}
        for i, name in enumerate(names):
            col = X[:, i]
            ref = col[keep & ~pos]
            ref = np.sort(ref[np.isfinite(ref)])
            if len(ref) < BINS:
                raise ValueError(f'{name}: too few reference values')
            cuts = np.quantile(ref, np.arange(1, BINS) / BINS)
            market = col[keep]
            market = market[np.isfinite(market)]
            mine = col[keep & pos]
            mine = mine[np.isfinite(mine)]
            pool_counts = np.bincount(_bins(market, cuts), minlength=BINS)
            pos_counts = np.bincount(_bins(mine, cuts), minlength=BINS)
            p_pos = (pos_counts + s) / (pos_counts.sum() + BINS * s)
            p_pool = (pool_counts + s) / (pool_counts.sum() + BINS * s)
            raw = np.log(p_pos / p_pool)
            weights = unimodal(raw, p_pool) if self.unimodal else raw
            peak = int(np.argmax(weights))
            features[name] = dict(cuts=[float(c) for c in cuts], weights=[float(w) for w in weights],
                                  raw_log_ratio=[float(r) for r in raw], positive_counts=pos_counts.tolist(),
                                  pool_counts=pool_counts.tolist(), peak_bin=peak + 1,
                                  sweet_spot=[None if peak == 0 else float(cuts[peak - 1]),
                                              None if peak == BINS - 1 else float(cuts[peak])])
        return dict(version=VERSION, bins=BINS, smoothing=s, unimodal=bool(self.unimodal),
                    liquidity=None if self.liquidity is None else [self.liquidity[0], float(self.liquidity[1])],
                    columns=names, features=features, positives=int((keep & pos).sum()),
                    reference_rows=int((keep & ~pos).sum()), missing_contribution=0.)


def score(feature_matrix, model_dict, feature_names=None):
    """Score rows under UnimodalPreference, QuotePreference, or RankLogisticPreference; rows below liquidity score NaN."""
    X = np.asarray(feature_matrix, float)
    names = list(feature_names) if feature_names is not None else list(model_dict['columns'])
    if model_dict.get('mode') == 'rank_logistic':
        return _score_rank_logistic(X, model_dict, names)
    out = np.zeros(len(X), dtype=float)
    for name, spec in model_dict['features'].items():
        col = X[:, names.index(name)]
        finite = np.isfinite(col)
        w = np.asarray(spec['weights'], float)
        out[finite] += w[_bins(col[finite], spec['cuts'], len(w))]
    if model_dict.get('liquidity'):
        name, floor = model_dict['liquidity']
        liq = X[:, names.index(name)]
        with np.errstate(invalid='ignore'):
            out[~(np.isfinite(liq) & (liq >= floor))] = np.nan
    return out


def _fit_knots(ref, n_knots):
    ref = np.sort(np.asarray(ref, dtype=float))
    ref = ref[np.isfinite(ref)]
    if len(ref) < 2:                    # nothing to rank against: a flat column (rank 0 wherever it is observed)
        return [float(f'{float(ref[0]):.6g}') if len(ref) else 0.0], [0.0]
    raw = np.quantile(ref, np.linspace(0.0, 1.0, int(n_knots)))
    n = len(ref)
    knots, ranks = [], []
    for v in np.unique(raw):
        fv = float(f'{float(v):.6g}')
        if knots and fv <= knots[-1]:
            continue
        left = int(np.searchsorted(ref, fv, side='left'))
        right = int(np.searchsorted(ref, fv, side='right'))
        r = max(-1.0, min(1.0, (left + right) / n - 1.0))
        knots.append(fv)
        ranks.append(round(float(r), 6))
    return knots, ranks


def _design_rank_logistic(X, names, numeric_cols, stage_cols, rank_features):
    n = len(X)
    p = len(numeric_cols)
    base = np.empty((n, 1 + 3 * p), dtype=np.float64)
    base[:, 0] = 1.0
    for i, name in enumerate(numeric_cols):
        col = X[:, names.index(name)]
        good = np.isfinite(col)
        r = np.zeros(n, dtype=np.float64)
        if good.any():
            spec = rank_features[name]
            r[good] = np.interp(col[good], spec['knots'], spec['ranks'])
        base[:, 1 + i] = r
        base[:, 1 + p + i] = np.where(good, r * r - 1.0 / 3.0, 0.0)
        base[:, 1 + 2 * p + i] = (~good).astype(np.float64)
    if stage_cols:
        ids = np.empty((n, len(stage_cols)), dtype=np.intp)
        for k, sname in enumerate(stage_cols):
            col = X[:, names.index(sname)]
            good = np.isfinite(col)
            with np.errstate(invalid='ignore'):
                st = np.where(good, np.clip(np.rint(col), 0, 2), 3).astype(np.intp)
            ids[:, k] = st + 4 * k
    else:
        ids = None
    return base, ids


def _conditional_loss(scores, labels, group_ids):
    """Equal weight per night, shared equally among its labelled names. IDs are contiguous from zero."""
    count = int(group_ids.max()) + 1
    peak = np.full(count, -np.inf)
    np.maximum.at(peak, group_ids, scores)
    centered = scores - peak[group_ids]
    exp = np.exp(centered)
    denom = np.bincount(group_ids, weights=exp)
    positives = np.bincount(group_ids, weights=labels)
    target = labels / positives[group_ids]
    loss = (np.log(denom).sum() - target @ centered) / count
    return float(loss), (exp / denom[group_ids] - target) / count


def _logistic_eval(base, ids, weights, labels, params, penalty, stage_interactions, *, scores=None, group_ids=None):
    dim = base.shape[1]
    width = 1 + 2 * ((dim - 1) // 3)
    grad = None if scores is not None else np.zeros_like(params)
    value = 0.0
    if group_ids is not None:
        logits = _logistic_eval(base, ids, None, None, params, 0, stage_interactions, scores=np.empty(len(base)))
        value, conditional_residual = _conditional_loss(logits, labels, group_ids)
    inter = params[dim:].reshape(-1, width) if (ids is not None and stage_interactions) else None
    stage_add = params[dim:] if (ids is not None and not stage_interactions) else None
    for start in range(0, len(base), _LOGISTIC_BLOCK):
        sl = slice(start, start + _LOGISTIC_BLOCK)
        x = base[sl]
        if scores is not None:              # row by row: a cell's score must not depend on how many are scored with it
            z = (x * params[:dim]).sum(axis=1)
            if ids is not None:
                if stage_interactions:
                    basis = x[:, :width]
                    for k in range(ids.shape[1]):
                        z = z + (basis * inter[ids[sl][:, k]]).sum(axis=1)
                else:
                    z = z + stage_add[ids[sl]].sum(axis=1)
            scores[sl] = z
            continue
        z = x @ params[:dim]
        if ids is not None:
            ids_sl = ids[sl]
            if stage_interactions:
                basis = x[:, :width]
                prod = basis @ inter.T
                z = z + np.take_along_axis(prod, ids_sl, axis=1).sum(axis=1)
            else:
                z = z + stage_add[ids_sl].sum(axis=1)
        if group_ids is None:
            y = labels[sl]
            w = weights[sl]
            value += float(w @ np.logaddexp(0.0, np.where(y, -z, z)))
            zc = np.clip(z, -50.0, 50.0)
            prob = 1.0 / (1.0 + np.exp(-zc))
            residual = (prob - y) * w
        else:
            residual = conditional_residual[sl]
        grad[:dim] += x.T @ residual
        if ids is not None:
            if stage_interactions:
                weighted = np.zeros_like(prod)
                np.put_along_axis(weighted, ids_sl, residual[:, None], axis=1)
                grad[dim:] += (weighted.T @ basis).reshape(-1)
            else:
                np.add.at(grad[dim:], ids_sl, residual[:, None])
    if scores is not None:
        return scores
    value += 0.5 * penalty * float(params[1:] @ params[1:])
    grad[1:] += penalty * params[1:]
    return value, grad


def _fit_lbfgs(base, ids, labels, penalty, stage_interactions, max_iter, tol, group_ids=None):
    """Deterministic pure-NumPy L-BFGS with Armijo backtracking line search."""
    n_pos = int(labels.sum())
    n_neg = int((~labels).sum())
    weights = np.where(labels, 0.5 / n_pos, 0.5 / n_neg)
    dim = base.shape[1]
    width = 1 + 2 * ((dim - 1) // 3)
    n_stage = 0 if ids is None else (4 * ids.shape[1] * (width if stage_interactions else 1))
    params = np.zeros(dim + n_stage, dtype=np.float64)
    def evaluate(p):
        return _logistic_eval(base, ids, weights, labels, p, penalty, stage_interactions, group_ids=group_ids)

    value, grad = evaluate(params)
    history = []
    steps = 0
    for _ in range(int(max_iter)):
        if float(np.max(np.abs(grad))) < tol:
            break
        direction = grad.copy()
        corrections = []
        for shift, delta, inv in reversed(history):
            corr = inv * float(shift @ direction)
            corrections.append(corr)
            direction -= corr * delta
        if history:
            shift, delta, _ = history[-1]
            denom = float(delta @ delta)
            if denom > 1e-18:
                direction *= float(shift @ delta) / denom
        for (shift, delta, inv), corr in zip(history, reversed(corrections)):
            direction += shift * (corr - inv * float(delta @ direction))
        slope = -float(grad @ direction)
        if slope >= 0.0:
            direction = grad.copy()
            slope = -float(grad @ direction)
        step = 1.0
        accepted = False
        for _ in range(20):
            proposal = params - step * direction
            new_val, next_grad = evaluate(proposal)
            if math.isfinite(new_val) and new_val <= value + 1e-4 * step * slope:
                accepted = True
                break
            step *= 0.5
        if not accepted:
            if history:
                history.clear()
                continue
            break
        shift = proposal - params
        delta = next_grad - grad
        strength = float(shift @ delta)
        if strength > 1e-12:
            history = (history + [(shift, delta, 1.0 / strength)])[-8:]
        params, value, grad = proposal, new_val, next_grad
        steps += 1
    if not np.isfinite(params).all():
        raise ValueError('RankLogisticPreference L-BFGS produced non-finite parameters')
    return params, dict(steps=steps, loss=round(float(value), 6), grad_inf=round(float(np.max(np.abs(grad))), 6))


def _score_rank_logistic(X, model_dict, names):
    numeric_cols = list(model_dict['numeric_columns'])
    stage_cols = list(model_dict.get('stage_columns') or ())
    stage_inter = bool(model_dict.get('stage_interactions', False))
    params = np.asarray(model_dict['params'], dtype=np.float64)
    base, ids = _design_rank_logistic(X, names, numeric_cols, stage_cols, model_dict['rank_features'])
    out = np.empty(len(X), dtype=np.float64)
    _logistic_eval(base, ids, None, None, params, 0.0, stage_inter, scores=out)
    for fname, spec in (model_dict.get('nb_overrides') or {}).items():
        col = X[:, names.index(fname)]
        finite = np.isfinite(col)
        w = np.asarray(spec['weights'], dtype=np.float64)
        out[finite] += w[_bins(col[finite], spec['cuts'], len(w))]
    if model_dict.get('liquidity'):
        name, floor = model_dict['liquidity']
        liq = X[:, names.index(name)]
        with np.errstate(invalid='ignore'):
            out[~(np.isfinite(liq) & (liq >= floor))] = np.nan
    return out


@dataclass(frozen=True)
class RankLogisticPreference:
    """Multi-dimensional pure-daily-K rank-quadratic regularized logistic scorer with optional NB sweet-spot overrides.

    Generalizes the frozen U-nb-11 / LOG+ scoring math inside the unified stock base in <50 KB plain JSON (no .npz):
    - each numeric feature is mapped onto [-1, 1] via compact quantile knots fitted strictly on reference rows
      (`keep & ~pos`) inside the bounded pre-adjustment selection window;
    - quadratic rank basis [1, r, r^2 - 1/3, is_missing] plus optional discrete stage columns (additive or interacting)
      is fitted with class-balanced L2-regularized L-BFGS;
    - optional `nb_features` replace those features' logistic linear+quadratic terms with 5-bin unimodal (or raw) NB
      log-ratios so declared sweet-spot intervals remain cleanly interpretable and bounded.
    """
    penalty: float = 0.05
    n_knots: int = 41
    max_iter: int = 60
    tol: float = 1e-6
    stage_columns: tuple[str, ...] = ()
    stage_interactions: bool = False
    nb_features: tuple[str, ...] = ()
    nb_unimodal: bool = True
    nb_smoothing: float = 1.0
    liquidity: tuple | None = None

    def _liquid(self, X, names):
        if self.liquidity is None:
            return np.ones(len(X), dtype=bool)
        name, floor = self.liquidity
        col = np.asarray(X[:, list(names).index(name)], float)
        with np.errstate(invalid='ignore'):
            return np.isfinite(col) & (col >= float(floor))

    def fit(self, feature_matrix, pos_mask, feature_names, *, pool_mask=None, objective='logistic', groups=None):
        X = np.asarray(feature_matrix, float)
        names = [str(n) for n in feature_names]
        pos = np.asarray(pos_mask, dtype=bool)
        if X.ndim != 2 or X.shape[1] != len(names) or pos.shape != (len(X),):
            raise ValueError('feature_matrix must be rows x features, matching feature_names and pos_mask')
        if not (isinstance(self.penalty, (int, float)) and math.isfinite(self.penalty) and self.penalty > 0):
            raise ValueError(f'penalty must be positive finite, got {self.penalty!r}')
        if not (5 <= int(self.n_knots) <= 129):
            raise ValueError(f'n_knots must be in [5, 129], got {self.n_knots!r}')
        stage_cols = [str(s) for s in self.stage_columns]
        if any(s not in names for s in stage_cols):
            raise ValueError(f'stage_columns must appear in feature_names: {stage_cols!r}')
        stage_set = set(stage_cols)
        numeric_cols = [n for n in names if n not in stage_set]
        if not numeric_cols:
            raise ValueError('RankLogisticPreference requires at least one numeric feature')
        nb_cols = [str(n) for n in self.nb_features]
        if any(n not in numeric_cols for n in nb_cols):
            raise ValueError(f'nb_features must be a subset of numeric features: {nb_cols!r}')

        pool = np.ones(len(X), dtype=bool) if pool_mask is None else np.asarray(pool_mask, dtype=bool)
        keep = pool & self._liquid(X, names)
        if not (keep & pos).any() or not (keep & ~pos).any():
            raise ValueError('Need both positive and reference rows above the liquidity floor')

        X_keep = X[keep]
        y_keep = pos[keep]
        group_ids = None
        if objective == 'conditional':
            if groups is None or np.asarray(groups).shape != pos.shape:
                raise ValueError('conditional fit requires one session per sample row')
            if len(set(names)) != len(names) or len(numeric_cols) > 10 or len(stage_cols) > 3:
                raise ValueError('conditional fit supports up to ten numeric and three stage features with unique names')
            if nb_cols or (self.stage_interactions and len(numeric_cols) > 1):
                raise ValueError('conditional fit uses additive stages or a single numeric interaction, without NB')
            _, group_ids = np.unique(np.asarray(groups)[keep], return_inverse=True)
            pos_counts = np.bincount(group_ids, weights=y_keep)
            neg_counts = np.bincount(group_ids, weights=~y_keep)
            if not np.all((pos_counts > 0) & (neg_counts > 0)):
                raise ValueError('each conditional group needs a positive and a same-session alternative')
        elif objective != 'logistic' or groups is not None:
            raise ValueError('grouped samples require objective="conditional"')
        rank_features = {}
        for name in numeric_cols:
            col = X_keep[:, names.index(name)]
            ref = col[~y_keep]
            knots, ranks = _fit_knots(ref, self.n_knots)
            rank_features[name] = dict(knots=knots, ranks=ranks)

        base, ids = _design_rank_logistic(X_keep, names, numeric_cols, stage_cols, rank_features)
        params, fit_stats = _fit_lbfgs(
            base, ids, y_keep, float(self.penalty), bool(self.stage_interactions), self.max_iter, float(self.tol), group_ids
        )
        if group_ids is not None:
            fit_stats.update(objective=objective, groups=len(pos_counts), negatives_per_group=float(neg_counts.mean()))

        p = len(numeric_cols)
        dim = base.shape[1]
        width = 1 + 2 * p
        nb_overrides = {}
        if nb_cols:
            s = float(self.nb_smoothing)
            for fname in nb_cols:
                idx = numeric_cols.index(fname)
                params[1 + idx] = 0.0
                params[1 + p + idx] = 0.0
                if stage_cols and self.stage_interactions:
                    inter = params[dim:].reshape(-1, width)
                    inter[:, 1 + idx] = 0.0
                    inter[:, 1 + p + idx] = 0.0
                col = X_keep[:, names.index(fname)]
                ref = col[~y_keep]
                ref = np.sort(ref[np.isfinite(ref)])
                if len(ref) < BINS:
                    raise ValueError(f'{fname}: too few reference values for NB override')
                cuts_list = [float(f'{float(c):.6g}') for c in np.quantile(ref, np.arange(1, BINS) / BINS)]
                cuts = np.asarray(cuts_list, dtype=float)
                market = col[np.isfinite(col)]
                mine = col[y_keep]
                mine = mine[np.isfinite(mine)]
                pool_counts = np.bincount(_bins(market, cuts), minlength=BINS)
                pos_counts = np.bincount(_bins(mine, cuts), minlength=BINS)
                p_pos = (pos_counts + s) / (pos_counts.sum() + BINS * s)
                p_pool = (pool_counts + s) / (pool_counts.sum() + BINS * s)
                raw = np.log(p_pos / p_pool)
                w = unimodal(raw, p_pool) if self.nb_unimodal else raw
                peak = int(np.argmax(w))
                nb_overrides[fname] = dict(
                    cuts=cuts_list,
                    weights=[round(float(x), 6) for x in w],
                    raw_log_ratio=[round(float(x), 6) for x in raw],
                    positive_counts=pos_counts.tolist(),
                    pool_counts=pool_counts.tolist(),
                    peak_bin=peak + 1,
                    sweet_spot=[None if peak == 0 else cuts_list[peak - 1],
                                None if peak == BINS - 1 else cuts_list[peak]],
                )

        out = dict(
            version=RANK_LOGISTIC_VERSION,
            mode='rank_logistic',
            penalty=float(self.penalty),
            n_knots=int(self.n_knots),
            stage_interactions=bool(self.stage_interactions),
            liquidity=None if self.liquidity is None else [str(self.liquidity[0]), float(self.liquidity[1])],
            columns=names,
            numeric_columns=numeric_cols,
            stage_columns=stage_cols,
            rank_features=rank_features,
            params=[round(float(v), 6) for v in params],
            nb_overrides=nb_overrides,
            nb_unimodal=bool(self.nb_unimodal),
            positives=int(y_keep.sum()),
            reference_rows=int((~y_keep).sum()),
            fit_stats=fit_stats,
            missing_contribution=0.0,
        )
        json.dumps(out, allow_nan=False)
        return out


@dataclass(frozen=True)
class QuotePreference:
    """Declarative sweet-spot interval scorer for Tier B-rule traders with no dated ledger (0-ledger mode).

    Uses the exact same JSON schema (`columns`, `features[name]['cuts'/'weights']`, optional `liquidity`) scored by
    `preference.score()`, so empirical Tier A models and quote-derived Tier B-rule models share one runtime path.

    Each entry in `intervals` is a dict:
        {'name': 'adr20_pct', 'low': 4.0, 'high': 12.0, 'inside': 1.0, 'outside': -0.5, 'source': 'RULES_CN.md ①'}
    where either `low` or `high` (not both) may be None for one-sided intervals (e.g. RS >= 80).
    """
    liquidity: tuple | None = None        # (feature name, minimum); no upper cap

    def build(self, intervals, *, trader='', note=''):
        if not intervals:
            raise ValueError('QuotePreference requires at least one declared interval')
        if self.liquidity is not None:
            liq_name, liq_floor = self.liquidity
            if not isinstance(liq_name, str) or not liq_name.strip():
                raise ValueError('liquidity feature name must be a non-empty string')
            liq_floor = float(liq_floor)
            if not math.isfinite(liq_floor):
                raise ValueError(f'liquidity floor must be finite, got {liq_floor!r}')
        columns, features = [], {}
        for item in intervals:
            name = item.get('name')
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f'interval name must be a non-empty string, got {name!r}')
            name = name.strip()
            if name in features:
                raise ValueError(f'duplicate feature {name!r}')
            low = None if item.get('low') is None else float(item['low'])
            high = None if item.get('high') is None else float(item['high'])
            source = item.get('source')
            if not isinstance(source, str) or not source.strip():
                raise ValueError(f'{name}: quote interval requires a non-empty string primary source citation')
            source = source.strip()
            if low is None and high is None:
                raise ValueError(f'{name}: at least one of low/high must be set')
            if low is not None and not math.isfinite(low):
                raise ValueError(f'{name}: low bound must be finite, got {low!r}')
            if high is not None and not math.isfinite(high):
                raise ValueError(f'{name}: high bound must be finite, got {high!r}')
            inside = float(item.get('inside', 1.0))
            outside = float(item.get('outside', -0.5))
            if not (math.isfinite(inside) and math.isfinite(outside)):
                raise ValueError(f'{name}: inside/outside weights must be finite')
            if inside <= outside:
                raise ValueError(f'{name}: inside weight ({inside}) must exceed outside weight ({outside})')
            if low is not None and high is not None:
                if not low < high:
                    raise ValueError(f'{name}: require low ({low}) < high ({high})')
                cuts, weights, peak = [low, high], [outside, inside, outside], 2
            elif low is not None:
                cuts, weights, peak = [low], [outside, inside], 2
            else:
                cuts, weights, peak = [high], [inside, outside], 1
            if not is_unimodal(weights):
                raise ValueError(f'{name}: declared weights are not unimodal')
            columns.append(name)
            features[name] = dict(cuts=cuts, weights=weights, peak_bin=peak, sweet_spot=[low, high], source=source)
        if self.liquidity is not None and self.liquidity[0] not in features:
            columns.append(str(self.liquidity[0]))
        out = dict(version=QUOTE_VERSION, mode='quote_intervals', unimodal=True,
                   liquidity=None if self.liquidity is None else [str(self.liquidity[0]), float(self.liquidity[1])],
                   columns=columns, features=features, missing_contribution=0.,
                   declaration=dict(trader=str(trader), note=str(note), fitted=False))
        json.dumps(out, allow_nan=False)
        return out


def safe_subpath(root, *parts):
    """Resolve root / *parts rejecting any symlink at any component inside root, `..`, absolute parts, or escape."""
    from pathlib import Path
    root_path = Path(root)
    root_real = root_path.resolve()
    cur = root_path
    for raw in parts:
        if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
            raise ValueError(f'path component must be a clean relative string, got {raw!r}')
        if '\\' in raw or '\x00' in raw:
            raise ValueError(f'path component contains forbidden characters: {raw!r}')
        rel = Path(raw)
        if rel.is_absolute() or '..' in rel.parts or not rel.parts:
            raise ValueError(f'path component must stay inside {root}: {raw!r}')
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f'symlink forbidden along path: {cur}')
    target = cur.resolve()
    if target == root_real or not target.is_relative_to(root_real):
        raise ValueError(f'path escapes {root}: {parts!r}')
    return target


def safe_study_module(root, trader, module='replicate'):
    """Ensure `studies/<trader>/<module>.py` is a non-symlinked file and not shadowed by a `<module>/` package."""
    from pathlib import Path
    safe_subpath(root, 'studies', '__init__.py')
    safe_subpath(root, 'studies', trader, '__init__.py')
    target = safe_subpath(root, 'studies', trader, f'{module}.py')
    shadow = Path(root) / 'studies' / trader / module
    if shadow.is_symlink() or shadow.exists():
        raise ValueError(f'study module {module!r} must be a single .py file, not shadowed by package {shadow}')
    if not target.is_file():
        raise FileNotFoundError(f'missing study module {target}')
    return target


def trader_module_closure(root, trader, entry_modules=('replicate',)):
    """Return sorted non-symlinked .py paths reachable via static imports inside `studies.<trader>` from `entry_modules`.

    Also rejects any shadowing package directory (e.g. `replicate/` alongside `replicate.py`) and any symlink along
    every reachable module path.
    """
    import ast
    from pathlib import Path

    root_path = Path(root)
    pkg_prefix = f'studies.{trader}'
    queue = []
    init_p = safe_subpath(root_path, 'studies', trader, '__init__.py')
    if init_p.is_file():
        queue.append((pkg_prefix, init_p))
    for mod in entry_modules:
        candidate = root_path / 'studies' / trader / f'{mod}.py'
        shadow = root_path / 'studies' / trader / mod
        if shadow.is_symlink() or shadow.exists() or candidate.is_symlink() or candidate.is_file():
            queue.append((f'{pkg_prefix}.{mod}', safe_study_module(root_path, trader, mod)))

    visited = {}

    def _resolve_target(fullname):
        if fullname == pkg_prefix:
            p = safe_subpath(root_path, 'studies', trader, '__init__.py')
            return p if p.is_file() else None
        if not fullname.startswith(pkg_prefix + '.'):
            return None
        parts = fullname[len(pkg_prefix) + 1:].split('.')
        if len(parts) == 1:
            cand_py = root_path / 'studies' / trader / f'{parts[0]}.py'
            cand_dir = root_path / 'studies' / trader / parts[0]
            if cand_dir.is_symlink() or cand_dir.is_dir():
                sub_init = safe_subpath(root_path, 'studies', trader, parts[0], '__init__.py')
                if cand_py.is_symlink() or cand_py.exists():
                    raise ValueError(f'study module {parts[0]!r} is shadowed by package {cand_dir}')
                return sub_init if sub_init.is_file() else None
            p = safe_subpath(root_path, 'studies', trader, f'{parts[0]}.py')
            return p if p.is_file() else None
        sub_init = safe_subpath(root_path, 'studies', trader, *parts, '__init__.py')
        if sub_init.is_file():
            return sub_init
        sub_py = safe_subpath(root_path, 'studies', trader, *parts[:-1], f'{parts[-1]}.py')
        return sub_py if sub_py.is_file() else None

    while queue:
        fullname, path = queue.pop(0)
        if fullname in visited:
            continue
        visited[fullname] = path
        # Ensure ancestor package __init__.py files inside studies.<trader> are included.
        parts = fullname.split('.')
        for i in range(2, len(parts)):
            anc = '.'.join(parts[:i])
            if anc not in visited:
                ap = _resolve_target(anc)
                if ap is not None:
                    queue.append((anc, ap))
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        except (OSError, SyntaxError):
            continue
        is_pkg = path.name == '__init__.py'
        cur_pkg = fullname if is_pkg else fullname.rpartition('.')[0]
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    pkg_parts = cur_pkg.split('.')
                    base_parts = pkg_parts[:len(pkg_parts) - node.level + 1]
                    base = '.'.join(base_parts)
                    if node.module:
                        base = f'{base}.{node.module}' if base else node.module
                else:
                    base = node.module or ''
                if base:
                    targets.append(base)
                    for alias in node.names:
                        if alias.name != '*':
                            targets.append(f'{base}.{alias.name}')
            elif isinstance(node, ast.Call):
                fn = node.func
                call_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else '')
                if call_name in ('import_module', '__import__') and node.args:
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and arg0.value:
                        mod_str = arg0.value
                        if mod_str.startswith('.'):
                            dots = len(mod_str) - len(mod_str.lstrip('.'))
                            pkg_parts = cur_pkg.split('.')
                            base_parts = pkg_parts[:max(0, len(pkg_parts) - dots + 1)]
                            tail = mod_str[dots:]
                            resolved = '.'.join(base_parts + ([tail] if tail else []))
                        else:
                            resolved = mod_str
                        if resolved:
                            targets.append(resolved)
            for t in targets:
                if t == pkg_prefix or t.startswith(pkg_prefix + '.'):
                    if t not in visited:
                        tp = _resolve_target(t)
                        if tp is not None:
                            queue.append((t, tp))
    return sorted(set(visited.values()), key=lambda p: p.as_posix())


def ensure_no_symlink_under(anchor_dir, path):
    """Verify `path` sits lexically under `anchor_dir` with zero symlink components from `anchor_dir` down to `path`."""
    from pathlib import Path
    anchor = Path(anchor_dir)
    if anchor.is_symlink():
        raise ValueError(f'anchor directory must not be a symlink: {anchor}')
    if anchor.parent.name == 'studies' and anchor.parent.is_symlink():
        raise ValueError(f'studies directory must not be a symlink: {anchor.parent}')
    p = Path(path)
    try:
        rel = p.relative_to(anchor)
    except ValueError as exc:
        raise ValueError(f'path {path!r} escapes {anchor_dir!r}') from exc
    if not rel.parts:
        raise ValueError(f'path must point inside {anchor_dir!r}, not the directory itself')
    return safe_subpath(anchor, *rel.parts)


def resolve_pref_path(reports_dir, pref_model):
    """Resolve a preference JSON path strictly inside a non-symlinked `reports_dir`.

    Rejects empty/padded strings, backslashes, absolute paths, `..` traversal, symlinked
    `reports/` or trader directories, any symlink component along `pref_model`, and `reports_dir` itself.
    """
    from pathlib import Path
    if not isinstance(pref_model, str) or not pref_model.strip() or pref_model != pref_model.strip():
        raise ValueError(f'pref_model must be a clean relative path string, got {pref_model!r}')
    if '\\' in pref_model or '\x00' in pref_model:
        raise ValueError(f'pref_model contains forbidden path characters: {pref_model!r}')
    rel = Path(pref_model)
    if rel.is_absolute() or '..' in rel.parts or not rel.parts:
        raise ValueError(f'pref_model must stay inside reports/: {pref_model!r}')
    reports_path = Path(reports_dir)
    if reports_path.is_symlink() or reports_path.parent.is_symlink():
        raise ValueError(f'reports directory must not be a symlink: {reports_dir}')
    if reports_path.parent.parent.name == 'studies' and reports_path.parent.parent.is_symlink():
        raise ValueError(f'studies directory must not be a symlink: {reports_path.parent.parent}')
    trader_real = reports_path.parent.resolve()
    base = reports_path.resolve()
    if base != trader_real / reports_path.name:
        raise ValueError(f'reports directory resolves outside trader directory: {reports_dir}')
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f'pref_model must not traverse symlinks: {pref_model!r}')
    target = (base / rel).resolve()
    if target == base or not target.is_relative_to(base):
        raise ValueError(f'pref_model escapes reports/: {pref_model!r}')
    return target


def pass_rate(scores, pos_mask, threshold):
    """dict(positives, market): the share of the trader's rows and of the other rows scoring >= threshold."""
    s = np.asarray(scores, float)
    pos = np.asarray(pos_mask, dtype=bool)
    ok = np.isfinite(s)
    with np.errstate(invalid='ignore'):
        hit = ok & (s >= threshold)
    mine, other = ok & pos, ok & ~pos
    return dict(positives=float(hit[mine].mean()) if mine.any() else None,
                market=float(hit[other].mean()) if other.any() else None,
                n_positives=int(mine.sum()), n_market=int(other.sum()), threshold=float(threshold))
