"""Replay four paired accounts per frozen case and seal one case at a time."""

import argparse
import gzip
from itertools import product
import json
import os
from pathlib import Path
import resource
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import METRICS as BASE_METRICS, compare_rows, taste

from .attribution import attribution, segment_days
from .execution import Policy, replay_functions
from .inputs import BASE_ACCOUNTS, BASE_DIR, OUT, ROOT, controls, ea, prepare
from .signals import BASE, CANDIDATES, Drawdown, SALE_REASONS

ARMS = BASE, *CANDIDATES
LEVELS, SEEDS, YEARS = ea.LEVELS, ea.SEEDS, ea.YEARS
METRICS = {**BASE_METRICS, **{
    name: (lambda row, key=name: row['attribution'][key])
    for name in ('inside', 'outside', 'post_peak', 'finance', 'nov_dec_pp', 'nov_dec', 'half_2025')
}}


def hard_lines(row):
    annual = row['summary']['annual']
    return dict(win=all(annual[y]['win'] is not None and annual[y]['win'] <= .35 for y in YEARS),
                entries=all(annual[y]['entries'] >= 52 for y in YEARS),
                simultaneous=row['max_holdings'] <= 15,
                position=row['realized']['max_active'] <= .30+1e-10,
                new=row['max_daily'] <= 5,
                profitable=row['summary']['compound'] >= 0)


def main(out):
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    signal_path = out/'signal-manifest.json'
    seal = ea.reading(signal_path)
    assert seal['ledgers'] == 22 and all(ea.Q.sha(path) == sha for path, sha in seal['files'].items())
    context, stages, panel, features, flags, original = prepare(out)
    assert seal['pins'] == original['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    days = context['days']
    _, below = market_inputs(days)
    prefs = ea.Preferences(context)
    hints, roster = ea.scope(context)
    spans = segment_days(context)
    dates = [d for d, day in enumerate(days) if ea.PERIOD[0] <= day <= ea.PERIOD[1]]
    inputs = [*sorted(ROOT.glob('*.py')), ROOT/'PREREG_CN.md', signal_path,
              BASE_ACCOUNTS, BASE_DIR/'manifest.json', Path(ea.system.__file__),
              *[ea.ROOT/name for name in ('run.py', 'engine.py', 'signals.py')],
              Path(ea.system.__file__).parent/'contract'/'manifest.py',
              BASE_ACCOUNTS.parent.parent/'task-e2e5-topexit.md']
    hashes = {str(path): ea.Q.sha(path) for path in inputs}
    fingerprint = ea.Q.digest(hashes)
    archived = controls()
    (control_sim, control_run), (candidate_sim, candidate_run) = replay_functions()
    count = 0
    with (out/'accounts.jsonl').open('x', encoding='utf-8') as accounts, gzip.open(
            out/'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers:
        for pool in ('L0', 'N1', 'full'):
            book, counts = ea.build_book(panel, features, stages, context['regime_cache'], dates, original['limits'],
                                         hints=hints if pool == 'L0' else None, roster=roster if pool == 'N1' else None)
            for seed, level in product(SEEDS if pool == 'full' else (0,), LEVELS):
                key = pool, level, seed
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == original['masks'][str(seed)] == archived[key]['mask_sha256']
                case = dict(arm='E-a', fold='pooled', delayed=False, pool=pool, leverage=level, seed=seed)
                for arm in ARMS:
                    gate = Gate(BASE, days, below)
                    policy = None if arm == BASE else Policy(arm, context, flags)
                    simulate = policy.binding(candidate_sim, panel, features) if policy else control_sim
                    runner = candidate_run if policy else control_run
                    with patch.object(ea, 'SALE_REASONS', ea.SALE_REASONS | SALE_REASONS):
                        row, ledger = runner(context, panel, features, book, counts, prefs.values[0],
                                             simulate, case, mask, fingerprint, gate=gate)
                    row['arm'] = ledger['arm'] = arm
                    ledger['gate'] = list(gate.trace.values())
                    row['manifest'] = dict(row['manifest'], tool='E2E5')
                    row['hard'] = hard_lines(row)
                    row['attribution'] = attribution(ledger, row, panel, context, spans)
                    if pool == 'full':
                        row['taste'] = taste(ledger, features, context)
                    if policy:
                        row['policy'] = policy.audit(ledger, panel, context)
                        if arm == 'T-D':
                            drawdown = Drawdown(ledger['curve']['days'])
                            equity = ledger['curve']['equity']
                            assert row['policy']['active_days'] == [
                                day for i, day in enumerate(ledger['curve']['days'])
                                if drawdown.close(equity[:i+1])[0]]
                        row['vs_ridx'] = compare_rows(row, reference, METRICS)
                        assert (row['vs_ridx']['v4']['delta'] is not None) == (pool == 'full')
                    else:
                        old = archived[key]
                        assert ledger['sha256'] == old['ledger_sha256'], key
                        assert row['summary'] == old['summary'], key
                        compatible = compare_rows(row, old, BASE_METRICS)
                        assert compatible['v4']['delta'] == (0. if pool == 'full' else None)
                        reference = row
                    for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                        ledger.pop(field, None)
                    ea.dn.write_row(accounts, row)
                    ea.dn.write_row(ledgers, ledger)
                    count += 1
                    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
                    assert rss <= 850
                    print(f'{count} {pool} {level} {seed} {arm} v4={row["summary"]["v4"]:.2f} '
                          f'post_peak={row["attribution"]["post_peak"]:+.2%} RSS={rss:.1f} MiB', flush=True)
    assert count == 104
    (out/'manifest.json').write_text(json.dumps(dict(count=count, fingerprint=fingerprint, sources=hashes,
        masks=original['masks'], pins=context['pins'], benchmarks=original['benchmarks'],
        outputs={name: ea.Q.sha(out/name) for name in ('accounts.jsonl', 'ledgers.jsonl.gz')},
        peak_rss_mib=rss), ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, default=OUT)
    main(parser.parse_args().out)
