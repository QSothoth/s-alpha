"""Fit a sparse sum of signed interval log-likelihoods on G1 probes."""
from collections import defaultdict
from itertools import combinations

import numpy as np

from studies.martin_luk.rflow_likelihood import average_ranks

from .samples import EXTRA_NAMES, NAMES, PF_NAMES

MAX_FEATURES = 7
TOLERANCE = .01
NEW_CONTEXT = {
    'market_stage': '大盘阶段', 'etf_stage': '板块阶段', 'stock_stage': '个股阶段',
    'weinstein_stage': '个股阶段',
    **{name: '个股 SMC' for name in NAMES if name.startswith(('smc_', 'swing_'))},
    **{name: '筹码与成本' for name in NAMES
       if name.startswith(('avwap_', 'vwap20_', 'chip_', 'volume_profile_'))},
    'watch_age': '观察池年龄', 'new_high60_age': '观察池年龄', 'volume_breakout_age': '观察池年龄',
    'low50_lift_pct': '主升位置', 'base_break_age': '主升位置',
    'low20_lift': '主升位置', 'low252_distance_pct': '主升位置', 'base_length': '主升位置',
    'high20_days': '观察池年龄', 'days_since_10pct_gap': '观察池年龄',
}
CANDIDATES = {'PF重训': PF_NAMES, '扩展重训': (*PF_NAMES, *EXTRA_NAMES)}


def auc(scores, positive, negative):
    """Compute exact weighted AUC, including tied scores and hard non-admission."""
    if positive.sum() == 0 or negative.sum() == 0:
        return None
    _, ids = np.unique(scores, return_inverse=True)
    p = np.bincount(ids, weights=positive)
    n = np.bincount(ids, weights=negative)
    return float(p @ (np.cumsum(n) - n / 2) / (p.sum() * n.sum()))


def counts(pairs, labels):
    rows, inverse = np.unique(pairs, return_inverse=True)
    size = np.bincount(inverse)
    positive = np.bincount(inverse, weights=labels) / size
    return rows, positive, 1 - positive


def interval_model(values, p, n):
    valid = np.isfinite(values)
    levels = np.unique(values[valid])
    background = values[valid & (n > 0)]
    if len(levels) < 2 or len(background) < 2 or p[valid].sum() == 0:
        return None
    category = len(levels) <= 5
    edges = levels if category else np.unique(
        np.quantile(background, [.2, .4, .6, .8], method='inverted_cdf'))
    if not category:
        edges = edges[edges < background.max()]
    bins = len(edges) + (not category)
    if bins < 2:
        return None
    groups = np.searchsorted(edges, values[valid], side='left')
    positives = np.bincount(groups, weights=p[valid], minlength=bins)
    negatives = np.bincount(groups, weights=n[valid], minlength=bins)
    positive_frequency = (positives + 2) / (positives.sum() + 2 * bins)
    negative_frequency = (negatives + 2) / (negatives.sum() + 2 * bins)
    return dict(kind='category' if category else 'interval', edges=edges.tolist(),
                positive=positives.tolist(), negative=negatives.tolist(),
                positive_frequency=positive_frequency.tolist(), negative_frequency=negative_frequency.tolist(),
                log_ratio=np.log(positive_frequency / negative_frequency).tolist())


def contribution(values, rule):
    edges = np.asarray(rule['edges'])
    group = np.searchsorted(edges, values, side='left')
    result = np.zeros(len(values))
    valid = np.isfinite(values)
    if rule['kind'] == 'category':
        valid &= (group < len(edges)) & (values == edges[np.minimum(group, len(edges) - 1)])
    result[valid] = np.asarray(rule['log_ratio'])[group[valid]]
    return result


def redundant(a, b, negatives):
    use = negatives & np.isfinite(a) & np.isfinite(b)
    x, y = (average_ranks(row[use]) for row in (a, b))
    return len(x) >= 2 and x.std() > 0 and y.std() > 0 and abs(np.corrcoef(x, y)[0, 1]) >= .9


def fit(x, rows, positive, negative, names):
    train = {name: x[NAMES.index(name), rows] for name in names}
    rules = {name: rule for name, v in train.items()
             if (rule := interval_model(v, positive, negative)) is not None}
    scores = {name: contribution(train[name], rule) for name, rule in rules.items()}
    combined = np.zeros(len(rows))
    choices, path = [], []
    while scores and len(choices) < MAX_FEATURES:
        best = max(scores, key=lambda name: auc(combined + scores[name], positive, negative))
        combined += scores.pop(best)
        choices.append(best)
        path.append(dict(added=best, auc=auc(combined, positive, negative)))
        scores = {name: values for name, values in scores.items()
                  if not redundant(train[name], train[best], negative > 0)}
    assert path
    peak = max(step['auc'] for step in path)
    remaining = {name: contribution(train[name], rules[name]) for name in choices}
    for size in range(1, len(choices) + 1):
        selected_auc, selected = max(
            ((auc(sum(remaining[k] for k in subset), positive, negative), subset)
             for subset in combinations(choices, size)),
            key=lambda item: item[0])
        if selected_auc >= peak - TOLERANCE:
            break
    return dict(features=list(selected), rules={k: rules[k] for k in selected},
                selected_train_auc=selected_auc, path=path)


def score(x, model, removed=()):
    combined = np.zeros(x.shape[1])
    for name, rule in model['rules'].items():
        if name not in removed:
            combined += contribution(x[NAMES.index(name)], rule)
    return combined


def ablations(model):
    groups = defaultdict(list)
    for name in model['features']:
        groups[NEW_CONTEXT.get(name, 'PF其余指标')].append(name)
    return [(name, [name]) for name in model['features']] + list(groups.items())
