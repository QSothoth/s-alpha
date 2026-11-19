"""Measure recognition from frozen openings, without running a trading account."""
from collections import Counter, defaultdict
import csv
import gzip
import json
import os
from pathlib import Path
import resource
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.PF1.fit import capacity_cut, probability

from . import fit, samples

BASELINE = 'PF1 LOG+'
WIDTHS = (10, 20, 30)
HORIZONS = (0, 1, 3, 5)
FOLDS = ('pooled', '2024', '2025')


def threshold(scores, fill_rows, width):
    finite = scores[fill_rows]
    finite = finite[np.isfinite(finite)]
    cut, n = capacity_cut(finite, round(len(finite) * width / 100))
    return dict(logit=cut, probability=float(probability(cut)), train_n=len(finite), train_pass=n)


def trade_auc(scores, fills, labels, common):
    selected = scores[fills]
    valid = common[fills]
    if valid.any():
        rows, p, n = fit.counts(fills[valid], labels[valid])
        unique_common = fit.auc(scores[rows], p, n)
    else:
        unique_common = None
    return dict(common=fit.auc(selected[valid], labels[valid], ~labels[valid]),
                all=fit.auc(selected, labels, ~labels), unique_common=unique_common, common_n=int(valid.sum()))


def sample_stats(probes, selection):
    filled = [probe for probe, use in zip(probes, selection, strict=True) if use]
    positive = [p for p in filled if p.segments]
    unique = {(p.code, p.day) for p in filled}
    positives = {(p.code, p.day) for p in positive}
    freq = Counter(p.code for p in positive)
    return dict(trials=len(filled), negative=len(filled) - len(positive), positive=len(positive),
                stocks=len({p.code for p in filled}), positive_stocks=len(freq), unique=len(unique),
                unique_positive=len(positives), positive_by_code=dict(freq.most_common()),
                filled_segments=len({key for p in positive for key in p.segments}),
                retries=sum('retry' in p.kind for p in filled))


def opportunities(probes, starts, end, pair_index, opens, segments):
    """Build only the five-session trace for each book's actual position."""
    windows = np.full((len(probes), samples.HORIZON + 1), -1, np.int32)
    segment_windows = {}
    open_prices = np.r_[opens, np.nan]
    for i, p in enumerate(probes):
        for d in range(p.day, min(p.day + samples.HORIZON, p.exit, end) + 1):
            windows[i, d - p.day] = pair_index[d, p.code]
        for key in p.segments:
            leg = segments[key]
            if leg['first'] > end or leg['peak'] < starts:
                continue
            stop = min(leg['peak'] - p.day, samples.HORIZON)
            loc = windows[i, :stop + 1]
            prices = np.r_[p.fill, open_prices[loc[1:]]]
            timely = (loc >= 0) & (prices <= leg['midpoint'])
            before_add = timely if p.first_add is None else timely & (p.day + np.arange(len(loc)) < p.first_add)
            segment_windows[i, key] = (loc, timely, before_add)
        if p.segments:
            cutoff = max(segments[key]['peak'] for key in p.segments) - p.day
            windows[i, cutoff + 1:] = -1
    return windows, segment_windows


def summarize_pass(probes, passed, segment_windows, windows, horizon, days, detail=False):
    lo, hi = (1, horizon + 1) if horizon else (0, 1)
    scored = passed[windows[:, lo:hi]].any(axis=1)
    positive = np.array([bool(p.segments) for p in probes])
    negatives = scored & ~positive
    firsts, timely, early_add = {}, set(), set()
    for (i, key), (loc, available, pre_add) in segment_windows.items():
        hits = np.flatnonzero(passed[loc[lo:hi]])
        if len(hits):
            p = probes[i]
            earliest = lo + int(hits[0])
            target = (p.leverage, p.seed, key)
            record = (p.day + earliest, p.day, p.trade_id)
            firsts[target] = min(firsts.get(target, record), record)
            if (passed[loc[lo:hi]] & available[lo:hi]).any():
                timely.add(key)
            if (passed[loc[lo:hi]] & pre_add[lo:hi]).any():
                early_add.add(key)
    by_account = Counter((level, seed) for level, seed, _ in firsts)
    segments = sorted({key for _, _, key in firsts})
    by_level = Counter(probe.leverage for probe in probes)
    false_by_level = Counter(probes[i].leverage for i in np.flatnonzero(negatives))
    stats = dict(segments=len(segments), segment_keys=segments, timely_segments=len(timely),
                 timely_segment_keys=sorted(timely), early_add_segments=len(early_add),
                 early_add_segment_keys=sorted(early_add),
                 positive_recognized=int((scored & positive).sum()), false_positive=int(negatives.sum()),
                 false_rate=float(negatives.mean()), total=len(probes),
                 per_leverage={level: dict(union=len({k for lev, _, k in firsts if lev == level}),
                     mean=fmean(by_account[level, seed] for seed in range(11)),
                     seed_counts=[by_account[level, seed] for seed in range(11)],
                     false_positive=false_by_level[level],
                     false_rate=false_by_level[level] / by_level[level]) for level in ('L2.8', 'L1')})
    if detail:
        stats['firsts'] = [dict(level=level, seed=seed, segment=key, day=days[d], fill_day=days[entry],
                                trade_id=trade_id)
                           for (level, seed, key), (d, entry, trade_id) in sorted(firsts.items())]
    return stats


def measure(probes, scores, windows, seg_windows, cut, days, detail=False):
    passed = np.r_[scores > cut, False]
    return {h: summarize_pass(probes, passed, seg_windows, windows, h, days, detail)
            for h in HORIZONS}


def report_arms(probes, scores, model, train_rows, evaluation, days, details):
    windows, seg_windows = evaluation
    tiers = {}
    for w in WIDTHS:
        cut = threshold(scores, train_rows, w)
        tiers[w] = dict(cut=cut, metrics=measure(probes, scores, windows, seg_windows,
                                                cut['logit'], days, detail=details))
    return dict(tiers=tiers, model=model)


def safe_training(probes, start, end, segments, half=False):
    if half:
        crossing = defaultdict(list)
        for leg in segments.values():
            if leg['first'] <= end < leg['peak']:
                crossing[leg['code']].append(leg)
        return np.array([start <= p.day and p.day + samples.HORIZON <= end and p.half_observed
                         and not any(p.day + samples.HORIZON >= leg['first'] for leg in crossing[p.code])
                         for p in probes])
    return np.array([start <= p.day <= end and
                     (not p.segments or any(segments[key]['peak'] <= end for key in p.segments)) for p in probes])


def percentile_summary(records):
    return {name: np.quantile([r[name] for r in records], [0.05, .5, .95]).tolist()
            for name in records[0]}


def null_diagnostics(probes, scores, train_targets, model, features, evaluation, days):
    indexes, y, train_fills = train_targets
    windows, segment_windows = evaluation
    capacity = 20
    rng = np.random.default_rng(20261119)
    shuffle, random = [], []
    for _ in range(30):
        shuffled = rng.permutation(y)
        fitted = fit.fit(features, indexes, shuffled, 1 - shuffled, fit.CANDIDATES[model])
        sims = {'random': rng.random(len(scores)), 'shuffle': fit.score(features, fitted)}
        for values, storage, labels in [(sims['random'], random, y), (sims['shuffle'], shuffle, shuffled)]:
            cut = threshold(values, train_fills, capacity)
            r = summarize_pass(probes, np.r_[values > cut['logit'], False], segment_windows, windows, 3, days)
            storage.append(dict(fitted_auc=fit.auc(values[indexes], labels, 1 - labels),
                                true_auc=fit.auc(values[indexes], y, 1 - y),
                                segments=r['segments'], false_rate=r['false_rate']))
    return {'random': percentile_summary(random), 'shuffle': percentile_summary(shuffle)}


def run():
    source = json.loads((samples.WORK / 'probes.json').read_text())
    data = samples.Probe
    probes = [data(**p) for p in source['probes']]
    days, codes, segments = (source[k] for k in ('days', 'codes', 'segments'))
    with np.load(samples.WORK / 'probes.npz') as handle:
        arrays = dict(handle)
    features, indices, cols, opens = (arrays[k] for k in ('features', 'days', 'cols', 'opens'))
    pair_index = {(int(d), codes[c]): i for i, (d, c) in enumerate(zip(indices, cols, strict=True))}
    fills = np.array([pair_index[p.day, p.code] for p in probes])
    y = np.array([bool(p.segments) for p in probes])
    half_y = np.array([p.half_day is not None for p in probes])
    years = {yr: (next(i for i, day in enumerate(days) if day.startswith(yr)),
                  max(i for i, day in enumerate(days) if day.startswith(yr))) for yr in FOLDS[1:]}
    pooled = (years['2024'][0], years['2025'][1])
    by_level = {lev: np.array([p.leverage == lev for p in probes]) for lev in ('L2.8', 'L1')}
    for lev in by_level:
        assert {p.seed for p in probes if p.leverage == lev} == set(range(11))
    results, published_scores = {}, {}
    for fold in FOLDS:
        start, end = pooled if fold == 'pooled' else years[fold]
        opposite = {'pooled': pooled, '2024': years['2025'], '2025': years['2024']}[fold]
        train_cutoff = np.array([opposite[0] <= p.day <= opposite[1] for p in probes])
        train_rows = fills[train_cutoff]
        train_y = safe_training(probes, *opposite, segments)
        training = fit.counts(fills[train_y], y[train_y])
        train_half = safe_training(probes, *opposite, segments, half=True)
        half_training = fit.counts(fills[train_half], half_y[train_half])
        can_fit_half = bool((half_y[train_half]).any() and (~half_y[train_half]).any())
        test = np.array([start <= p.day <= end for p in probes])
        test_half = safe_training(probes, start, end, segments, half=True)
        cohort = [p for p, use in zip(probes, test, strict=True) if use]
        evaluation = opportunities(cohort, start, end, pair_index, opens, segments)
        old = arrays[fold]
        common = np.isfinite(old)
        score = {BASELINE: old}
        summary = dict(sample=sample_stats(probes, test), train_range=[days[d] for d in opposite],
                       evaluate_range=[days[start], days[end]], train_used=int(train_y.sum()),
                       train_positive=int(y[train_y].sum()), half_n=int(test_half.sum()),
                       half_positive=int(half_y[test_half].sum()), half_fit_n=int(train_half.sum()),
                       half_fit_positive=int(half_y[train_half].sum()),
                       half_positive_days=int(len(np.unique(fills[test_half & half_y]))),
                       segment_denominator=sum(s['first'] <= end and s['peak'] >= start for s in segments.values()),
                       oracle=measure(cohort, np.zeros(len(indices)), *evaluation, -1., days))
        arms = {}
        for name in (BASELINE, *fit.CANDIDATES):
            model = half_model = None
            if name != BASELINE:
                model = fit.fit(features, *training, fit.CANDIDATES[name])
                score[name] = fit.score(features, model)
                if can_fit_half:
                    half_model = fit.fit(features, *half_training, fit.CANDIDATES[name])
            arm = report_arms(cohort, score[name], model, train_rows, evaluation, days, details=fold == 'pooled')
            arm['auc'] = trade_auc(score[name], fills[test], y[test], common)
            arm['auc_by_leverage'] = {level: trade_auc(score[name], fills[test & lev], y[test & lev], common)
                                      for level, lev in by_level.items()}
            half_labels = half_y[test_half]
            arm['half'] = dict(model=half_model, auc=None, hits=None, false_positive=None, flagged=None,
                               original_target_auc=trade_auc(score[name], fills[test_half], half_labels, common))
            if name == BASELINE or half_model is not None:
                half_score = old if half_model is None else fit.score(features, half_model)
                half_cut = threshold(half_score, fills[train_half], 20)
                half_predict = half_score[fills[test_half]] > half_cut['logit']
                arm['half'].update(auc=trade_auc(half_score, fills[test_half], half_labels, common),
                                   cut=half_cut, hits=int((half_predict & half_labels).sum()),
                                   false_positive=int((half_predict & ~half_labels).sum()),
                                   flagged=int(half_predict.sum()))
            if name != BASELINE and fold == 'pooled':
                arm['ablation'] = []
                for label, dropped in fit.ablations(model):
                    values = fit.score(features, model, removed=dropped)
                    cut = threshold(values, train_rows, 20)
                    diag = summarize_pass(cohort, np.r_[values > cut['logit'], False],
                                          evaluation[1], evaluation[0], 3, days)
                    arm['ablation'].append(dict(name=label, removed=dropped, metrics=diag,
                                               auc=trade_auc(values, fills[test], y[test], common)['common']))
            arms[name] = arm
            print(fold, name, arm['auc'], flush=True)
        summary['arms'] = arms
        if fold == 'pooled':
            key = (20, 3)
            baseline, base = arms[BASELINE], arms[BASELINE]['tiers'][key[0]]['metrics'][key[1]]
            criteria = {}
            for name in fit.CANDIDATES:
                arm = arms[name]
                value = arm['tiers'][key[0]]['metrics'][key[1]]
                criteria[name] = dict(auc=arm['auc']['common'] >= baseline['auc']['common'] + .02,
                    coverage=value['segments'] >= base['segments'] + 2,
                    false_rate=value['false_rate'] <= base['false_rate'],
                    timely=value['timely_segments'] >= base['timely_segments'])
            passed = [name for name, gate in criteria.items() if all(gate.values())]
            ordered = sorted(passed or list(fit.CANDIDATES), key=lambda name: (
                len(arms[name]['model']['features']) if passed else -arms[name]['auc']['common'],
                -arms[name]['tiers'][20]['metrics'][3]['segments'],
                arms[name]['tiers'][20]['metrics'][3]['false_positive'], -arms[name]['auc']['common']))
            winner = ordered[0]
            summary.update(criteria=criteria, preferred=winner, passed=bool(passed))
            summary['nulls'] = null_diagnostics(cohort, score[winner], (*training[:2], train_rows),
                                               winner, features, evaluation, days)
        results[fold] = summary
        published_scores[fold] = score

    path = samples.OUT / 'fills.csv.gz'
    with gzip.open(path, 'wt', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['leverage', 'seed', 'trade_id', 'code', 'day', 'exit', 'kind', 'fill', 'segments',
                         'first_add', 'half_day', 'half_observed'])
        for p in probes:
            writer.writerow([p.leverage, p.seed, p.trade_id, p.code, days[p.day], days[p.exit], p.kind, p.fill,
                             '|'.join(p.segments), '' if p.first_add is None else days[p.first_add],
                             '' if p.half_day is None else days[p.half_day], int(p.half_observed)])
    with gzip.open(samples.OUT / 'scores.csv.gz', 'wt', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['code', 'day', 'cutoff', 'open', *(f'{f}/{m}' for f in FOLDS for m in (BASELINE, *fit.CANDIDATES))])
        for i, (d, col) in enumerate(zip(indices, cols, strict=True)):
            vals = [values[i] for scores in published_scores.values() for values in scores.values()]
            writer.writerow([codes[col], days[d], days[d - 1], float(opens[i]) if np.isfinite(opens[i]) else '',
                             *(v if np.isfinite(v) else '' for v in vals)])
    scopes = {level: sample_stats(probes, mask) for level, mask in by_level.items()}
    code_dir = Path(__file__).parent
    inputs = [code_dir / name for name in ('PREREG_CN.md', 'samples.py', 'fit.py', 'measure.py')]
    segment_dates = {k: [leg['code'], days[leg['first']], days[leg['peak']]] for k, leg in segments.items()}
    output = dict(results=results, scopes=scopes, segments=segment_dates, evidence=source['evidence'],
                  feature_names=list(samples.NAMES),
                  prereg_and_code_sha256={p.name: samples.Q.sha(p) for p in inputs},
                  rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    samples.write(samples.OUT / 'results.json', output)


if __name__ == '__main__':
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    run()
