"""Reconcile K-pre trigger contention and replay a reserved-budget queue."""
from collections import Counter, defaultdict
import csv
from dataclasses import replace
import gzip
import os
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E2.diagnose import marks
from studies.martin_luk.flow.rounds.E2E2.gate import adapt
from studies.martin_luk.flow.rounds.VR1 import run as vr
from studies.trader_replication.contract.manifest import mismatches
from studies.trader_replication.execution import notional_room

ea, e19, prior = vr.ea, vr.e19, vr.base.prior
PERIOD, SEEDS = vr.PERIOD, vr.SEEDS
GROUPS = {('K-pre', 'L1'): e19.OUT, ('C-50', 'L2.8'): vr.OUT}
OUT = vr.OUT.with_name('qo1')
PREREG = Path(__file__).with_name('PREREG_CN.md')
TRIAL_WEIGHT = .15
DAILY = 'daily.csv'
ORDERS = 'displaced.csv'
PLANS = 'reservations.csv'
COMPARISONS = 'comparisons.jsonl'
METRICS = ('v4', 'coverage_2024', 'coverage_2025', 'half', 'money_share', '2024', '2025', 'compound', 'drawdown')
DAILY_FIELDS = ('arm', 'leverage', 'seed', 'day', 'held', 'daily_limit', 'room', 'submitted',
                'eligible_triggers', 'triggers', 'filled', 'funding', 'partial', 'slot_unsubmitted',
                'slot_excess', 'same_phase_split', 'open_rejects', 'intraday_rejects')
ORDER_FIELDS = ('arm', 'leverage', 'seed', 'day', 'code', 'overnight_rank',
                'phase', 'status', 'segment', 'fill_price', 'allocated', 'target')
PLAN_FIELDS = ('arm', 'leverage', 'seed', 'day', 'room', 'equity', 'gross', 'budget',
               'reserved', 'submitted', 'triggers', 'filled', 'funding')


def require_limits():
    group = Path('/sys/fs/cgroup') / Path(Path('/proc/self/cgroup').read_text().strip().split('::')[1]).relative_to('/')
    assert (group/'cpuset.cpus.effective').read_text().strip() == '0' and os.sched_getaffinity(0) == {0}
    quota, period = map(int, (group/'cpu.max').read_text().split())
    assert 5*quota == 2*period
    assert int((group/'memory.max').read_text()) <= 700*1024**2
    assert (group/'memory.swap.max').read_text().strip() == '0'
    assert (group/'pids.max').read_text().strip() == '1'
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'


def full_notional(trigger, stop, equity, buy_cost, sell_cost, weight=TRIAL_WEIGHT):
    risk_width = (trigger-stop + trigger*buy_cost + stop*sell_cost) / trigger
    return min(notional_room(weight, equity, 0., buy_cost), .005*equity/risk_width)


def funded_prefix(terms, equity, gross, gross_cap, buy_cost, sell_cost, weight=TRIAL_WEIGHT):
    budget = max(0., notional_room(gross_cap, equity, gross, buy_cost))
    remaining = budget
    reserved = {}
    for j, trigger, stop in terms:
        amount = full_notional(trigger, stop, equity, buy_cost, sell_cost, weight)
        if amount <= .001*equity or amount > remaining:
            break
        reserved[j] = amount
        remaining -= amount
    return budget, reserved


def observe_orders(panel, features, book, logits, mask, gate):
    def record(d, contenders, room):
        queues[d] = (contenders, room)

    queues = {}
    build = adapt(prior.orders, [('        pending = contenders[:room]',
                                  '        record(d, contenders, room)\n        pending = contenders[:room]')],
                  record=record)
    return build(panel, features, book, logits, 'E-a', False, mask, {}, None, gate=gate), queues


def measure(row, ledger, panel, features, context, book, logits, mask, spans, daily, missed):
    di, ci, codes = (context[k] for k in ('di', 'ci', 'codes'))
    identity = {k: row[k] for k in ('arm', 'leverage', 'seed')}
    gate = {di[g['day']]: g for g in ledger['gate']}
    assert [g['day'] for g in gate.values()] == ledger['curve']['days']
    orders, queues = observe_orders(panel, features, book, logits, mask,
                                    SimpleNamespace(daily_limit=lambda d: gate[d]['max_new']))
    trades = {(t['entry'], t['code']): t for t in ledger['trades']}
    fills = defaultdict(dict)
    for e in ledger['entries']:
        fills[e['day']][ci[e['code']]] = e
    assert len(trades) == sum(map(len, fills.values()))
    assert not any(t['why'] == 'margin_call' for t in trades.values())
    buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    opening, high, low = (panel[k] for k in ('open', 'high', 'low'))
    held = set()
    counts = Counter()
    for day, _, weights in marks(ledger, panel, context):
        d = di[day]
        assert gate[d]['cutoff'] == context['days'][d-1]
        orders.reserve(d, held)
        contenders, room = queues.pop(d)
        submitted = {e[1]: e for e in orders(d, None, held, None)}
        filled = fills[day]
        assert filled.keys() <= submitted.keys() and len(filled) == gate[d]['entries']
        assert room >= 0 and len(submitted) <= room
        phase_fills = Counter(e['phase'] for e in filled.values())
        phase_rejects = Counter()
        unposted, partial = 0, 0
        for rank, j in enumerate(contenders, 1):
            op, trigger = float(opening[d, j]), float(high[d-1, j])
            if not (0 < op < float('inf') and (op > trigger or high[d, j] > trigger)):
                assert j not in submitted
                continue
            phase = 'open' if op > trigger else 'intraday'
            price = max(op, trigger)
            code = codes[j]
            amount = target = None
            if rank > room:
                assert j not in submitted
                status = 'slot_unsubmitted'
                unposted += 1
            else:
                assert submitted[j][3] == price
                stop = float(low[d-1, j])
                assert 0 < stop < price and full_notional(price, stop, 1., buy, sell) > .001
                if j not in filled:
                    status = 'funding'
                    phase_rejects[phase] += 1
                else:
                    e = filled[j]
                    t = trades[day, code]
                    assert e['phase'] == phase and t['fill'] == price and t['stop'] == stop
                    amount = t['executions'][0]['shares'] * price
                    equity = amount / e['weight'] + amount*buy
                    target = full_notional(price, stop, equity, buy, sell)
                    assert amount <= target + 1e-9*equity
                    if amount >= target - 1e-9*equity:
                        continue
                    status = 'partial'
                    partial += 1
            missed.writerow(dict(identity, day=day, code=code, overnight_rank=rank, phase=phase,
                                 status=status, segment=int(d in spans.get(code, ())), fill_price=price,
                                 allocated=amount, target=target))
        demand = len(submitted)+unposted
        excess = max(0, demand-room)
        rejected = sum(phase_rejects.values())
        assert rejected == len(submitted)-len(filled)
        split = any(phase_fills[p] and phase_rejects[p] for p in phase_fills)
        daily.writerow(dict(identity, day=day, held=len(held), daily_limit=gate[d]['max_new'], room=room,
                            submitted=min(len(contenders), room), eligible_triggers=demand, triggers=len(submitted),
                            filled=len(filled), funding=rejected, partial=partial, slot_unsubmitted=unposted,
                            slot_excess=excess, same_phase_split=int(split), open_rejects=phase_rejects['open'],
                            intraday_rejects=phase_rejects['intraday']))
        counts.update(sessions=1, fills=len(filled), rejected=rejected, excess_days=int(bool(rejected or excess)))
        held = {ci[code] for code in weights}
    assert counts['fills'] == row['reject']['filled'] and counts['rejected'] == row['reject'].get('risk_or_gross', 0)
    assert row['reject'].keys() <= {'filled', 'risk_or_gross'}
    return counts


def pressure_orders(panel, features, book, logits, arm, delayed, mask, supply, details, *, gate):
    high, low = panel['high'], panel['low']
    plans = {}

    def limit(d, contenders, room, equity, gross, rules, weight):
        terms = ((j, float(high[d-1, j]), float(low[d-1, j])) for j in contenders[:room])
        budget, reserved = funded_prefix(terms, equity, gross, rules.max_gross,
                                         rules.buy_cost, rules.sell_cost, weight)
        provide.reserved = reserved
        plans[d] = dict(room=room, equity=float(equity), gross=float(gross), budget=float(budget),
                        reserved=float(sum(reserved.values())), submitted=len(reserved), orders=reserved)
        return list(reserved)

    build = adapt(prior.orders, [
        ('def reserve(d, positions):', 'def reserve(d, positions, equity, gross, rules, weight):'),
        ('        pending = contenders[:room]', '        pending = limit(d, contenders, room, equity, gross, rules, weight)'),
        ('        return triggered', "        assert all(j in provide.reserved for j in supply[d])\n"
                                     "        plans[d]['triggers'] = len(triggered)\n        return triggered"),
    ], limit=limit, plans=plans)
    provide = build(panel, features, book, logits, arm, delayed, mask, supply, details, gate=gate)
    provide.plans = plans
    return provide


def replay_engine():
    original_transform = prior.transform
    books = []

    def orders(*args, **kwargs):
        provider = pressure_orders(*args, **kwargs)
        books.append(provider.plans)
        return provider

    def transform(source):
        source = original_transform(source)
        source = prior.substitute(source, ".reserve(d, pos)",
                                  ".reserve(d, pos, cash + value(d-1), gross(d-1), day_rules, trial_weight)")
        return prior.substitute(source,
            '            val = min(cap_room, gross_room, risk_room)',
            "            val = min(cap_room, gross_room, risk_room, px['e2e13_prior_orders'].reserved[j])")

    # prior.replay_functions supplies its own order builder to gate.adapt.
    with (patch.object(prior, 'orders', orders), patch.object(prior, 'transform', transform)):
        simulate, run_case = prior.replay_functions()
    return simulate, run_case, books


def replay(ref, fingerprint, context, panel, features, flags, book, counts, logits, mask, below, spans, engine):
    simulate, run_case, books = engine
    arm, level, seed = (ref[k] for k in ('arm', 'leverage', 'seed'))
    policy = (prior.PriorPolicy(context, flags, level) if arm == vr.PRIOR
              else vr.e20.Policy(context, flags, level, arm))
    gate = e19.Gate('R-idx', context['days'], below)
    case = dict(arm='E-a', fold='pooled', delayed=False, pool='full', leverage=level, seed=seed)
    row, ledger = run_case(context, panel, features, book, counts, logits, policy.binding(simulate, panel, features),
                           case, mask, fingerprint, gate=gate)
    plans = books.pop()
    actual = e19.Manifest.from_dict(row['manifest'])
    sealed = e19.Manifest.from_dict(ref['manifest'])
    manifest = replace(actual, tool='QO1', pool=sealed.pool, timing=sealed.timing)
    assert not mismatches(manifest, sealed)
    assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
    assert row['mask_sha256'] == ref['mask_sha256']
    ledger.update(arm=arm, sort='PF1', gate=list(gate.trace.values()))
    row.update(arm=arm, sort='PF1', variant='funded_prefix', manifest=manifest.to_dict(), hard=e19.hard_lines(row),
               attribution=e19.attribution(ledger, row, panel, context, spans))
    assert not e19.audit_prices(ledger, panel, context)['outside_bar']
    for trade in ledger['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        first = trade['executions'][0]
        cap = plans[d]['orders'][j]
        assert first['price']*first['shares'] <= cap + 1e-10*plans[d]['equity']
    ledger['variant'] = row['variant']
    for name in ('stops', 'competition', 'attempts', 'proof_attempts'):
        ledger.pop(name, None)
    pairs = vr.e21.compare_rows(row, ref, {name: vr.METRICS[name] for name in METRICS})
    assert all(m['kind'] == 'diagnostic' and m['delta'] is None and len(m['reasons']) == 2 for m in pairs.values())
    return row, ledger, pairs, plans


def main():
    started = perf_counter()
    require_limits()
    assert PREREG.read_bytes() == (OUT/PREREG.name).read_bytes()
    outputs = DAILY, ORDERS, PLANS, vr.ACCOUNTS, vr.LEDGERS, COMPARISONS
    assert not any((OUT/name).exists() for name in (*outputs, 'manifest.json'))
    context, stages, panel, features, flags, original, below = vr.prepare()
    ea.Q.OUT = OUT
    _, _, (book, counts) = vr.base.supply(context, stages, panel, features, original)
    logits = ea.Preferences(context).values[0]
    spans = e19.segment_days(context)
    expected_days = [day for day in context['days'] if PERIOD[0] <= day <= PERIOD[-1]]
    inputs = {str(p): ea.Q.sha(p) for p in (PREREG, Path(__file__), Path(prior.__file__), Path(vr.__file__))}
    archives, totals = {}, {}
    with ((OUT/DAILY).open('x', newline='') as raw_days, (OUT/ORDERS).open('x', newline='') as raw_orders):
        daily = csv.DictWriter(raw_days, DAILY_FIELDS)
        missed = csv.DictWriter(raw_orders, ORDER_FIELDS)
        daily.writeheader()
        missed.writeheader()
        for (arm, level), directory in GROUPS.items():
            manifest_path = directory/'manifest.json'
            seal = ea.reading(manifest_path)
            inputs[str(manifest_path)] = ea.Q.sha(manifest_path)
            assert context['pins'] == seal['pins']
            for name in (vr.ACCOUNTS, vr.LEDGERS):
                p = directory/name
                inputs[str(p)] = ea.Q.sha(p)
                assert inputs[str(p)] == seal['outputs'][name]
            refs = {k: row for k, row in vr.archive_rows(directory)
                    if (k[0], k[1], k[3]) == (arm, level, vr.MAIN)}
            assert set(refs) == {(arm, level, seed, vr.MAIN) for seed in SEEDS}
            total = Counter()
            for ref, ledger in vr.archive_ledgers(directory, refs):
                assert ledger['curve']['days'] == expected_days
                assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ref['ledger_sha256'] == ledger['sha256']
                seed = ref['seed']
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == seal['masks'][str(seed)] == ref['mask_sha256'] == original['masks'][str(seed)]
                total.update(measure(ref, ledger, panel, features, context, book, logits, mask, spans, daily, missed))
            archives.update(refs)
            totals[f'{arm} {level}'] = dict(total)
            print(f'{arm} {level}: {dict(total)}', flush=True)

    ran = any(10*t['excess_days'] >= t['sessions'] for t in totals.values())
    if ran:
        index_prefix = {name: ea.Q.digest(vr.index_prefix(path)[1]) for name, path in e19.INDEX_FILES.items()}
        fingerprint = ea.Q.digest([inputs, index_prefix])
        ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
        engine = replay_engine()
        with ((OUT/vr.ACCOUNTS).open('x') as accounts, (OUT/COMPARISONS).open('x') as comparisons,
              gzip.open(OUT/vr.LEDGERS, 'xt', compresslevel=3) as ledgers, (OUT/PLANS).open('x', newline='') as stream):
            plans_out = csv.DictWriter(stream, PLAN_FIELDS)
            plans_out.writeheader()
            for seed in SEEDS:
                mask = ea.mask_for(panel['close'].shape, seed)
                for arm, level in GROUPS:
                    ref = archives[arm, level, seed, vr.MAIN]
                    row, ledger, comparison, plans = replay(
                        ref, fingerprint, context, panel, features, flags, book, counts, logits, mask, below, spans, engine)
                    assert len(plans) == len(expected_days)
                    for d, plan in plans.items():
                        g = ledger['gate'][d - context['di'][PERIOD[0]]]
                        assert plan['reserved'] <= plan['budget'] + 1e-12 and plan['submitted'] <= plan['room']
                        del plan['orders']
                        plans_out.writerow(dict(arm=arm, leverage=level, seed=seed, day=g['day'], **plan,
                                               filled=g['entries'], funding=plan['triggers']-g['entries']))
                    assert sum(p['triggers'] for p in plans.values()) == sum(row['reject'].values())
                    ea.dn.write_row(accounts, row)
                    ea.dn.write_row(ledgers, ledger)
                    ea.dn.write_row(comparisons, dict(arm=arm, leverage=level, seed=seed, metrics=comparison))
                print(f'Pressure seed {seed}, RSS {vr.base.pools.peak_rss():.1f} MiB', flush=True)
    else:
        outputs = DAILY, ORDERS
    vr.base.pools.DUMP(OUT/'manifest.json', dict(
        period=PERIOD, inputs=inputs, pins=context['pins'], totals=totals, pressure=ran,
        index_prefix={name: dict(bytes_read=vr.index_prefix(path)[2], last=PERIOD[-1],
                                 digest=ea.Q.digest(vr.index_prefix(path)[1])) for name, path in e19.INDEX_FILES.items()},
        seconds=perf_counter()-started, peak_rss_mib=vr.base.pools.peak_rss(),
        outputs={name: ea.Q.sha(OUT/name) for name in outputs}))


if __name__ == '__main__':
    main()
