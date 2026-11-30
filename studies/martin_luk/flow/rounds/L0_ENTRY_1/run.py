"""Run the three preregistered level-zero entry translations on the frozen panel."""
import argparse
from collections import Counter
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import shutil
import statistics
import time
from unittest.mock import patch

import numpy as np

from studies.martin_luk import rflow_evaluator as evaluator
from studies.martin_luk.flow import js_harness as harness, js1_concentration
from studies.trader_data.symbols import match
from studies.trader_replication import funnel, system
from studies.trader_replication.contract import Manifest, Timing, compare, timing

YEARS = ('2024', '2025')
CAPS = {'C0': None, 'C1': .05, 'C2': .03}
SEEDS = tuple(range(1, 6))
OUTPUT = Path('/root/replication-jobs/martin-l0-1')
INPUT = OUTPUT.parent / 'owner-l0/mh1/reconciliation.json'
EXPECTED = '50692eb518c93f3e4759aaed4ddfebea2e150a09c91bf2b8ab65f1d8f48fb039'


def resource_check(directory):
    if shutil.disk_usage(directory).free < 2 * 1024**3:
        raise RuntimeError('Disk free space below 2 GiB')
    if sum(p.stat().st_size for p in directory.iterdir() if p.is_file()) >= 200_000_000:
        raise RuntimeError('Round artifact budget exceeded')


def seed_orders(gate, mask):
    if mask is None:
        return
    eligible = gate.eligible
    retries = gate.retries
    gate.eligible = lambda d, night=False: [j for j in eligible(d, night) if not mask[d, j]]
    gate.retries = lambda d, pos, night: [j for j in retries(d, pos, night) if not mask[d, j]]


def translate(A, day, order, cap, group):
    priority, j, side, _, _, kind = order[:6]
    if side < 0:
        return order
    close, low = (float(A[key][day, j]) for key in ('close', 'low'))
    if not all(math.isfinite(v) and v > 0 for v in (close, low)) or low > close:
        return None
    adr = float(A['adr'][day-1, j]) / 200
    width = max(.01, min(cap, adr if math.isfinite(adr) else cap, (close-low)/close))
    stop = close * (1-width)
    priority = (priority[0], (group, *priority[1]))
    return (priority, j, side, close, stop, kind, None, *order[7:])


def order_filters(A, gate, cap, mask):
    seed_orders(gate, mask)
    deferred = []

    def morning(d, orders, positions, trades):
        orders = gate.morning(d, orders, positions, trades)
        if mask is not None:
            orders = [e for e in orders if not mask[d, e[1]]]
        if cap is None:
            return orders
        deferred[:] = [e for e in orders if e[2] > 0]
        return [e for e in orders if e[2] < 0]

    def close(d, orders, positions, trades):
        orders = gate.close(d, orders, positions, trades)
        if mask is not None:
            orders = [e for e in orders if not mask[d, e[1]]]
        if cap is None:
            return orders
        return [translated for group, batch in enumerate((deferred, orders)) for order in batch
                if (translated := translate(A, d, order, cap, group)) is not None]

    return morning, close


def manifest(summary, audit, seed, fingerprint):
    inputs = {'open': Timing('prior_close', 'prior_close', 'open'),
              'intraday': Timing('prior_close', 'prior_close', 'intraday'),
              'close': Timing('close', 'prior_close', 'close', 'preclose')}
    phases = {d.fill.phase for d in audit.decisions if d.action == 'open'}
    paths = tuple(path for phase, path in inputs.items() if phase in phases)
    timing_spec = paths[0] if len(paths) == 1 else Timing(paths=paths)
    return Manifest(**{**summary['manifest'], 'timing': timing_spec,
                       'seeds': (seed,), 'code': fingerprint,
                       'costs': summary['manifest']['costs'] + ';trial=0.015;trade_risk_max=0.005'})


def replay(context, theta, case, leverage, seed, mask, fingerprint):
    audit = evaluator.execution_timing()
    output = {}

    def run(x, t, lev, level, fold, window):
        start = time.perf_counter()
        A, book, rules, metadata, gate, regime, dynamic = harness.J.execution_inputs(x, t, lev, level, fold, window)
        assert regime is None and window is None
        morning, close = order_filters(A, gate, CAPS[case], mask)
        account, track = evaluator.simulate(A, book, rules, metadata, x['snap']['end'],
            day_book_filter=morning, close_book_filter=close, conservative_close_day0=True,
            compact_attempts=True, joint_policy=dynamic, trial_weight=.015, timing_audit=audit)
        output.update(account=account, rules=rules, A=A, track=track)
        return account, rules, book, time.perf_counter()-start, A

    with patch.object(harness.J, 'run', run):
        summary = harness.summary(context, theta, 0, leverage)
    assert not timing.check(audit.decisions)
    if case != 'C0':
        assert all(d.fill.phase == 'close' for d in audit.decisions if d.action == 'open')
    summary['manifest'] = manifest(summary, audit, seed, fingerprint).to_dict()
    summary['timing_audit'] = dict(decisions=len(audit.decisions), path_unknown=len(audit.path_unknown),
        same_close=sum(d.proxy == 'preclose' for d in audit.decisions), violations=0)
    summary['timing_audit']['open_phases'] = dict(Counter(d.fill.phase for d in audit.decisions if d.action == 'open'))
    output['summary'] = summary
    return output


def trade_detail(trade):
    return {k: trade[k] for k in ('code', 'entry', 'exit', 'side', 'kind', 'fill', 'stop', 'why', 'r', 'pnl', 'executions')}


def diagnostics(result, winners, legs):
    account, rules, A, summary = (result[k] for k in ('account', 'rules', 'A', 'summary'))
    trades = account['trades']
    keyed = {(t['code'], t['entry'], t['side']): t for t in trades}
    assert len(keyed) == len(trades)
    big = []
    for row in winners:
        code = match(row['code'], A['codes'])
        day = row['entry']
        trade = keyed.get((code, day, 1))
        leg = next((g for g in legs if g['code'] == code and g['first_date'] == day), None)
        capture = None if trade is None or leg is None else funnel.effective_coverage(
            A, dict(curve=account['curve'], trades=[trade]), [leg])[0]['capture']
        attempts = [q['reason'] for q in account['attempts'] if q['code'] == code and q['day'] == day]
        big.append(dict(id=row['id'], code=code, entry=day, his_r=row['his_r'], capture=capture,
            kept=bool(trade and (trade['r'] >= 5 or (capture is not None and capture >= .5))),
            trade=trade_detail(trade) if trade else None, attempts=attempts))
    day_zero = [trade_detail(t) for t in trades if t['why'] == 'stop_day0']
    gap = [trade_detail(t) for t in trades if t['why'] == 'gap_stop' and t['r'] < 0]
    concentration = js1_concentration.measure(account, **js1_concentration.account_costs(A, account, rules))
    summary.update(big_winners=big, entry_day_stops=day_zero, gap_losses=gap,
                   gap_loss_r=math.fsum(t['r'] for t in gap), concentration=concentration)
    return summary


def independent_inputs(result, winners):
    A, rules, account = (result[k] for k in ('A', 'rules', 'account'))
    best = sorted((r['trade'] for r in winners if r['trade'] and r['trade']['r'] > 0),
                  key=lambda t: -t['r'])[:2]
    assert len(best) == 2
    losses = sorted((t for t in account['trades'] if t['side'] > 0 and t['r'] < 0),
                    key=lambda t: (t['entry'], t['code']))
    best.extend((next(t for t in losses if t['why'] == 'gap_stop'),
                 next(t for t in losses if t['why'] in ('stop', 'close_stop'))))
    days = list(map(str, A['days']))
    codes = list(map(str, A['codes']))
    columns = dict(zip(codes, range(len(codes))))
    last_day = max(t['exit'] for t in best)
    # OHLC for the selected trades and close marks needed to reconstruct the other holdings.
    bars = {}
    for code in sorted({t['code'] for t in best}):
        j = columns[code]
        bars[code] = {name: [float(v) if np.isfinite(v) else None for v in A[name][:days.index(last_day)+1, j]]
                      for name in ('open', 'high', 'low', 'close')}
    marks = {code: [float(v) if np.isfinite(v) else None for v in A['close'][:days.index(last_day)+1, columns[code]]]
             for code in sorted({t['code'] for t in account['trades'] if t['entry'] <= last_day})}
    return dict(days=days[:days.index(last_day)+1], bars=bars, marks=marks,
                selected=[(t['code'], t['entry']) for t in best], rules=asdict(rules), account=account)


def run(directory):
    resource_check(directory)
    source_paths = (Path(__file__), Path(harness.__file__), Path(harness.J.__file__),
                    Path(evaluator.__file__), Path(system.__file__), Path(funnel.__file__),
                    Path(harness.match_score.__code__.co_filename))
    fingerprints = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths}
    fingerprint = harness.J.Q.digest(fingerprints)
    source = INPUT.read_bytes()
    source_digest = hashlib.sha256(source).hexdigest()
    assert source_digest == 'd4a2c6d4fab8350770c74f633d5cb64e590920f7f911b5b9675af05d7d2da6a9'
    big = [r for r in json.loads(source)['rows'] if r['side'] == 1 and r['status'] == 'ok' and r['big_label']]
    with (directory / 'results.json').open('w') as out, (directory / 'independent-inputs.json').open('w') as review:
        context = harness.load_context()
        assert all(r['entry'][:4] in YEARS for r in big)
        non_etf = set(context['A']['codes'])
        winners = [r for r in big if match(r['code'], non_etf)]
        assert len(winners) == 6 and [r['code'] for r in big if r not in winners] == ['US.TQQQ']
        theta = harness.config({})
        shape = harness.J.level_zero(context)['A']['close'].shape
        nominal, paired, cash = {}, {}, {}
        for case in CAPS:
            resource_check(directory)
            result = replay(context, theta, case, 'L2.8', 0, None, fingerprint)
            nominal[case] = diagnostics(result, big, context['snap']['legs'])
            if case == 'C0':
                assert nominal[case]['account_sha256'] == EXPECTED
            elif case == 'C1':
                review_data = independent_inputs(result, [r for r in nominal[case]['big_winners'] if r['code'] in non_etf])
                json.dump(review_data, review, allow_nan=False)
            cash[case] = replay(context, theta, case, 'L1', 0, None, fingerprint)['summary']
            print(case, 'nominal', nominal[case]['score']['score'], flush=True)
        for seed in SEEDS:
            resource_check(directory)
            mask = np.random.default_rng(1000+seed).random(shape) < .02
            paired[seed] = {case: replay(context, theta, case, 'L2.8', seed, mask, fingerprint)['summary'] for case in CAPS}
            print(seed, {k: v['score']['score'] for k, v in paired[seed].items()}, flush=True)
        comparisons = {case: [score_pair(paired[seed][case], paired[seed]['C0']) for seed in SEEDS]
                       for case in ('C1', 'C2')}
        stats = {}
        for case, contrasts in comparisons.items():
            diffs = [c['candidate'] - c['reference'] for c in contrasts]
            stats[case] = dict(mean=statistics.fmean(diffs), se=statistics.stdev(diffs)/math.sqrt(len(diffs)),
                diagnostics=contrasts, nominal=score_pair(nominal[case], nominal['C0']))
        json.dump(dict(config=theta, fold='2024', source_fingerprints=fingerprints, big_sample_sha256=source_digest,
            nominal=nominal, L1=cash, paired=paired, comparisons=stats), out, allow_nan=False)


def score_pair(candidate, reference):
    result = compare((Manifest.from_dict(candidate['manifest']), candidate),
                     (Manifest.from_dict(reference['manifest']), reference), lambda row: row['score']['score'])
    assert result['kind'] == 'diagnostic' and result['delta'] is None
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    run(parser.parse_args().output)
