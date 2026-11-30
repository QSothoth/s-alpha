"""Replay only gate-eligible variants with written and AUD7 execution."""

from dataclasses import replace
import gzip
from itertools import product
from math import isclose
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E19 import run as e19
from studies.martin_luk.flow.rounds.E2E19.report import check_weak_exits
from studies.martin_luk.flow.rounds.E2E20.measure import references
from studies.martin_luk.flow.rounds.E2E20.run import ACCOUNTS, COMPARISONS, LEDGERS, case_key
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows
from studies.martin_luk.flow.rounds.E2E5.signals import SALE_REASONS
from studies.martin_luk.flow.rounds.E2E11.run import METRICS

from .preflight import LEVELS, OUT, PREFLIGHT, base, ea
from .trail import ARMS, ENTRY_STOP, MAIN, STRESS, Lines, Policy, replays

MANIFEST = OUT/'manifest.json'
OUTPUTS = ACCOUNTS, LEDGERS, COMPARISONS
PATHS = MAIN, STRESS
AUD7 = OUT.with_name('aud7')


def identity(row):
    return row['arm'], row['leverage'], row['seed'], row['path']


def audit(ledger, panel, features, context, orders, lines, active_days):
    fills = base.prior.audit_fills(ledger, panel, features, context, orders)
    check_weak_exits(ledger, panel, context)
    di, ci = context['di'], context['ci']
    arm, stress = ledger['arm'], ledger['path'] == STRESS
    stress_fills = trail_fills = events = 0
    for trade in ledger['trades']:
        j, d = ci[trade['code']], di[trade['entry']]
        last = trade['executions'][-1]
        expected_stop = stress and panel['low'][d, j] <= trade['stop']
        assert (last['action'] == ENTRY_STOP) == expected_stop
        for event in trade['executions']:
            k, action, price = di[event['time']], event['action'], event['price']
            if action != 'end':
                assert 0 < panel['low'][k, j] <= price <= panel['high'][k, j]
                events += 1
            if action == ENTRY_STOP:
                assert d == k and price == trade['stop']
                stress_fills += 1
            elif action != 'entry':
                assert k > d or action == 'end'
            if action == 'add':
                assert d < di[event['proof_day']] < k
            if action in ARMS.values():
                signal = di[event['signal_day']]
                assert action == ARMS[arm] and d < signal < k
                assert context['days'][signal] not in active_days
                width = trade['fill']-trade['stop']
                closings = panel['close'][d+1:signal+1, j].astype(float)
                openings = panel['open'][d+1:signal+1, j]
                armed = ((closings-trade['fill'])/width >= 2) & (openings > 0)
                assert any(armed)
                threshold = lines.threshold(arm, signal, j, any(armed[:-1]))
                assert panel['low'][d, j] <= closings[-1] < threshold
                assert price == panel['open'][k, j]
                assert not any(panel['open'][signal+1:k, j] > 0)
                trail_fills += 1
    return dict(fills, first_day_stops=stress_fills, trail=trail_fills, executable_events=events)


def verify_aud7(ledger, reference):
    def executions(trades):
        return {(t['code'], t['entry']): t for t in trades}

    actual, expected = map(executions, (ledger['trades'], reference['trades']))
    assert actual.keys() == expected.keys(), (len(actual), len(expected), sorted(actual.keys() ^ expected.keys())[:8])
    assert ledger['curve']['days'] == reference['curve']['days']
    for key in actual:
        trade, target = actual[key], expected[key]
        for field in ('exit', 'why'):
            assert trade[field] == target[field], (key, field, trade[field], target[field])
        for field in ('fill', 'stop', 'pnl'):
            assert isclose(trade[field], target[field], abs_tol=2e-12, rel_tol=2e-12), (key, field)
        for left, right in zip(trade['executions'], target['executions'], strict=True):
            assert all(left[field] == right[field] for field in ('time', 'action'))
            assert all(isclose(left[field], right[field], abs_tol=2e-12, rel_tol=2e-12)
                       for field in ('price', 'shares'))
    error = max(abs(a-b) for a, b in zip(ledger['curve']['equity'], reference['curve']['equity'], strict=True))
    assert error <= 2e-12, error
    return dict(trades=len(actual), equity_error=error)


def main():
    started = perf_counter()
    base.require_systemd_limits()
    assert not any((OUT/name).exists() for name in (*OUTPUTS, MANIFEST.name))
    gate_record = ea.reading(PREFLIGHT)
    hashes = gate_record['inputs']
    assert all(ea.Q.sha(p) == h for p, h in hashes.items())
    seal = ea.reading(base.OUT/'manifest.json')
    refs = references()
    context, stages, panel, features, flags, original = base.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] == gate_record['pins']
    _, below = e19.market_inputs(context['days'])
    _, _, (orders, counts) = base.supply(context, stages, panel, features, original)
    logits = ea.Preferences(context).values[0]
    spans = e19.segment_days(context)
    lines = Lines(context['days'], panel)
    engines = replays()
    ea.SALE_REASONS |= SALE_REASONS | {base.prior.WEAK_EXIT, *ARMS.values()}
    audits = {level: AUD7/f'{level}-entry-day-stop-reconciled.json' for level in LEVELS}
    files = (Path(__file__), PREFLIGHT, Path(base.prior.__file__), Path(e19.__file__), *audits.values())
    hashes.update({str(p): ea.Q.sha(p) for p in files})
    fingerprint = ea.Q.digest(hashes)
    eligible = [arm for arm, g in gate_record['arms'].items() if g['replay']]
    half_gate, rows, reproduced = {}, {}, {}

    def archived(arm, level, seed):
        return refs[case_key(arm, level, seed)]

    def control(level, seed, path):
        return archived(base.PRIOR, level, seed) if path == MAIN else rows[base.PRIOR, level, seed, path]

    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        def replay(arm, level, seed, path, mask):
            simulate, run_case = engines[path]
            budget = e19.Gate('R-idx', context['days'], below)
            policy = Policy(context, flags, level, arm, lines)
            case = dict(arm='E-a', fold='pooled', delayed=False, pool='full', leverage=level, seed=seed)
            ref = archived(base.PRIOR, level, seed)
            # Include the stress reason in behavior rates for this path only.
            stops = ea.dn.STOPS | {ENTRY_STOP} if path == STRESS else ea.dn.STOPS
            with patch.object(ea.dn, 'STOPS', stops):
                row, ledger = run_case(context, panel, features, orders, counts, logits,
                                       policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
            assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
            assert row['mask_sha256'] == ref['mask_sha256'] == seal['masks'][str(seed)]
            ledger.update(arm=arm, path=path, sort='PF1', gate=list(budget.trace.values()))
            trace = [(g['day'], g['cutoff'], g['index_below']) for g in ledger['gate']]
            assert ea.Q.digest(trace) == gate_record['index_gate_sha256']
            prior_manifest = e19.Manifest.from_dict(ref['manifest'])
            manifest = replace(prior_manifest, tool='E2E21', code=fingerprint)
            active = policy.audit(ledger, panel, context)
            assert active['active_days'] == e19.states(ledger['curve'], level)
            row.update(arm=arm, path=path, sort='PF1', hard=e19.hard_lines(row), manifest=manifest.to_dict(),
                       policy=active, attribution=e19.attribution(ledger, row, panel, context, spans),
                       taste=e19.taste(ledger, features, context),
                       expectation=e19.closed_returns(ledger, spans, context),
                       exit_audit=audit(ledger, panel, features, context, orders, lines, set(active['active_days'])))
            k = identity(row)
            assert k not in rows and k == identity(ledger)
            if arm == base.PRIOR and seed == 0:
                if path == MAIN:
                    assert row['ledger_sha256'] == ref['ledger_sha256'] and row['summary'] == ref['summary']
                    reproduced[level, path] = dict(ledger_sha256=row['ledger_sha256'])
                else:
                    reproduced[level, path] = verify_aud7(ledger, ea.reading(audits[level]))
            rows[k] = row
            for name in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(name, None)
            ea.dn.write_row(accounts, row)
            ea.dn.write_row(ledgers, ledger)
            print(f'{arm} {level} {path} seed {seed}: {row["summary"]["v4"]:.2f}, '
                  f'half {row["summary"]["half"]}, RSS {base.pools.peak_rss():.1f} MiB', flush=True)

        mask = ea.mask_for(panel['close'].shape, 0)
        for level, path in product(LEVELS, PATHS):
            replay(base.PRIOR, level, 0, path, mask)
        for arm in eligible:
            checks = {}
            for level, path in product(LEVELS, PATHS):
                replay(arm, level, 0, path, mask)
                checks[f'{level}/{path}'] = dict(candidate=rows[arm, level, 0, path]['summary']['half'],
                                                 reference=control(level, 0, path)['summary']['half'])
            extended = all(g['candidate'] >= g['reference'] for g in checks.values())
            half_gate[arm] = dict(checks=checks, expanded=extended)
            print(f'{arm} expansion: {extended}', flush=True)
        full = [arm for arm, result in half_gate.items() if result['expanded']]
        for seed in ea.SEEDS[1:]:
            mask = ea.mask_for(panel['close'].shape, seed)
            for level in LEVELS:
                replay(base.PRIOR, level, seed, STRESS, mask)
            for arm, level, path in product(full, LEVELS, PATHS):
                replay(arm, level, seed, path, mask)

    with (OUT/COMPARISONS).open('x', encoding='utf-8') as stream:
        for k, row in rows.items():
            arm, level, seed, path = k
            if arm == base.PRIOR:
                continue
            for other, ref in ((base.PRIOR, control(level, seed, path)), (base.BASE, archived(base.BASE, level, seed))):
                comparison = compare_rows(row, ref, METRICS)
                assert comparison['v4']['kind'] == 'diagnostic' and comparison['v4']['delta'] is None
                ea.dn.write_row(stream, dict(candidate=k, reference=other, metrics=comparison))
    base.pools.DUMP(MANIFEST, dict(inputs=hashes, pins=context['pins'], half_gate=half_gate, count=len(rows),
                                  reproduced=[dict(level=k[0], path=k[1], **v) for k, v in reproduced.items()],
                                  seconds=perf_counter()-started, peak_rss_mib=base.pools.peak_rss(),
                                  outputs={p: ea.Q.sha(OUT/p) for p in OUTPUTS}))


if __name__ == '__main__':
    main()
