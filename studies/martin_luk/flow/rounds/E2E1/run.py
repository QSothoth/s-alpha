"""Replay E2E1 and its frozen seed, timing and cross-year comparisons."""
from collections import Counter, defaultdict
from dataclasses import asdict, replace
import gzip
import json
from math import fsum, isclose
import os
from pathlib import Path
import resource
import shutil
from statistics import median
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.AD1.run import Preferences
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.martin_luk.flow.rounds.EX10.run import mask_digest
from studies.martin_luk.flow.rounds.KN1.run import coverage_origin, summarize
from studies.martin_luk.flow.rounds.LK1.likeness import annual_stats, measure, read_rows
from studies.martin_luk.flow.rounds.MS1.measure import mask_for
from studies.trader_data.symbols import match
from studies.trader_replication import system, systems
from studies.trader_replication.contract import Manifest, Timing, compare

from .diagnose import BASE, OUT, PERIOD, Q, load, quantiles
from .engine import engine, manager
from .signals import ARMS, Features, bands, build_book, orders

ROOT = Path(__file__).resolve().parent
YEARS, SEEDS, LEVELS = dn.YEARS, dn.SEEDS, ('L2.8', 'L1')
METRICS = ('v4', 'compound', 'drawdown', 'money_share', 'half')
G1 = OUT.with_name('kn4')
H = dn.harness
SALE_REASONS = {'signal_low', 'ema9', 'ema21', 'stale', 'climax_trim', 'extension_trim'}


def reading(path):
    return json.loads(path.read_text(encoding='utf-8'))


def scope(context):
    hints = defaultdict(set)
    for leg in context['snap']['legs']:
        hints[leg['first']].add(context['ci'][leg['code']])
    for row in context['rows']:
        code = match(row['ticker'], context['ci'])
        if code is not None and row['entry_date'] and row['side'] == 'long':
            hints[context['di'][row['entry_date']]].add(context['ci'][code])
    roster = reading(OUT.with_name('ms2') / 'results.json')['rosters']['N1']
    assert len(roster) == 26 and set(roster) == {g['code'] for g in context['snap']['legs']}
    return hints, np.array([c in roster for c in context['codes']])


def compare_rows(candidate, reference, *, raw='summary'):
    pair = [(Manifest.from_dict(r['manifest']), r[raw]) for r in (candidate, reference)]
    return {key: compare(*pair, lambda r: r[key]) for key in METRICS}


def realized_weights(ledger, panel, context):
    # Track deployed weights at fills, and mark winners each close including passive drift.
    curve = ledger['curve']
    eq_by_date = dict(zip(curve['days'], curve['equity'], strict=True))
    starts = {(e['day'], e['code']): e for e in ledger['entries']}
    wins, deployed = [], []
    for trade in ledger['trades']:
        code, entry = trade['code'], trade['entry']
        weight = starts[entry, code]['weight']
        if 'weight_after' in trade['executions'][0]:
            weight = trade['executions'][0]['weight_after']
        shares = 0.
        passive = weight
        active = weight
        events = defaultdict(list)
        for execution in trade['executions']:
            events[execution['time']].append(execution)
            if execution['action'] == 'add':
                active = max(active, execution.get('weight_after', 0.))
        j = context['ci'][code]
        start, finish = (context['di'][day] for day in (entry, trade['exit']))
        mark = trade['fill']
        for d in range(start, finish+1):
            day = context['days'][d]
            for e in events[day]:
                action = e['action']
                if action != 'end':
                    shares += e['shares'] if action in ('entry', 'add') else -e['shares']
            close = float(panel['close'][d, j])
            if np.isfinite(close) and close > 0:
                mark = close
            passive = max(passive, max(shares, 0.) * mark / eq_by_date[day])
        deployed.append(active)
        if trade['side'] == 1 and trade['why'] != 'end' and trade['pnl'] > 0:
            wins.append((active, passive))
    return dict(winner_active=median(r[0] for r in wins) if wins else None,
                winner_peak=median(r[1] for r in wins) if wins else None,
                max_active=max(deployed, default=0.))


def coverage_counts(context, ledger, captures):
    periods = defaultdict(list)
    for t in ledger['trades']:
        if t['side'] == 1:
            periods[t['code']].append((context['di'][t['entry']], context['di'][t['exit']]))
    counts = Counter({'entry': 0, 'held': 0, 'early_entry': 0, 'n': 0})
    for g in context['snap']['legs']:
        if g['key'] not in captures:
            continue
        a, b = g['first'], g['peak']
        counts['n'] += 1
        rows = periods[g['code']]
        counts['entry'] += any(a <= d <= b for d, e in rows)
        counts['held'] += any(d <= b and e >= a for d, e in rows)
        counts['early_entry'] += any(a <= d <= (a+b)//2 for d, _ in rows)
    return dict(counts)


def check_ledger(ledger, panel, features, case, context, track, audit, rules):
    trades, curve = ledger['trades'], ledger['curve']
    attempts = [a for a in track['entry_attempts'] if a['reason'] == 'filled']
    by_entry = {(e['day'], e['code']): e for e in attempts}
    assert len(by_entry) == len(trades)
    known = {(d.code, d.fill.session, d.action): d for d in audit.decisions if d.action != 'open'}
    end_fee = 0.
    for t in trades:
        code = t['code']
        d, j = context['di'][t['entry']], context['ci'][code]
        i = d - int(case['delayed'])
        price = float(panel['open' if case['delayed'] else 'close'][d, j])
        assert price == t['fill'] and i == context['di'][t['signal_day']] and t['side'] == 1
        stop = float(panel['low'][i, j])
        if t['channel'] == 'B':
            assert case['arm'] != 'E-c'
            stop = min(stop, float(panel['close'][i, j])-1.5*float(features.atr[i-1, j]))
        elif case['arm'] == 'E-b':
            stop = min(stop, float(panel['low'][i-1, j]))
        assert stop == t['stop'] and 0 < stop < price
        e0 = t['executions'][0]
        attempt = by_entry[t['entry'], code]
        risk = e0['shares'] * (price*(1+rules.buy_cost) - stop*(1-rules.sell_cost))
        assert risk <= .005*attempt['equity'] + 1e-10
        assert isclose(attempt['amount'], e0['shares'] * price, abs_tol=1e-10)
        shares = cash = 0.
        for e in t['executions']:
            k, action = context['di'][e['time']], e['action']
            quantity, fill = e['shares'], e['price']
            buy = action in ('entry', 'add')
            shares += quantity if buy else -quantity
            cash += (-quantity*fill*(1+rules.buy_cost) if buy else quantity*fill*(1-rules.sell_cost))
            if action == 'add':
                proof = context['di'][e['proof_day']]
                proof_price = float(panel['close'][proof, j])
                assert proof == k-1 and proof_price > panel['e9'][proof, j]
                assert proof_price >= price+(price-stop)-1e-10 and e['stop'] == stop
                assert fill == panel['open'][k, j] and e['weight_after'] <= .25+1e-10
                assert e['gross_after'] <= rules.max_gross+1e-10
            if action in SALE_REASONS:
                decision = known[code, k, 'reduce' if action.endswith('_trim') else 'exit']
                assert decision.known.phase == 'close' and decision.known.session < k
                assert decision.fill.phase == 'open' and fill == panel['open'][k, j]
                trigger = decision.known.session
                e['signal_day'] = context['days'][trigger]
                if action == 'signal_low':
                    assert panel['close'][trigger, j] < stop
                if action == 'stale':
                    assert trigger-d >= 5 and panel['close'][trigger, j] <= price
            if action == 'end':
                end_fee += quantity*fill*rules.sell_cost
        assert abs(shares) < 1e-9 and isclose(cash, t['pnl'], abs_tol=1e-9), (code, t['entry'], shares, cash, t['pnl'], t['executions'])
    error = abs(fsum(t['pnl'] for t in trades) + end_fee - track['margin'] - (curve['equity'][-1]-1))
    assert error < 1e-8, error
    assert max(track['new']) <= 5 and max(track['open']) <= 15
    return error, attempts


def run_case(context, panel, features, book, counts, logits, simulate, case, mask, fingerprint):
    arm, level, seed, delayed, fold, pool = (case[k] for k in ('arm', 'leverage', 'seed', 'delayed', 'fold', 'pool'))
    period = ((next(d for d in context['days'] if d.startswith(fold)),
               next(d for d in reversed(context['days']) if d.startswith(fold))) if fold != 'pooled' else PERIOD)
    years = YEARS if fold == 'pooled' else (fold,)
    rules = system.Rules(risk=.005, max_position=.30, max_gross=float(level[1:]), trims=(), trail='',
                         max_open=15, max_new_long=5, max_new_all=5, borrow_rate=.03, gross_cost=True,
                         maintenance=.3, buy_cost=.0005, sell_cost=.0005)
    audit = dn.evaluator.execution_timing()
    track = dict(entry_attempts=[], compact_attempts=True, capital_trace=[])
    trace = [] if seed == 0 and level == 'L2.8' and fold == 'pooled' and arm == 'E-a' and not delayed else None
    supplied, details = {}, {} if trace is not None else None
    order_book = orders(panel, features, book, logits, arm, delayed, mask, supplied, details)
    market = {**panel, 'dates': np.array(context['days']),
              'e2e1_manage': manager(panel, features, trace)}
    ema = {k: panel[k] for k in ('e9', 'e21')}
    equity, days, trades = simulate(
        market, ema, rules, [], *period, audit=True, track=track, execution_audit=audit,
        trial_weight=.15, daily_trial=True, daily_long='ema',
        daily_proof=system.DailyProof(targets=(.25,), risk_fraction=None, freeze_stop=True),
        day_book_filter=order_book if delayed else None, close_book_filter=None if delayed else order_book)
    curve = dict(days=list(map(str, days)), equity=list(map(float, equity)))
    assert (curve['days'][0], curve['days'][-1]) == period
    for trade in trades:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        signal, channel = supplied[d][j]
        trade.update(signal_day=context['days'][signal], channel=channel)
        assert mask is None or not mask[signal, j]
    account = dict(curve=curve, trades=trades, attempts=track['entry_attempts'])
    ledger = dict(case, curve=curve, trades=trades)
    error, attempts = check_ledger(ledger, panel, features, case, context, track, audit, rules)
    digest = Q.digest([trades, curve])
    entries = []
    for a in attempts:
        post = a['equity']-a['amount']*rules.buy_cost
        weight = a['amount']/post
        assert weight <= .15+1e-10
        entries.append(dict(day=a['day'], code=a['code'], weight=weight, phase=a['phase']))
    ledger.update(sha256=digest, entries=entries, stops=trace, margin=track['margin'])
    if trace is not None:
        ledger.update(competition=details, attempts=track['entry_attempts'], proof_attempts=track['daily_proofs'])

    def settled(*args, **kwargs):
        return account, rules, None, 0., panel

    with patch.object(H.J, 'run', settled), coverage_origin(context, period[0]):
        row = H.summary(context, H.config({}), level={'L0': 0, 'N1': 1, 'full': 2}[pool], lev=level,
                        years=years)
    original = Manifest.from_dict(row['manifest'])
    entry_timing = Timing('close', 'prior_close', 'next_open') if delayed else Timing(**systems.CLOSE)
    timing = Timing(paths=(entry_timing, Timing('close', 'prior_close', 'next_open'))) if not delayed else entry_timing
    manifest = replace(original, tool='E2E1', period=period, timing=timing, seeds=(seed,), code=fingerprint,
                       costs=systems.stock_costs(rules.buy_cost, rules.sell_cost, rules.margin_rate, rules.borrow_rate))
    moments = [(context['di'][t['signal_day']]-1, context['ci'][t['code']]) for t in trades]
    night = []
    for d, j in moments:
        ema9 = float(panel['e9'][d, j])
        ce9 = float(panel['close'][d, j])/ema9-1 if np.isfinite(ema9) and ema9 > 0 else None
        night.append(dict(ce9=ce9))
    row.update(case, manifest=manifest.to_dict(), ledger_sha256=digest, settings=asdict(rules),
               mask_sha256=mask_digest(mask), capital=dn.capital(panel, account, context),
               daily_behavior=dn.behavior(panel, trades, context['di'], context['ci']),
               periods=dn.period_results(curve), max_daily=max(track['new']), max_holdings=max(track['open']),
               signal_count=[counts[context['di'][day]-int(delayed)]['a'] +
                             (counts[context['di'][day]-int(delayed)]['b'] if arm != 'E-c' else 0)
                             if context['di'][day]-int(delayed) in counts else 0 for day in curve['days']],
               anatomy=quantiles(night, 'ce9'),
               timing=dict(decisions=len(audit.decisions), unknown=len(audit.path_unknown)),
               exits=dict(Counter(t['why'] for t in trades)), channels=dict(Counter(t['channel'] for t in trades)),
               reject=dict(Counter(t['reason'] for t in track['entry_attempts'])),
               coverage=coverage_counts(context, ledger, row['captures']),
               realized=realized_weights(ledger, panel, context),
               trade_stats=annual_stats(trades), cash_error=error)
    row['summary'] = summarize(row)
    if fold == 'pooled':
        row['likeness'] = measure(ledger, row)
    winners = sorted((t['pnl'] for t in trades if t['pnl'] > 0), reverse=True)
    row['top3_share'] = fsum(winners[:3])/fsum(winners) if winners else None
    return row, ledger


def g1_rows():
    rows = {('pooled', r.get('pool', 'full'), r['leverage'], r['seed']): r
            for r in read_rows(G1/'accounts-pooled.jsonl') if r['arm'] == 'G1'}
    rows.update({('pooled', r['pool'], r['leverage'], r['seed']): r
                 for r in read_rows(BASE/'accounts.jsonl') if r['arm'] == 'G1' and r['pool'] != 'full'})
    for year in YEARS:
        rows.update({(year, 'full', r['leverage'], 0): r
                     for r in read_rows(OUT.with_name('cy1')/f'accounts-{year}.jsonl')
                     if r['arm'] == 'G1' and r['seed'] == 0})
    assert len(rows) == 30
    return rows


def main():
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    assert shutil.disk_usage(OUT).free >= 3*1024**3
    diagnosis = reading(OUT/'diagnosis.json')
    seal = reading(G1/'manifest-pooled.json')
    pins = [G1/'manifest-pooled.json', G1/'accounts-pooled.jsonl', BASE/'accounts.jsonl',
            BASE/'ledgers.jsonl.gz', OUT/'diagnosis.json', OUT.with_name('ad1')/'probabilities.json',
            OUT.with_name('ad1')/'logits.npy', OUT.with_name('ms2')/'results.json',
            *(OUT.with_name('cy1')/f'accounts-{y}.jsonl' for y in YEARS),
            *[ROOT/name for name in ('PREREG_CN.md', 'diagnose.py', 'run.py', 'engine.py', 'signals.py')],
            Path(system.__file__)]
    hashes = {str(p): Q.sha(p) for p in pins}
    fingerprint = Q.digest(hashes)
    guard = Q.guard

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, (OUT.with_name('ad1')/'logits.npy').resolve()))

    with patch.object(Q, 'guard', guarded):
        context, stages, panel = load()
    assert diagnosis['pins'] == context['pins'] == seal['pins']
    prefs = Preferences(context)
    features = Features(panel)
    hints, roster = scope(context)
    mode = ['pooled', *YEARS]
    limits = {'pooled': bands(diagnosis['people']),
              **{evaluate: bands(diagnosis['people'], train) for evaluate, train in zip(YEARS, YEARS[::-1])}}
    print('Frozen limits', limits, flush=True)
    simulate = engine()
    g1 = g1_rows()
    counts, probes = {}, []
    n = 0
    with (OUT/'accounts.jsonl').open('x', encoding='utf-8') as accounts, gzip.open(
            OUT/'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers:
        for fold in mode:
            indexes = [d for d, day in enumerate(context['days'])
                       if PERIOD[0] <= day <= PERIOD[1] and (fold == 'pooled' or day.startswith(fold))]
            for pool in ('L0', 'N1', 'full') if fold == 'pooled' else ('full',):
                book, daily = build_book(panel, features, stages, context['regime_cache'], indexes, limits[fold],
                                         hints=hints if pool == 'L0' else None, roster=roster if pool == 'N1' else None)
                counts[f'{fold}/{pool}'] = {context['days'][i]: value for i, value in daily.items()}
                if pool == 'full' and fold == 'pooled':
                    for g in context['snap']['legs']:
                        first, peak, code = g['first'], g['peak'], g['code']
                        j = context['ci'][code]
                        days = []
                        for i in range(first, (first+peak)//2+1):
                            flags = features.eligible(panel, context['regime_cache'], stages.market, i, limits[fold])
                            days.append(dict(day=context['days'][i], **{key: bool(flags[key][j]) for key in
                                             ('watch', 'a', 'ep', 'near', 'shape', 'strong', 'active', 'main')},
                                             ce9_adr=float(flags['extension'][j]) if np.isfinite(flags['extension'][j]) else None))
                        probes.append(dict(key=g['key'], days=days))
                for seed in SEEDS if fold == 'pooled' and pool == 'full' else (0,):
                    mask = mask_for(panel['close'].shape, seed)
                    assert mask_digest(mask) == seal['masks'][str(seed)]
                    for leverage in LEVELS:
                        reference = g1[fold, pool, leverage, seed]
                        assert reference['mask_sha256'] == mask_digest(mask)
                        peer = None
                        variants = [(a, False) for a in ARMS]
                        if pool == 'full' and fold == 'pooled':
                            variants.append(('E-a', True))
                        for arm, delayed in variants:
                            case = dict(arm=arm, delayed=delayed, fold=fold, pool=pool, seed=seed, leverage=leverage)
                            row, ledger = run_case(context, panel, features, book, daily, prefs.values[int(fold != "pooled")],
                                                   simulate, case, mask, fingerprint)
                            row['vs_g1'] = compare_rows(row, reference)
                            assert not any(v['delta'] is not None for v in row['vs_g1'].values())
                            if peer is None:
                                assert (arm, delayed) == ('E-a', False)
                                peer = row
                            else:
                                row['vs_ea'] = compare_rows(row, peer)
                                assert (row['vs_ea']['v4']['delta'] is not None) == (pool == 'full' and not delayed)
                            dn.write_row(accounts, row)
                            dn.write_row(ledgers, ledger)
                            n += 1
                            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
                            assert rss <= 850
                            print(f'{n} {fold} {pool} {leverage} {seed} {arm} {"open" if delayed else "close"} '
                                  f'v4={row["score"]["score"]:.2f} trades={len(ledger["trades"])} RSS={rss:.1f}', flush=True)
                            del row, ledger
    assert n == 112
    (OUT/'manifest.json').write_text(json.dumps(dict(count=n, fingerprint=fingerprint, sources=hashes,
        masks=seal['masks'], pins=context['pins'], peak_rss_mib=rss, limits=limits, counts=counts, probes=probes),
        ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
