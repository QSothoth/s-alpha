"""Replay three first-entry sizes on the frozen C1 selection-period accounts."""
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import gzip
import inspect
import math
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine
from studies.martin_luk.flow.rounds.EX7 import accounts
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest

OUT = Path('/root/replication-jobs/ex10')
ROOT = Path(__file__).resolve().parent
Q, dn, ex1, ex2, ex5, ex6 = accounts.Q, accounts.dn, accounts.ex1, accounts.ex2, accounts.ex5, accounts.ex6
TARGETS = {'C1': None, 'T15': .015, 'W20': .005 / .025}
LEVELS = ex2.LEVERAGES
ARM_KEYS = ('arm', 'pool', 'leverage', 'seed')


def entry_engine(target):
    if target is None:
        return system.simulate
    # The admission calculation is nested inside simulate. Keep the two sizing
    # substitutions local to this round and fail if the pinned entry block moves.
    lines, first = inspect.getsourcelines(system.simulate)
    source = '\n' * (first - 1) + ''.join(lines)
    cap = '            entry_cap = min(.30 if native_long and not daily_trial else trial_weight, cap)'
    sizing = '            val = min(cap_room, gross_room, risk_room)'
    assert source.count(cap) == source.count(sizing) == 1
    source = source.replace(cap, cap + f'\n            if native_long:\n                entry_cap = min({target!r}, cap)')
    source = source.replace(sizing, sizing + '\n            if native_long:\n'
                            '                risk_room = float("inf")\n'
                            '                val = min(cap_room, gross_room)')
    namespace = {}
    exec(compile(source, system.__file__, 'exec'), vars(system), namespace)
    return namespace['simulate']


def mask_digest(mask):
    return sha256(memoryview(mask).cast('B')).hexdigest() if mask is not None else None


def check_entries(ledger, row):
    target = TARGETS[row['arm']]
    settings = row['settings']
    buy, sell = settings['buy_cost'], settings['sell_cost']
    attempts = {}
    limits = Counter()
    near = accounts.accounting.near
    for order in ledger['sizing_attempts']:
        rooms = order['rooms']
        if target is not None:
            desired = target * order['equity'] / (1 + target * buy)
            near(rooms['entry_cap'], desired)
        elif not math.isfinite(rooms['entry_risk']):
            raise AssertionError('C1 must retain the per-trade risk budget')
        expected = min(rooms.values())
        limits[min(rooms, key=rooms.get), order['reason']] += 1
        if order['reason'] == 'filled':
            near(order['amount'], expected)
            ident = (order['code'], order['day'])
            assert ident not in attempts
            attempts[ident] = order
        else:
            assert order['reason'] == 'risk_or_gross'
            assert expected <= .001 * order['equity'] and order['amount'] == 0.
    entries = []
    for trade in ledger['trades']:
        if trade['side'] < 0:
            continue
        ident = trade['code'], trade['entry']
        attempt = attempts.pop(ident)
        fill, stop = trade['fill'], trade['stop']
        entry = trade['executions'][0]
        shares = entry['shares']
        assert entry['action'] == 'entry' and entry['time'] == trade['entry']
        assert 0 < stop < fill
        near(fill, attempt['price'])
        near(stop, attempt['stop'])
        near(fill, entry['price'])
        near(shares * fill, attempt['amount'])
        equity = attempt['equity'] - shares * fill * buy
        weight = shares * fill / equity
        price_risk = shares * (fill - stop) / equity
        risk = shares * (fill * (1 + buy) - stop * (1 - sell)) / equity
        if target is None:
            assert risk <= .005003 + 1e-10
        else:
            assert weight <= target + 1e-10
        entries.append(dict(code=ident[0], day=ident[1], kind=trade['kind'], phase=attempt['phase'],
                            fill=fill, stop=stop, shares=shares, equity=equity, weight=weight,
                            width=(fill - stop) / fill, price_risk=price_risk, risk=risk,
                            net_return=trade['pnl'] / equity, exit=trade['exit'],
                            exit_reason=trade['why']))
    assert not attempts
    return entries, {f'{key}/{reason}': n for (key, reason), n in limits.items()}


def replay(book, arm, pool, levy, seed, mask, source, execute):
    sized = []

    def engine(*args, **kwargs):
        track = kwargs['track']
        track.setdefault('capital_trace', [])
        result = execute(*args, **kwargs)
        for order in track['entry_attempts']:
            if 'rooms' in order and order['side'] > 0:
                entry = dict(order)
                if TARGETS[arm] is not None:
                    entry['rooms'] = {k: v for k, v in order['rooms'].items() if k != 'entry_risk'}
                sized.append(entry)
        return result

    with patch.object(wf05_engine, 'simulate', engine):
        if pool == 'L0':
            ref = book.l0_ref[ex2.OLD, pool, levy]
            row, ledger = ex6.replay(book.context, book.theta, ref, source, levy)
        else:
            features, flags = book.full
            # The historical DK2 sequence only ran L1 at seed 0. This
            # reference supplies the fixed settings, never orders or scores.
            ref = book.frozen[0, levy]
            row, ledger = ex5.replay_with_rules(lambda: ex1.play(
                book.context, book.theta, ex2.OLD, 2, seed, mask, levy, source, features, flags, ref), 'C1')
            manifest = Manifest.from_dict(row['manifest'])
            paths = manifest.timing.paths or (manifest.timing,)
            row['manifest'] = replace(manifest, timing=replace(manifest.timing,
                paths=(*paths, accounts.ex3.PROOF_PATH))).to_dict()

    manifest = replace(Manifest.from_dict(row['manifest']), tool='EX10')
    assert manifest.seeds == (seed,) and manifest.period == ('2024-01-02', '2025-12-31')
    row.update(arm=arm, scope='decision_evidence', manifest=manifest.to_dict(), first_target=TARGETS[arm])
    ledger.update(arm=arm, sizing_attempts=sized)
    if mask is not None:
        ci, di = book.context['ci'], book.context['di']
        assert all(not mask[di[t['entry']], ci[t['code']]] for t in ledger['trades'])
    if seed == 0 and arm == 'C1':
        old = book.c1[arm, pool, levy]
        for name in ('ledger_sha256', 'annual', 'score', 'capital', 'captures', 'periods', 'proof'):
            assert Q.digest(row[name]) == Q.digest(old[name]), (pool, levy, name)
    entries, row['entry_limits'] = check_entries(ledger, row)
    ledger['entries'] = entries
    # The original account attempt list also includes rejected signals that
    # never reach sizing. This round's raw artifact retains the sizing trace.
    ledger = {k: ledger[k] for k in (*ARM_KEYS, 'trades', 'curve', 'sha256',
                                    'proof_attempts', 'stop_trace', 'sizing_attempts', 'entries')}
    return row, ledger


def run(runs, ledgers, final):
    sources = set(ex1.read(ex5.OUT/'results.json')['sources'])
    sources.update(str(Path(p).resolve().relative_to(Path.cwd())) for p in
                   (__file__, ROOT/'PREREG_CN.md', accounts.__file__, ex6.__file__, system.__file__))
    hashes = {p: Q.sha(p) for p in sorted(sources)}
    source = Q.digest(hashes)
    book = accounts.Accounts()
    assert len(book.context['codes']) == 3433 and len(book.context['snap']['legs']) == 28
    assert book.context['pins'] == ex1.read(ex5.OUT/'results.json')['pins']
    engines = {arm: entry_engine(target) for arm, target in TARGETS.items()}
    Q.OUT = OUT
    count = 0
    masks = {}

    def block(pool, levy, seed, mask):
        nonlocal count
        for arm in TARGETS:
            row, ledger = replay(book, arm, pool, levy, seed, mask, source, engines[arm])
            if arm == 'C1':
                base = row
            else:
                assert row['settings'] == base['settings'] and row['proof_policy'] == base['proof_policy']
                assert row['exit_rule'] == base['exit_rule']
            value = ex1.compare_row(row, base)
            assert (value['delta'] is None) == (pool == 'L0'), value
            row.update(comparison=value, mask_sha256=masks.get(seed), rss_mib=ex5.resources(OUT))
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            runs.flush()
            print(arm, pool, levy, seed, f'{value["candidate"]:.6f}', len(ledger['entries']),
                  f'{row["rss_mib"]:.1f} MiB', flush=True)
            count += 1

    for levy in LEVELS:
        block('L0', levy, 0, None)
    book.full = accounts.dk2.prepare(book.context, None, saved_bands=book.upstream['bands'])[:2]
    for seed in dn.SEEDS:
        mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(book.context['A']['close'].shape) < .02
        masks[seed] = mask_digest(mask)
        for levy in LEVELS:
            block('full', levy, seed, mask)
        del mask
    assert count == 72 and len(set(masks.values())) == 11
    dn.write_row(final, dict(count=count, mask_sha256=masks, sources=hashes, fingerprint=source,
                            pins=book.context['pins'], rss_mib=ex5.resources(OUT)))


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'run_manifest.json').open('x') as final,
          (OUT/'ledgers.jsonl.gz').open('xb') as raw, gzip.open(raw, 'wt', compresslevel=3) as ledgers):
        run(runs, ledgers, final)
