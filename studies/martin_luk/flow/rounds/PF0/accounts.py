"""Level-zero DK2-a execution and the public-date rolling-list diagnostic."""
from collections import Counter
from dataclasses import asdict, replace
import json
from pathlib import Path
from unittest.mock import patch

from studies.martin_luk.flow import js1_concentration
from studies.martin_luk.flow.rounds.DK2 import upstream as dk2
from studies.martin_luk.flow.rounds.DK2.orders import Orders
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_data.symbols import match
from studies.trader_replication import systems
from studies.trader_replication.contract import Manifest, compare, timing

OUT = Path('/root/replication-jobs/pf0')
PUBLIC = {'lS9zbnLi1Gg': '2025-05-01', 'VKNEJA5r8zw': '2026-02-01',
          '56ECvN_79n0': '2025-11-26'}
H = dn.harness


def roster(context):
    activation = {}
    source_counts = Counter()
    for row in context['rows']:
        source = row['source'].split('@')[0]
        code = match(row['ticker'], context['ci'])
        source_counts[source, code is not None] += 1
        if source in PUBLIC and code is not None:
            after = row['window_hi'] or row['entry_date']
            available = next((day for day in context['days'] if day > after and day >= PUBLIC[source]), None)
            if available:
                activation[code] = min(activation.get(code, available), available)
    return activation, [{'source': k, 'mapped': mapped, 'rows': n}
                        for (k, mapped), n in sorted(source_counts.items())]


def rolling_gate(gate, activation):
    known = {gate.ci[code]: day for code, day in activation.items()}
    allowed = [{j for j, start in known.items() if day >= start} for day in gate.days]
    eligible, retries, shape = gate.eligible, gate.retries, gate.shape
    gate.eligible = lambda d, night=False: [j for j in eligible(d, night) if j in allowed[d]]
    gate.retries = lambda d, pos, night: [j for j in retries(d, pos, night) if j in allowed[d]]
    gate.shape = lambda d, ids: shape(d, [j for j in ids if j in allowed[d]])
    # Native V can enter outside eligible(); restrict before every shortlist.
    top = gate.top
    gate.top = lambda ids, d, limit=None: top(set(ids) & allowed[d], d, limit)
    # Restrict the frozen short supply before its existing daily sub-limit.
    gate.x = dict(gate.x, shorts={i: [[e for e in entries if e[1] in allowed[d]]
                  for d, entries in enumerate(book)] for i, book in gate.x['shorts'].items()})
    return allowed


def replay(context, theta, arm, leverage, frozen_rules, activation, features=None, flags=None):
    captured = {}
    audit = dn.evaluator.execution_timing()
    level = int(arm == 'L1')
    source = H.J.Q.sha(__file__)

    def run(x, t, lev, _, fold, window):
        A, book, rules, metadata, gate, regime, dynamic = H.J.execution_inputs(x, t, lev, level, fold, window)
        assert regime is None and dynamic is None and window is None
        if arm == 'L0':
            # Level zero adds a management alias for the ledger short orders. DK2-a has the same
            # underlying short policy; preserve the exact DK2-a rules object for the diagnostic.
            management = dict(rules.management_by_kind)
            assert management.pop('s_r036_close') == management['s_js1']
            rules = replace(rules, management_by_kind=management)
            wanted = {(g['first'], gate.ci[g['code']]) for g in x['snap']['legs']}
            for r in x['rows']:
                code = match(r['ticker'], gate.ci)
                if r['entry_date'] and r['side'] == 'long' and code:
                    wanted.add((x['di'][r['entry_date']], gate.ci[code]))
            assert wanted == {(d, j) for d, ids in gate.targets.items() for j in ids}
            morning, close, rejected = dn.order_filters(A, gate, 'ema', None, {})
            captured.update(targets=len(wanted), target_shorts=sum(len(row) for row in book))
        else:
            # Level 1's stock-pool filter is only a permissive superset of the rolling list.
            gate.x = dict(gate.x, names=set(activation))
            allowed = rolling_gate(gate, activation)
            adapter = Orders(gate, features, flags, True, False)
            morning, close, rejected = adapter.morning, adapter.close, adapter.rejected
            captured['roster_sizes'] = [len(allowed[d]) for d, day in enumerate(x['days']) if day >= '2024']
        settings = asdict(rules)
        prior = json.loads(json.dumps(settings))
        assert prior == frozen_rules, {k: (v, frozen_rules[k]) for k, v in prior.items() if v != frozen_rules[k]}
        ac, track = dn.evaluator.simulate(A, book, rules, metadata, x['snap']['end'],
            day_book_filter=morning, close_book_filter=close, conservative_close_day0=True,
            compact_attempts=True, trial_weight=.015, timing_audit=audit, daily_long='ema')
        captured.update(account=ac, A=A, settings=settings, track=track, rules=rules, rejected=dict(rejected))
        return ac, rules, book, 0., A

    with patch.object(H.J, 'run', run):
        summary = H.summary(context, theta, level=level, lev=leverage)
    ac, A = captured.pop('account'), captured.pop('A')
    rules, track = captured.pop('rules'), captured.pop('track')
    assert not timing.check(audit.decisions)
    if arm == 'L1':
        assert all(t['code'] in activation and activation[t['code']] <= t['entry'] for t in ac['trades'])
    else:
        assert all(t['side'] > 0 for t in ac['trades'])
    columns = {str(c): j for j, c in enumerate(A['codes'])}
    costs = systems.stock_costs(rules.buy_cost, rules.sell_cost, rules.margin_rate, rules.borrow_rate, rules.max_gross)
    pool = dict(kind='hindsight' if arm == 'L0' else 'rolling_known',
                id='his-ledger-tickets-and-dates' if arm == 'L0' else 'confirmed-public-martin-ledger')
    manifest = replace(Manifest.from_dict(summary['manifest']), pool=pool, seeds=(0,), code=source,
        costs=costs+';trial=0.015', tool='PF0', period=(ac['curve']['days'][0], ac['curve']['days'][-1]))
    summary.update(captured, manifest=manifest.to_dict(),
        ledger_sha256=H.J.Q.digest([ac['trades'], ac['curve']]),
        periods=dn.period_results(ac['curve']), capital=dn.capital(A, ac, dict(context, ci=columns)),
        concentration=js1_concentration.measure(ac, **js1_concentration.account_costs(A, ac, rules)),
        entries=dict(Counter('long' if t['side'] == 1 else 'short' for t in ac['trades'])),
        timely=[g['key'] for g in context['snap']['legs'] if any(t['side'] > 0 and t['code'] == g['code']
                and g['first_date'] <= t['entry'] <= context['days'][(g['first']+g['peak'])//2]
                for t in ac['trades'])],
        timing_check=dict(violations=0, decisions=len(audit.decisions), path_unknown=len(audit.path_unknown),
                          fills=dict(Counter(d.fill.phase for d in audit.decisions if d.action == 'open'))),
        max_daily=max(track['new']), max_holdings=max(track['open']))
    return summary, dict(trades=ac['trades'], curve=ac['curve'])


def main():
    dn.resources(OUT)
    upstream = json.loads((dk2.OUT/'upstream.json').read_text())
    bands = upstream['filter']['levels'][upstream['filter']['chosen']]['bands']
    source = dk2.OUT/'runs.jsonl'
    frozen = {}
    with source.open() as rows:
        for line in rows:
            row = json.loads(line)
            if row['arm'] == 'DK2-a' and row['mode'] == 'original':
                frozen[row['leverage'], row['seed']] = row
    theta = H.config({})
    reference = frozen['L2.8', 0]
    assert len([k for k in frozen if k[0] == 'L2.8']) == 11
    with (OUT/'accounts.json').open('w') as result, (OUT/'diagnostic-ledgers.jsonl').open('w') as trades:
        context = dk2.open_selection()
        assert context['pins'] == upstream['pins']
        features, flags, _ = dk2.prepare(context, None, saved_bands=bands)
        activation, sources = roster(context)
        arms = {}
        for arm in ('L0', 'L1'):
            for lev in ('L2.8', 'L1'):
                dn.resources(OUT)
                report, ledger = replay(context, theta, arm, lev, frozen[lev, 0]['settings'],
                                         activation, features, flags)
                arms[arm, lev] = report
                dn.write_row(trades, dict(arm=arm, leverage=lev, **ledger))
                print(arm, lev, report['score']['score'], report['entries'], flush=True)
        score = lambda row: row['score']['score']
        comparisons = {a: compare((Manifest.from_dict(arms[a, 'L2.8']['manifest']), arms[a, 'L2.8']),
                        (Manifest.from_dict(reference['manifest']), reference), score) for a in ('L0', 'L1')}
        assert all(r['kind'] == 'diagnostic' and r['delta'] is None for r in comparisons.values())
        dn.write_row(result, dict(arms={a: {lev: arms[a, lev] for lev in ('L2.8', 'L1')} for a in ('L0', 'L1')},
            seed0={k: reference[k] for k in ('annual','periods','score','capital','capture_count','settings','manifest')},
            seed0_cash=frozen['L1', 0]['periods'], score_mean=sum(score(v) for k,v in frozen.items() if k[0]=='L2.8')/11,
            comparisons=comparisons, roster=activation, sources=sources, pins=context['pins'], theta=theta))


if __name__ == '__main__':
    main()
