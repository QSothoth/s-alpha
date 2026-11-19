"""Run the PF1 watchlists through the EX10b R05 account."""
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import replace
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine
from studies.martin_luk.flow.rounds.DK2 import run as dk2
from studies.martin_luk.flow.rounds.DN1 import review as audit
from studies.martin_luk.flow.rounds.EX10 import verify as fills
from studies.martin_luk.flow.rounds.EX10b import run as ex10b
from studies.martin_luk.flow.rounds.MS2.run import SYSTEM_PATH, pinned_engine
from studies.martin_luk.flow.rounds.PF1.measure import Orders, PreferenceOrders
from studies.trader_data.symbols import match
from studies.trader_replication import funnel, system
from studies.trader_replication.contract import Manifest, compare

from .lists import ARMS, OUT, fit
from .review import samples

ROOT = Path(__file__).resolve().parent
Q, dn, ex1, ex10 = ex10b.Q, ex10b.dn, ex10b.ex1, ex10b.ex10
H = dn.harness
BASELINES = ('R05', 'DK2-a')
LEVELS = ex10b.LEVELS


def jsonl(path, *, compressed=False):
    opener = gzip.open if compressed else open
    with opener(path, 'rt', encoding='utf-8') as stream:
        yield from map(json.loads, stream)


def open_lists(context, fold, path):
    lists = {arm: {} for arm in ARMS}
    for row in jsonl(path, compressed=True):
        if row['fold'] != fold:
            continue
        d = context['di'][row['day']]
        assert row['cutoff'] == context['days'][d-1]
        for arm, members in row['lists'].items():
            assert d not in lists[arm] and len({c for c, _ in members}) == len(members)
            lists[arm][d] = dict(members)
    years = dn.YEARS if fold == 'pooled' else (fold,)
    assert all(set(days) == {d for d, day in enumerate(context['days']) if day[:4] in years}
               for days in lists.values())
    return lists


def watch_orders(members, flags, ranks):
    class WatchOrders(PreferenceOrders):
        def __init__(self, gate, features, hits, rank_filter, union, mask, omitted, *, trace, order_filters):
            assert gate.targets is None and gate.t['retry_boost'] == 0. and gate.regime is None
            assert rank_filter and not union and not omitted
            Orders.__init__(self, gate, features, flags, rank_filter, union, mask, omitted,
                            trace=trace, order_filters=order_filters)
            self.preference = np.full(len(gate.codes), -np.inf)

        def morning(self, d, *args):
            names = members[d]
            self.point_at(d, names.items())
            ids = self.sort([self.gate.ci[c] for c in names], d)
            ranks[d, ids] = np.arange(len(ids))
            return super().morning(d, *args)

        def close(self, d, *args):
            entries = super().close(d, *args)
            assert all(e[2] < 0 or self.hits[d, e[1]] == 15 for e in entries)
            self.gate.resolved.pop(d, None)
            return entries

    return WatchOrders


def coverage_origin(context, start):
    if not any(g['first_date'] == start for g in context['snap']['legs']):
        return nullcontext()
    previous = context['days'][context['di'][start] - 1]
    calculate = funnel.effective_coverage

    def coverage(A, record, legs, **kwargs):
        curve = record['curve']
        assert curve['days'][0] == start
        anchored = dict(days=[previous, *curve['days']], equity=[1., *curve['equity']])
        return calculate(A, dict(record, curve=anchored), legs, **kwargs)

    # Coverage needs starting capital on the session before a leg begins.
    # The anchor belongs to the scorer only and leaves the account curve intact.
    return patch.object(funnel, 'effective_coverage', coverage)


def replay(book, arm, seed, mask, leverage, fingerprint, period, years, members, r05):
    summarize = H.summary

    def summary(*args, **kwargs):
        dn_run = H.J.run

        def run(x, theta, lev, level, fold, window):
            # The engine receives the exact exchange dates below. Retain
            # the full prior panel and DK2's original supply arguments.
            assert window is None or window[0] <= period[0] <= period[1] <= window[1]
            return dn_run(x, theta, lev, level, fold, None)

        with patch.object(H.J, 'run', run):
            return summarize(*args, **kwargs, years=years)

    execute = system.simulate if arm == 'DK2-a' else r05
    flags, ranks = None, None
    sized = []
    if members is not None:
        flags = np.zeros(book.context['A']['close'].shape, np.uint8)
        ranks = np.zeros(flags.shape, np.int16)

    def engine(px, ema, rules, entries, start, end, **kwargs):
        if ranks is not None:
            assert 'entry_rank' not in px and not rules.fresh_ignition_order
            px = dict(px, entry_rank=ranks)
        track = kwargs['track']
        if arm != 'DK2-a':
            track.setdefault('capital_trace', [])
        result = execute(px, ema, rules, entries, *period, **kwargs)
        if arm != 'DK2-a':
            sized.extend(a for a in track['entry_attempts'] if 'rooms' in a and a['side'] > 0)
        return result

    with (patch.object(H, 'summary', summary), patch.object(wf05_engine, 'simulate', engine),
          coverage_origin(book.context, period[0])):
        if arm == 'DK2-a':
            return dk2.replay(book.context, book.theta, *book.full, arm, seed, mask, {},
                              fingerprint, leverage)
        adapter = ex1.DK2Orders if members is None else watch_orders(members, flags, ranks)
        with patch.object(ex1, 'DK2Orders', adapter):
            row, ledger = ex10b.ex5.replay_with_rules(lambda: ex1.play(
                book.context, book.theta, ex10b.accounts.ex2.OLD, 2, seed, mask, leverage,
                fingerprint, *book.full, book.frozen[0, leverage]), 'C1')
    manifest = Manifest.from_dict(row['manifest'])
    paths = manifest.timing.paths or (manifest.timing,)
    timing = replace(manifest.timing, paths=(*paths, ex10b.accounts.ex3.PROOF_PATH))
    row.update(arm=arm, manifest=replace(manifest, timing=timing).to_dict())
    ledger.update(arm=arm, sizing_attempts=sized)
    with patch.object(ex10, 'TARGETS', dict.fromkeys((*ARMS, 'R05'))):
        ledger['entries'], row['entry_limits'] = ex10.check_entries(ledger, row)
    return row, ledger


def summarize(row):
    periods, capital = row['periods'], row['capital']
    months = periods['returns']['month']
    worst_month = min(months, key=months.get)
    return dict(v4=row['score']['score'], compound=periods['cumulative'], drawdown=periods['drawdown'],
                money_share=capital['money_share'], segment_days=capital['segment_weight_days'],
                weight_days=capital['weight_days'], half=row['capture_count'], max_daily=row['max_daily'],
                max_close_weight=capital['max_close_weight'], drift_days=capital['close_weight_over_30'],
                worst_month=months[worst_month], worst_month_date=worst_month, annual={
                    year: dict(v4=scored['score'], return_=row['annual'][year]['return'],
                               parts={name: part['score'] for name, part in scored['parts'].items()},
                               entries=row['daily_behavior']['all']['years'][year]['entries'],
                               win=row['annual'][year]['win'], peak=row['behavior'][year]['concurrent_peak'])
                    for year, scored in row['score']['annual'].items()})


def comparison(candidate, reference):
    assert candidate['mask_sha256'] == reference['mask_sha256']
    pair = [(Manifest.from_dict(r['manifest']), r) for r in (candidate, reference)]
    return {metric: compare(*pair, lambda r: r['summary'][metric])
            for metric in ('v4', 'compound', 'drawdown', 'money_share')}


def verify(row, ledger, context, years, mask, members, known, prices):
    assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
    assert dn.period_results(ledger['curve']) == row['periods']
    assert tuple(row['manifest']['period']) == (ledger['curve']['days'][0], ledger['curve']['days'][-1])
    assert row['max_holdings'] <= 15 and row['max_daily'] <= 6
    x = dict(context, snap=dict(context['snap'], legs=[
        g for g in context['snap']['legs'] if g['first_date'][:4] in years
        and g['peak_date'] <= ledger['curve']['days'][-1]]))
    with patch.object(audit, 'YEARS', years), coverage_origin(context, ledger['curve']['days'][0]):
        audit.score_audit(ledger, row, x)
    error, attribution = audit.cash_audit(ledger, row, context)
    trades = ledger['trades']
    if mask is not None:
        assert all(not mask[context['di'][t['entry']], context['ci'][t['code']]] for t in trades)
    buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    if 'proof_policy' in row:
        fills.check_prices(ledger['entries'], context, buy, sell)
        assert all(e['weight'] <= .30 + 1e-10 for e in ledger['entries'])
        assert not any('trial_pool' in a['rooms'] for a in ledger['sizing_attempts'])
        ex10b.accounts.verify_proofs(ledger, row, context, row['proof_policy'])
    timely, timely_weight = fills.timely_entries(trades, row['captures'],
                                                [p for p in prices if p['key'] in row['captures']])
    checked = dict(cash_error=error, attribution=attribution, timely=timely, timely_weight=timely_weight)
    if members is None:
        return checked
    for entry in ledger['entries']:
        signal = context['di'][entry['day']] - (entry['phase'] == 'open')
        assert entry['code'] in members[signal], entry
    pnl = {}
    for year in (*years, 'total') if len(years) > 1 else years:
        pnl[year] = {}
        for label, side, study_names in (('known', 1, True), ('other', 1, False), ('short', -1, False)):
            group = [t['pnl'] for t in trades if (year == 'total' or t['entry'].startswith(year))
                     and t['side'] == side and (side < 0 or (t['code'] in known) == study_names)]
            pnl[year][label] = dict(trades=len(group), gains=sum(v for v in group if v > 0),
                                    losses=sum(v for v in group if v < 0), net=sum(group))
    end_fees = 0.
    for trade in trades:
        last = trade['executions'][-1]
        if last['action'] == 'end':
            rate = sell if trade['side'] > 0 else buy
            end_fees += last['price'] * last['shares'] * rate
    total = pnl['total' if len(years) > 1 else years[0]]
    audit.near(sum(group['net'] for group in total.values()) + attribution['unassigned_margin'] + end_fees,
               row['periods']['cumulative'])
    concentration = {}
    for year in years:
        winners = sorted((t['pnl'] for t in trades if t['entry'].startswith(year) and t['pnl'] > 0),
                         reverse=True)
        concentration[year] = sum(winners[:3]) / sum(winners) if winners else None
    return dict(checked, pnl=pnl, end_fees=end_fees, concentration=concentration)


def archived_rows(seal, shape):
    jobs = OUT.parent
    r05 = {(r['leverage'], r['seed']): r for r in jsonl(ex10b.OUT / 'runs.jsonl')
           if r['arm'] == 'R05' and r['pool'] == 'full'}
    original = {(r['leverage'], r['seed']): r for r in jsonl(dk2.OUT / 'runs.jsonl')
                if r['arm'] == 'DK2-a' and r['mode'] == 'original'}
    recovered = ex1.read(jobs / 'ms1/dk2-l1-recovered.json')
    assert [r['seed'] for r in recovered] == list(dn.SEEDS[1:])
    original.update({('L1', r['seed']): r for r in recovered})
    check = ex1.read(jobs / 'orc3/pairs.json')
    assert check['shape'] == list(shape)
    assert Q.sha(dk2.OUT / 'runs.jsonl') == check['source_hashes'][str(dk2.OUT / 'runs.jsonl')]
    masks = {str(r['seed']): r['mask_sha256'] for r in check['records']}
    assert masks == seal['mask_sha256'] == ex1.read(jobs / 'ms1/results.json')['mask_sha256']
    expected = {(lev, seed) for lev in LEVELS for seed in dn.SEEDS}
    assert set(r05) == set(original) == expected
    for key in expected:
        digest = masks[str(key[1])]
        assert r05[key]['mask_sha256'] == digest
        original[key]['mask_sha256'] = digest
    return {'R05': r05, 'DK2-a': original}


def replay_grid(fold, out):
    seal = ex1.read(ex10b.OUT / 'run_manifest.json')
    r05 = pinned_engine(seal['sources'][SYSTEM_PATH])
    list_path = OUT / 'watchlists.jsonl.gz'
    prices_path = OUT.parent / 'orc1/results.json'
    inputs = [list_path, ex10b.OUT / 'run_manifest.json', ex10b.OUT / 'runs.jsonl',
              dk2.OUT / 'runs.jsonl', OUT.parent / 'ms1/dk2-l1-recovered.json', fit.OUT / 'fits.json',
              prices_path, fit.OUT / 'watchlists.jsonl.gz', fit.OUT / 'upstream.json']
    assert Q.sha(ex10b.OUT / 'runs.jsonl') == ex1.read(
        OUT.parent / 'ex13/run_manifest.json')['inputs'][str(ex10b.OUT / 'runs.jsonl')]
    hashes = {str(p): Q.sha(p) for p in inputs}
    source_paths = set(seal['sources']) | {str(p.relative_to(Path.cwd()))
        for p in ROOT.iterdir() if p.suffix == '.py' or p.name == 'PREREG_CN.md'}
    sources = {p: Q.sha(p) for p in sorted(source_paths)}
    fingerprint = Q.digest(dict(sources=sources, inputs=hashes, engine=seal['sources'][SYSTEM_PATH]))
    context = dk2.upstream.open_selection()
    Q.OUT = OUT
    assert context['pins'] == seal['pins'] and len(context['snap']['legs']) == 28
    shape = context['A']['close'].shape
    assert shape == (752, 3433)
    reference = archived_rows(seal, shape)
    config = ex1.read(ex1.OUT / 'results.json')
    archived_config = ex1.read(dk2.OUT / 'results.json')
    assert config['pins'] == context['pins']
    assert all(config[k] == archived_config[k] for k in ('config', 'bands', 'pins'))
    theta = H.config(config['config'])
    book = SimpleNamespace(context=context, theta=theta, frozen=ex1.frozen_rows(),
                           full=dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2])
    years = dn.YEARS if fold == 'pooled' else (fold,)
    dates = [d for d in context['days'] if d[:4] in years]
    period = (dates[0], dates[-1])
    known = {g['code'] for g in context['snap']['legs']} | {
        c for r in context['rows'] if r['side'] == 'long' and (c := match(r['ticker'], context['codes']))}
    prices = ex1.read(prices_path)
    assert prices['cutoff'] == '2025-12-31'
    assert {p['key'] for p in prices['prices']} == {g['key'] for g in context['snap']['legs']}
    lists = open_lists(context, fold, list_path)
    for seed in dn.SEEDS:
        mask = None if seed == 0 else np.empty(shape, dtype=bool)
        if mask is not None:
            rng = np.random.default_rng(1000 + seed)
            for daily in mask:
                daily[:] = rng.random(shape[1]) < .02
        mask_digest = sha256(memoryview(mask).cast('B')).hexdigest() if mask is not None else None
        assert mask_digest == seal['mask_sha256'][str(seed)]
        for lev in LEVELS:
            baseline = {}
            for arm in (*BASELINES, *ARMS):
                use_archive = fold == 'pooled' and arm in BASELINES
                if use_archive:
                    row = reference[arm][lev, seed]
                if not use_archive or (arm == 'R05' and seed == 0):
                    replayed, ledger = replay(book, arm, seed, mask, lev, fingerprint, period, years,
                                              lists.get(arm), r05)
                    if use_archive:
                        for name in ('ledger_sha256', 'score', 'annual', 'captures', 'periods', 'capital',
                                     'settings', 'proof_policy', 'exit_rule', 'entry_limits'):
                            assert Q.digest(row[name]) == Q.digest(replayed[name]), (arm, lev, name)
                    else:
                        row = replayed
                        row['manifest'] = replace(Manifest.from_dict(row['manifest']), tool='KN1').to_dict()
                    measures = verify(row, ledger, context, years, mask, lists.get(arm), known,
                                      prices['prices'])
                    row.update(measures=measures)
                    if (fold, arm, lev, seed) == ('pooled', 'K10', 'L2.8', 0):
                        samples(context, row, ledger, lists[arm], known, OUT / 'sample-trades.json')
                    del ledger, replayed
                row.update(fold=fold, mask_sha256=mask_digest, summary=summarize(row), reused=use_archive)
                if arm in BASELINES:
                    baseline[arm] = row
                else:
                    for field in ('settings', 'exit_rule', 'proof_policy'):
                        assert Q.digest(row[field]) == Q.digest(baseline['R05'][field]), field
                    row['pairs'] = {key: comparison(row, value) for key, value in baseline.items()}
                    assert row['pairs']['R05']['v4']['delta'] is not None
                    dk2_pair = row['pairs']['DK2-a']['v4']
                    assert dk2_pair['delta'] is None and len(dk2_pair['reasons']) == 1
                    assert dk2_pair['reasons'][0].startswith('timing differs:')
                dn.write_row(out, row)
                rss = ex10b.ex5.resources(OUT)
                print(f"{fold} {arm} {lev} {seed} v4 {row['summary']['v4']:.4f} RSS {rss:.1f} MiB", flush=True)
    return dict(fold=fold, years=years, period=period, sources=sources, inputs=hashes, fingerprint=fingerprint,
                pins=context['pins'], mask_sha256=seal['mask_sha256'], r05_engine=seal['sources'][SYSTEM_PATH],
                rss_mib=ex10b.ex5.resources(OUT))


if __name__ == '__main__':
    fold, = sys.argv[1:]
    assert fold in fit.FOLDS
    ex10b.ex5.resources(OUT)
    with (OUT / f'accounts-{fold}.jsonl').open('x', encoding='utf-8') as out:
        seal = replay_grid(fold, out)
    with (OUT / f'manifest-{fold}.json').open('x', encoding='utf-8') as out:
        dn.write_row(out, seal)
