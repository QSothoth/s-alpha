"""Three preregistered R039 retry-list candidates, with fixed entry sources."""
from dataclasses import asdict
import argparse
import os
import resource

from studies.martin_luk.flow import r039_ladder as L

X, P, R, OUT = L.X, L.P, L.R, L.OUT
CANDIDATES = dict(R='H4', RS='S', RU='U')
RETENTION = 20


def s_book(A, sources):
    """Reuse frozen R035 S ranks; preserve every original native fill and stop."""
    native, metadata, rules, _ = sources['v5']
    selected = R.P.read(P.FLOW / 'rounds/R035/work/selection-picks-S.json')['picks']
    book, picks = [], {}
    for d, day in enumerate(map(str, A['days'])):
        own = {str(A['codes'][e[1]]): e for e in native[d] if e[2] > 0}
        names = selected.get(str(d), [])
        assert set(names) == set(own), (day, 'S must preserve native trigger membership')
        picks[day] = names
        ordered = []
        for rank, code in enumerate(names):
            e = own[code]
            ordered.append(((0, (rank, *e[0][1][1:])), *e[1:]))
        book.append(ordered + [e for e in native[d] if e[2] < 0])
    return book, metadata, rules, picks


def run():
    A, snap, cfg, pins = X.setup()
    names = set(R.P.read(OUT / 'diagnosis_checks.json')['pool_names'])
    diagnosis = R.P.read(OUT / 'diagnosis.json')
    zero = R.P.read(OUT / 'stage_a.json')['PE']
    paths = ('studies/martin_luk/flow/r039_candidates.py', 'studies/martin_luk/flow/r039_ladder.py',
        'studies/martin_luk/flow/r039_execute.py', 'studies/martin_luk/wf05_engine.py',
        'studies/martin_luk/rflow_evaluator.py',
        'studies/martin_luk/flow/rounds/R035/work/selection-picks-S.json')
    sources_sha = {n: R.B.sha(R.P.ROOT / n) for n in paths}
    evidence, components = {}, {}
    for lev in X.LEVELS:
        sources = L.books(A, snap, cfg, lev)
        sources['S'] = s_book(A, sources)
        assert all(asdict(s[2]) == asdict(sources['H4'][2]) for s in sources.values())
        components[lev] = L.replay('component-S', lev, '2', A, snap, cfg, sources['S'], retry=False)
        for name, source in CANDIDATES.items():
            if source in diagnosis:
                one = diagnosis[source][lev]['1']
                for suffix in ('.json', '-list.json'):
                    target = OUT / f'work/{name}-{lev}-level1{suffix}'
                    if not target.exists():
                        os.link(OUT / f'work/diag-{source}-{lev}-level1{suffix}', target)
            else:
                one = L.replay(name, lev, '1', A, snap, cfg, sources[source], names=names)
            two = L.replay(name, lev, '2', A, snap, cfg, sources[source], retention=RETENTION)
            evidence.setdefault(name, {})[lev] = {'0': zero[lev], '1': one, '2': two}
    assert all(R.B.sha(R.P.ROOT / n) == h for n, h in sources_sha.items())
    P.write('execution.json', evidence)
    P.write('components.json', components)
    P.write('execution_checks.json', dict(frozen_inputs=pins, source_sha256=sources_sha,
        retention=RETENTION, candidates=CANDIDATES,
        credibility_checks=['positive_all_profiles', 'positive_without_top1'],
        fingerprint_restarts=1, g1={}, holdout=None,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('run',))
    globals()[parser.parse_args().action]()
