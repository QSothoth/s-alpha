"""Reconcile the frozen Batch 2 JS1 level-zero accounts by transaction."""
from collections import Counter
import json
import math
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow import js_harness as harness
from studies.martin_luk import rflow_evaluator as evaluator, wf05_engine
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, compare

PREVIOUS = 'c261542^'
FIRST_SHARED = '3bc330d'
ROOT = '/root/replication-jobs'
JS1 = 'studies/martin_luk/flow/js1_system.py'


def historical_source(rev, path):
    return subprocess.check_output(['git', 'show', f'{rev}:{path}'])


def load_source(name, source, source_path=None):
    module = ModuleType(name)
    sys.modules[name] = module
    exec(compile(source, source_path or name, 'exec'), vars(module))
    return module


def replay(context, theta, runner, *, trial_weight=None):
    original = evaluator.simulate

    def simulate(*args, **kwargs):
        return original(*args, **{**kwargs, 'trial_weight': trial_weight})

    def run(*args):
        result = runner(*args)
        account['value'] = result[0]
        return result

    account = {}
    with patch.object(harness.J, 'run', run):
        if trial_weight is None:
            score = harness.summary(context, theta, level=0)
        else:
            with patch.object(evaluator, 'simulate', simulate):
                score = harness.summary(context, theta, level=0)
    return score, account['value']


def keyed(account):
    trades, counts = {}, Counter()
    for trade in account['trades']:
        key = (trade['entry'], trade['code'], trade['side'])
        counts[key] += 1
        trades[(*key, counts[key])] = trade
    return trades


def events(trade):
    return [e for e in trade['executions'] if e['action'] != 'end']


def accounting_diff(left, right):
    before, after = keyed(left), keyed(right)
    categories = Counter()
    rows = []
    for key in sorted(before.keys() | after.keys()):
        a, b = before.get(key), after.get(key)
        if a is None or b is None:
            label = 'added' if a is None else 'removed'
        elif (a['kind'], a['fill'], a['stop']) != (b['kind'], b['fill'], b['stop']):
            label = 'entry_path_or_price'
        elif [(e['time'], e['action'], e['price']) for e in events(a)] != [
                (e['time'], e['action'], e['price']) for e in events(b)]:
            label = 'management_path_or_price'
        elif any(not math.isclose(e['shares'], f['shares'], abs_tol=1e-12, rel_tol=0)
                 for e, f in zip(events(a), events(b), strict=True)):
            label = 'shares_only'
        else:
            label = 'identical_fills'
        categories[key[0][:4], label] += 1
        rows.append(dict(key=key, category=label, before=a, after=b))
    return dict(categories={year: {label: n for (y, label), n in categories.items() if year == y}
                            for year in ('2024', '2025')}, rows=rows)


def level_zero_row(path):
    with path.open() as stream:
        return next(row for row in map(json.loads, stream) if row.get('level') == 0)


def main():
    revision = subprocess.check_output(['git', 'rev-parse', PREVIOUS], text=True).strip()
    paths = Path(ROOT) / 'batch2'
    old_expected = level_zero_row(paths / 'martin-before.jsonl')
    new_expected = level_zero_row(paths / 'martin-after.jsonl')
    old_module = load_source('_martin_batch2_old_js1', historical_source(PREVIOUS, JS1))
    old_eval = load_source('_martin_batch2_old_evaluator', historical_source(
        PREVIOUS, 'studies/martin_luk/rflow_evaluator.py'))
    old_exec = load_source('_martin_batch2_old_engine', historical_source(
        PREVIOUS, 'studies/martin_luk/wf05_engine.py'))
    old_eval.wf05_engine = old_exec
    old_module.R = SimpleNamespace(E=old_eval, capital=old_module.R.capital)
    first_js = load_source('_martin_batch2_first_js1', historical_source(FIRST_SHARED, JS1))
    first_system = load_source('studies.trader_replication._martin_batch2_first_engine', historical_source(
        FIRST_SHARED, 'studies/trader_replication/system.py'), system.__file__)
    with (Path(ROOT) / 'martin-l0-1' / 'batch2-trade-diff.json').open('w') as out:
        context = harness.load_context()
        theta = harness.config({})
        current_run = harness.J.run
        old_score, old = replay(context, theta, old_module.run)
        rank_score, rank = replay(context, theta, current_run, trial_weight=0.)
        current_score, current = replay(context, theta, current_run)
        with patch.object(harness.J, 'execution_inputs', first_js.execution_inputs), patch.object(
                wf05_engine, 'simulate', first_system.simulate):
            first_rank_score, first_rank = replay(context, theta, current_run, trial_weight=0.)
            first_score, first = replay(context, theta, current_run)
        assert old_score['account_sha256'] == old_expected['account_sha256']
        assert current_score['account_sha256'] == new_expected['account_sha256']
        assert rank_score['score'] == new_expected['ranking_score']
        comparisons = {}
        for label, a, b in [('prior_ranking', old, rank), ('notional_sizing', rank, current),
                            ('initial_ranking', old, first_rank), ('initial_sizing', first_rank, first),
                            ('initial_shared', old, first), ('initial_to_final', first, current)]:
            comparisons[label] = accounting_diff(a, b)
        stages = dict(old=old_score, ranking=rank_score, initial_ranking=first_rank_score,
                      initial_shared=first_score, final=current_score)
        for stage, score in stages.items():
            print(stage, score['score']['score'], score['account_sha256'], flush=True)
        old_score['manifest']['timing']['rank_inputs'] = 'close'
        old_score['manifest']['costs'] += ';sizing=legacy'
        old_score['manifest']['code'] = revision
        for path in old_score['manifest']['timing']['paths']:
            if path['fill'] == 'close':
                path['rank_inputs'] = 'close'
        first_score['manifest']['code'] = FIRST_SHARED
        first_rank_score['manifest']['code'] = FIRST_SHARED
        first_rank_score['manifest']['costs'] += ';sizing=legacy'
        rank_score['manifest']['costs'] += ';sizing=legacy'
        contracted = {label: compare((Manifest.from_dict(score['manifest']), score),
                                     (Manifest.from_dict(old_score['manifest']), old_score),
                                     lambda row: row['score']['score'])
                      for label, score in stages.items() if label != 'old'}
        json.dump(dict(stages=stages, comparisons=comparisons, contract=contracted), out)
        for label, comparison in comparisons.items():
            print(label, comparison['categories'], flush=True)


if __name__ == '__main__':
    main()
