"""Replay the frozen E8-c accounts and two registered leverage caps offline."""

from contextlib import ExitStack
import csv
from dataclasses import replace
import gzip
from inspect import getsource
import os
from pathlib import Path
import shutil
from textwrap import dedent
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E2.diagnose import INDEX_FILES, market_inputs
from studies.martin_luk.flow.rounds.AD1.engine import substitute
from studies.martin_luk.flow.rounds.E2E2.gate import Gate
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows, taste
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.E2E5.execution import Policy, replay_functions
from studies.martin_luk.flow.rounds.E2E5.run import METRICS, hard_lines
from studies.martin_luk.flow.rounds.E2E5.signals import SALE_REASONS
from studies.martin_luk.flow.rounds.E2E6.pool import Book
from studies.martin_luk.flow.rounds.E2E8.measure import OUT as E8, ea, pools, prepare, states
from studies.martin_luk.flow.rounds.E2E8.policy import ScaledPolicy

from .diagnostics import CAUSES, positions, prior_orders, rejections

ROOT = Path(__file__).resolve().parent
OUT = E8.with_name('e2e9')
TASK = OUT.parent/'task-e2e9-diag.md'
BASE = 'E8-c'
NEW_LEVELS = ('L1.8', 'L2.2')
LEVELS = ('L1', *NEW_LEVELS, 'L2.8')
ACCOUNTS, LEDGERS = 'accounts.jsonl', 'ledgers.jsonl.gz'
ORDERS, REJECTIONS, SEGMENTS, POSITIONS = 'prior-orders.csv.gz', 'rejections.csv.gz', 'segments.csv', 'positions.csv.gz'
OUTPUTS = (ACCOUNTS, LEDGERS, ORDERS, REJECTIONS, SEGMENTS, POSITIONS)
HEADERS = {
    ORDERS: 'day code segment anchor early weak channel fill gap stop close_vs_fill stop_close5 half_left return5 return20',
    REJECTIONS: ('leverage seed day code channel cause raw engine_reason public missed rank positions '
                 'earlier_fills equity gross gross_cap daily_cap'),
    SEGMENTS: 'leverage seed segment overlap signals filled ' + ' '.join(CAUSES),
    POSITIONS: ('leverage seed code entry exit end_mark pnl entry_weight active peak inside_peak first_big '
                'first_big_in_segment inside_weight_days weight_days width proof_lag add_lag add_in_segment '
                'five_fill two_fill five_proof two_proof two_at_proof two_at_add_close add_pnl '
                'first_proof_status five_attempt two_attempt'),
}


class ScaledGate(Gate):
    def start(self, d, trades, rules):
        budget = super().start(d, trades, replace(rules, max_gross=2.8))
        cap = budget.max_gross * (rules.max_gross / 2.8)
        self.trace[d]['max_gross'] = cap
        return replace(budget, max_gross=cap)


def cases():
    for seed in ea.SEEDS:
        for level in LEVELS:
            yield level, seed, 'PF1', False
            if seed == 0 and level in ea.LEVELS:
                yield level, seed, 'code', False
                yield level, seed, 'PF1', True


def case_key(row):
    return tuple(row[k] for k in ('leverage', 'seed', 'sort', 'delayed'))


def read_rows(name):
    return ea.read_rows(OUT/name)


def source_seal():
    seal = ea.reading(E8/'manifest.json')
    for name in (ACCOUNTS, LEDGERS):
        assert ea.Q.sha(E8/name) == seal['outputs'][name], name
    assert all(ea.Q.sha(path) == digest for path, digest in seal['inputs'].items())
    archives = {case_key(row): row for row in ea.read_rows(E8/ACCOUNTS)
                if row['arm'] == BASE and row['pool'] == 'full'}
    seen = set()
    for ledger in ea.read_rows(E8/LEDGERS):
        if ledger['arm'] == BASE and ledger['pool'] == 'full':
            k = case_key(ledger)
            assert k not in seen and ea.Q.digest([ledger['trades'], ledger['curve']]) == archives[k]['ledger_sha256']
            seen.add(k)
    assert len(seen) == 24 and seen == archives.keys()
    return seal, archives


def text_csv(stack, name):
    opener = gzip.open if name.endswith('.gz') else open
    stream = stack.enter_context(opener(OUT/name, 'xt', newline='', encoding='utf-8'))
    writer = csv.DictWriter(stream, HEADERS[name].split())
    writer.writeheader()
    return writer


def opening_policy_audit():
    source = substitute(dedent(getsource(Policy.audit)), 'assert entry < signal < fill',
                        'assert entry <= signal < fill')
    namespace = {}
    exec(compile(source, '<E2E9 open-entry audit>', 'exec'), Policy.audit.__globals__, namespace)
    return namespace['audit']


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    prereg = ROOT/'PREREG_CN.md'
    assert prereg.read_bytes() == (OUT/prereg.name).read_bytes()
    started = perf_counter()
    seal, archives = source_seal()
    inputs = dict(seal['inputs'])
    inputs.update({str(p): ea.Q.sha(p) for p in (TASK, prereg, Path(__file__),
                    ROOT/'diagnostics.py', E8/'manifest.json', E8/ACCOUNTS, E8/LEDGERS)})
    fingerprint = ea.Q.digest(inputs)
    context, stages, panel, features, flags, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins']
    assert {str(p): ea.Q.sha(p) for p in INDEX_FILES.values()} == original['benchmarks']
    days = context['days']
    dates = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    _, below = market_inputs(days)
    book = Book({}, {}, {})
    for d in dates:
        f = features.eligible(panel, context['regime_cache'], stages.market, d, original['limits'])
        book.add(d, f['watch'], f)
    baseline = ea.reading(E8.with_name('e2e7')/'preflight.json')
    assert {days[d]: value for d, value in book.counts.items()} == baseline['daily']['R-idx']
    logits = ea.Preferences(context).values[0]
    ranks = {'PF1': logits, 'code': np.broadcast_to(np.float32(np.nan), logits.shape)}
    spans = segment_days(context)
    _, (simulate, run_case) = replay_functions()
    opening_audit = opening_policy_audit()
    ea.SALE_REASONS |= SALE_REASONS
    previous_seed, mask, mask_hash = None, None, None
    trial_cases = tuple(cases())
    with ExitStack() as stack:
        accounts = stack.enter_context((OUT/ACCOUNTS).open('x', encoding='utf-8'))
        ledgers = stack.enter_context(gzip.open(OUT/LEDGERS, 'xt', compresslevel=3, encoding='utf-8'))
        writers = {name: text_csv(stack, name) for name in HEADERS}
        touches = prior_orders(book, panel, features, context, stages, original['limits'], writers[ORDERS])
        print(f'Prior-high orders measured in {perf_counter()-started:.1f}s', flush=True)
        for i, k in enumerate(trial_cases, 1):
            level, seed, sort, delayed = k
            if seed != previous_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                mask_hash = ea.mask_digest(mask)
                assert mask_hash == seal['masks'][str(seed)]
                previous_seed = seed
            gate = (ScaledGate if level in NEW_LEVELS else Gate)('R-idx', days, below)
            policy = ScaledPolicy(context, flags, level)
            play = policy.binding(simulate, panel, features)
            track = {}

            def replay(*args, **kwargs):
                result = play(*args, **kwargs)
                track.update(kwargs['track'])
                return result

            case = dict(arm='E-a', fold='pooled', delayed=delayed, pool='full', leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, book.signals, book.counts, ranks[sort],
                                   replay, case, mask, fingerprint, gate=gate)
            row.update(arm=BASE, sort=sort, hard=hard_lines(row))
            row['manifest'] = dict(row['manifest'], tool='E2E9', pool=dict(row['manifest']['pool'], kind='hindsight'))
            ledger.update(arm=BASE, sort=sort, gate=list(gate.trace.values()))
            row['attribution'] = attribution(ledger, row, panel, context, spans)
            row['taste'] = taste(ledger, features, context)
            row['policy'] = (opening_audit(policy, ledger, panel, context) if delayed
                             else policy.audit(ledger, panel, context))
            assert row['policy']['active_days'] == states(ledger['curve'], level)
            if k in archives:
                archive = archives[k]
                for field in ('ledger_sha256', 'summary', 'policy', 'likeness', 'attribution', 'capital', 'taste'):
                    assert row[field] == archive[field], (k, field)
                row['archived'] = True
            if k not in archives or sort == 'code':
                ref = archives[level if delayed or sort == 'code' else 'L2.8', seed, 'PF1', False]
                row['comparison'] = compare_rows(row, ref, METRICS)
                assert all(v['kind'] == 'diagnostic' and v['delta'] is None for v in row['comparison'].values())
            if level in ea.LEVELS and sort == 'PF1' and not delayed:
                row['admission'] = rejections(ledger, book.signals, track['entry_attempts'], mask, panel, features,
                                              context, writers[REJECTIONS], writers[SEGMENTS])
                positions(ledger, row, panel, context, spans, track['daily_proofs'], writers[POSITIONS])
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{i}/{len(trial_cases)} {k} v4={row["summary"]["v4"]:.2f} '
                  f'RSS={pools.peak_rss():.1f} MiB', flush=True)
    pools.DUMP(OUT/'manifest.json', dict(inputs=inputs, outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS},
        pins=seal['pins'], masks=seal['masks'], touches=touches, cases=len(trial_cases),
        exact_replays=len(archives), seconds=perf_counter()-started, peak_rss_mib=pools.peak_rss()))


if __name__ == '__main__':
    main()
