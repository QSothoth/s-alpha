"""Run the gated W variants and the prior-high reference on the frozen accounts."""
from dataclasses import replace
import gzip
import os
from pathlib import Path
import shutil
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import taste
from studies.martin_luk.flow.rounds.E2E5 import execution
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy
from studies.martin_luk.flow.rounds.E2E9.run import opening_policy_audit
from studies.martin_luk.flow.rounds.E2E11.measure import closed_returns
from studies.martin_luk.flow.rounds.E2E11.run import ACCOUNTS, LEDGERS, hard_lines, key, pair, states
from studies.martin_luk.flow.rounds.E2E12.run import REFERENCES, controls
from studies.trader_replication.contract import Manifest, Timing

from . import prior
from .preflight import E8, OUT, ea, pools, prepare
from .signals import BASE, PRIOR, build


def cases(chosen):
    for seed in ea.SEEDS:
        for level in ea.LEVELS:
            if seed == 0:
                yield BASE, 'full', level, seed, 'PF1', False
                yield PRIOR, 'full', level, seed, 'PF1', False
            for arm in chosen:
                yield arm, 'full', level, seed, 'PF1', False
                if seed == 0:
                    for pool, sort, delayed, _ in REFERENCES:
                        if pool != 'L0':
                            yield arm, pool, level, seed, sort, delayed


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/name).exists() for name in (ACCOUNTS, LEDGERS, 'manifest.json'))
    gate_path = OUT/'preflight.json'
    preflight = ea.reading(gate_path)
    seal = ea.reading(E8/'manifest.json')
    inputs = dict(seal['inputs'], **preflight['inputs'])
    assert all(ea.Q.sha(p) == digest for p, digest in inputs.items())
    paths = (Path(__file__), Path(prior.__file__), gate_path, E8/'manifest.json', *INDEX_FILES.values())
    inputs.update({str(p): ea.Q.sha(p) for p in paths})
    references = controls()
    fingerprint = ea.Q.digest(inputs)
    context, stages, panel, features, flags, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] == preflight['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    _, below = market_inputs(context['days'])
    period = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    configs = {arm: preflight['configs'][arm] for arm in (BASE, *preflight['chosen'])}
    books, prior_supply, _ = build(context, stages, panel, features, original['limits'], period, configs)
    for arm, book in books.items():
        assert list(book.counts.values()) == [{k: v for k, v in d.items() if k != 'day'}
                                             for d in preflight['daily'][arm]]
    _, roster = ea.scope(context)
    is_main = features.tv20 >= 100_000_000
    names = {arm: book.restrict(roster, is_main) for arm, book in books.items() if arm != BASE}
    del is_main
    preferences = ea.Preferences(context)
    ranks = dict(PF1=preferences.values[0], CY1=preferences.values[1])
    ranks['code'] = np.broadcast_to(np.float32(np.nan), ranks['PF1'].shape)
    spans = segment_days(context)
    _, regular = execution.replay_functions()
    resting = prior.replay_functions()
    delayed_audit = opening_policy_audit()
    ea.SALE_REASONS |= execution.SALE_REASONS | {prior.WEAK_EXIT}
    mains, reproduced = {}, {}
    previous_seed = None
    outputs = (ACCOUNTS, LEDGERS)
    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        for number, k in enumerate(cases(preflight['chosen']), 1):
            arm, pool, level, seed, sort, delayed = k
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == original['masks'][str(seed)] == seal['masks'][str(seed)]
                previous_seed = seed
            policy = (prior.PriorPolicy if arm == PRIOR else ScaledPolicy)(context, flags, level)
            if arm == PRIOR:
                simulate, run_case = resting
                signals, counts = prior_supply
            else:
                simulate, run_case = regular
                book = books[arm] if pool == 'full' else names[arm]
                signals, counts = book.signals, book.counts
            budget = Gate('R-idx', context['days'], below)
            case = dict(arm='E-a', fold='pooled', delayed=delayed, pool=pool, leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, signals, counts, ranks[sort],
                                   policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
            row.update(arm=arm, sort=sort, hard=hard_lines(row))
            ledger.update(arm=arm, sort=sort, gate=list(budget.trace.values()))
            manifest = Manifest.from_dict(row['manifest'])
            timing = manifest.timing
            if arm == PRIOR:
                timing = Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                                       Timing('prior_close', 'prior_close', 'intraday'),
                                       Timing('close', 'prior_close', 'next_open')))
                row['prior_fills'] = prior.audit_fills(ledger, panel, features, context, signals)
            row['manifest'] = replace(manifest, tool='E2E13', pool=dict(manifest.pool, kind='hindsight'),
                                      timing=timing).to_dict()
            row['policy'] = (delayed_audit(policy, ledger, panel, context) if delayed
                             else policy.audit(ledger, panel, context))
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            row['attribution'] = attribution(ledger, row, panel, context, spans)
            row['expectation'] = closed_returns(ledger, spans, context)
            if pool == 'full':
                row['taste'] = taste(ledger, features, context)
            ref = references[BASE, *k[1:]]
            if arm == BASE:
                assert row['ledger_sha256'] == ref['ledger_sha256']
                assert row['summary'] == ref['summary'] and row['expectation'] == ref['expectation']
                reproduced[level] = row['ledger_sha256']
            else:
                row['vs_base'] = pair(row, ref)
                if seed == 0:
                    if pool == 'full' and sort == 'PF1' and not delayed:
                        mains[arm, level] = row
                        if arm != PRIOR:
                            hinted = references[BASE, 'L0', level, 0, 'PF1', False]
                            row['l0'] = pair(hinted, hinted)
                    else:
                        row['vs_main'] = pair(row, mains[arm, level])
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{number} {k}: v4={row["summary"]["v4"]:.2f}, RSS={pools.peak_rss():.1f} MiB', flush=True)
    pools.DUMP(OUT/'manifest.json', dict(inputs=inputs, fingerprint=fingerprint, pins=context['pins'],
        masks=seal['masks'], chosen=preflight['chosen'], reproduced=reproduced, count=number,
        seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss(),
        outputs={name: ea.Q.sha(OUT/name) for name in outputs}))


if __name__ == '__main__':
    main()
