"""Run the frozen EX2 selection-period accounts in one process."""
from collections import Counter
from dataclasses import asdict, replace
from functools import partial
import gzip
import json
from pathlib import Path
import resource
import statistics
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.EX1 import run as ex1
from studies.trader_replication.contract import Manifest, Timing, timing

from . import orders

OUT = Path('/root/replication-jobs/ex2')
ROOT = Path(__file__).resolve().parent
OLD, BASE = 'EX1-A', 'short-fix'
H, dn, dk2 = ex1.H, ex1.dn, ex1.dk2
LEVERAGES = ('L2.8', 'L1')


def level_zero(x, theta, arm, seed, mask, leverage, source, historical):
    state = {}
    audit = dn.evaluator.execution_timing()
    config = dict(theta, **orders.VARIANTS.get(arm, {}))

    def simulate(context, t, lev, level, fold, window):
        A, book, rules, metadata, gate, regime, dynamic = H.J.execution_inputs(context, t, lev, level, fold, window)
        assert level == 0 and regime is None and dynamic is None and window is None
        original_management = dict(rules.management_by_kind)
        assert original_management.pop('s_r036_close') == original_management['s_js1']
        original_rules = replace(rules, management_by_kind=original_management)
        assert H.J.Q.digest(asdict(original_rules)) == H.J.Q.digest(historical['settings'])
        if arm == OLD:
            rules = original_rules
        local_mask = mask
        morning, close, rejected = dn.order_filters(A, gate, 'ema', local_mask, {})
        if arm in orders.VARIANTS:
            retry = state['retry'] = orders.RetryOrders(gate, local_mask)
            old_morning, old_close = morning, close

            def morning(d, entries, positions, trades):
                return retry.morning(d, old_morning(d, entries, positions, trades), positions, trades)

            def close(d, entries, positions, trades):
                return retry.close(d, old_close(d, entries, positions, trades), positions, trades)
        if arm != OLD:
            close = orders.keep_shorts(close)
        account, tracks = dn.evaluator.simulate(
            A, book, rules, metadata, context['snap']['end'], day_book_filter=morning,
            close_book_filter=close, conservative_close_day0=True, compact_attempts=True,
            trial_weight=.015, timing_audit=audit, daily_long='ema')
        state.update(A=A, account=account, tracks=tracks, rules=rules, rejected=dict(rejected),
                     target_shorts=sum(len(batch) for batch in book))
        return account, rules, book, 0., A

    with (patch.object(H.J, 'run', simulate),
          patch.object(dn, 'long_order', partial(dn.long_order, structure_adr_mult=None))):
        row = H.summary(x, config, level=0, lev=leverage)
    assert not timing.check(audit.decisions)
    A, account, tracks, rules = (state[k] for k in ('A', 'account', 'tracks', 'rules'))
    trades, curve = account['trades'], account['curve']
    columns = {str(code): j for j, code in enumerate(A['codes'])}
    manifest = Manifest.from_dict(historical['manifest'])
    paths = manifest.timing.paths or (manifest.timing,)
    retry = state.get('retry')
    if retry:
        paths += (Timing('close', 'prior_close', 'next_open'),)
    manifest = replace(manifest, timing=Timing(paths=paths) if len(paths) > 1 else paths[0],
                       seeds=(seed,), code=source, tool='EX2')
    ledger_sha = H.J.Q.digest([trades, curve])
    short_attempts = [a for a in account['attempts'] if a['kind'] == 's_r036_close']
    if not seed:
        assert state['target_shorts'] == 3 and len(short_attempts) == (0 if arm == OLD else 3)
    row.update(arm=arm, pool='L0', seed=seed, leverage=leverage, manifest=manifest.to_dict(),
        ledger_sha256=ledger_sha, settings=asdict(rules), config=config,
        capital=dn.capital(A, account, dict(x, ci=columns)),
        concentration=dn.js1_concentration.measure(account, **dn.js1_concentration.account_costs(A, account, rules)),
        periods=dn.period_results(curve), daily_behavior=dn.behavior(A, trades, x['di'], columns),
        rejected=state['rejected'], short_attempts=short_attempts,
        max_daily=max(tracks['new']), max_holdings=max(tracks['open']),
        execution=dict(decisions=len(audit.decisions), paths_unknown=len(audit.path_unknown),
            phases=dict(Counter(d.fill.phase for d in audit.decisions if d.action == 'open')),
            preclose=sum(d.proxy == 'preclose' for d in audit.decisions)))
    assert row['max_daily'] <= rules.max_new_all and row['max_holdings'] <= rules.max_open
    if arm == OLD:
        assert ledger_sha == historical['ledger_sha256']
        assert row['score'] == historical['score'] and row['captures'] == historical['captures']
    ledger = dict(arm=arm, pool='L0', seed=seed, leverage=leverage, trades=trades, curve=curve,
                  sha256=ledger_sha, attempts=account['attempts'], signals=retry.signals if retry else [],
                  openings=retry.opening.trace if retry else [])
    if retry:
        actual = {(t['entry'], t['code']) for t in trades if t['kind'] == 'daily_signal_open_retry'}
        checked = {(str(A['days'][d.fill.session]), d.code) for d in audit.decisions if
                   d.action == 'open' and d.fill.phase == 'open' and d.known.phase == 'close' and
                   d.known.session == d.fill.session-1}
        assert actual <= checked
    return row, ledger


def main():
    dn.resources(OUT)
    q = H.J.Q
    old = {(r['pool'], r['leverage']): r for r in map(json.loads, (ex1.OUT/'runs.jsonl').open())
           if r['seed'] == 0 and r['arm'] == OLD}
    old_results = ex1.read(ex1.OUT/'results.json')
    dk2_baseline = ex1.frozen_rows()
    theta = H.config(old_results['config'])
    paths = [__file__, orders.__file__, dn.system.__file__, H.J.__file__, dn.__file__,
             ex1.__file__, H.__file__, dn.evaluator.__file__, ROOT/'PREREG_CN.md', ROOT/'test_timing.py']
    sources = {str(Path(p).resolve().relative_to(Path.cwd())): q.sha(p) for p in paths}
    source = q.digest(sources)
    rows = {}

    with ((OUT/'runs.jsonl').open('w') as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'wt', compresslevel=3) as ledgers,
          (OUT/'results.json').open('w') as result):
        x = dk2.open_selection()
        assert x['pins'] == old_results['pins'] and len(x['codes']) == 3433
        local = H.J.level_zero(x)
        mapping = [x['ci'].get(str(code)) for code in local['A']['codes']]
        codes = [(i, j) for i, j in enumerate(mapping) if j is not None]
        columns, original = zip(*codes, strict=True)

        def write(row, ledger, baseline):
            row['comparison'] = ex1.compare_row(row, baseline)
            row['rss_mib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
            assert row['rss_mib'] <= 850
            key = tuple(row[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            rows[key] = row
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(*key, round(row['score']['score'], 4), row['capture_count'],
                  round(row['capital']['money_share'] or 0, 4), round(row['rss_mib']), flush=True)

        def one(arm, lev, seed=0, mask=None):
            dn.resources(OUT)
            hist = old['L0', lev]
            row, ledger = level_zero(x, theta, arm, seed, mask, lev, source, hist)
            baseline = rows[BASE, 'L0', seed, lev] if arm in orders.VARIANTS else hist
            write(row, ledger, baseline)
            assert row['comparison']['kind'] == 'diagnostic' and row['comparison']['delta'] is None
            return row

        for arm in (OLD, BASE, *orders.VARIANTS):
            for lev in LEVERAGES:
                one(arm, lev)
        best = max(orders.VARIANTS, key=lambda arm: rows[arm, 'L0', 0, 'L2.8']['score']['score'])
        value = ex1.compare_row(rows[best, 'L0', 0, 'L2.8'], old['L0', 'L2.8'])
        pairs = {}
        if value['candidate'] - value['reference'] >= 3:
            for seed in dn.SEEDS[1:]:
                raw = np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
                mask = np.zeros(local['A']['close'].shape, dtype=bool)
                mask[:, columns] = raw[:, original]
                del raw
                one(BASE, 'L2.8', seed, mask)
                one(best, 'L2.8', seed, mask)
            pairs = {s: rows[best, 'L0', s, 'L2.8']['comparison'] for s in dn.SEEDS}
        diffs = [p['candidate'] - p['reference'] for p in pairs.values()]
        dn.resources(OUT)
        features, flags, _ = dk2.prepare(x, None, saved_bands=old_results['bands'])
        for lev in LEVERAGES:
            row, ledger = ex1.play(x, theta, OLD, 2, 0, None, lev, source, features, flags, dk2_baseline[0, lev])
            assert row['ledger_sha256'] == old['full', lev]['ledger_sha256']
            assert row['score'] == old['full', lev]['score'] and row['captures'] == old['full', lev]['captures']
            write(row, ledger, old['full', lev])
        dn.write_row(result, dict(best=best, against_original=value, pairs=pairs, count=len(rows), config=theta,
            variants=orders.VARIANTS, sources=sources, fingerprint=source, pins=x['pins'],
            paired_mean=statistics.fmean(diffs) if diffs else None,
            paired_se=statistics.stdev(diffs)/len(diffs)**.5 if diffs else None))


if __name__ == '__main__':
    main()
