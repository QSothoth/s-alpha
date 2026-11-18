"""Audit the saved account pairs and assemble EX10b's decision metrics."""
from collections import Counter, defaultdict
import gzip
import json
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX10 import verify as audit

from .run import ARM_KEYS, OUT, PAIRS, POOLS, Q, TARGETS, accounts, check_c1, dn, ex1, ex10, reference_rows, resources


def clips(row, ledger):
    target = TARGETS[row['arm']]
    pool_cap = POOLS[row['arm']]
    settings = row['settings']
    buy, sell, gross_cap = (settings[k] for k in ('buy_cost', 'sell_cost', 'max_gross'))
    assert row['opening_pool_cap'] == pool_cap and row['first_target'] == target
    assert settings['max_position'] == .30 and settings['max_new_risk'] == 0.
    assert row['max_daily'] <= settings['max_new_all'] == settings['max_new_long'] == 6
    assert row['max_holdings'] <= settings['max_open'] == 15
    counts = Counter()
    near = accounts.accounting.near
    for order in ledger['sizing_attempts']:
        rooms = order['rooms']
        equity, fill, stop = (order[k] for k in ('equity', 'price', 'stop'))
        width = 1. - stop / fill
        position_cap = .30 if target is None else target
        cap_room = position_cap * equity / (1. + position_cap * buy)
        risk_room = .005 * equity / (width + buy + (1. - width) * sell)
        expected = {'entry_cap': cap_room, 'gross': (gross_cap * equity - order['gross']) / (1. + gross_cap * buy)}
        if target is None:
            expected['entry_risk'] = risk_room
        if pool_cap is None:
            assert 'trial_risk' not in order
        else:
            expected['trial_pool'] = max(0., pool_cap * equity - order['trial_risk']) / width
        assert rooms.keys() == expected.keys()
        for limit, amount in expected.items():
            near(rooms[limit], amount)
        reason = min(rooms, key=rooms.get)
        if order['reason'] == 'filled':
            desired = risk_room if target is None else cap_room
            assert order['amount'] <= desired + 1e-10
            if order['amount'] < desired - equity * 1e-10:
                assert reason in ('entry_cap', 'gross', 'trial_pool')
                counts[f'{reason}_clips'] += 1
        else:
            assert order['reason'] == 'risk_or_gross'
    return {key: counts[key] for key in ('entry_cap_clips', 'gross_clips', 'trial_pool_clips')}


def verify():
    seal = ex1.read(OUT/'run_manifest.json')
    assert Q.digest(seal['sources']) == seal['fingerprint']
    for path, expected in seal['sources'].items():
        assert Q.sha(path) == expected, path
    assert Q.sha(ex10.OUT/'runs.jsonl') == seal['ex10_runs_sha256']
    assert ex1.read(ex10.OUT/'run_manifest.json')['mask_sha256'] == seal['mask_sha256']
    references = reference_rows()
    book = accounts.Accounts()
    Q.OUT = OUT
    assert seal['pins'] == book.context['pins']
    segment_path = OUT.parent/'orc1/results.json'
    oracle = ex1.read(segment_path)
    assert len(oracle['prices']) == 28 and oracle['cutoff'] == '2025-12-31'
    rows, base = {}, {}
    groups = defaultdict(list)
    max_open = 0.
    proof_counts = Counter()
    mask_seed = mask = None
    with ((OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers,
          patch.object(ex10, 'TARGETS', TARGETS)):
        for run_line, ledger_line in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, pool, levy, seed = key = tuple(row[k] for k in ARM_KEYS)
            pair = pool, levy, seed
            assert key == tuple(ledger[k] for k in ARM_KEYS) and key not in rows
            assert row['manifest']['code'] == seal['fingerprint'] and row['manifest']['seeds'] == [seed]
            assert row['mask_sha256'] == seal['mask_sha256'][str(seed)]
            if seed != mask_seed:
                mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(book.context['A']['close'].shape) < .02
                assert ex10.mask_digest(mask) == row['mask_sha256']
                mask_seed = seed
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            if arm == 'C1':
                check_c1(row, references[pair])
                base[pair] = row
            comparison = ex1.compare_row(row, base[pair])
            assert row['comparison'] == comparison
            assert (comparison['delta'] is None) == (pool == 'L0')
            context = book.local if pool == 'L0' else book.context
            if mask is not None:
                assert all(not mask[context['di'][t['entry']], context['ci'][t['code']]] for t in ledger['trades'])
            entries, limits = ex10.check_entries(ledger, row)
            assert entries == ledger['entries'] and limits == row['entry_limits']
            audit.check_prices(ledger['entries'], context, row['settings']['buy_cost'], row['settings']['sell_cost'])
            audited_clips = clips(row, ledger)
            accounts.accounting.score_audit(ledger, row, context)
            max_open = max(max_open, audit.opening_audit(ledger, row, context))
            proof_counts.update(accounts.verify_proofs(ledger, row, context, row['proof_policy']))
            record = audit.metrics(row, ledger, context, oracle['prices'])
            record['gross_rejects'] = limits.get('gross/risk_or_gross', 0)
            rows[key] = dict(record, **audited_clips, comparison=comparison, risk=audit.risk_summary(ledger['entries']))
            groups[pool, levy, arm].extend(ledger['entries'])
    assert set(rows) == {(arm, *pair) for pair in PAIRS for arm in TARGETS}
    assert len(rows) == seal['count'] == 96 and len(base) == 24
    with patch.object(audit, 'TARGETS', TARGETS):
        result = audit.aggregate(rows)
    for (pool, levy, arm), group in groups.items():
        summary = result[f'{pool}/{levy}/{arm}']
        summary['risk'] = audit.risk_summary(group)
        members = [rows[arm, p, lev, seed] for p, lev, seed in PAIRS if (p, lev) == (pool, levy)]
        for field in ('entry_cap_clips', 'gross_clips', 'trial_pool_clips', 'pool_rejects', 'gross_rejects'):
            summary[f'total_{field}'] = sum(row[field] for row in members)
    with (OUT/'results.json').open('x') as stream:
        dn.write_row(stream, dict(accounts=len(rows), c1_reproduced=len(base),
            sizing_fills=sum(map(len, groups.values())), max_open_error=max_open,
            max_close_error=max(r['cash_error'] for r in rows.values()), proof_checks=dict(proof_counts),
            segment_sha256=Q.sha(segment_path), groups=result,
            seeds={'/'.join(map(str, k)): v for k, v in rows.items()}, rss_mib=resources()))
    print(f'{len(rows)} accounts, {len(base)} exact C1 replays, {sum(map(len, groups.values()))} long entries, '
          f'maximum opening error {max_open:.3g}', flush=True)


if __name__ == '__main__':
    verify()
