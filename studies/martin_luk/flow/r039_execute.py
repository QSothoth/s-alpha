"""R039 selection-only execution ladder; oracle inputs stay in diagnostic levels."""
from dataclasses import asdict, replace
import argparse
import gc
import resource

from studies.martin_luk.flow import r038_execute as E

P, R = E.P, E.R
OUT = P.FLOW / 'rounds/R039'
LEVELS = ('L1', 'L2', 'L2.8')


def setup():
    P.OUT = OUT
    return P.setup()


def policy(rules, name):
    rules = P.execution(rules, 'D25')
    return replace(rules, stop_ema_only=True, stop_ema_buffer=.01, probe_ema_priority=True) if name == 'A1' else rules


def save(name, lev, level, market, snap, cfg, rules, book, metadata, gate):
    offered = P.execution_book(market, book, rules, 'D25')
    ac, track = R.E.simulate(market, offered, rules, metadata, snap['end'], close_book_filter=gate)
    resolved = [gate.resolved.get(d, []) for d in range(len(offered))] if gate else offered
    row = P.summarize(market, snap, cfg, ac, rules, resolved)
    row['retry_entries'] = sum(t['kind'] == E.KIND for t in ac['trades'])
    P.write(f'work/{name}-{lev}-level{level}.json', dict(account=ac, rules=asdict(rules)))
    print(name, lev, level, row['score']['score'], row['layers']['annual']['all']['counts']['capture'], flush=True)
    del ac, track
    gc.collect()
    return row


def stage_a():
    A, snap, cfg, pins = setup()
    B = P.with_etf(A)
    rows, digest = P.ledger()
    sources = {n: R.B.sha(R.P.ROOT / n) for n in (
        'studies/martin_luk/flow/r039_execute.py', 'studies/martin_luk/wf05_engine.py',
        'studies/martin_luk/rflow_evaluator.py', 'studies/martin_luk/flow/r038_execute.py')}
    evidence = {}
    for lev in LEVELS:
        rules = P.D.D.configuration(snap, cfg, 'H4', lev)
        native, meta, rules = P.D.D.native_book(A, snap, rules, 'H4')
        B['_focus_picks'] = A['_focus_picks']
        zero, metadata = P.full_book(B, snap, native, meta, rows)
        book = E.retry_book(B, zero, snap['legs'], 'PE')
        for name in ('PE', 'A1'):
            gate = E.RetryFilter(B, snap['legs'], 'PE')
            evidence.setdefault(name, {})[lev] = save(name, lev, '0', B, snap, cfg,
                policy(P.close_short_rules(rules), name), book, metadata, gate)
            if name == 'PE':
                expected = R.P.read(P.FLOW / f'rounds/R038/work/PE-{lev}-level0.json')['account']
                actual = R.P.read(OUT / f'work/PE-{lev}-level0.json')['account']
                assert not list(P.D.D.D.Q.differences(actual, expected))
    assert all(R.B.sha(R.P.ROOT / n) == h for n, h in sources.items())
    P.write('stage_a.json', evidence)
    P.write('stage_a_checks.json', dict(frozen_inputs=pins, selection_ledger_sha256=digest,
        source_sha256=sources, fingerprint_restarts=2, g1={}, holdout=None,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('stage_a',))
    globals()[parser.parse_args().action]()
