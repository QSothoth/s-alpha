"""Replay the EX15 first-proof hypothesis on the frozen R05 entry path."""
from dataclasses import replace
import gzip
import inspect
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow.rounds.EX13.run import entry_code, mask_for
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest

from .measure import OUT, PIN, Q, SEGMENTS, accounts, allowed, pf0, r05, saved_rows, select

ROOT = Path(__file__).resolve().parent
MEASUREMENT = OUT / 'measurement.json'
MEASUREMENT_SHA256 = '1877ec01ed6b1b24b6039d867c02a8b8005861e83d85494987db37556dc00b8e'
ARMS = ('P2', 'P2+JS1')
EX10, ex5, ex1, dn = r05.ex10, r05.ex5, r05.ex1, r05.dn


class StockStages:
    def __init__(self):
        self.close = None
        self.states = {}

    def __call__(self, panel, d, j):
        close = panel['close']
        if self.close is not close:
            self.close = close
            self.states.clear()
        if j not in self.states:
            self.states[j] = pf0.states(pf0.stage(close[:, j], panel['high'][:, j], panel['low'][:, j])[0])
        return allowed(self.states[j][d])


def first_proof_engine(gated):
    # The original engine keeps both the admission calculation and the proof
    # conditions inside simulate. Replace only the first proof and reuse R05's
    # sealed admission function, which disables the pool cap.
    lines, first = inspect.getsourcelines(system.simulate)
    source = '\n' * (first - 1) + ''.join(lines)
    guard = '''            threshold = q.fill + multiple*(q.fill-q.stop0)
            if stage > len(daily_proof.targets):
                status = 'stages_complete'
            elif not c[d, j] >= threshold:
                status = 'confirmation_r'
            elif not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
'''
    revised = '''            threshold = q.fill if stage == 1 else q.fill + multiple*(q.fill-q.stop0)
            if stage > len(daily_proof.targets):
                status = 'stages_complete'
            elif stage == 1 and not c[d, j] > threshold:
                status = 'confirmation_price'
            elif stage == 1 and gated and not stock_allowed(px, d, j):
                status = 'confirmation_stage'
            elif stage > 1 and not c[d, j] >= threshold:
                status = 'confirmation_r'
            elif stage > 1 and not c[d, j] > ema[proof_ema][d, j]:
                status = 'confirmation_ema'
'''
    assert source.count(guard) == 1
    namespace = {**vars(system), 'gated': gated, 'stock_allowed': StockStages()}
    exec(compile(source.replace(guard, revised), system.__file__, 'exec'), namespace)
    engine = namespace['simulate']
    original = entry_code(engine)
    no_pool = entry_code(r05.entry_engine('R05'))
    assert (original.co_freevars, original.co_cellvars) == (no_pool.co_freevars, no_pool.co_cellvars)
    engine.__code__ = engine.__code__.replace(co_consts=tuple(
        no_pool if c is original else c for c in engine.__code__.co_consts))
    return engine


def run(runs, ledgers):
    history = saved_rows()
    assert set(history) == set(r05.PAIRS)
    assert Q.sha(MEASUREMENT) == MEASUREMENT_SHA256
    measurement = ex1.read(MEASUREMENT)
    assert measurement['selected'] == select(measurement['summary']) == ARMS[0]
    for path, digest in measurement['inputs'].items():
        assert Q.sha(path) == digest, path
    base = ex1.read(PIN)
    masks = base['mask_sha256']
    assert len(set(masks.values())) == 11
    sources = set(base['sources']) | {
        str(path.relative_to(Path.cwd())) for path in
        (ROOT / 'run.py', ROOT / 'measure.py', ROOT / 'PREREG_CN.md', ROOT / 'SELECTION_CN.md',
         Path(pf0.__file__), Path(pf0.js_regime.__file__))}
    hashes = {path: Q.sha(path) for path in sorted(sources)}
    fingerprint = Q.digest(hashes)
    book = accounts.Accounts()
    assert book.context['pins'] == base['pins'] == measurement['pins']
    shape = book.context['A']['close'].shape
    Q.OUT = OUT
    engines = {arm: first_proof_engine(arm.endswith('+JS1')) for arm in ARMS}
    mask_seed, mask, count = None, None, 0
    with patch.object(EX10, 'TARGETS', dict.fromkeys(ARMS)):
        for pool, levy, seed in r05.PAIRS:
            if pool == 'full' and book.full is None:
                book.full = accounts.dk2.prepare(book.context, None, saved_bands=book.upstream['bands'])[:2]
            digest = masks[str(seed)]
            if seed != mask_seed:
                mask = mask_for(shape, seed, digest)
                mask_seed = seed
            reference = history[pool, levy, seed]
            assert reference['mask_sha256'] == digest
            for arm, engine in engines.items():
                row, ledger = EX10.replay(book, arm, pool, levy, seed, mask, fingerprint, engine)
                manifest = replace(Manifest.from_dict(row['manifest']), tool='EX15')
                for field in ('settings', 'exit_rule', 'proof_policy', 'config'):
                    assert Q.digest(row.get(field)) == Q.digest(reference.get(field)), (arm, field)
                row.update(manifest=manifest.to_dict(), mask_sha256=digest,
                           opening_pool_cap=None, rss_mib=ex5.resources(OUT))
                comparison = ex1.compare_row(row, reference)
                assert (comparison['delta'] is None) == (pool == 'L0'), comparison
                row['comparison'] = comparison
                dn.write_row(runs, row)
                dn.write_row(ledgers, ledger)
                count += 1
                print(arm, pool, levy, seed, f'{comparison["candidate"]:.6f}',
                      f'{row["periods"]["cumulative"]:+.2%}', f'{row["rss_mib"]:.1f} MiB', flush=True)
    assert count == 48
    return dict(count=count, reused=len(history), pins=book.context['pins'], mask_sha256=masks,
                fingerprint=fingerprint, sources=hashes, measurement_sha256=MEASUREMENT_SHA256,
                rss_mib=ex5.resources(OUT))


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'runs.jsonl').open('x') as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        manifest = run(runs, ledgers)
    with (OUT/'run_manifest.json').open('x') as stream:
        dn.write_row(stream, manifest)
