"""Real frozen-list, baseline-account and truncated execution checks for R031."""
import argparse
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk import rflow_lookalikes as K
from studies.martin_luk.flow import r031_diagnose as Q, r030_scale as S
from studies.martin_luk.flow.flowfix_20261113 import differences
from studies.martin_luk.flow.r029_verify import events

R = Q.D.R


def preflight():
    directory, snap = Q.D.inputs()
    cfg = R.profile.load(Q.P.FLOW, selection_only=True)
    Q.guard(directory)
    frozen = Q.P.read(Q.P.FLOW / 'rounds/R028/verification.json')['frozen_inputs']
    for name, digest in frozen.items():
        assert Q.P.sha(directory / name) == digest, name
    cube = K.L.build_features(snap, Q.P.FLOW / 'rounds/R028/work')
    raw = np.load(Q.P.WORK / 'features.npy', mmap_mode='r')
    for d in range(len(snap['calendar'])):
        for name in ('drawdown20_adr', 'close_pos'):
            np.testing.assert_allclose(cube[d, :, K.L.FI[name]], raw[d, :, Q.P.FI[name]],
                                       rtol=2e-6, atol=1e-6, equal_nan=True)
        Q.P.release(cube, raw)
    codes = list(map(str, np.load(Path(snap['panel']) / 'codes.npy')))
    models = Q.P.read(Q.P.FLOW / 'rounds/R028/parameters.json')['models']
    for mode in K.L.MODES:
        actual = K.select(cube, snap['calendar'], codes, models, mode)
        expected = Q.P.read(Q.P.FLOW / f'rounds/R028/work/selection-picks-{mode}.json')['picks']
        assert actual == expected, mode
        Q.P.release(cube)
    del cube, raw
    A = R.E.market(snap)
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    h4 = Q.P.read(Q.P.FLOW / 'rounds/R029/plan.json')['candidates']['H4']
    for label in ('v5', 'H4'):
        selected = snap['picks'] if label == 'v5' else Q.P.read(Q.P.FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
        picks = {snap['calendar'][int(k)]: v for k, v in selected.items()}
        if label == 'v5':
            book, _, rules, metadata = R.wf02_joint.build(A, picks, base)
        else:
            book, metadata = K.L.entry_book(A, picks, base)
            rules = R.E.configured_rules(base, h4)
        rules = R.capital.candidate_rules(rules, cfg['capital'], 'L2.8')
        A['_focus_picks'] = picks
        if snap.get('short_mode'):
            book, rules = R.rflow_shorts.build(A, snap['panel'], book, rules, snap['short_mode'], max_daily=snap.get('short_daily_limit', 1))
        account, _ = R.E.simulate(A, book, rules, metadata, snap['end'])
        expected = S.load(label, 'L2.8')['account']
        assert not list(differences(account, expected)), label
        print('Full baseline replay unchanged', label, flush=True)
    Q.write('preflight.json', dict(all_four_original_lists_match=True, v5_and_H4_full_replays_match=True,
        added_features_match_all_2581616_stock_days=True, frozen_inputs=len(frozen),
        source_code={str(Path(m.__file__).relative_to(Q.P.ROOT)): Q.P.sha(m.__file__) for m in (K, K.L, R.E)},
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, holdout_used=False))


def verify():
    out = Q.P.FLOW / 'rounds/R030'
    plan = Q.P.read(out / 'plan.json')
    expanded = Q.P.read(out / 'work/plan-expanded.json')
    directory = Path(expanded['_rflow']['inputs'])
    snap = Q.P.read(directory / 'selection-inputs.json')
    cfg = R.profile.load(Q.P.FLOW, selection_only=True)
    assert snap['end'] == '2025-12-31'
    result = Q.P.read(out / 'result.json')
    assert result['holdout'] is None
    for name, digest in Q.P.read(Q.P.FLOW / 'rounds/R028/verification.json')['frozen_inputs'].items():
        assert Q.P.sha(directory / name) == digest, name
    cube = K.L.build_features(snap, out / 'work')
    Q.guard(directory)
    codes = list(map(str, np.load(Path(snap['panel']) / 'codes.npy')))
    baselines = {lev: S.load('v5', lev)['account'] for lev in ('L1', 'L2', 'L2.8')}
    prefixes = []
    for name, change in plan['candidates'].items():
        selected = Q.P.read(out / f'work/selection-picks-{name}.json')['picks']
        rebuilt = K.select(cube, snap['calendar'], codes, plan['preference_likelihood'], name,
                           preferences=plan['lookalike_preferences'])
        assert rebuilt == selected, name
        Q.P.release(cube)
        saved = Q.P.read(out / f'work/selection-account-{name}.json')
        assert not list(differences(saved['baseline'], baselines['L2.8']))
        account = saved['candidate']
        for cut in ('2024-09-30', '2025-09-30'):
            stop = snap['calendar'].index(cut) + 1
            chosen = K.select(cube[:stop], snap['calendar'][:stop], codes, plan['preference_likelihood'], name,
                              preferences=plan['lookalike_preferences'])
            assert chosen == {k: v for k, v in selected.items() if int(k) < stop}, (name, cut)
            Q.P.release(cube)
            prefix = dict(snap, **{k: snap[k][:stop] for k in ('calendar', 'counts', 'qqq')}, end=cut)
            prefix['picks'] = chosen
            prefix['qqq_ohlcv'] = {k: v[:stop] if isinstance(v, list) else v for k, v in snap['qqq_ohlcv'].items()}
            A = R.E.market(prefix)
            picks = {snap['calendar'][int(k)]: v for k, v in chosen.items()}
            A['_focus_picks'] = picks
            base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
            rules = R.capital.candidate_rules(R.E.configured_rules(base, change), cfg['capital'], 'L2.8')
            book, metadata = K.L.entry_book(A, picks, rules)
            if snap.get('short_mode'):
                book, rules = R.rflow_shorts.build(A, snap['panel'], book, rules, snap['short_mode'], max_daily=snap.get('short_daily_limit', 1))
            replay, _ = R.E.simulate(A, book, rules, metadata, cut)
            assert not list(differences(events(replay, cut), events(account, cut))), (name, cut)
            np.testing.assert_allclose(replay['curve']['equity'],
                [v for d, v in zip(account['curve']['days'], account['curve']['equity']) if d <= cut], rtol=1e-8, atol=1e-9)
            prefixes.append([name, cut])
            print('Real list and execution prefix passed', name, cut, flush=True)
            del A, book, replay
    Q.write('independent_checks.json', dict(formal_round=out.name, sources_unchanged=True,
        full_candidate_lists_rebuilt=True, baseline_accounts_match=True, real_prefixes=prefixes,
        holdout_used=False, independent_g1=list(result['g1']),
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('preflight', 'verify'))
    args = parser.parse_args()
    (preflight if args.action == 'preflight' else verify)()
