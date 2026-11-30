"""Replay EX2's frozen accounts with only daily long exits varied."""
from dataclasses import asdict, replace
import gzip
import json
from pathlib import Path
import resource
import shutil
import statistics
from unittest.mock import patch

import numpy as np

from studies.martin_luk import wf05_engine
from studies.martin_luk.flow.rounds.EX2 import run as ex2
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, timing

from . import test_timing

OUT = Path('/root/replication-jobs/ex4')
ROOT = Path(__file__).resolve().parent
ex1, dn, dk2, H = ex2.ex1, ex2.dn, ex2.dk2, ex2.H
BASE = 'R1'
VARIANTS = {
    'X1': system.DailyLongExit(trim=False),
    'X2': system.DailyLongExit(atr_buffer=1.),
    'X3': system.DailyLongExit(ema21_after_r=2.),
}


def record_replay(replay, variant, save_trace):
    simulate = wf05_engine.simulate
    state = {}

    def with_exit(*args, **kwargs):
        assert kwargs['daily_long'] == 'ema'
        result = simulate(*args, **kwargs, daily_exit=variant)
        close_exits = [t for t in result[2] if t['side'] > 0 and t['why'] == 'close_stop']
        audit = kwargs['execution_audit']
        dates = result[1]
        assert not timing.check(audit.decisions)
        # Warmup precedes the account window. The decisions use panel indices.
        panel_dates = args[0]['dates']
        next_opens = {(d.code, str(panel_dates[d.known.session]), str(panel_dates[d.fill.session]))
                      for d in audit.decisions if d.action == 'exit' and d.known.phase == 'close'
                      and d.fill.phase == 'open' and d.known.session < d.fill.session}
        assert {(t['code'], t['trail_signal'], t['exit']) for t in close_exits} <= next_opens
        state.update(exits=len(close_exits), sessions=len(dates),
                     stop_trace=kwargs['track']['daily_long_stops'] if save_trace else [])
        return result

    with patch.object(wf05_engine, 'simulate', with_exit):
        row, ledger = replay()
    row['close_exits_checked'] = state['exits']
    assert state['sessions'] == len(ledger['curve']['days'])
    ledger['stop_trace'] = state['stop_trace']
    return row, ledger


def resources():
    dn.resources(OUT)
    if shutil.disk_usage(OUT).free < 3 * 1024**3:
        raise RuntimeError('Disk free space below 3 GiB')
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    if rss > 700:
        raise RuntimeError(f'RSS exceeded 700 MiB ({rss:.1f} MiB)')
    return rss


def main():
    resources()
    q = H.J.Q
    upstream = ex1.read(ex1.OUT/'results.json')
    prior = ex1.read(ex2.OUT/'results.json')
    assert prior['variants']['R1'] == ex2.orders.VARIANTS['R1']
    with (ex2.OUT/'runs.jsonl').open() as stream:
        historical = {(r['pool'], r['leverage']): r for r in map(json.loads, stream)
                      if r['seed'] == 0 and (r['pool'], r['arm']) in (('L0', BASE), ('full', ex2.OLD))}
    with (ex1.OUT/'runs.jsonl').open() as stream:
        prior_l0 = {r['leverage']: r for r in map(json.loads, stream)
                    if r['pool'] == 'L0' and r['arm'] == ex2.OLD and r['seed'] == 0}
    theta = H.config(prior['config'])
    paths = set(prior['sources']) | {str(Path(p).resolve().relative_to(Path.cwd()))
        for p in (system.__file__, wf05_engine.__file__, __file__, ROOT/'PREREG_CN.md', test_timing.__file__)}
    sources = {p: q.sha(p) for p in sorted(paths)}
    source = q.digest(sources)
    rows = {}

    with ((OUT/'runs.jsonl').open('x') as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers,
          (OUT/'results.json').open('x') as out):
        x = dk2.open_selection()
        assert x['pins'] == upstream['pins'] == prior['pins'] and len(x['codes']) == 3433

        def write(row, ledger, arm, pool, seed, leverage):
            key = arm, pool, seed, leverage
            row['arm'] = ledger['arm'] = arm
            expected = historical[pool, leverage]
            assert q.digest(row['settings']) == q.digest(expected['settings'])
            if arm == BASE and not seed:
                assert all(row[k] == expected[k] for k in ('ledger_sha256', 'score', 'captures'))
            base = row if arm == BASE else rows[BASE, pool, seed, leverage]
            manifest = replace(Manifest.from_dict(row['manifest']), tool='EX4',
                               timing=Manifest.from_dict(expected['manifest']).timing)
            row.update(manifest=manifest.to_dict(),
                       exit_rule=asdict(VARIANTS.get(arm, system.DailyLongExit())),
                       scope='diagnostic', rss_mib=resources())
            row['comparison'] = ex1.compare_row(row, base)
            if pool == 'L0':
                assert row['comparison']['kind'] == 'diagnostic' and row['comparison']['delta'] is None
            rows[key] = row
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(*key, round(row['score']['score'], 4), row['capture_count'],
                  f'{row["rss_mib"]:.1f} MiB', flush=True)

        def level_zero(arm, lev, seed=0, mask=None):
            def play():
                return ex2.level_zero(x, theta, BASE, seed, mask, lev, source, prior_l0[lev])
            row, ledger = record_replay(play, VARIANTS.get(arm), save_trace=not seed and lev == 'L2.8')
            write(row, ledger, arm, 'L0', seed, lev)

        for arm in (BASE, *VARIANTS):
            for lev in ex2.LEVERAGES:
                level_zero(arm, lev)
        best = max(VARIANTS, key=lambda arm: rows[arm, 'L0', 0, 'L2.8']['comparison']['candidate'])
        nominal = rows[best, 'L0', 0, 'L2.8']['comparison']
        pairs = {}
        if nominal['candidate'] >= nominal['reference'] + 3:
            local = H.J.level_zero(x)['A']
            columns, original = zip(*[(i, x['ci'][str(code)]) for i, code in enumerate(local['codes'])
                                     if str(code) in x['ci']], strict=True)
            for seed in dn.SEEDS[1:]:
                raw = np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
                mask = np.zeros(local['close'].shape, dtype=bool)
                mask[:, columns] = raw[:, original]
                del raw
                for arm in (BASE, best):
                    level_zero(arm, 'L2.8', seed, mask)
            pairs = {s: rows[best, 'L0', s, 'L2.8']['comparison'] for s in dn.SEEDS}
        diffs = [p['candidate'] - p['reference'] for p in pairs.values()]
        features, flags, _ = dk2.prepare(x, None, saved_bands=upstream['bands'])
        dk2_baseline = ex1.frozen_rows()
        for arm in (BASE, *VARIANTS):
            for lev in ex2.LEVERAGES:
                def play():
                    return ex1.play(x, theta, ex2.OLD, 2, 0, None, lev, source, features, flags, dk2_baseline[0, lev])
                row, ledger = record_replay(play, VARIANTS.get(arm), save_trace=False)
                write(row, ledger, arm, 'full', 0, lev)
        inputs = {str(p): q.sha(p) for p in (ex2.OUT/'review.json', ex2.OUT/'runs.jsonl',
                  ex2.OUT/'results.json', ex2.OUT/'ledgers.jsonl.gz', ex1.OUT/'results.json')}
        dn.write_row(out, dict(best=best, l0_seed0=nominal, pairs=pairs, count=len(rows), pins=x['pins'],
            sources=sources, inputs=inputs, fingerprint=source,
            paired_mean=statistics.fmean(diffs) if diffs else None,
            paired_se=statistics.stdev(diffs)/len(diffs)**.5 if diffs else None))


if __name__ == '__main__':
    main()
