"""Fit two-stage interval preferences and remeasure the frozen upstream exams."""
import csv
from dataclasses import dataclass
import gzip
from itertools import combinations
import json
import os
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk.flow.rounds.PF1.fit import capacity_cut
from studies.martin_luk.flow.rounds.PT1 import measure as pt1
from studies.martin_luk.flow.rounds.PT1.samples import Probe

from .data import FOLDS, JOBS, NAMES, OUT, Q, TECHNICAL, read, selection, write
from .waves import PT1_TURNOVER

OPPOSITE = dict(pooled='pooled', **{'2024': '2025', '2025': '2024'})
WIDTHS = (10, 20)
MODES = ('weak', 'public', 'pu', 'minimal')
STAGES = NAMES[len(TECHNICAL):]
PRIOR_WAVES = 10


def row_ids(values, edges, stage=False):
    finite = np.isfinite(values)
    if stage:
        return np.where(finite, values, 3).astype(np.intp)
    return np.where(finite, np.searchsorted(edges, values, side='left'), len(edges) + 1)


def fit(features, labels):
    weak, public, negative = (labels[k].ravel() for k in ('weak', 'public', 'negative'))
    assert weak.sum() > 0 and public.sum() > 0 and (negative > 0).any()
    rows = features.reshape(-1, len(NAMES))
    rules = {}
    for i, name in enumerate(NAMES):
        values = rows[:, i]
        valid_controls = values[(negative > 0) & np.isfinite(values)]
        assert len(valid_controls) > 0
        stage = name in STAGES
        edges = np.array([]) if stage else np.unique(np.quantile(
            valid_controls, [.2, .4, .6, .8], method='inverted_cdf'))
        if name == 'dollar_vol20_M':
            edges = np.union1d(edges, [100, PT1_TURNOVER])
        ids = row_ids(values, edges, stage)
        n = 4 if stage else len(edges) + 2
        counts = {key: np.bincount(ids, weights=weights, minlength=n) for key, weights in
                  [('weak', weak), ('public', public), ('negative', negative > 0)]}
        probs = {key: (row + 1) / (row.sum() + n) for key, row in counts.items()}
        blended = counts['public'] + PRIOR_WAVES * probs['weak'] + 1
        probs['pu'] = blended / blended.sum()
        rules[name] = dict(edges=edges.tolist(), stage=stage,
                           counts={key: row.tolist() for key, row in counts.items()},
                           ratios={m: np.log(probs[m] / probs['negative']).tolist() for m in MODES[:3]})
    return rules


def components(rows, rules, mode):
    return {name: np.asarray(rule['ratios'][mode])[row_ids(rows[..., i], rule['edges'], rule['stage'])]
            for i, (name, rule) in enumerate(rules.items())}


def combine(parts, names=NAMES):
    return sum(parts[name] for name in names)


def csv_rows(path):
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        yield from csv.DictReader(stream)


@dataclass
class Exam:
    probes: list
    coords: tuple
    fills: np.ndarray
    labels: np.ndarray
    known: np.ndarray
    baseline: dict
    legacy: dict
    inputs: dict


def load_exam(meta):
    days, codes, legs = (meta[k] for k in ('days', 'codes', 'legs'))
    period = selection(days)['pooled']
    by_day = {k: d for d, k in enumerate(days[period], period.start)}
    by_code = {k: j for j, k in enumerate(codes)}
    paths = tuple(JOBS / f'pt1/{name}' for name in ('fills.csv.gz', 'scores.csv.gz', 'results.json'))
    fills, scores = (list(csv_rows(path)) for path in paths[:2])
    assert len(fills) == 9940
    probes = []
    for row in fills:
        d = by_day[row['day']]
        labels = tuple(row['segments'].split('|')) if row['segments'] else ()
        assert set(labels) == {k for k, g in legs.items() if g['code'] == row['code'] and g['first'] <= d <= g['peak']}
        probes.append(Probe(row['leverage'], int(row['seed']), int(row['trade_id']), row['code'], d,
                            by_day[row['exit']], row['kind'], float(row['fill']), labels,
                            by_day.get(row['first_add']), by_day.get(row['half_day']), bool(int(row['half_observed']))))
    pairs = {(by_day[row['day']], row['code']): i for i, row in enumerate(scores)}
    assert len(pairs) == len(scores)
    ds = np.array([d for d, _ in pairs])
    js = np.array([by_code[c] for _, c in pairs])
    assert all(row['cutoff'] == days[d - 1] for d, row in zip(ds, scores, strict=True))
    baseline = {fold: {name: np.asarray([float(row[f'{fold}/{name}'] or '-inf') for row in scores])
                       for name in ('PF1 LOG+', 'PF重训', '扩展重训')} for fold in FOLDS}
    legacy = read(paths[2])['results']
    opens = np.array([float(row['open'] or 'nan') for row in scores])
    windows = {fold: pt1.opportunities([p for p in probes if p.day in range(span.start, span.stop)], span.start,
                                       span.stop - 1, pairs, opens, legs) for fold, span in selection(days).items()}
    return Exam(probes, (ds - period.start, js), np.array([pairs[p.day, p.code] for p in probes]),
                np.array([bool(p.segments) for p in probes]), np.array([p.code in meta['known'] for p in probes]),
                baseline, legacy, dict(windows=windows, sha256={path.name: Q.sha(path) for path in paths}))


def trial_stats(scores, exam, fold, periods, days, *, detail=False):
    start, end = periods[fold].start, periods[fold].stop
    train = periods[OPPOSITE[fold]]
    d = np.array([p.day for p in exam.probes])
    fit_rows = exam.fills[(train.start <= d) & (d < train.stop)]
    test = (start <= d) & (d < end)
    cohort = [p for p, ok in zip(exam.probes, test, strict=True) if ok]
    windows, seg_windows = exam.inputs['windows'][fold]
    result = {}
    for w in WIDTHS:
        cut = pt1.threshold(scores, fit_rows, w)
        passed = np.r_[scores > cut['logit'], False]
        horizons = {}
        for h in ((0, 3) if detail else (3,)):
            counts = pt1.summarize_pass(cohort, passed, seg_windows, windows, h, days)
            flags = passed[windows[:, :1] if h == 0 else windows[:, 1:h + 1]].any(axis=1)
            known = int((flags & exam.known[test]).sum())
            n = int(flags.sum())
            assert n == counts['false_positive'] + counts['positive_recognized']
            counts.update(passed=n, known=known, purity=known / n if n else 0.,
                          negative_rate=counts['false_positive'] / int((~exam.labels[test]).sum()))
            horizons[str(h)] = counts
        result[str(w)] = dict(cut=cut, windows=horizons)
    return result


def trial_width(trials, width):
    return trials[str(width)]['windows']['3']


def minimal_subset(parts, full, exam, periods, days):
    def retained(trials, w):
        comparable, old = (trial_width(r, w) for r in (trials, full))
        return (all(comparable[k] >= old[k] for k in ('segments', 'timely_segments', 'purity')) and
                comparable['false_positive'] <= old['false_positive'])

    explored = []
    for size in range(len(TECHNICAL)):
        accepted = []
        for group in combinations(TECHNICAL, size):
            names = group + STAGES
            trials = trial_stats(combine(parts, names), exam, 'pooled', periods, days)
            explored.append(dict(features=names, widths={w: {k: trial_width(trials, w)[k] for k in
                ('segments', 'timely_segments', 'false_positive', 'purity')} for w in WIDTHS}))
            if all(retained(trials, w) for w in WIDTHS):
                accepted.append((trial_width(trials, 20)['false_positive'], names))
        if accepted:
            return min(accepted, key=lambda item: item[0])[1], explored
    return NAMES, explored


def market_stats(passed, eligible, negative, period, meta):
    days, codes, legs = (meta[k] for k in ('days', 'codes', 'legs'))
    col = {code: j for j, code in enumerate(codes)}
    n = int(passed.sum())
    counts = passed.sum(axis=1)
    firsts = {}
    universe = []
    for key, leg in legs.items():
        begin = max(leg['first'], period.start)
        end = min((leg['first'] + leg['peak']) // 2, period.stop - 1)
        if begin > end:
            continue
        j = col[leg['code']]
        window = slice(begin - period.start, end - period.start + 1)
        if eligible[window, j].any():
            universe.append(key)
        hits = np.flatnonzero(passed[window, j])
        firsts[key] = days[begin + int(hits[0])] if len(hits) else None
    known = int(passed[:, [col[c] for c in meta['known']]].sum())
    dated = sum(int(passed[int(d) - period.start, col[c]]) for d, names in meta['targets'].items()
                if period.start <= int(d) < period.stop for c in names)
    return dict(listed=int(n), eligible=int(eligible.sum()), per_day=float(counts.mean()), max_daily=int(counts.max()),
                empty_days=int((counts == 0).sum()), known=known, purity=known / n if n else 0.,
                dated=dated, dated_share=dated / n if n else 0., segments=sum(v is not None for v in firsts.values()),
                denominator=len(firsts), eligible_segments=len(universe), firsts=firsts,
                negative={name: dict(total=int((negative == k).sum()), passed=int((passed & (negative == k)).sum()))
                          for name, k in [('down', 1), ('flat', 2)]})


def market_widths(scores, eligible, negative, train, test, period, meta):
    selected = scores[train][eligible[train]]
    targets = {f'p{w}': round(len(selected) * w / 100) for w in WIDTHS} | {
        'list10': 10 * (train.stop - train.start)}
    result = {}
    for key, wanted in targets.items():
        cut, size = capacity_cut(selected, wanted)
        stats = market_stats((scores[test] > cut) & eligible[test], eligible[test], negative, period, meta)
        result[key] = dict(cut=cut, train_size=size, train_eligible=len(selected), **stats)
    return result


def legacy_list_masks(meta, periods):
    path = JOBS / 'pf1/watchlists.jsonl.gz'
    fits = read(JOBS / 'pf1/fits.json')['folds']
    by_day = {d: i for i, d in enumerate(meta['days'])}
    by_code = {c: j for j, c in enumerate(meta['codes'])}
    masks = {fold: np.zeros((span.stop - span.start, len(by_code)), bool) for fold, span in periods.items()}
    seen = set()
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            fold, day = row['fold'], row['day']
            d = by_day[day]
            assert (fold, day) not in seen
            seen.add((fold, day))
            assert periods[fold].start <= d < periods[fold].stop
            assert row['cutoff'] == meta['days'][d - 1]
            masks[fold][d - periods[fold].start, [by_code[c] for c, _ in row['lists']['LOG+-10']]] = True
    assert len(seen) == 1004
    return masks, fits, Q.sha(path)


def scoped(period, begin):
    return slice(period.start - begin, period.stop - begin)


def run():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    meta = read(OUT / 'inputs.json')
    waves = read(OUT / 'waves.json')
    assert meta['features_sha256'] == waves['feature_sha256'] == Q.sha(OUT / 'features.npy')
    features = np.load(OUT / 'features.npy', mmap_mode='r')
    eligible = np.load(OUT / 'eligible.npy', mmap_mode='r')
    days = meta['days']
    periods = selection(days)
    begin = periods['pooled'].start
    exam = load_exam(meta)
    probes = features[exam.coords]
    old_market, old_fits, list_sha = legacy_list_masks(meta, periods)
    grid = np.load(JOBS / 'ad1/logits.npy', mmap_mode='r')[0, periods['pooled']]
    assert Q.sha(JOBS / 'ad1/logits.npy') == meta['ad1_logits_sha256']
    full = {}
    output = dict(folds=full, input_sha256=exam.inputs['sha256'] | {'pf1/watchlists.jsonl.gz': list_sha},
                  prereg_sha256=Q.sha(OUT / 'PREREG_CN.md'), features_sha256=meta['features_sha256'])
    assert output['prereg_sha256'] == Q.sha(Path(__file__).with_name('PREREG_CN.md'))
    assert output['prereg_sha256'] == (OUT / 'prereg.sha256').read_text().split()[0]
    for fold in FOLDS:
        train_fold = OPPOSITE[fold]
        train = scoped(periods[train_fold], begin)
        test = scoped(periods[fold], begin)
        for name in set((train_fold, fold)):
            assert waves['label_sha256'][name] == Q.sha(OUT / f'labels-{name}.npz')
        with np.load(OUT / f'labels-{train_fold}.npz') as source:
            rules = fit(features[train], dict(source))
        with np.load(OUT / f'labels-{fold}.npz') as source:
            negative = source['negative']
        trials = {name: trial_stats(scores, exam, fold, periods, days, detail=True)
                  for name, scores in exam.baseline[fold].items()}
        for name, rows in trials.items():
            for w, tier in rows.items():
                archived = exam.legacy[fold]['arms'][name]['tiers'][w]
                assert tier['cut'] == archived['cut'], (fold, name, w, tier['cut'], archived['cut'])
                for h, value in tier['windows'].items():
                    for k in ('segments', 'segment_keys', 'timely_segments', 'false_positive', 'total'):
                        assert value[k] == archived['metrics'][h][k], (fold, name, w, h, k)
        old = old_fits[fold]['cutoffs']['LOG+-10']
        assert not (old_market[fold] & ~eligible[test]).any()
        market = {'PF1 LOG+': {'list10': dict(cut=old['score'], train_size=old['train_n'],
                    **market_stats(old_market[fold], eligible[test], negative, periods[fold], meta))}}
        if fold == 'pooled':
            recomputed = market_widths(grid, eligible, negative, train, test, periods[fold], meta)
            assert np.array_equal(grid > old['score'], old_market[fold])
            assert recomputed['list10']['listed'] == market['PF1 LOG+']['list10']['listed'] == 5020
            market['PF1 LOG+'] |= {k: v for k, v in recomputed.items() if k != 'list10'}
        all_scores = {}
        trial_scores = dict(exam.baseline[fold])
        for mode in MODES[:3]:
            part = components(probes, rules, mode)
            trial_score = combine(part)
            trial_scores[mode] = trial_score
            trials[mode] = trial_stats(trial_score, exam, fold, periods, days, detail=True)
            parts = components(features, rules, mode)
            scores = combine(parts)
            market[mode] = market_widths(scores, eligible, negative, train, test, periods[fold], meta)
            all_scores[mode] = scores[test].copy()
            if mode == 'pu':
                if fold == 'pooled':
                    names, explored = minimal_subset(part, trials[mode], exam, periods, days)
                    output['subset_search'] = dict(selected=names, explored=explored)
                    ablations = {}
                    for drop in NAMES:
                        use = tuple(k for k in NAMES if k != drop)
                        ablations[drop] = dict(trial=trial_stats(combine(part, use), exam, fold, periods, days),
                            market=market_widths(combine(parts, use), eligible, negative, train, test, periods[fold], meta))
                    output['ablation'] = ablations
                trial_score = combine(part, names)
                trial_scores['minimal'] = trial_score
                scores = combine(parts, names)
                trials['minimal'] = trial_stats(trial_score, exam, fold, periods, days, detail=True)
                market['minimal'] = market_widths(scores, eligible, negative, train, test, periods[fold], meta)
                all_scores['minimal'] = scores[test].copy()
            del parts, scores
        np.savez(OUT / f'market-scores-{fold}.npz', **all_scores)
        np.savez(OUT / f'trial-scores-{fold}.npz', **{k: trial_scores[k] for k in MODES})
        test_fills = np.array([periods[fold].start <= p.day < periods[fold].stop for p in exam.probes])
        common = np.isfinite(exam.baseline[fold]['PF1 LOG+'])
        auc = {k: pt1.trade_auc(v, exam.fills[test_fills], exam.labels[test_fills], common)
               for k, v in trial_scores.items()}
        full[fold] = dict(training=train_fold, rules=rules, trial=trials, market=market, auc=auc)
        print(fold, {name: [trial_width(r, w)['segments'] for w in WIDTHS] for name, r in trials.items()}, flush=True)
    main = full['pooled']
    baseline = trial_width(main['trial']['PF1 LOG+'], 20)
    assert baseline['segments'] == 18 and trial_width(main['trial']['PF重训'], 20)['segments'] == 16
    assert main['market']['PF1 LOG+']['list10']['segments'] == 26
    assert round(main['market']['PF1 LOG+']['list10']['purity'], 4) == .4361
    comparisons = {}
    for arm in ('pu', 'minimal'):
        trial = main['trial'][arm]
        final = trial_width(trial, 20)
        market = main['market'][arm]['list10']
        old = main['market']['PF1 LOG+']['list10']
        comparisons[arm] = dict(segments=final['segments'] >= 19,
            timely=final['timely_segments'] >= baseline['timely_segments'],
            false_positive=final['false_positive'] <= baseline['false_positive'],
            narrow_segments=trial_width(trial, 10)['segments'] >= 12,
            full_market_segments=market['segments'] >= old['segments'], full_market_purity=market['purity'] >= old['purity'])
    output['gate'] = comparisons
    output['rss_mib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    write(OUT / 'results.json', output)


if __name__ == '__main__':
    run()
