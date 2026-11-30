"""Measure the archived 2024–25 accounts and fill the missing DK2-a cash seeds."""
from collections import Counter, defaultdict
import gzip
import json
from math import fsum, isfinite, sqrt
from pathlib import Path
import resource
from statistics import fmean, stdev
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DK1.structure import legacy_setup
from studies.martin_luk.flow.rounds.DK2 import run as dk2
from studies.martin_luk.flow.rounds.DN1.review import near, score_audit
from studies.martin_luk.flow.rounds.EX10b import run as ex10b

JOBS = Path('/root/replication-jobs')
OUT = JOBS / 'ms1'
H, Q, dn, ex1 = dk2.dn.harness, ex10b.Q, dk2.dn, ex10b.ex1
LEVERAGES = ('L2.8', 'L1')
ARMS = ('DK2-a', 'C1', 'R05')
YEARS = ('2024', '2025')
STATES = ('bullish', 'neutral', 'bearish')
BUCKETS = ('inside', 'outside', 'short', 'financing')
SETUPS = ('breakout', 'pullback', 'EP', 'retry', 'other', 'short', 'financing')
PERIOD = ['2024-01-02', '2025-12-31']
SEEDS = tuple(range(11))


def read(relative):
    return json.loads((JOBS / relative).read_text())


def rows(relative):
    with (JOBS / relative).open() as stream:
        yield from map(json.loads, stream)


def save(name, value):
    pending = OUT / (name + '.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n')
    pending.replace(OUT / name)


def mask_for(shape, seed):
    # Generate one date row at a time, with the same PCG64 sequence as DK2.
    if seed == 0:
        return None
    rng = np.random.default_rng(1000 + seed)
    mask = np.empty(shape, dtype=bool)
    for row in mask:
        row[:] = rng.random(shape[1]) < .02
    return mask


def full_reference(context, mask_hashes):
    source = read('dk2/results.json')
    theta = H.config(source['config'])
    archive = {(r['leverage'], r['seed']): r for r in rows('dk2/runs.jsonl')
               if r['arm'] == 'DK2-a' and r['mode'] == 'original'}
    assert set(archive) == {('L2.8', s) for s in SEEDS} | {('L1', 0)}
    assert source['pins'] == context['pins']
    assert source['cache_files'] == H.cache_manifest()['files']
    historical = dk2.OUT / 'orders-as-replayed.py'
    assert historical.read_text().strip() == Path(dk2.orders.__file__).read_text().strip()
    prior_pairing = read('orc3/pairs.json')
    shape = context['A']['close'].shape
    assert list(shape) == prior_pairing['shape'] == [752, 3433]
    assert {str(r['seed']): r['mask_sha256'] for r in prior_pairing['records']} == mask_hashes
    assert Q.sha(dk2.OUT / 'runs.jsonl') == prior_pairing['source_hashes'][str(dk2.OUT / 'runs.jsonl')]

    source_fingerprint = Q.digest({
        str(Path(m.__file__)): Q.sha(m.__file__) for m in (dk2, dk2.orders, H, dn, dn.system)
    })
    recovered_path = OUT / 'dk2-l1-recovered.json'
    if recovered_path.exists():
        recovered = read('ms1/dk2-l1-recovered.json')
        assert [r['seed'] for r in recovered] == list(SEEDS[1:])
        for row in recovered:
            assert (row['arm'], row['mode'], row['leverage']) == ('DK2-a', 'original', 'L1')
            assert row['manifest']['code'] == source_fingerprint
            assert row['settings'] == archive['L1', 0]['settings']
            archive['L1', row['seed']] = row
        return archive

    f, flags, _ = dk2.upstream.prepare(context, None, saved_bands=source['bands'])
    recovered = []
    for seed in SEEDS:
        mask = mask_for(shape, seed)
        assert ex10b.ex10.mask_digest(mask) == mask_hashes[str(seed)]
        row, ledger = dk2.replay(context, theta, f, flags, 'DK2-a', seed, mask, {},
                                 source_fingerprint, 'L1')
        assert Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256']
        score_audit(ledger, row, context)
        assert Q.digest(row['settings']) == Q.digest(archive['L1', 0]['settings'])
        if mask is not None:
            assert all(not mask[context['di'][t['entry']], context['ci'][t['code']]] for t in ledger['trades'])
        if seed == 0:
            compare_fields = ('ledger_sha256', 'score', 'annual', 'periods', 'captures', 'capital', 'behavior')
            assert all(Q.digest(row[k]) == Q.digest(archive['L1', 0][k]) for k in compare_fields)
        else:
            archive['L1', seed] = row
            recovered.append(row)
        print('DK2-a L1', seed, row['score']['score'], flush=True)
    save('dk2-l1-recovered.json', recovered)
    return archive


def setup_for(trade, gate, context):
    kind = trade['kind']
    if trade['side'] < 0:
        return 'short'
    if kind.endswith('_retry'):
        return 'retry'
    if kind == 'js1_pending':
        return 'breakout'
    assert kind == 'js1_close', kind
    shape = legacy_setup(gate, context['di'][trade['entry']], context['ci'][trade['code']])
    return shape if shape in ('EP', 'pullback', 'breakout') else 'other'


def attribute(ledger, row, context, market, gate, segment_days):
    """Audit net marked P/L by trade and day, then group the same cash flows."""
    trades, curve = ledger['trades'], ledger['curve']
    settings = row['settings']
    columns = [context['ci'][trade['code']] for trade in trades]
    setups = [setup_for(trade, gate, context) for trade in trades]
    events = defaultdict(list)
    for i, trade in enumerate(trades):
        for event in trade['executions']:
            if event['action'] != 'end':
                events[event['time']].append((i, event))

    by_state = {state: Counter() for state in STATES}
    by_setup = {setup: Counter() for setup in SETUPS}
    entries = Counter(setups)
    shares, prev_marks = {}, {}
    cash, equity_before, max_error = 1., 1., 0.
    pnl_by_trade = Counter()
    mark = context['A']['close']
    for day, equity in zip(curve['days'], curve['equity'], strict=True):
        d, state = context['di'][day], market[day]
        finance = max(0., fsum(v for v in prev_marks.values() if v > 0) - equity_before)
        finance *= settings['margin_rate'] / 252
        flows = Counter({i: value * settings['borrow_rate'] / 252 for i, value in prev_marks.items()
                         if value < 0})
        for i, event in events[day]:
            action_sign = 1 if event['action'] in ('entry', 'add') else -1
            change = trades[i]['side'] * event['shares'] * action_sign
            fee_rate = settings['buy_cost'] if change > 0 else settings['sell_cost']
            flows[i] -= (change + abs(change) * fee_rate) * event['price']
            shares[i] = shares.get(i, 0.) + change
        shares = {i: qty for i, qty in shares.items() if abs(qty) > 1e-10}
        marks = {}
        for i, qty in shares.items():
            j, k = columns[i], d
            price = float(mark[k, j])
            while not isfinite(price) or price <= 0:
                k -= 1
                assert k >= 0
                price = float(mark[k, j])
            marks[i] = qty * price

        by_state[state]['financing'] -= finance
        by_setup['financing']['financing'] -= finance
        for i in prev_marks.keys() | marks.keys() | flows.keys():
            trade = trades[i]
            bucket = 'inside' if (trade['code'], day) in segment_days else 'outside'
            if trade['side'] < 0:
                bucket = 'short'
            pnl = marks.get(i, 0.) - prev_marks.get(i, 0.) + flows[i]
            by_state[state][bucket] += pnl
            by_setup[setups[i]][bucket] += pnl
            pnl_by_trade[i] += pnl
        cash += fsum(flows.values()) - finance
        rebuilt = cash + fsum(marks.values())
        max_error = max(max_error, abs(rebuilt - equity))
        near(rebuilt, equity)
        equity_before, prev_marks = equity, marks

    for i, trade in enumerate(trades):
        last = trade['executions'][-1]
        end_fee = 0.
        if last['action'] == 'end':
            rate = settings['sell_cost' if trade['side'] > 0 else 'buy_cost']
            end_fee = last['price'] * last['shares'] * rate
        near(pnl_by_trade[i], trade['pnl'] + end_fee)
    for table in (by_state, by_setup):
        near(fsum(v for group in table.values() for v in group.values()), row['periods']['cumulative'])
    for bucket in BUCKETS:
        near(fsum(g[bucket] for g in by_state.values()), fsum(g[bucket] for g in by_setup.values()))
    return dict(by_state=by_state, by_setup=by_setup, entries=entries, max_error=max_error)


def verify_unresolved_l0(context, expected):
    """Trace the one archived nonfill that lacks a sizing record."""
    from studies.martin_luk.flow.rounds.EX7.accounts import Accounts

    book = Accounts()
    assert book.context is context
    target = ('2025-09-09', 'US.IONQ')
    trace = {}
    original = H.J.execution_inputs

    def inputs(*args, **kwargs):
        result = original(*args, **kwargs)
        gate = result[4]
        morning = gate.morning

        def observe(d, orders, positions, trades):
            returned = morning(d, orders, positions, trades)
            if gate.days[d] == target[0]:
                j = gate.ci[target[1]]
                assert j in gate.targets[d]
                assert all(e[1] != j or e[2] < 0 for e in returned)
                assert j in gate.watched and not gate.retry_allowed(d, j, True)
                trace.update(reason='watched_retry_gate', stopped=gate.days[gate.watched[j]],
                             held=j in positions)
            return returned

        gate.morning = observe
        return result

    with patch.object(H.J, 'execution_inputs', inputs), patch.dict(ex10b.ex10.TARGETS, R05=None):
        row, _ = ex10b.ex10.replay(book, 'R05', 'L0', 'L1', 0, None,
                                  expected['manifest']['code'], ex10b.entry_engine('R05'))
    assert trace and row['ledger_sha256'] == expected['ledger_sha256']
    return trace


def pending_rows(ledger, cases, context, detail):
    """Join the EX1 prior-day plan and the saved close-proxy admission."""
    trades = defaultdict(list)
    attempts = defaultdict(list)
    for trade in ledger['trades']:
        if trade['side'] > 0:
            trades[trade['entry'], trade['code']].append(trade)
    for attempt in ledger['sizing_attempts']:
        if attempt['kind'].startswith('js1_pending'):
            attempts[attempt['day'], attempt['code']].append(attempt)

    evidence = []
    for case in cases:
        key = case['day'], case['code']
        prior, today, _ = case['bars']
        source = case['paths']['pending']
        order = attempts[key]
        same_day = trades[key]
        fills = [t for t in same_day if t['kind'].startswith('js1_pending')]
        trace = None
        assert len(fills) <= 1 and len(order) <= 1
        if fills:
            assert source == 'triggered' and order[0]['reason'] == 'filled' and order[0]['phase'] == 'close'
            near(fills[0]['fill'], today['close'])
            status = 'filled_close_proxy'
        elif order:
            assert source == 'triggered' and order[0]['reason'] == 'risk_or_gross'
            status = min(order[0]['rooms'], key=order[0]['rooms'].get)
        elif source == 'triggered':
            assert (ledger['arm'], ledger['leverage'], *key) == ('R05', 'L1', '2025-09-09', 'US.IONQ')
            trace = detail
            status = trace['reason']
        else:
            assert source in ('missing_plan', 'gap_limit', 'untriggered'), source
            status = source
        d, j = context['di'][key[0]], context['ci'][key[1]]
        adr = float(context['A']['adr'][d-1, j]) * prior['close'] / 100
        trigger = prior['high']
        near(float(context['A']['high'][d-1, j]), trigger)
        if source == 'gap_limit':
            assert today['open'] > trigger + adr
        if source == 'untriggered':
            assert today['high'] < trigger
        touched = source == 'triggered' and status != 'watched_retry_gate'
        touch_price = max(today['open'], trigger) if touched else None
        prices = case['leg']['prices']
        threshold = sqrt(prices['prior_close'] * prices['peak_close'])
        evidence.append(dict(day=key[0], code=key[1], trigger=None if status in ('missing_plan', 'watched_retry_gate') else trigger,
                             open=today['open'], high=today['high'], close=today['close'], status=status,
                             trace=trace, touch_price=touch_price, touch_at_open=touched and today['open'] >= trigger,
                             timely_at_touch=touched and touch_price <= threshold,
                             timely_at_close=today['close'] <= threshold,
                             proxy_fill=fills[0]['fill'] if fills else None,
                             other_fill=[t['kind'] for t in same_day if t not in fills]))
    assert len(evidence) == 28
    return evidence


def summary(row):
    periods = row['periods']
    year, month = (periods['returns'][part] for part in ('year', 'month'))
    near((1 + year['2024']) * (1 + year['2025']) - 1, periods['cumulative'])
    capital = row['capital']
    near(capital['segment_weight_days'] / capital['weight_days'], capital['money_share'])
    assert row['capture_count'] == sum((r['capture'] or 0) >= .5 for r in row['captures'].values())
    assert len(row['captures']) == 28
    fields = {}
    for y in YEARS:
        behavior = row['daily_behavior']['all']['years'][y]
        near(behavior['win'], row['annual'][y]['win'])
        fields[y] = dict(entries=behavior['entries'], win=behavior['win'], ret=year[y],
                         win_score=row['score']['annual'][y]['parts']['win']['score'],
                         holdings_peak=row['behavior'][y]['concurrent_peak'])
    assert max(fields[y]['holdings_peak'] for y in YEARS) == row['max_holdings']
    worst_month = min(month, key=month.get)
    return dict(score=row['score']['score'], cumulative=periods['cumulative'], drawdown=periods['drawdown'],
                worst_month=worst_month, month_return=month[worst_month], money_share=capital['money_share'],
                weights=capital['segment_weight_days'], weight_total=capital['weight_days'], half=row['capture_count'],
                holdings_peak=row['max_holdings'], annual=fields)


def main():
    ex10, ex10b_seal, ex13 = (read(f'{src}/run_manifest.json') for src in ('ex10', 'ex10b', 'ex13'))
    mask_hashes = ex10['mask_sha256']
    for seal in (ex10b_seal, ex13):
        assert seal['mask_sha256'] == mask_hashes and seal['pins'] == ex10['pins']
    for source in ('ex10', 'ex10b'):
        path = JOBS / source / 'runs.jsonl'
        assert Q.sha(path) == ex13['inputs'][str(path)]
    assert Q.sha(JOBS / 'ex10/runs.jsonl') == ex10b_seal['ex10_runs_sha256']
    (result10, result10b, result13) = (read(f'{s}/results.json') for s in ('ex10', 'ex10b', 'ex13'))
    c1 = {(r['pool'], r['leverage'], r['seed']): r for r in rows('ex10/runs.jsonl') if r['arm'] == 'C1'}
    diagnosis = read('ex1/diagnosis.json')
    cases = [c for c in diagnosis['cases'] if c['leg']]
    assert len(cases) == 28 and max(diagnosis['market']) == PERIOD[1]

    context = dk2.upstream.open_selection()
    Q.OUT = OUT
    assert context['pins'] == ex10['pins']
    refs = full_reference(context, mask_hashes)
    print('Saved all DK2-a cash seeds', flush=True)
    theta = H.config(read('ex1/results.json')['config'])
    gate = H.J.execution_inputs(context, theta, 'L2.8', 2, '2024', None)[4]
    segment_days = {(g['code'], context['days'][d]) for g in context['snap']['legs']
                    for d in range(g['first'], g['peak'] + 1)}
    archived = {}
    attributes, pendings = {}, {}
    with ((JOBS / 'ex10b/runs.jsonl').open() as runs,
          gzip.open(JOBS / 'ex10b/ledgers.jsonl.gz', 'rt') as ledgers):
        for raw, book in zip(runs, ledgers, strict=True):
            row = json.loads(raw)
            arm, pool, lev, seed = key = tuple(row[k] for k in ex10b.ARM_KEYS)
            if arm not in ('C1', 'R05'):
                continue
            ledger = json.loads(book)
            assert key == tuple(ledger[k] for k in ex10b.ARM_KEYS)
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            assert row['manifest']['period'] == PERIOD and row['manifest']['seeds'] == [seed]
            assert row['mask_sha256'] == (mask_hashes[str(seed)] if pool == 'full' else None)
            if arm == 'C1':
                ex10b.check_c1(row, c1[pool, lev, seed])
            if pool == 'L0':
                check = verify_unresolved_l0(context, row) if (arm, lev) == ('R05', 'L1') else None
                pendings[f'{arm}/{lev}'] = pending_rows(ledger, cases, context, check)
            else:
                archived[arm, lev, seed] = row
                assert dn.period_results(ledger['curve']) == row['periods']
                if arm == 'R05':
                    attributes[f'{lev}/{seed}'] = attribute(ledger, row, context, diagnosis['market'],
                                                           gate, segment_days)
    assert len(archived) == 44 and len(pendings) == 4
    pairs, values = {}, {}
    for lev in LEVERAGES:
        for seed in SEEDS:
            base = refs[lev, seed]
            assert base['manifest']['period'] == PERIOD and base['manifest']['seeds'] == [seed]
            values[f'DK2-a/{lev}/{seed}'] = summary(base)
            for arm in ('C1', 'R05'):
                row = archived[arm, lev, seed]
                assert base['captures'].keys() == row['captures'].keys()
                result = ex1.compare_row(row, base)
                assert result['delta'] is None and len(result['reasons']) == 1
                assert result['reasons'][0].startswith('timing differs:')
                pairs[f'{arm}/{lev}/{seed}'] = result
                values[f'{arm}/{lev}/{seed}'] = summary(row)
        for arm in ('C1', 'R05'):
            group = [values[f'{arm}/{lev}/{s}'] for s in SEEDS]
            for field, legacy in (('score', 'score'), ('cumulative', 'cumulative'), ('drawdown', 'drawdown'),
                                  ('weights', 'weights'), ('half', 'half')):
                mean = fmean(r[field] for r in group)
                near(mean, result13['metrics'][f'full/{lev}/{arm}'][legacy])
            near(fmean(r['score'] for r in group), result10b['groups'][f'full/{lev}/{arm}']['score'])
            if arm == 'C1':
                near(fmean(r['score'] for r in group), result10['groups'][f'full/{lev}/{arm}']['score'])
        for bucket, historic in zip(BUCKETS, ('pnl_in', 'pnl_out', 'pnl_short', 'pnl_margin'), strict=True):
            expected = result13['metrics'][f'full/{lev}/R05'][historic]
            actual = fmean(fsum(g.get(bucket, 0.) for g in attributes[f'{lev}/{s}']['by_state'].values())
                          for s in SEEDS)
            near(actual, expected)
    diffs = [pairs[f'C1/L2.8/{s}']['candidate'] - pairs[f'C1/L2.8/{s}']['reference'] for s in SEEDS]
    prior = read('orc3/pairs.json')
    near(fmean(diffs), prior['mean'])
    near(stdev(diffs) / sqrt(len(diffs)), prior['se'])

    for (arm, lev, seed), row in archived.items():
        other = archived['C1', lev, seed]
        if arm == 'R05':
            assert ex1.compare_row(row, other) == row['comparison']
    rss = max(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
              max(row['rss_mib'] for (lev, seed), row in refs.items() if lev == 'L1' and seed))
    assert rss <= 850
    save('results.json', dict(accounts=values, pairs=pairs, pnl=attributes, pending=pendings,
                              market_days=Counter(diagnosis['market'][d] for d in context['days']
                                                  if PERIOD[0] <= d <= PERIOD[1]),
                              mask_sha256=mask_hashes, rss_mib=rss))
    print(f'{len(values)} account summaries, {len(attributes)} cash reconciliations, peak RSS {rss:.1f} MiB')


if __name__ == '__main__':
    main()
