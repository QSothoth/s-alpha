"""Frozen-recognition conditional execution-parameter leave-one-regime-run-out."""
import argparse
import gc
import json
import random
import statistics
import time

import numpy as np

from . import js1_search as S, js1_system as J, js_harness as H, js_regime as G

Q = J.Q
PLAN = 'regime-folds-fast.json'
BASELINE = 'regime-baselines-fast.json'
SEALED = 'regime-selections.json'
STARTED = 'regime-validation-started.json'
VALIDATION = 'regime-validation.json'
BUDGET = 64


def write(name, value, exclusive=False):
    path = J.OUT/name
    with path.open('x' if exclusive else 'w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, sort_keys=True)
        stream.write('\n')


def longest_runs(days, series):
    """Split at year boundaries before selecting; ties retain the earliest run."""
    best = {}; runs = []
    for d, (day, state) in enumerate(zip(days, series)):
        year = str(day)[:4]; state = int(state)
        if year not in ('2024', '2025') or state == 255:
            continue
        if (not runs or runs[-1]['state'] != state or runs[-1]['year'] != year
                or runs[-1]['last_index'] != d-1):
            runs.append(dict(state=state, year=year, start=str(day), end=str(day), n=1, last_index=d))
        else:
            runs[-1].update(end=str(day), n=runs[-1]['n']+1, last_index=d)
    for run in runs:
        if run['state'] not in best or run['n'] > best[run['state']]['n']:
            best[run['state']] = run
    return [{k:v for k,v in best[state].items() if k != 'last_index'} for state in sorted(best)]


def fold_windows(days, run):
    train = {}; held = (run['start'], run['end'])
    for year in ('2024', '2025'):
        windows = []; current = []
        for day in map(str, days):
            if not day.startswith(year): continue
            if held[0] <= day <= held[1]:
                if current: windows.append((current[0], current[-1])); current = []
            else: current.append(day)
        if current: windows.append((current[0], current[-1]))
        train[year] = windows
    mask = np.array([str(d)[:4] in train and not held[0] <= str(d) <= held[1] for d in days], bool)
    return train, held, mask


def average_metrics(metrics):
    """Two annual objectives carry equal weight, independent of window length."""
    result = {key: statistics.fmean(m[key] for m in metrics)
              for key in ('capture_mean', 'distance', 'log_growth')}
    result.update(valid=all(m['valid'] for m in metrics), annual={y:m for y,m in zip(('2024','2025'), metrics)},
                  capture_count=sum(m['capture_count'] for m in metrics),
                  replay_seconds=sum(m['replay_seconds'] for m in metrics))
    result['objectives'] = S.objectives(result)
    return result


def evaluate_training(x, theta, fold):
    mask = np.array(fold['train_mask'], bool)
    metrics = [S.metric(x, theta, year, model_fold='cluster',
                       spans_override=fold['training'][year], train_mask=mask)
               for year in ('2024', '2025')]
    return average_metrics(metrics)


def pins():
    return dict(source=S.source_pins(), inputs=S.input_pins(), cv_source=Q.sha(__file__))


def check(plan):
    if pins() != plan['pins']: raise ValueError('Regime CV source/input drift')


def preregister():
    J.resources()
    if (J.OUT/PLAN).exists(): raise FileExistsError(PLAN)
    H.ensure_cache(); x = H.load_context(); cache = x['regime_cache']
    series = G.states(cache.market_score, cache.market_extension, 5, .5, 2.)
    runs = longest_runs(x['days'], series); folds = []
    for run in runs:
        training, held, mask = fold_windows(x['days'], run)
        if any(not training[y] for y in ('2024', '2025')):
            raise ValueError('A regime run leaves an empty annual training side')
        rng = random.Random(11540+run['state']); candidates = []; identities = set()
        while len(candidates) < BUDGET:
            theta = S.random_theta(rng); identity = Q.digest(theta)
            if identity in identities: continue
            identities.add(identity); candidates.append(theta)
        folds.append(dict(id='state'+str(run['state']), run=run, training=training,
                          held=list(held), train_mask=mask.tolist(),
                          reference_train_state_days=np.bincount(series[mask & (series != 255)], minlength=5).tolist(),
                          seed=11540+run['state'], candidates=candidates))
    plan = dict(protocol='JS1-regime-LOO-1', reference=dict(states=5, threshold=.5, extension=2., relative=0.),
                folds=folds, pins=pins(), space=S.SPACE, weights=S.WEIGHTS, trials_per_fold=BUDGET,
                total_trials=BUDGET*len(folds), recognition_fold='cluster',
                limitation='Frozen upstream recognition includes supervised history from held runs; conditional execution-parameter LOO only.',
                selection='One training Top1 per objective; descending objective, fewer changed fields, trial id. All folds sealed before validation.',
                capture='Only target segments wholly contained in each independent empty-start span; crossing segments purged.',
                annual_qualified=False)
    # Freeze dates and candidate vectors before even the fixed RU baseline replays.
    write(PLAN, plan, exclusive=True)
    baselines = {}
    for fold in folds:
        train = evaluate_training(x, None, fold)
        held = S.metric(x, None, fold['run']['year'], model_fold='cluster',
                        spans_override=[fold['held']], train_mask=np.array(fold['train_mask'], bool))
        baselines[fold['id']] = dict(training=train, held=held)
    write(BASELINE, dict(plan_sha256=Q.sha(J.OUT/PLAN), baselines=baselines), exclusive=True)
    print('regime LOO registered',len(folds),'folds',plan['total_trials'],'trials',flush=True)


def train():
    J.resources(); plan = Q.read(J.OUT/PLAN); check(plan)
    if (J.OUT/SEALED).exists(): raise FileExistsError(SEALED)
    baseline = Q.read(J.OUT/BASELINE)
    if baseline['plan_sha256'] != Q.sha(J.OUT/PLAN): raise ValueError('Baseline plan mismatch')
    H.ensure_cache(); x = H.load_context(); selected = {}; logs = {}
    for fold in plan['folds']:
        path = J.OUT/('regime-cv-'+fold['id']+'.jsonl'); rows = []
        if path.exists():
            with path.open() as stream: rows = [json.loads(line) for line in stream if line.strip()]
        if len(rows) > BUDGET: raise ValueError('Regime CV budget exceeded')
        for i, row in enumerate(rows):
            if row['theta'] != fold['candidates'][i] or row['id'] != fold['id']+f'-{i:03}':
                raise ValueError('Deterministic CV resume mismatch')
        with path.open('a', encoding='utf-8') as stream:
            for i in range(len(rows), BUDGET):
                J.resources(); tick = time.perf_counter(); theta = fold['candidates'][i]
                metric = evaluate_training(x, theta, fold)
                row = dict(id=fold['id']+f'-{i:03}',theta=theta,metric=metric,wall_seconds=time.perf_counter()-tick)
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False)+'\n'); stream.flush()
                rows.append(row); gc.collect()
                print('regime train',row['id'],flush=True)
        selected[fold['id']] = {}
        for objective in S.WEIGHTS:
            top = min(rows, key=lambda r:(-r['metric']['objectives'][objective],
                sum(r['theta'][k] != J.DEFAULT[k] for k in S.SPACE), r['id']))
            selected[fold['id']][objective] = dict(id=top['id'],theta=top['theta'],training=top['metric'])
        logs[path.name] = Q.sha(path)
    write(SEALED, dict(selected=selected, logs_sha256=logs, plan_sha256=Q.sha(J.OUT/PLAN),
                       baseline_sha256=Q.sha(J.OUT/BASELINE), pins=pins()), exclusive=True)


def validate():
    J.resources(); plan = Q.read(J.OUT/PLAN); check(plan); sealed = Q.read(J.OUT/SEALED)
    if sealed['plan_sha256'] != Q.sha(J.OUT/PLAN) or sealed['pins'] != pins(): raise ValueError('Seal mismatch')
    if sealed['baseline_sha256'] != Q.sha(J.OUT/BASELINE): raise ValueError('Baseline drift')
    for name, digest in sealed['logs_sha256'].items():
        if Q.sha(J.OUT/name) != digest: raise ValueError('Training log drift')
    write(STARTED,dict(selections_sha256=Q.sha(J.OUT/SEALED)),exclusive=True)
    baseline = Q.read(J.OUT/BASELINE)['baselines']
    H.ensure_cache(); x = H.load_context(); results = []
    for fold in plan['folds']:
        unique = {}
        for objective, candidate in sealed['selected'][fold['id']].items():
            item = unique.setdefault(candidate['id'],dict(candidate,objectives=[])); item['objectives'].append(objective)
        for item in unique.values():
            held = S.metric(x,item['theta'],fold['run']['year'],model_fold='cluster',
                            spans_override=[fold['held']],train_mask=np.array(fold['train_mask'],bool))
            ru = baseline[fold['id']]
            passed = {objective:(item['training']['objectives'][objective] > ru['training']['objectives'][objective]+1e-9
                       and held['objectives'][objective] > ru['held']['objectives'][objective]+1e-9)
                      for objective in item['objectives']}
            results.append(dict(item,fold=fold['id'],run=fold['run'],held=held,baseline=ru,passed=passed,
                                annual_qualified=False,train_market_days=sum(fold['train_mask']),
                                held_market_days=fold['run']['n'],
                                reference_train_state_days=fold['reference_train_state_days']))
            write(VALIDATION,dict(results=results,complete=False,annual_qualified=False,
                                  selections_sha256=Q.sha(J.OUT/SEALED),limitation=plan['limitation']))
            print('regime validate',fold['id'],item['id'],passed,flush=True)
    write(VALIDATION,dict(results=results,complete=True,annual_qualified=False,
                          selections_sha256=Q.sha(J.OUT/SEALED),limitation=plan['limitation']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('preregister','train','validate'))
    args = parser.parse_args(); globals()[args.action]()


if __name__ == '__main__': main()
