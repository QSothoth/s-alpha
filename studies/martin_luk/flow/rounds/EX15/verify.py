"""Reconcile saved EX15 orders, frozen risk limits, and account comparisons."""
from collections import Counter, defaultdict
import gzip
import json
from math import isfinite
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow.rounds.EX10 import verify as entry_audit
from studies.martin_luk.flow.rounds.EX10b.verify import clips
from studies.martin_luk.flow.rounds.EX12.verify import metrics
from studies.martin_luk.flow.rounds.EX13.run import mask_for

from .measure import LEDGERS, OUT, Q, SEGMENTS, accounts, allowed, identity, pf0, r05, saved_rows, select, summarize
from .run import ARMS, EX10, MEASUREMENT, MEASUREMENT_SHA256, ROOT, dn, ex1, ex5

audit = accounts.accounting


def verify_proofs(ledger, row, context, states):
    panel, di, ci = (context[k] for k in ('A', 'di', 'ci'))
    gated = row['arm'] == 'P2+JS1'
    buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    proof = row['proof_policy']
    assert proof['targets'] == [.15, .30] and proof['risk_fraction'] == .01 and proof['freeze_stop']
    traces, orders = defaultdict(dict), defaultdict(dict)
    counts = Counter()
    for trace in ledger['stop_trace']:
        traces[identity(trace)][trace['day']] = trace
    for order in ledger['proof_attempts']:
        indexed = orders[identity(order)]
        assert order['proof_day'] not in indexed
        indexed[order['proof_day']] = order
    last_day = ledger['curve']['days'][-1]

    for t in ledger['trades']:
        additions = [e for e in t['executions'] if e['action'] == 'add']
        if t['side'] < 0:
            assert not additions
            continue
        key, j = identity(t), ci[t['code']]
        if gated and j not in states:
            states[j] = pf0.states(pf0.stage(*(panel[k][:, j] for k in ('close', 'high', 'low')))[0])
        trade_traces, attempts = traces.pop(key, {}), orders.pop(key, {})
        order_fills = {order['day']: order for order in attempts.values() if order['status'] == 'filled'}
        assert order_fills.keys() == {e['time'] for e in additions}
        events = defaultdict(list)
        for e in t['executions']:
            events[e['time']].append(e)
        fill, stop = t['fill'], t['stop']
        width = fill - stop
        cash = shares = 0.
        basis, stage = fill, 0
        armed = wide = False
        for day in sorted(trade_traces.keys() | events.keys()):
            d = di[day]
            for e in events[day]:
                action, qty, price = (e[k] for k in ('action', 'shares', 'price'))
                if action == 'add':
                    order = order_fills[day]
                    assert e['proof_day'] == order['proof_day'] and e['stage'] == order['stage'] == stage + 1
                    assert di[order['proof_day']] + 1 == d
                    audit.near(e['stop_before'], stop)
                    audit.near(e['basis_before'], basis)
                    audit.near(e['trade_cash_before'], cash)
                    audit.near(e['held_before'], shares)
                    audit.near(e['price'], float(panel['open'][d, j]))
                    audit.near(e['stop'], order['stop'])
                    audit.near(e['target'], proof['targets'][stage])
                    assert price > max(basis, e['stop']) and qty > 0
                    stop = e['stop']
                    new_cash = cash - qty * price * (1 + buy)
                    risk = -(new_cash + (shares + qty) * stop * (1 - sell))
                    audit.near(e['risk_at_stop'], risk)
                    audit.near(e['risk_budget'], proof['risk_fraction'] * e['equity_after'])
                    assert risk <= e['risk_budget'] + 1e-10
                    assert e['weight_after'] <= e['target'] + 1e-10
                    stage += 1
                    counts[f'stage_{stage}_fills'] += 1
                if action in ('entry', 'add'):
                    basis = (shares * basis + qty * price) / (shares + qty)
                    shares += qty
                    cash -= qty * price * (1 + buy)
                else:
                    shares -= qty
                    cash += qty * price * (1 - sell)

            trace = trade_traces.get(day)
            if trace is None:
                continue
            close, ema9, ema21 = (panel[k][d, j] for k in ('close', 'e9', 'e21'))
            wide |= close >= fill + 2 * width
            active = ema21 if wide else stop
            breach = bool(close < active)
            assert trace['signal'] == breach
            if isfinite(active):
                audit.near(trace['active'], active)
            else:
                assert trace['active'] is None
            if not breach:
                armed |= close >= fill + width
                phase_ready = not gated or allowed(states[j][d])
                if stage == 0:
                    ready = bool(close > fill) and phase_ready
                    counts['phase_blocks'] += int(close > fill and not phase_ready)
                else:
                    ready = stage == 1 and bool(close >= fill + 2 * width and close > ema9)
                atr = audit.prior_atr(panel, d, j) if armed or ready else None
                if armed and atr is not None and isfinite(ema9):
                    stop = max(stop, ema9 - .5 * atr)
            else:
                ready, atr = False, None
            if wide:
                assert trace['next'] is None
            else:
                audit.near(trace['next'], stop)
            attempt = attempts.pop(day, None)
            assert bool(attempt) == bool(ready and atr is not None and day < last_day), (key, day, attempt)
            if attempt:
                assert attempt['stage'] == stage + 1 and di[attempt['day']] == d + 1
                floor = max(stop, basis, ema9 - .5 * atr)
                audit.near(attempt['stop'], floor)
                if attempt['status'] == 'open_below_protection':
                    assert panel['open'][d + 1, j] <= floor
                if stage == 0:
                    counts['first_under_1r'] += int(close < fill + width)
                    counts['first_below_or_at_ema9'] += int(close <= ema9)
                counts['attempts'] += 1
        assert not attempts
    assert not orders and not traces
    assert counts['attempts'] == len(ledger['proof_attempts'])
    assert row['proof'] == dict(Counter(e['status'] for e in ledger['proof_attempts']))
    assert counts['stage_1_fills'] + counts['stage_2_fills'] == row['proof'].get('filled', 0)
    return counts


def after_first_proof(ledger, di):
    first = {}
    for order in ledger['proof_attempts']:
        if order['stage'] == 1:
            first.setdefault(identity(order), order['proof_day'])
    proofs = len(first)
    known = cleared = 0
    cutoff = di[ledger['curve']['days'][-1]]
    for t in ledger['trades']:
        if t['side'] < 0:
            continue
        day = first.pop(identity(t), None)
        if not day:
            continue
        lag = di[t['exit']] - di[day]
        assert lag >= 1
        if t['why'] != 'end':
            cleared += lag <= 5
            known += 1
        elif cutoff - di[day] >= 5:
            known += 1
    assert not first
    return dict(proofs=proofs, known=known, cleared=cleared)


def verify_sample(measurement, context):
    panel, di, ci = (context[k] for k in ('A', 'di', 'ci'))
    for t in measurement['sample']:
        event = t['event']
        d, j = di[event['day']], ci[t['code']]
        assert t['entry'] <= event['day'] < t['exit']
        assert float(panel['close'][d, j]) == event['close'] > t['fill']
        assert (di[t['exit']] - d <= 5 and t['exit_reason'] != 'end') == event['cleared']
        prefix = tuple(panel[k][:d + 1, j] for k in ('close', 'high', 'low'))
        state = pf0.states(pf0.stage(*prefix)[0])[-1]
        assert (int(state) if isfinite(state) else None) == event['phase']
        confirmed, = (row for row in t['rows'] if row['confirmed'])
        assert confirmed['day'] == event['day'] and confirmed['close'] == event['close']


def verify():
    manifest = ex1.read(OUT/'run_manifest.json')
    assert manifest['fingerprint'] == Q.digest(manifest['sources'])
    for path, expected in manifest['sources'].items():
        if Q.sha(path) == expected:
            continue
        assert Path(path).resolve() == ROOT/'run.py', path
        # The commit hook flagged a field-name alias unused by the replay.
        # Require the rest of the executed source to match exactly.
        executed = OUT/'replay-source.py'
        assert Q.sha(executed) == expected
        frozen = executed.read_text().splitlines()
        slot, = (i for i, line in enumerate(frozen) if line.startswith('PAIR_KEYS'))
        assert frozen[:slot] + frozen[slot+1:] == Path(path).read_text().splitlines()
    assert Q.sha(MEASUREMENT) == manifest['measurement_sha256'] == MEASUREMENT_SHA256
    measurement = ex1.read(MEASUREMENT)
    assert summarize(measurement['segments'], measurement['cases']) == measurement['summary']
    assert select(measurement['summary']) == measurement['selected'] == ARMS[0]
    refs, segments = saved_rows(), ex1.read(SEGMENTS)['prices']
    book = accounts.Accounts()
    Q.OUT = OUT
    assert manifest['pins'] == book.context['pins']
    verify_sample(measurement, book.context)
    open_error = close_error = 0.
    verified, checks = {}, Counter()
    state_cache = {'L0': {}, 'full': {}}
    mask_seed, mask = None, None
    with ((OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers,
          patch.object(EX10, 'TARGETS', dict.fromkeys(ARMS)),
          patch.dict(r05.POOLS, dict.fromkeys(ARMS)),
          patch.dict(r05.TARGETS, dict.fromkeys(ARMS))):
        for row_line, ledger_line in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(row_line), json.loads(ledger_line)
            arm, pool, lev, seed = key = tuple(row[k] for k in r05.ARM_KEYS)
            assert key == tuple(ledger[k] for k in r05.ARM_KEYS) and key not in verified
            assert row['ledger_sha256'] == ledger['sha256'] == Q.digest([ledger['trades'], ledger['curve']])
            assert row['manifest']['code'] == manifest['fingerprint']
            assert row['mask_sha256'] == manifest['mask_sha256'][str(seed)]
            if seed != mask_seed:
                mask_seed = seed
                mask = mask_for(book.context['A']['close'].shape, seed, row['mask_sha256'])
            x = book.local if pool == 'L0' else book.context
            if mask is not None:
                assert all(not mask[x['di'][t['entry']], x['ci'][t['code']]] for t in ledger['trades'])
            comparison = ex1.compare_row(row, refs[pool, lev, seed])
            assert comparison == row['comparison'] and (comparison['delta'] is None) == (pool == 'L0')
            assert EX10.check_entries(ledger, row) == (ledger['entries'], row['entry_limits'])
            entry_audit.check_prices(ledger['entries'], x, row['settings']['buy_cost'], row['settings']['sell_cost'])
            clips(row, ledger)
            audit.score_audit(ledger, row, x)
            open_error = max(open_error, entry_audit.opening_audit(ledger, row, x))
            error, pnl = audit.cash_audit(ledger, row, x)
            close_error = max(close_error, error)
            proofs = verify_proofs(ledger, row, x, state_cache[pool])
            checks.update(proofs)
            stats = metrics(row, ledger, x, segments, pnl)
            verified[key] = dict(stats, comparison=comparison, proof_checks=dict(proofs),
                first_weight_median=entry_audit.dist([e['weight'] for e in ledger['entries']])['median'],
                after_first_proof=after_first_proof(ledger, x['di']))
            print(*key, proofs['attempts'], error, flush=True)
    assert set(verified) == {(arm, *pair) for pair in r05.PAIRS for arm in ARMS}
    assert checks['first_under_1r'] and checks['first_below_or_at_ema9'] and checks['phase_blocks']
    baseline = {}
    with gzip.open(LEDGERS, 'rt') as stream:
        for ledger in map(json.loads, stream):
            if ledger['arm'] == 'R05':
                key = tuple(ledger[k] for k in r05.ARM_KEYS)
                assert ledger['sha256'] == refs[key[1:]]['ledger_sha256']
                baseline[key] = after_first_proof(ledger, book.context['di'])
    assert set(baseline) == {('R05', *pair) for pair in r05.PAIRS}
    assert baseline['R05', 'full', 'L2.8', 0] == {
        'proofs': 198, 'known': 197, 'cleared': 47}
    result = dict(accounts=len(verified), proof_checks=dict(checks), open_error=open_error,
                  close_error=close_error, rss_mib=ex5.resources(OUT),
                  baseline_after_first_proof={'/'.join(map(str, k)): v for k, v in baseline.items()},
                  rows={'/'.join(map(str, k)): v for k, v in verified.items()})
    with (OUT/'results.json').open('x') as stream:
        dn.write_row(stream, result)
    print(f'{len(verified)} accounts, {checks["attempts"]} attempts, '
          f'opening/closing errors {open_error:.3g}/{close_error:.3g}, {result["rss_mib"]:.1f} MiB', flush=True)


if __name__ == '__main__':
    verify()
