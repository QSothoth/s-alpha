"""Default-off replay, pinned feature reuse, and real prefix/financing checks."""
import argparse
import mmap
import os
from pathlib import Path
import resource
import sys

import numpy as np

from studies.martin_luk import rflow_coverage as C
from studies.martin_luk.flow import r033_diagnose as D
from studies.martin_luk.flow.r029_verify import events

R, OUT = D.R, D.FLOW / 'rounds/R033_COVERAGE'
ROUND = D.FLOW / 'rounds/R033'


def setup():
    directory, snap = D.Q.D.inputs()
    cfg = R.profile.load(D.FLOW, selection_only=True)
    pins = R.P.read(D.OUT / 'diagnosis.json')['checks']['frozen_inputs']
    D.Q.D.OUT = OUT
    D.Q.D.guard(directory)
    for name, digest in pins.items():
        assert R.B.sha(directory/name) == digest
    return directory, snap, cfg, pins


def preflight():
    _, snap, cfg, pins = setup()
    A = R.E.market(snap)
    for name in ('v5', 'H4'):
        D.Q.replay(A, snap, cfg, name)
        print('Default-off exact replay', name, flush=True)
    R.write(OUT / 'preflight.json', dict(default_off_v5_H4_exact=True, frozen_inputs=pins,
        engine_sha256=R.B.sha(R.wf05_engine.simulate.__code__.co_filename), holdout_used=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def prepare():
    source, target = D.FEATURES.parent, ROUND / 'work'
    target.mkdir(exist_ok=True)
    pin = R.P.read(source / 'likelihood-features.json')
    assert R.B.sha(source / 'likelihood-features.npy') == pin['sha256']
    assert R.B.sha(D.L.__file__) == pin['code']
    for name in ('likelihood-features.npy', 'likelihood-features.json'):
        if not (target/name).exists():
            os.link(source/name, target/name)
        assert (target/name).samefile(source/name)
    print('Pinned read-only feature links ready', flush=True)


def selected(A, snap, cube, plan, mode, base):
    if mode in C.MODES:
        native = {snap['calendar'][int(k)]: v for k, v in snap['picks'].items() if int(k) < len(snap['calendar'])}
        book, _, _, _ = R.wf02_joint.build(A, native, base)
        return C.select(cube, A, plan['preference_likelihood'], mode, book)
    return D.L.select(cube, snap['calendar'], list(map(str, A['codes'])), plan['preference_likelihood'], mode)


class CapitalObserver:
    def __init__(self):
        self.pending, self.entries, self.adds = {}, 0, 0

    def __call__(self, frame, event, arg):
        if frame.f_code.co_filename != R.wf05_engine.simulate.__code__.co_filename:
            return
        name, v = frame.f_code.co_name, frame.f_locals
        if name == 'open_pos' and event == 'return' and arg:
            assert v['entry_gross'] == 1.
            assert v['val'] <= v['room'] + 1e-10
            self.entries += 1
        if name != 'add_pos':
            return
        if event == 'call':
            q, price, d, rules = v['q'], v['price'], v['d'], v['rules']
            self.pending[id(frame)] = (q, len(q.executions),
                q.cash+q.size*price*(1-rules.sell_cost), d)
        elif event == 'return':
            q, n, pnl, d = self.pending.pop(id(frame))
            if len(q.executions) > n and q.executions[-1]['action'] == 'add':
                eq = v['cash']+v['value'](d)
                if v['gross'](d) > eq + 1e-9:
                    assert pnl > 0
                self.adds += 1


def verify():
    # Guard permits the one pinned R028 cube as well as the prepared selection arrays.
    directory, snap = D.Q.D.inputs()
    cfg = R.profile.load(D.FLOW, selection_only=True)
    pins = R.P.read(D.OUT / 'diagnosis.json')['checks']['frozen_inputs']
    D.OUT = OUT
    D.guard(directory)
    plan, result = (R.P.read(ROUND / n) for n in ('plan.json', 'result.json'))
    assert result['holdout'] is None
    cube = np.load(D.FEATURES, mmap_mode='r')
    assert R.B.sha(D.FEATURES) == R.P.read(D.FEATURES.with_suffix('.json'))['sha256']
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    prefixes, allocations = [], {}
    for name, change in plan['candidates'].items():
        chosen = R.P.read(ROUND / f'work/selection-picks-{name}.json')['picks']
        account = R.P.read(ROUND / f'work/selection-account-{name}.json')['candidate']
        for cut in ('2024-09-30', '2025-09-30', '2025-12-31'):
            stop = snap['calendar'].index(cut)+1
            short = dict(snap, **{k: snap[k][:stop] for k in ('calendar', 'counts', 'qqq')}, end=cut)
            short['picks'] = {k: v for k, v in snap['picks'].items() if int(k) < stop}
            short['qqq_ohlcv'] = {k: v[:stop] if isinstance(v, list) else v for k, v in snap['qqq_ohlcv'].items()}
            A = R.E.market(short)
            picks = selected(A, short, cube[:stop], plan, change['selection']['likelihood'], base)
            assert picks == {k: v for k, v in chosen.items() if int(k) < stop}
            cube._mmap.madvise(mmap.MADV_DONTNEED)
            actual = {short['calendar'][int(k)]: v for k, v in picks.items()}
            A['_focus_picks'] = actual
            book, metadata = D.L.entry_book(A, actual, base)
            rules = R.capital.candidate_rules(R.E.configured_rules(base, change), cfg['capital'], 'L2.8')
            if snap.get('short_mode'):
                book, rules = R.rflow_shorts.build(A, short['panel'], book, rules, snap['short_mode'], max_daily=snap.get('short_daily_limit', 1))
            observer = CapitalObserver() if rules.winner_only_leverage else None
            sys.setprofile(observer)
            try:
                replay, _ = R.E.simulate(A, book, rules, metadata, cut)
            finally:
                sys.setprofile(None)
            assert not list(D.Q.differences(events(replay, cut), events(account, cut))), (name, cut)
            np.testing.assert_allclose(replay['curve']['equity'],
                [v for d, v in zip(account['curve']['days'], account['curve']['equity']) if d <= cut], rtol=1e-8, atol=1e-9)
            if observer:
                allocations[name+'/'+cut] = dict(entries=observer.entries, adds=observer.adds,
                    new_entries_l1_capacity=True, borrowed_adds_profitable=True)
            prefixes.append([name, cut])
            print('Real nomination and execution prefix passed', name, cut, flush=True)
            del A, book, replay
        if name == 'P':
            low = R.P.read(ROUND / 'work/report-account-P-L1.json')['account']
            assert not list(D.Q.differences(low, D.Q.S.load('H4', 'L1')['account']))
    for path, digest in pins.items():
        assert R.B.sha(directory/path) == digest
    R.write(OUT / 'independent_checks.json', dict(prefixes=prefixes, allocations=allocations,
        P_L1_identical_H4=True, frozen_inputs=pins, holdout_used=False, independent_g1=list(result['g1']),
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('preflight', 'prepare', 'verify'))
    {'preflight': preflight, 'prepare': prepare, 'verify': verify}[parser.parse_args().action]()
