"""Measure and replay stop-and-reclaim opportunities in the selection lab."""
from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import asdict, replace
from math import isfinite
import os
from pathlib import Path
from statistics import fmean, median

from . import ar1, ar4, cache, fz3, fz5, fz6, hl1, hl2, replay, reentry
from .engine import ReentryQueue
from .gt1 import hard_lines, pair, paired_stats
from .guard import JOBS, L1, L2, install_guard, preflight_check, read_json, sha256
from .open_audit import LOG_DIR
from .reentry import CHANNEL, STOP_EXITS, WINDOW, StoppedLong, forward_trade

OUT = JOBS / 'hl3'
PREREG_SHA = 'dfd55f3361b911c2d89f404480e5cec3b5ac1eca0de55aa78e0b9e9b177dd95e'
BASES = {hl2.L1_BASE: 'L1', ar1.U: 'L2.8'}
STAGES = (*ar1.MAIN, *ar1.STRESS)
ARMS = {f'{base} / {arm}': (base, arm) for base in BASES for arm in ('RE-1', 'RE-1n')}


def load_freeze():
    if sha256(OUT / 'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('HL3 preregistration changed')
    return hl1.load_freeze()


def start_runner(out, frozen):
    preflight_check(out, (out,))
    grids = (Path(asset['score_grid']) for asset in frozen['model_assets'].values())
    guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), (L1, L2, cache.HARNESS),
                          (*grids, *replay.INDEX_FILES.values()))
    runner = replay.Replay(out, guard)
    fz3.verify_inputs(runner, frozen)
    return runner


def stage_inputs(runner, frozen, stage):
    recipes, archives = hl2.stage_inputs(runner, frozen, stage)
    return {base: recipes[base] for base in BASES}, {base: archives[base] for base in BASES}


def near_status(runner, d, j):
    close = runner.panel['close'][d, j]
    fast = runner.panel['e9'][d, j]
    adr = runner.features.adr[d, j]
    if not all(map(isfinite, (close, fast, adr))) or min(close, fast, adr) <= 0:
        return 'missing', None
    ext = float((close / fast - 1) / adr)
    return ('above' if ext > .6 else 'below' if ext < -.8 else 'near'), ext


def measure(runner, recipe, row, tape):
    ctx, panel = runner.context, runner.panel
    di, ci, days = (ctx[k] for k in ('di', 'ci', 'days'))
    end = di[tape['curve']['days'][-1]]
    legs, by_code = defaultdict(list), defaultdict(list)
    for leg in ctx['snap']['legs']:
        if leg['key'] in row['captures']:
            legs[leg['code']].append(leg)
    for trade in tape['trades']:
        if trade['side'] == 1:
            by_code[trade['code']].append(trade)
    stops, opportunities = [], []
    for code, trades in by_code.items():
        trades.sort(key=lambda t: t['entry'])
        j = ci[code]
        for i, trade in enumerate(trades):
            if trade['why'] not in STOP_EXITS:
                continue
            stopped = StoppedLong.from_bars(panel, j, di[trade['entry']], di[trade['exit']])
            hold = stopped.exit - stopped.entry
            stops.append(dict(code=code, exit=trade['exit'], hold=hold,
                              full_window=stopped.exit+WINDOW+1 <= end))
            for d in range(stopped.exit+1, min(end-1, stopped.exit+WINDOW)+1):
                if not stopped.reclaim(panel, j, d):
                    continue
                status, extension = near_status(runner, d, j)
                next_entry = trades[i+1]['entry'] if i+1 < len(trades) else None
                opportunities.append(dict(
                    code=code, entry=trade['entry'], exit=trade['exit'], hold=hold, why=trade['why'],
                    high=stopped.high, signal=days[d], order_day=days[d+1], near=status, extension=extension,
                    in_legs=[g['key'] for g in legs[code] if g['first'] <= d <= g['peak']],
                    order_legs=[g['key'] for g in legs[code] if g['first'] <= d+1 <= g['peak']],
                    already_reentered=next_entry is not None and next_entry <= days[d],
                    ordinary_next=next_entry == days[d+1],
                    forward=forward_trade(panel, j, d+1, end, recipe.queue.gap_adr,
                                          runner.features.adr[d, j], row['settings']['buy_cost'],
                                          row['settings']['sell_cost'])))
                break
    return dict(stops=stops, opportunities=opportunities)


def precheck(out, frozen):
    runner = start_runner(out, frozen)
    recipes, archives = stage_inputs(runner, frozen, 'pooled')
    rows, exact = {}, {}
    for base, level in BASES.items():
        recipe = recipes[base]
        row, tape = runner.evaluate(recipe, level, 0)
        exact[base] = fz6.exact(row, archives[base]['0'])
        rows[base] = measure(runner, recipe, row, tape)
    hits = sorted({(r['code'], r['exit']) for data in rows.values() for r in data['opportunities']
                   if r['hold'] <= 3 and r['in_legs'] and r['near'] in ('above', 'below')})
    assert not runner.guard.denied
    cache.write_json(OUT / 'precheck.json', dict(rows=rows, exact=exact, threshold_hits=hits,
                                                use_fast=len(hits) >= 3, guard_denied=runner.guard.denied))
    print(f'HL3: {len(hits)} unique near-blocked short-hold opportunities in public legs', flush=True)


def retry_fills(runner, recipe, tape):
    ctx, panel = runner.context, runner.panel
    di, ci = ctx['di'], ctx['ci']
    previous, filled, used = {}, [], set()
    traces = {(r['code'], r['day']): r for r in tape['reentry']}
    assert len(traces) == len(tape['reentry'])
    for trade in sorted(tape['trades'], key=lambda t: t['entry']):
        code = trade['code']
        if trade['channel'] == CHANNEL:
            prev = previous[code]
            entry, exit, d = map(di.__getitem__, (prev['entry'], prev['exit'], trade['entry']))
            p, j = d-1, ci[code]
            trace = traces[code, trade['entry']]
            stop = StoppedLong.from_bars(panel, j, entry, exit)
            assert prev['why'] in STOP_EXITS and prev['side'] == trade['side'] == 1
            assert recipe.queue.max_stop_hold is None or exit-entry <= recipe.queue.max_stop_hold
            assert stop.reclaim(panel, j, p) and not any(stop.reclaim(panel, j, k) for k in range(exit+1, p))
            assert (trace['entry'], trace['exit'], trace['signal']) == (prev['entry'], prev['exit'], trade['signal_day'])
            identity = code, entry, exit
            assert identity not in used
            used.add(identity)
            assert all(trace['screens'].values()) and trace['submitted']
            assert not (trace['ordinary'] or trace['masked'] or trace['cooldown'])
            assert near_status(runner, p, j)[0] in ('above', 'below')
            assert trade['stop'] == panel['low'][p, j]
            opening, trigger = panel['open'][d, j], panel['high'][p, j]
            if recipe.queue.mode == 'next_open':
                assert trade['fill'] == opening
            else:
                assert trace['reserved'] and (opening > trigger or panel['high'][d, j] > trigger)
                assert trade['fill'] == max(opening, trigger)
            trace['filled'] = True
            filled.append({k: trade[k] for k in ('code', 'signal_day', 'entry', 'exit', 'fill', 'stop',
                                                  'pnl', 'ret_invested', 'why')} | {'prior_exit': prev['exit']})
        previous[code] = trade
    return filled


def evaluate(runner, recipe, base, arm, seed, *, details):
    if arm:
        recipe = replace(recipe, queue=ReentryQueue(**asdict(recipe.queue), max_stop_hold=3 if arm == 'RE-1' else None))
    row, tape = runner.evaluate(recipe, BASES[base], seed)
    weights = [e['weight'] for e in tape['entries']]
    weights.extend(e['weight_after'] for e in ar4.additions(tape))
    row['gt1'] = dict(max_active=max(weights, default=0.))
    fz5.check_account(row, recipe, BASES[base], seed)
    capture, trades = hl1.capture_trades(runner, tape, keep_details=details)
    captures = {k: v for k, v in row['captures'].items() if v['capture'] is not None}
    touch = replay.coverage_counts(runner.context, tape, captures)
    assert len(row['captures']) == 28 or recipe.fold != 'pooled'
    trace = tape.get('reentry', [])
    fills = retry_fills(runner, recipe, tape) if arm else []
    closed = [t for t in fills if t['why'] != 'end']
    row['name'] = f'{base} / {arm}' if arm else base
    row['hl3'] = dict(capture,
        holding=median(t['days'] for t in tape['trades'] if t['side'] == 1 and t['why'] != 'end'),
        touch=touch['held'], segments=len(row['captures']),
        segments_captured=sum(s['capture'] >= .30 for s in captures.values()),
        hard_lines=hard_lines(row), reclaims=len(trace),
        near_outside=sum(r['screens']['near_outside'] for r in trace),
        near_only=sum(all(r['screens'].values()) and not r['ordinary'] for r in trace),
        reserved=sum(r['reserved'] for r in trace), submitted=sum(r['submitted'] for r in trace),
        reentries=len(fills), closed=len(closed), pnl=sum(t['pnl'] for t in closed),
        marked_pnl=sum(t['pnl'] for t in fills if t['why'] == 'end'),
        wins=sum(t['pnl'] > 0 for t in closed))
    if details:
        row['hl3_trades'] = trades
    if arm:
        row['retry_fills'] = fills
        if seed == 0:
            row['retry_trace'] = trace
    return row


def source_digest():
    return replay.digest([PREREG_SHA, *(sha256(p) for p in (
        replay.engine.__file__, replay.__file__, reentry.__file__, __file__))])


def run_stage(runner, frozen, stage, arms, seeds, data=None):
    recipes, archives = stage_inputs(runner, frozen, stage)
    selected = tuple(dict.fromkeys(ARMS[label][0] for label in arms))
    if data is None:
        data = dict(controls={base: {} for base in selected}, rows={label: {} for label in arms},
                    pairs={label: {} for label in arms}, exact={})
    for seed in seeds:
        key = str(seed)
        for base in selected:
            recipe = recipes[base]
            reference = evaluate(runner, recipe, base, None, seed, details=stage == 'pooled')
            data['exact'].setdefault(base, {})[key] = fz6.exact(reference, archives[base][key])
            data['controls'][base][key] = reference
            for label in arms:
                owner, arm = ARMS[label]
                if owner != base:
                    continue
                row = evaluate(runner, recipe, base, arm, seed, details=stage == 'pooled')
                if not row['hl3']['reentries']:
                    fz6.exact(row, reference)
                match = pair(row, reference)
                assert all(d['kind'] == 'diagnostic' and not any(' differs:' in why for why in d['reasons'])
                           for d in match.values())
                data['rows'][label][key] = row
                data['pairs'][label][key] = match
                if seed == 0:
                    print(f'{stage} {label}: {row["hl3"]["reentries"]} reentries, '
                          f'{row["hl3"]["near_only"]} near-only signals', flush=True)
    assert not runner.guard.denied
    return dict(data, stage=stage, metric='hl3', code=source_digest(), guard_denied=runner.guard.denied)


def decide(stages, arms, *, use_fast):
    results = {}
    for label in arms:
        base, _ = ARMS[label]
        own = {stage: d['rows'][label] for stage, d in stages.items()}
        stats = {stage: paired_stats(d['pairs'][label].values()) for stage, d in stages.items()}
        losing = {stage: sum(any(y['return_'] < 0 for y in row['summary']['annual'].values())
                             for row in rows.values()) for stage, rows in own.items()}
        pooled, refs = own['pooled'], stages['pooled']['controls'][base]
        miss, segments = (fmean(pooled[s]['hl3'][k] - refs[s]['hl3'][k] for s in pooled)
                          for k in ('miss_rate', 'segments_captured'))
        checks = dict(sample=use_fast, capture=miss <= -.05 or segments > 0,
                      v4=stats['pooled']['v4']['delta'] >= -1.,
                      drawdown=stats['pooled']['drawdown']['delta'] >= -.02,
                      behavior=all(r['hl3']['hard_lines'] for stage in ar1.MAIN for r in own[stage].values()))
        for stage in ar1.MAIN[1:]:
            checks[stage] = (losing[stage] == 0 and
                             all(stats[stage][k]['delta'] >= 0 for k in ('v4', 'compound')))
        for stage in ar1.STRESS:
            checks[stage] = stats[stage]['v4']['delta'] >= -1.
        results[label] = dict(passed=all(checks.values()), checks=checks, stats=stats, losing=losing,
                              miss_delta=miss, segments_captured_delta=segments)
    return results


def run(out, frozen, phase):
    runner = start_runner(out, frozen)
    precheck = read_json(OUT / 'precheck.json')
    use_fast = precheck['use_fast']
    assert not precheck['guard_denied'] and use_fast == (len(precheck['threshold_hits']) >= 3)
    arms, stages = tuple(ARMS), {}
    if phase == 'full':
        fast = read_json(OUT / 'fast-decision.json')
        arms = tuple(label for label in arms if fast[label]['passed'])
    for stage in STAGES if arms else ():
        stress = stage in ar1.STRESS
        prior, seeds = None, (0,) if stress or not use_fast else range(3)
        if phase == 'full':
            prior = read_json(OUT / f'fast-{stage}.json')
            assert prior['code'] == source_digest()
            for key in ('rows', 'pairs'):
                prior[key] = {label: prior[key][label] for label in arms}
            seeds = () if stress else range(3, 11)
        stages[stage] = run_stage(runner, frozen, stage, arms, seeds, prior)
        cache.write_json(OUT / f'{phase}-{stage}.json', stages[stage])
    cache.write_json(OUT / f'{phase}-decision.json', decide(stages, arms, use_fast=use_fast))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('precheck', 'fast', 'full', 'verify-parity', 'test-full', 'report'))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--revision')
    args = parser.parse_args()
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or not os.environ.get(LOG_DIR):
        parser.error('Selection-only mode and file-open auditing are required')
    if not args.out.resolve().is_relative_to(OUT):
        parser.error('Outputs must be inside the HL3 job directory')
    fz5.disk(OUT)
    if args.phase == 'test-full':
        from . import test_runner

        test_runner.LAB = Path(test_runner.__file__).parent / 'sl5_site'
        return test_runner.test(args.out, 'full')
    if args.phase == 'verify-parity':
        from .ar3 import verify_parity

        return verify_parity(args.out)
    frozen = load_freeze()
    if args.phase == 'precheck':
        precheck(args.out, frozen)
    elif args.phase in ('fast', 'full'):
        run(args.out, frozen, args.phase)
    else:
        from .hl3_report import render

        preflight_check(args.out, (args.out,))
        install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
        render(args.revision)


if __name__ == '__main__':
    raise SystemExit(main())
