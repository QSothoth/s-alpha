"""Frozen-account replay and real daily-bar prefix checks for R032."""
import argparse
import os
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk.flow import r032_loss as Q
from studies.martin_luk.flow.r029_verify import events

R, OUT = Q.R, Q.OUT
ROUND = Q.D.FLOW / 'rounds/R032'


def prepare():
    source = Q.D.FLOW / 'rounds/R028/work'
    target = ROUND / 'work'
    target.mkdir(exist_ok=True)
    pin = R.P.read(source / 'likelihood-features.json')
    assert R.B.sha(source / 'likelihood-features.npy') == pin['sha256']
    assert R.B.sha(Q.D.L.__file__) == pin['code']
    for name in ('likelihood-features.npy', 'likelihood-features.json'):
        if not (target / name).exists():
            os.link(source / name, target / name)
        assert (target / name).samefile(source / name)
    print('Verified R028 feature hard links ready before run', flush=True)


def setup():
    directory, snap = Q.D.inputs()
    cfg = R.profile.load(Q.D.FLOW, selection_only=True)
    Q.D.OUT = OUT
    Q.D.guard(directory)
    pins = R.P.read(Q.D.OLD / 'verification.json')['frozen_inputs']
    for name, digest in pins.items():
        assert R.B.sha(directory / name) == digest, name
    return snap, cfg, pins


def preflight():
    snap, cfg, pins = setup()
    A = R.E.market(snap)
    for label in ('v5', 'H4'):
        Q.replay(A, snap, cfg, label)
        print('Default-off exact replay', label, flush=True)
    Q.write('preflight.json', dict(v5_H4_exact=True, frozen_inputs=pins, holdout_used=False,
        engine_sha256=R.B.sha(R.wf05_engine.simulate.__code__.co_filename),
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def verify():
    snap, cfg, pins = setup()
    plan = R.P.read(ROUND / 'plan.json')
    expected = R.P.read(Q.D.FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
    assert plan['preference_likelihood'] == R.P.read(Q.D.FLOW / 'rounds/R029/plan.json')['preference_likelihood']
    result = R.P.read(ROUND / 'result.json')
    assert result['holdout'] is None
    checks, prefixes = {}, []
    for name, change in plan['candidates'].items():
        selected = R.P.read(ROUND / f'work/selection-picks-{name}.json')['picks']
        assert selected == expected, name
        account = R.P.read(ROUND / f'work/selection-account-{name}.json')['candidate']
        bounded = gaps = 0
        if change['trade'].get('added_risk_1r'):
            for trade in account['trades']:
                if trade['side'] < 0:
                    continue
                unit = trade['executions'][0]['shares'] * (trade['fill']-trade['stop'])
                added = [e for e in trade['executions'] if e['action'] == 'add']
                for e in added:
                    assert e['risk_at_stop'] <= unit + 1e-10, (name, trade['code'], e)
                    bounded += 1
                if added and trade['why'] != 'gap_stop':
                    assert trade['r'] >= -1.00001, (name, trade)
                if added and trade['why'] == 'gap_stop' and trade['r'] < -1:
                    gaps += 1
        checks[name] = dict(H4_lists_match=True, actual_adds_bounded=bounded, added_gap_overshoots=gaps)
        for cut in ('2024-09-30', '2025-09-30'):
            stop = snap['calendar'].index(cut)+1
            prefix = dict(snap, **{k: snap[k][:stop] for k in ('calendar', 'counts', 'qqq')}, end=cut)
            prefix['picks'] = {k: v for k, v in selected.items() if int(k) < stop}
            prefix['qqq_ohlcv'] = {k: v[:stop] if isinstance(v, list) else v for k, v in snap['qqq_ohlcv'].items()}
            A = R.E.market(prefix)
            picks = {snap['calendar'][int(k)]: v for k, v in prefix['picks'].items()}
            A['_focus_picks'] = picks
            rules = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
            rules = R.capital.candidate_rules(R.E.configured_rules(rules, change), cfg['capital'], 'L2.8')
            book, metadata = Q.D.L.entry_book(A, picks, rules)
            if snap.get('short_mode'):
                book, rules = R.rflow_shorts.build(A, snap['panel'], book, rules, snap['short_mode'], max_daily=snap.get('short_daily_limit', 1))
            replay, _ = R.E.simulate(A, book, rules, metadata, cut)
            assert not list(Q.differences(events(replay, cut), events(account, cut))), (name, cut)
            np.testing.assert_allclose(replay['curve']['equity'],
                [v for d, v in zip(account['curve']['days'], account['curve']['equity']) if d <= cut], rtol=1e-8, atol=1e-9)
            prefixes.append([name, cut])
            print('Real execution prefix passed', name, cut, flush=True)
            del A, book, replay
    Q.write('independent_checks.json', dict(frozen_inputs=pins, candidates=checks,
        prefixes=prefixes, holdout_used=False, independent_g1=list(result['g1']),
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'preflight', 'verify'))
    args = parser.parse_args()
    {'prepare': prepare, 'preflight': preflight, 'verify': verify}[args.action]()
