"""Freeze the upstream gate and replay the admitted DN-b variants."""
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

from studies.martin_luk.flow import js1_system
from studies.martin_luk.flow.rounds.DK1 import structure
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_data.symbols import match
from studies.trader_replication import systems
from studies.trader_replication.contract import Manifest, compare

from . import orders, upstream
from .upstream import ARMS, OUT, ROOT

BASE = 'DK2-0'
TARGETS = {'EP': .15, 'pullback': .28, 'breakout': .35, 'short': .20}


def replay(x, theta, f, flags, arm, seed, mask, excluded, fingerprint, leverage):
    trace = seed == 0 and not excluded and leverage == 'L2.8'
    captured = {}
    base_filters, simulate = dn.order_filters, dn.evaluator.simulate

    def make_filters(A, gate, mode, candidate_mask, omitted):
        adapter = orders.Orders(gate, f, flags, *ARMS[arm], candidate_mask, omitted,
                                trace=trace, order_filters=base_filters)
        captured['adapter'] = adapter
        return adapter.morning, adapter.close, adapter.rejected

    def track_simulation(*args, **kwargs):
        account, track = simulate(*args, **kwargs)
        captured['track'] = track
        return account, track

    with (patch.object(dn, 'order_filters', make_filters),
          patch.object(dn.evaluator, 'simulate', track_simulation)):
        row, ledger = dn.replay(x, theta, 'DN-b', seed, leverage, mask, excluded, fingerprint)
    row['arm'] = ledger['arm'] = arm
    row['layers'] = ARMS[arm]
    manifest = Manifest.from_dict(row['manifest'])
    rules = row['settings']
    costs = systems.stock_costs(*(rules[k] for k in ('buy_cost', 'sell_cost', 'margin_rate', 'borrow_rate')))
    pool = manifest.pool if not excluded else {'kind': 'hindsight', 'id': 'DK2-0 highest non-ledger code by year'}
    row['manifest'] = replace(manifest, costs=costs, pool=pool, tool='DK2').to_dict()

    adapter, track = captured['adapter'], captured['track']
    trades = ledger['trades']
    labels = [adapter.entries[t['entry'], t['code']] if t['side'] > 0 else ('short', 'short') for t in trades]
    row['setups'] = dict(Counter(k for k, _ in labels))
    row['setup_sources'] = dict(Counter(src for _, src in labels))
    row['mean_holdings'] = statistics.fmean(track['open'])
    row['mean_gross'] = statistics.fmean(track['gross'])
    row['stop_over_2r'] = sum(t['side'] > 0 and t['why'] in dn.STOPS and t['r'] < -2 for t in trades)
    assert row['max_daily'] <= rules['max_new_all'] and row['max_holdings'] <= rules['max_open']
    ledger['setup_labels'] = labels
    if trace:
        ledger['entry_notes'] = [dict(ticker=t['code'], day=t['entry'], **adapter.notes[t['entry'], t['code']])
                                 for t in trades if t['side'] > 0]
    return row, ledger


def comparisons(rows, active):
    result = {}
    for mode in ('original', 'removed'):
        result[mode] = {}
        for arm in active[1:]:
            pairs = []
            for seed in dn.SEEDS:
                candidate, base = (rows[a, seed, mode] for a in (arm, BASE))
                pair = compare((Manifest.from_dict(candidate['manifest']), candidate),
                               (Manifest.from_dict(base['manifest']), base), lambda r: r['score']['score'])
                assert pair['kind'] == ('promotable' if mode == 'original' else 'diagnostic')
                pairs.append(pair)
            differences = [p['delta'] for p in pairs if p['delta'] is not None]
            mean = statistics.fmean(differences) if differences else None
            se = statistics.stdev(differences)/math.sqrt(len(differences)) if differences else None
            result[mode][arm] = dict(pairs=pairs, mean=mean, se=se,
                                     passes=mean is not None and mean > 3 and mean > 2*se)
    return result


def freeze(u, active, sha):
    lines = ['# DK2 账户运行名单', '', '规则与门槛见 [预登记](PREREG_CN.md)。', '',
             f'上游快照 SHA256 为 `{sha}`。采用结构区间级别 {u["filter"]["chosen"]}%。', '']
    for arm, row in u['choices'].items():
        metrics = ' / '.join(str(row[key]) for key in upstream.STAGES)
        action = '运行账户' if arm in active else '三项均低于 DN-b，跳过账户'
        lines.append(f'- {arm}，及时／可成交／前四 {metrics}，{action}。')
    content = '\n'.join(lines) + '\n'
    for directory in (ROOT, OUT):
        with (directory/'ACCOUNT_RUN_CN.md').open('x') as file:
            file.write(content)


def main():
    dn.resources(OUT)
    u = json.loads((OUT/'upstream.json').read_text())
    active = upstream.active_arms(u['choices'])
    assert active == u['active']
    q = dn.harness.J.Q
    freeze(u, active, q.sha(OUT/'upstream.json'))
    sources = [ROOT/name for name in ('PREREG_CN.md', 'ACCOUNT_RUN_CN.md', 'orders.py',
                                     'test_timing.py', 'upstream.py', 'run.py')]
    sources.extend(Path(m.__file__).resolve() for m in (dn, dn.evaluator, dn.harness, dn.system, js1_system, structure))
    fingerprint = q.digest({p.name: q.sha(p) for p in sources})
    baseline = {}
    with (OUT.parent/'dn1/runs.jsonl').open() as file:
        for line in file:
            row = json.loads(line)
            if row['arm'] == 'DN-b' and row['mode'] == 'original':
                baseline[row['seed'], row['leverage']] = row['ledger_sha256']
    start = time.monotonic()
    with ((OUT/'runs.jsonl').open('x') as run_file, (OUT/'ledgers.jsonl.gz').open('xb') as raw_file,
          gzip.open(raw_file, 'wt', compresslevel=3) as ledger_file, (OUT/'results.json').open('x') as final):
        x = upstream.open_selection()
        assert x['pins'] == u['pins'] and len(x['codes']) == u['pool']
        bands = u['filter']['levels'][u['filter']['chosen']]['bands']
        f, flags, _ = upstream.prepare(x, None, saved_bands=bands)
        theta = dn.harness.config({})
        own = {code for row in x['rows'] if (code := match(row['ticker'], x['codes'])) is not None}
        rows = {}
        parity = {}
        dnb_rules = {}

        def one(arm, seed, mask, removed, leverage):
            dn.resources(OUT)
            row, ledger = replay(x, theta, f, flags, arm, seed, mask, removed, fingerprint, leverage)
            if arm == BASE:
                dnb_rules[leverage] = row['settings']
                if not removed:
                    assert baseline[seed, leverage] == ledger['sha256']
                    parity[f'{seed}/{leverage}'] = ledger['sha256']
            assert row['settings'] == dnb_rules[leverage]
            dn.write_row(run_file, row)
            dn.write_row(ledger_file, ledger)
            print(arm, seed, row['mode'], leverage, round(row['score']['score'], 3),
                  f'RSS {row["rss_mib"]:.0f} MiB', flush=True)
            return row, ledger['trades']

        for seed in dn.SEEDS:
            mask = None if seed == 0 else np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
            removed = {}
            for mode in ('original', 'removed'):
                for arm in active:
                    row, trades = one(arm, seed, mask, removed, 'L2.8')
                    rows[arm, seed, mode] = row
                    if arm == BASE and mode == 'original':
                        removal = dn.excluded_codes(trades, own)
                        assert set(removal) == set(dn.YEARS)
                    del trades
                removed = removal
        cash = [one(arm, 0, None, {}, 'L1')[0] for arm in active]
        dn.write_row(final, dict(active=active, accounts=len(rows), L1=cash, parity=parity, bands=bands,
            comparisons=comparisons(rows, active), pins=x['pins'], fingerprint=fingerprint, config=theta,
            cache_files=dn.harness.cache_manifest()['files'], latest=x['days'][-1],
            ledger_codes=len({r['ticker'] for r in x['rows']}), mapped_codes=len(own),
            seconds=time.monotonic()-start))


if __name__ == '__main__':
    main()
