"""Replay only qualified queues on the frozen E8-c account policy."""

from contextlib import ExitStack
import csv
import gzip
from itertools import product
import os
from pathlib import Path
import shutil
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E2 import gate as original_gate
from studies.martin_luk.flow.rounds.E2E9 import run as previous

from .preflight import GATE_SEGMENTS, OUT, PREFLIGHT, ROOT, choices, ea
from .queue import BASE, Ranking, measures

ACCOUNTS, LEDGERS, REJECTIONS, SEGMENTS = previous.ACCOUNTS, previous.LEDGERS, previous.REJECTIONS, previous.SEGMENTS
OUTPUTS = ACCOUNTS, LEDGERS, REJECTIONS, SEGMENTS
LEVELS = ea.LEVELS
METRICS = {**previous.METRICS, 'holdings': lambda row: row['likeness']['concurrent_mean']}
OLD_SORT = """            proposed.sort(key=lambda item: (-logits[signal, item[0]]
                         if np.isfinite(logits[signal, item[0]]) else np.inf, str(codes[item[0]])))"""


def key(row):
    return row['arm'], row['leverage'], row['seed'], row['delayed']


def cases(chosen):
    for seed, level, arm in product(ea.SEEDS, LEVELS, chosen):
        yield arm, level, seed, False
        if seed == 0:
            yield arm, level, seed, True


def controls():
    rows = {previous.case_key(r): r for r in previous.read_rows(ACCOUNTS) if r['leverage'] in LEVELS}
    assert len(rows) == 26
    return rows


def compare(row, refs):
    _, level, seed, delayed = key(row)
    matched = refs[level, seed, 'PF1', delayed]
    results = {BASE: previous.compare_rows(row, matched, METRICS)}
    if delayed:
        results['close'] = previous.compare_rows(row, refs[level, seed, 'PF1', False], METRICS)
    assert all(p['kind'] == 'diagnostic' and p['delta'] is None and p['reasons']
               for group in results.values() for p in group.values())
    return results


def replay_functions():
    adapt = original_gate.adapt

    def with_ranking(function, changes, **bindings):
        if function is ea.orders:
            changes = [*changes, (OLD_SORT, '            logits.sort(proposed, signal, positions)')]
        return adapt(function, changes, **bindings)

    with patch.object(original_gate, 'adapt', with_ranking):
        return previous.replay_functions()[1]


class TaggedWriter:
    def __init__(self, writer, arm):
        self.writer, self.arm = writer, arm

    def writerow(self, row):
        self.writer.writerow(dict(arm=self.arm, **row))


def writer(stack, name):
    opener = gzip.open if name.endswith('.gz') else open
    stream = stack.enter_context(opener(OUT/name, 'xt', newline='', encoding='utf-8'))
    out = csv.DictWriter(stream, ('arm', *previous.HEADERS[name].split()))
    out.writeheader()
    return out


def main():
    started = perf_counter()
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    preflight = ea.reading(OUT/PREFLIGHT)
    assert preflight['chosen'] == choices(preflight['measured'])
    assert ea.Q.sha(OUT/GATE_SEGMENTS) == preflight['segments_sha256']
    assert all(ea.Q.sha(path) == digest for path, digest in preflight['inputs'].items())
    baseline_seal, archived = previous.source_seal()
    refs = controls()
    assert all(refs[k]['ledger_sha256'] == row['ledger_sha256'] and refs[k]['summary'] == row['summary']
               for k, row in archived.items())
    assert baseline_seal['masks'] == preflight['masks']
    hashes = dict(baseline_seal['inputs'], **preflight['inputs'])
    for path in (Path(__file__), OUT/PREFLIGHT, OUT/GATE_SEGMENTS):
        hashes[str(path)] = ea.Q.sha(path)
    fingerprint = ea.Q.digest(hashes)
    trial_cases = tuple(cases(preflight['chosen']))
    if trial_cases:
        run_accounts(trial_cases, preflight, refs, fingerprint)
    rss = previous.pools.peak_rss()
    assert rss < 850
    previous.pools.DUMP(OUT/'manifest.json', dict(inputs=hashes,
        outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS if trial_cases},
        fingerprint=fingerprint, pins=preflight['pins'], masks=preflight['masks'],
        chosen=preflight['chosen'], accounts=len(trial_cases), archived_controls=len(refs),
        seconds=perf_counter()-started, peak_rss_mib=rss))


def run_accounts(trial_cases, preflight, refs, fingerprint):
    context, stages, panel, features, flags, original = previous.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == preflight['pins']
    assert {str(p): ea.Q.sha(p) for p in previous.INDEX_FILES.values()} == original['benchmarks']
    days = context['days']
    _, below = previous.market_inputs(days)
    book = previous.Book({}, {}, {})
    dates = range(context['di'][ea.PERIOD[0]], context['di'][ea.PERIOD[1]]+1)
    for d in dates:
        eligibility = features.eligible(panel, context['regime_cache'], stages.market, d, original['limits'])
        book.add(d, eligibility['watch'], eligibility)
    expected = ea.reading(previous.E8.with_name('e2e7')/'preflight.json')['daily']['R-idx']
    assert {days[d]: counts for d, counts in book.counts.items()} == expected
    logits = ea.Preferences(context).values[0]
    distance, early, fit = measures(panel, features, context)
    assert fit == preflight['fit']
    ranks = {arm: Ranking(arm, np.asarray(context['codes']), distance, logits, early)
             for arm in preflight['chosen']}
    spans = previous.segment_days(context)
    simulate, run_case = replay_functions()
    opening_audit = previous.opening_policy_audit()
    ea.SALE_REASONS = ea.SALE_REASONS | previous.SALE_REASONS
    last_seed = None
    with ExitStack() as stack:
        accounts = stack.enter_context((OUT/ACCOUNTS).open('x', encoding='utf-8'))
        ledgers = stack.enter_context(gzip.open(OUT/LEDGERS, 'xt', compresslevel=3, encoding='utf-8'))
        decisions, segments = (writer(stack, name) for name in (REJECTIONS, SEGMENTS))
        for i, (arm, level, seed, delayed) in enumerate(trial_cases, 1):
            if seed != last_seed:
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == preflight['masks'][str(seed)]
                last_seed = seed
            gate = previous.Gate('R-idx', days, below)
            policy = previous.ScaledPolicy(context, flags, level)
            play = policy.binding(simulate, panel, features)
            track = {}

            def replay(*args, **kwargs):
                result = play(*args, **kwargs)
                track.update(kwargs['track'])
                return result

            case = dict(arm='E-a', fold='pooled', delayed=delayed, pool='full', leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, book.signals, book.counts, ranks[arm],
                                   replay, case, mask, fingerprint, gate=gate)
            row.update(arm=arm, hard=previous.hard_lines(row))
            ledger.update(arm=arm, gate=list(gate.trace.values()))
            row['manifest'] = dict(row['manifest'], tool='E2E10', pool=dict(row['manifest']['pool'], kind='hindsight'))
            row['attribution'] = previous.attribution(ledger, row, panel, context, spans)
            row['taste'] = previous.taste(ledger, features, context)
            row['policy'] = (opening_audit(policy, ledger, panel, context) if delayed
                             else policy.audit(ledger, panel, context))
            assert row['policy']['active_days'] == previous.states(ledger['curve'], level)
            row['comparison'] = compare(row, refs)
            if not delayed:
                row['admission'] = previous.rejections(ledger, book.signals, track['entry_attempts'], mask,
                    panel, features, context, TaggedWriter(decisions, arm), TaggedWriter(segments, arm))
            for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(field, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            rss = previous.pools.peak_rss()
            assert rss < 850
            print(f'{i}/{len(trial_cases)} {key(row)} v4={row["summary"]["v4"]:.2f} RSS={rss:.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
