"""Record the unmodified EX5-C1 decision path."""
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk import wf05_engine
from studies.martin_luk.flow.rounds.EX3 import run as ex3
from studies.martin_luk.flow.rounds.EX5 import run as ex5
from studies.trader_replication.contract import Manifest, Timing

OUT = Path('/root/replication-jobs/ex6')
ex2, ex1, dn, dk2, H = ex5.ex2, ex5.ex1, ex5.dn, ex5.dk2, ex5.H


def replay(context, theta, history, source, leverage, seed=0, mask=None):
    traces = {}
    invalid_stops = []
    original_engine = wf05_engine.simulate
    original_replay = dn.evaluator.simulate

    def engine(*args, **kwargs):
        track = kwargs['track']
        track['capital_trace'] = []
        result = original_engine(*args, **kwargs)
        traces.update({key: track[key] for key in ('capital_trace', 'gross', 'open', 'new')})
        return result

    def with_stop_trace(A, *args, **kwargs):
        original_order = dn.long_order

        def trace_order(panel, d, order, *order_args, **order_kwargs):
            translated = original_order(panel, d, order, *order_args, **order_kwargs)
            if translated is None:
                _, j, side, *_ = order
                invalid_stops.append(dict(code=str(panel['codes'][j]), day=str(panel['days'][d]),
                                          side=side, kind=order[5], reason='invalid_structure_stop'))
            return translated

        with patch.object(dn, 'long_order', trace_order):
            return original_replay(A, *args, **kwargs)

    with (patch.object(wf05_engine, 'simulate', engine),
          patch.object(dn.evaluator, 'simulate', with_stop_trace)):
        row, ledger = ex5.replay_with_rules(
            lambda: ex2.level_zero(context, theta, ex5.BASE, seed, mask, leverage, source, history), 'C1')
    manifest = Manifest.from_dict(row['manifest'])
    row['manifest'] = replace(manifest, tool='EX6',
                              timing=Timing(paths=(*manifest.timing.paths, ex3.PROOF_PATH))).to_dict()
    row['arm'] = ledger['arm'] = 'C1'
    ledger.update(traces, invalid_stops=invalid_stops)
    return row, dn.evaluator.D.clean(ledger)


def collect():
    ex5.resources(OUT)
    q = H.J.Q
    known = ex3.seed_rows(ex5.OUT)
    old = ex3.seed_rows(ex1.OUT)
    upstream = ex1.read(ex1.OUT/'results.json')
    original = ex1.read(ex5.OUT/'results.json')
    context = dk2.open_selection()
    assert context['pins'] == original['pins'] == upstream['pins']
    assert context['snap']['end'] == '2025-12-31'
    paths = set(original['sources']) | {str(Path(__file__).relative_to(Path.cwd())),
                                        str(Path(__file__).with_name('test_timing.py').relative_to(Path.cwd()))}
    sources = {p: q.sha(p) for p in sorted(paths)}
    source = q.digest(sources)
    theta = H.config(upstream['config'])
    baselines = {}
    for leverage in ex2.LEVERAGES:
        row, ledger = replay(context, theta, old[ex2.OLD, 'L0', leverage], source, leverage)
        reference = known['C1', 'L0', leverage]
        for key in ('ledger_sha256', 'score', 'captures', 'annual', 'settings', 'capital', 'periods', 'proof'):
            assert q.digest(row[key]) == q.digest(reference[key]), (leverage, key)
        assert q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256']
        baselines[leverage] = dict(row=row, ledger=ledger, comparison=ex5.compare_diagnostic(row, reference))
        print(leverage, row['score']['score'], row['annual']['2025']['return'],
              f'{ex5.resources(OUT):.1f} MiB', flush=True)
    return dict(baselines=baselines, pins=context['pins'], sources=sources,
                fingerprint=source, rss_mib=ex5.resources(OUT))


if __name__ == '__main__':
    with (OUT/'baseline.json').open('x') as out:
        dn.write_row(out, collect())
