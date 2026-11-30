"""Replay the three preregistered policies on DK2-a's frozen whole-pool paths."""
from collections import Counter
from dataclasses import replace
import gzip
import json
import math
from pathlib import Path
import statistics
import time
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DK1 import structure
from studies.martin_luk.flow.rounds.DK2 import orders as dk2_orders, upstream as dk2
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_replication import system, systems
from studies.trader_replication.contract import Manifest, Timing, compare

from .orders import DAILY_EP_OPEN_KINDS, Orders
from .upstream import ARMS, BASE, OUT, ROOT


def ep_metrics(trades):
    closed = [t for t in trades if t['why'] != 'end']
    n = len(closed)
    return dict(n=len(trades), closed=n, win=sum(t['pnl'] > 0 for t in closed)/n if n else None,
                r=dn.sample([t['r'] for t in closed]), holding=dn.sample([t['days'] for t in closed]),
                gte5=sum(t['r'] >= 5 for t in closed),
                stop_3d=sum(t['days'] <= 3 and t['why'] in dn.STOPS for t in closed),
                pnl=math.fsum(t['pnl'] for t in trades),
                exits=dict(Counter(t['why'] for t in closed)))


def replay(x, theta, features, flags, arm, seed, mask, excluded, fingerprint, leverage):
    captured = {}
    base_filters, simulate = dn.order_filters, dn.evaluator.simulate
    trace = not excluded and leverage == 'L2.8'

    def make_filters(A, gate, mode, candidate_mask, omitted):
        adapter = Orders(gate, features, flags, ARMS[arm], candidate_mask, omitted, order_filters=base_filters)
        captured['adapter'] = adapter
        return adapter.morning, adapter.close, adapter.rejected

    def track_simulation(*args, **kwargs):
        account, track = simulate(*args, **kwargs)
        captured['track'] = track
        return account, track

    with (patch.object(dn, 'order_filters', make_filters),
          patch.object(dn.evaluator, 'simulate', track_simulation)):
        row, ledger = dn.replay(x, theta, 'DN-b', seed, leverage, mask, excluded, fingerprint)

    manifest = Manifest.from_dict(row['manifest'])
    rules = row['settings']
    timing = Timing(paths=(*manifest.timing.paths, Timing('close', 'prior_close', 'next_open')))
    pool = {'kind': 'hindsight', 'id': 'DK2-a frozen exclusion for this seed'} if excluded else manifest.pool
    costs = systems.stock_costs(*(rules[k] for k in
                                 ('buy_cost', 'sell_cost', 'margin_rate', 'borrow_rate', 'max_gross')))
    row['manifest'] = replace(manifest, timing=timing, pool=pool, costs=costs, tool='DK3').to_dict()

    adapter, track = captured['adapter'], captured['track']
    trades = ledger['trades']
    ep = [t for t in trades if t['kind'] in DAILY_EP_OPEN_KINDS]
    attempts = Counter(a['reason'] for a in track['entry_attempts'] if a['kind'] in DAILY_EP_OPEN_KINDS)
    assert attempts['filled'] == len(ep) == len(track.get('daily_ep_entries', []))
    ep_orders = {(a['day'], a['code']): a for a in track.get('daily_ep_entries', [])}
    assert len(ep_orders) == len(ep)

    notes = []
    for trade in ep:
        key = trade['entry'], trade['code']
        d = x['di'][key[0]]
        plan = adapter.opening_plans[key]
        rec = ep_orders[key]
        decisions = track['timing'].decisions
        assert any(a.action == 'open' and a.code == key[1] and a.known.session == d-1
                   and a.known.phase == 'close' and a.fill.session == d and a.fill.phase == 'open'
                   for a in decisions)
        notes.append(dict(**rec, signal=x['days'][d-1], adr=plan.adr, rank=plan.order[0][1][0]+1))
    labels = [adapter.entries[t['entry'], t['code']][0] if t['side'] > 0 else 'short'
              for t in trades if t['kind'] not in DAILY_EP_OPEN_KINDS]
    row.update(arm=arm, ep_limit={BASE: 'off', 'DK3-a': 2., 'DK3-b': 'none'}[arm],
               ep=ep_metrics(ep), setup_mix=dict(Counter(labels + ['EP']*len(ep))),
               mean_gross=statistics.fmean(track['gross']), mean_holdings=statistics.fmean(track['open']),
               ep_orders=dict(**adapter.ep_counts, no_next_session=len(adapter.plans)), ep_attempts=dict(attempts))
    ledger.update(arm=arm, ep_entries=notes,
                  code_trace=track['daily_long_stops'] if trace and seed == 0 else [])
    assert row['max_daily'] <= rules['max_new_all'] and row['max_holdings'] <= rules['max_open']
    return row, ledger


def comparisons(rows):
    result = {}
    for mode in ('original', 'removed'):
        result[mode] = {}
        for arm in tuple(ARMS)[1:]:
            pairs = []
            for seed in dn.SEEDS:
                candidate, base = (rows[a, seed, mode] for a in (arm, BASE))
                pair = compare((Manifest.from_dict(candidate['manifest']), candidate),
                               (Manifest.from_dict(base['manifest']), base), lambda r: r['score']['score'])
                assert pair['kind'] == ('promotable' if mode == 'original' else 'diagnostic'), pair
                pairs.append(pair)
            values = [p['delta'] for p in pairs if p['delta'] is not None]
            mean = statistics.fmean(values) if values else None
            se = statistics.stdev(values)/math.sqrt(len(values)) if values else None
            result[mode][arm] = dict(pairs=pairs, mean=mean, se=se,
                                     passes=mean is not None and mean > 3 and mean > 2*se)
    return result


def main():
    dn.resources(OUT)
    q = dn.harness.J.Q
    u = json.loads((OUT/'upstream.json').read_text())
    dk2_result = json.loads((dk2.OUT/'results.json').read_text())
    preceding = {}
    with (dk2.OUT/'runs.jsonl').open() as old:
        for text in old:
            item = json.loads(text)
            if item['arm'] == 'DK2-a':
                preceding[item['seed'], item['mode'], item['leverage']] = item
    assert len(preceding) == 23 and dk2_result['bands'] == u['bands']
    sources = [ROOT/name for name in ('PREREG_CN.md', 'orders.py', 'test_timing.py', 'upstream.py', 'run.py')]
    sources.extend(Path(m.__file__).resolve()
                   for m in (dn, dn.evaluator, dn.harness, dn.harness.J, system, structure, dk2, dk2_orders))
    source_shas = {str(p.relative_to(Path.cwd())): q.sha(p) for p in sources}
    fingerprint = q.digest(source_shas)
    t0 = time.monotonic()
    parity, rows = {}, {}
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'ledgers.jsonl.gz').open('xb') as raw,
          gzip.open(raw, 'wt', compresslevel=3) as ledgers, (OUT/'results.json').open('x') as result):
        x = dk2.open_selection()
        assert x['pins'] == u['pins'] == dk2_result['pins'] and len(x['codes']) == u['pool']
        features, flags, _ = dk2.prepare(x, None, saved_bands=u['bands'])
        theta = dn.harness.config({})
        assert q.digest(theta) == q.digest(dk2_result['config'])

        def run(arm, seed, mask, excluded, leverage):
            dn.resources(OUT)
            row, ledger = replay(x, theta, features, flags, arm, seed, mask, excluded, fingerprint, leverage)
            mode = row['mode']
            ref = preceding[seed, mode, leverage]
            assert q.digest(row['settings']) == q.digest(ref['settings'])
            if arm == BASE:
                assert ledger['sha256'] == ref['ledger_sha256'], (seed, mode, leverage, ledger['sha256'])
                parity[f'{seed}/{mode}/{leverage}'] = ledger['sha256']
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(arm, seed, mode, leverage, 'v4', round(row['score']['score'], 3),
                  'EP', row['ep']['n'], f'RSS {row["rss_mib"]:.0f} MiB', flush=True)
            return row

        for seed in dn.SEEDS:
            mask = None if seed == 0 else np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
            for mode in ('original', 'removed'):
                excluded = preceding[seed, mode, 'L2.8']['excluded']
                for arm in ARMS:
                    rows[arm, seed, mode] = run(arm, seed, mask, excluded, 'L2.8')
        cash = [run(arm, 0, None, {}, 'L1') for arm in ARMS]
        dn.write_row(result, dict(accounts=len(rows), L1=cash, comparisons=comparisons(rows), parity=parity,
                                  config=theta, fingerprint=fingerprint, sources=source_shas, pins=x['pins'],
                                  latest=x['days'][-1], upstream_sha256=q.sha(OUT/'upstream.json'),
                                  baseline_sha256=q.sha(dk2.OUT/'runs.jsonl'),
                                  cache_files=dn.harness.cache_manifest()['files'], seconds=time.monotonic()-t0))


if __name__ == '__main__':
    main()
