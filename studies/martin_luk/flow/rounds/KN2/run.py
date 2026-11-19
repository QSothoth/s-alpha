"""Replay only opening-size changes on the selection-period R05 accounts."""
from collections import Counter
from dataclasses import replace
import gzip
import inspect
import json
import os
from pathlib import Path
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.MS2 import run as ms2
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, compare

r05, Q, dn, ex1, accounts = ms2.r05, ms2.Q, ms2.dn, ms2.ex1, ms2.accounts
ex10 = r05.ex10
ROOT = Path(__file__).resolve().parent
OUT = r05.OUT.with_name('kn2')
TARGETS = dict(R05=None, R075=None, R10=None, T15n=.015, W20n=.20)
RISKS = dict(R05=.005, R075=.0075, R10=.01)
NEW = ('R075', 'R10', 'T15n')
ROW_FIELDS = ex10.ARM_KEYS
PAIRS = (*r05.PAIRS, *(('N1', levy, 0) for levy in r05.LEVELS))


def engines(pinned_sha):
    """Reuse EX10b's no-pool engine and change only the native long risk literal."""
    original_transform = r05.entry_engine

    def transform(_):
        base = original_transform('R05')
        result = {'R05': base}
        with patch.object(r05, 'TARGETS', TARGETS), patch.object(r05, 'POOLS', dict.fromkeys(TARGETS)):
            for arm in ('W20n', 'T15n'):
                result[arm] = original_transform(arm)

        # Read the pinned function while MS2 has it installed for this callback.
        lines, first = inspect.getsourcelines(system.simulate)
        source = '\n' * (first - 1) + ''.join(lines)
        before, opening = source.split('    def open_pos(', 1)
        opening, after = opening.split('    def add_pos(', 1)
        pool_guard = 'rules.joint_search and side > 0'
        budget = '.005 if native_long else min(frac, .005)'
        assert opening.count(pool_guard) == 3 and opening.count(budget) == 1
        opening = opening.replace(pool_guard, 'False')
        for arm in ('R075', 'R10'):
            modified = opening.replace(budget, f'{RISKS[arm]!r} if native_long else min(frac, .005)')
            text = before + '    def open_pos(' + modified + '    def add_pos(' + after
            namespace = {}
            exec(compile(text, system.__file__, 'exec'), vars(system), namespace)
            result[arm] = namespace['simulate']
        return result

    with patch.object(r05, 'entry_engine', transform):
        return ms2.pinned_engine(pinned_sha)


def check_entries(ledger, row):
    """Recalculate planned limits and effective fee-inclusive risk from the fills."""
    arm = row['arm']
    target = TARGETS[arm]
    settings = row['settings']
    buy, sell, gross = (settings[k] for k in ('buy_cost', 'sell_cost', 'max_gross'))
    cap = .30 if target is None else target
    assert settings['max_position'] == .30 and settings['max_new_risk'] == 0.
    assert row['max_daily'] <= settings['max_new_all'] == settings['max_new_long'] == 6
    assert row['max_holdings'] <= settings['max_open'] == 15
    near = accounts.accounting.near
    fills, limits = {}, Counter()
    for order in ledger['sizing_attempts']:
        equity, fill, stop = (order[k] for k in ('equity', 'price', 'stop'))
        assert 0 < stop < fill and 'trial_risk' not in order
        room = dict(entry_cap=cap * equity / (1 + cap * buy),
                    gross=(gross * equity - order['gross']) / (1 + gross * buy))
        if target is None:
            room['entry_risk'] = RISKS[arm] * equity * fill / (fill * (1 + buy) - stop * (1 - sell))
        assert room.keys() == order['rooms'].keys()
        for key, amount in room.items():
            near(order['rooms'][key], amount)
        expected = min(room.values())
        reason = order['reason']
        limits[min(order['rooms'], key=order['rooms'].get), reason] += 1
        if reason == 'filled':
            near(order['amount'], expected)
            ident = order['code'], order['day']
            assert ident not in fills
            fills[ident] = order
        else:
            assert reason == 'risk_or_gross' and order['amount'] == 0. and expected <= .001 * equity + 1e-10

    entries = []
    for trade in ledger['trades']:
        if trade['side'] < 0:
            continue
        code, day = trade['code'], trade['entry']
        order = fills.pop((code, day))
        fill, stop = trade['fill'], trade['stop']
        entry = trade['executions'][0]
        assert entry['action'] == 'entry' and entry['time'] == day
        shares = entry['shares']
        near(fill, order['price'])
        near(stop, order['stop'])
        near(fill, entry['price'])
        near(shares * fill, order['amount'])
        equity = order['equity'] - shares * fill * buy
        weight = shares * fill / equity
        assert weight <= cap + 1e-10
        entries.append(dict(code=code, day=day, kind=trade['kind'], phase=order['phase'],
                            fill=fill, stop=stop, shares=shares, equity=equity, weight=weight,
                            width=(fill - stop) / fill, price_risk=shares * (fill - stop) / equity,
                            risk=shares * (fill * (1 + buy) - stop * (1 - sell)) / equity,
                            net_return=trade['pnl'] / equity, exit=trade['exit'], exit_reason=trade['why']))
    assert not fills
    return entries, {f'{limit}/{reason}': count for (limit, reason), count in limits.items()}


def references():
    with (r05.OUT / 'runs.jsonl').open() as stream:
        rows = {tuple(row[k] for k in ROW_FIELDS): row for row in map(json.loads, stream)
                if row['arm'] in ('R05', 'W20n')}
    ms2_data = ex1.read(ms2.OUT / 'results.json')
    for levy, account in ms2_data['accounts']['N1'].items():
        rows['R05', 'N1', levy, 0] = dict(account['row'], pool='N1')
    return rows, ms2_data['rosters']['N1']


def replay(book, arm, pair, mask, fingerprint, engine, roster):
    pool, levy, seed = pair
    base_orders = ex1.DK2Orders

    class RosterOrders(base_orders):
        def __init__(self, gate, *args, **kwargs):
            assert gate.targets is None
            ms2.PF0.rolling_gate(gate, roster)
            super().__init__(gate, *args, **kwargs)

    orders = RosterOrders if pool == 'N1' else base_orders
    with (patch.object(ex1, 'DK2Orders', orders), patch.object(ex10, 'TARGETS', TARGETS),
          patch.object(ex10, 'check_entries', check_entries)):
        row, ledger = ex10.replay(book, arm, pool, levy, seed, mask, fingerprint, engine)
    manifest = Manifest.from_dict(row['manifest'])
    if pool == 'N1':
        assert all(roster[t['code']] <= t['entry'] for t in ledger['trades'])
        assert all(roster[t['code']] <= t['day'] for t in ledger['sizing_attempts'])
        manifest = replace(manifest, pool=dict(kind='hindsight', id=f'MS2-hindsight:{Q.digest(roster)}'),
                           hints=dict(tickets=True, dates=False))
    ledger['pool'] = pool
    row.update(pool=pool, manifest=replace(manifest, tool='KN2').to_dict(), mask_sha256=ex10.mask_digest(mask),
               opening_pool_cap=None, first_risk=RISKS.get(arm))
    return row, ledger


def comparison(row, base):
    for key in ('pool', 'leverage', 'seed', 'mask_sha256', 'settings', 'proof_policy', 'exit_rule'):
        assert Q.digest(row[key]) == Q.digest(base[key]), (key, row['arm'], row['pool'])
    result = compare((Manifest.from_dict(row['manifest']), row),
                     (Manifest.from_dict(base['manifest']), base), lambda value: value['score']['score'])
    assert (result['delta'] is not None) == (row['pool'] == 'full'), result
    return result


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY')
    r05.ex5.resources(OUT)
    seal_path = r05.OUT / 'run_manifest.json'
    seal = ex1.read(seal_path)
    frozen = {path: digest for path, digest in seal['sources'].items() if path != ms2.SYSTEM_PATH}
    assert {path: Q.sha(path) for path in frozen} == frozen
    runners = engines(seal['sources'][ms2.SYSTEM_PATH])
    sources = dict(seal['sources'])
    for path in (ROOT / 'PREREG_CN.md', Path(__file__), Path(ms2.__file__), Path(ms2.PF0.__file__),
                 Path(inspect.getfile(compare))):
        sources[str(path.resolve().relative_to(Path.cwd()))] = Q.sha(path)
    input_paths = [seal_path, r05.OUT / 'runs.jsonl', r05.OUT / 'ledgers.jsonl.gz',
                   r05.OUT / 'results.json', ms2.OUT / 'results.json', ms2.OUT / 'ledgers.jsonl.gz',
                   OUT.parent / 'orc1' / 'results.json']
    inputs = {str(path): Q.sha(path) for path in input_paths}
    fingerprint = Q.digest(sources)
    saved, roster = references()
    book = accounts.Accounts()
    x = book.context
    assert x['pins'] == seal['pins']
    assert len(x['codes']) == 3433 and len(x['snap']['legs']) == 28
    expected_n1 = dict.fromkeys(sorted({s['code'] for s in x['snap']['legs']}), ms2.START)
    assert roster == expected_n1 and len(roster) == 26
    Q.OUT = OUT
    current_seed, mask, digest = None, None, None
    parity, count = {}, 0
    with ((OUT / 'runs.jsonl').open('x') as runs,
          gzip.open(OUT / 'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        for pair in PAIRS:
            pool, levy, seed = pair
            if pool != 'L0' and book.full is None:
                book.full = accounts.dk2.prepare(x, None, saved_bands=book.upstream['bands'])[:2]
            if seed != current_seed:
                mask = None if seed == 0 else np.random.default_rng(1000 + seed).random(x['A']['close'].shape) < .02
                digest = ex10.mask_digest(mask)
                assert digest == seal['mask_sha256'][str(seed)]
                current_seed = seed
            ref = saved['R05', *pair]
            if seed == 0:
                row, ledger = replay(book, 'R05', pair, mask, fingerprint, runners['R05'], roster)
                r05.check_c1(row, ref)
                comparison(row, ref)
                parity[f'{pool}/{levy}'] = row['ledger_sha256']
                del row, ledger
                print(pool, levy, 'R05 parity', flush=True)
            arms = (*NEW, 'W20n') if pool == 'N1' else NEW
            for arm in arms:
                row, ledger = replay(book, arm, pair, mask, fingerprint, runners[arm], roster)
                assert row['mask_sha256'] == digest
                row['comparison'] = comparison(row, ref)
                row['rss_mib'] = r05.resources()
                dn.write_row(runs, row)
                dn.write_row(ledgers, ledger)
                runs.flush()
                print(pool, levy, seed, arm, f'{row["comparison"]["candidate"]:.6f}',
                      f'{row["rss_mib"]:.1f} MiB', flush=True)
                count += 1
                del row, ledger
    assert count == 80 and len(parity) == 6
    with (OUT / 'run_manifest.json').open('x') as stream:
        dn.write_row(stream, dict(count=count, parity=parity, pins=x['pins'], inputs=inputs, sources=sources,
                                  system_revision=ms2.SYSTEM_REVISION, fingerprint=fingerprint,
                                  mask_sha256=seal['mask_sha256'], rss_mib=r05.resources()))


if __name__ == '__main__':
    main()
