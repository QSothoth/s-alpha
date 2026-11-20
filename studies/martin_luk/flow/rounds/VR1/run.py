"""Verify the registered 11-seed grid using the sealed K-pre accounts."""
from collections import Counter
import csv
from dataclasses import replace
from functools import cache
import gzip
from itertools import product
import os
from pathlib import Path
import sys
from time import perf_counter
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.E2E19 import run as e19
from studies.martin_luk.flow.rounds.E2E20 import run as e20
from studies.martin_luk.flow.rounds.E2E21 import run as e21
from studies.martin_luk.flow.rounds.E2E2.gate import adapt
from studies.martin_luk.flow.rounds.KN4 import diagnose as kn4
from studies.trader_replication.contract.manifest import mismatches

base, ea = e21.base, e21.ea
PRIOR, BASE = base.PRIOR, base.BASE
LEVELS, PATHS = e21.LEVELS, e21.PATHS
MAIN, STRESS, ENTRY_STOP = e21.MAIN, e21.STRESS, e21.ENTRY_STOP
ARMS = (PRIOR, 'C-50', 'X-2c')
CLOSE = 'close'
SEEDS = tuple(ea.SEEDS)
OUT = e21.OUT.with_name('vr1')
ROOT = Path(__file__).resolve().parent
ARCHIVES = base.OUT, e20.OUT, e21.OUT
ACCOUNTS, LEDGERS, COMPARISONS = e21.OUTPUTS
OUTPUTS = ACCOUNTS, LEDGERS, COMPARISONS
PERIOD = ea.PERIOD
METRICS = {
    **e21.METRICS,
    **{f'coverage_{year}': (lambda row, y=year: row['summary']['annual'][y]['parts']['coverage'])
       for year in ea.YEARS},
    **{key: (lambda row, k=key: row['trade_stats'][k]) for key in ('mean_win', 'payoff')},
    'winner_peak': lambda row: row['realized']['winner_peak'],
    'holding': lambda row: row['likeness']['concurrent_mean'],
}
EXPECTED = (set(product(ARMS, LEVELS, SEEDS, PATHS))
            | {(BASE, level, seed, CLOSE) for level, seed in product(LEVELS, SEEDS)})


def compare_pair(row, ref):
    assert ref['arm'] == PRIOR and row['arm'] in ARMS[1:]
    assert e21.identity(row)[1:] == e21.identity(ref)[1:]
    assert all(row[k] == ref[k] for k in ('pool', 'sort', 'fold', 'delayed', 'mask_sha256'))
    assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
    left, right = (e19.Manifest.from_dict(r['manifest']) for r in (row, ref))
    assert not mismatches(left, right)
    for manifest in (left, right):
        assert manifest.pool['kind'] == 'hindsight'
        assert manifest.problems() == [f'fed hindsight: pool {manifest.pool["id"]} chosen after the fact']
    result = e21.compare_rows(row, ref, METRICS)
    assert all(m['kind'] == 'diagnostic' and m['delta'] is None and len(m['reasons']) == 2
               for m in result.values())
    return dict(candidate=e21.identity(row), reference=e21.identity(ref), metrics=result)


@cache
def index_prefix(path):
    """Read chronologically through the final selection session, without read-ahead."""
    fields = ('close', 'high', 'low')
    rows = {}
    previous = ''
    with path.open('rb', buffering=0) as stream:
        header = next(csv.reader([stream.readline().decode('utf-8').strip()]))
        assert header[0] == 'time_key'
        cols = [header.index(field) for field in fields]
        while previous != PERIOD[-1]:
            prefix = stream.read(10)
            day = prefix.decode('ascii')
            assert len(day) == 10 and previous < day <= PERIOD[-1], (path, day)
            line = stream.readline()
            if day >= '2023-01-01':
                row = next(csv.reader([line.decode('utf-8')]))
                rows[day] = [float(row[i]) for i in cols]
            previous = day
        end = stream.tell()
    return fields, rows, end


def selection_bars(path, days):
    assert max(days) == PERIOD[-1]
    fields, rows, _ = index_prefix(path)
    values = np.array([rows.get(day, (np.nan,) * len(fields)) for day in days])
    return dict(zip(fields, values.T, strict=True))


def prepare():
    # The DK1 and KN4 inputs used to scan mixed-period source files via mmap.
    # Replace their readers for this round, keeping the frozen source signatures.
    dk2 = kn4.kn1.dk2
    select = adapt(dk2.upstream.open_selection, [
        ('H.J.selection_indexes(snap)', 'selection_indexes(snap)'),
    ], selection_indexes=lambda snap: {'QQQ': selection_bars(e19.INDEX_FILES['QQQ'], snap['calendar'])})
    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    for path in e19.INDEX_FILES.values():
        index_prefix(path)

    mixed = {p.resolve() for p in e19.INDEX_FILES.values()}
    mixed.add((kn4.ROOT.parents[2]/'notes/trades.csv').resolve())

    def guard(event, args):
        if event == 'open' and not isinstance(args[0], int) and Path(os.fsdecode(args[0])).resolve() in mixed:
            raise PermissionError(f'Full-period source locked: {args[0]}')

    sys.addaudithook(guard)
    with (patch.object(kn4.pf0, 'etf_bars', selection_bars),
          patch.object(dk2.upstream, 'open_selection', select)):
        context, stages, panel, features, flags, original = base.prepare()
        _, below = e19.market_inputs(context['days'])
    ea.Q.OUT = OUT
    assert context['days'][0] >= '2023-01-01' and context['days'][-1] == PERIOD[-1]
    return context, stages, panel, features, flags, original, below


def archive_rows(directory):
    for row in ea.read_rows(directory/ACCOUNTS):
        assert tuple(row['manifest']['period']) == PERIOD
        if row['leverage'] not in LEVELS or row['sort'] != 'PF1' or row['delayed'] or row['pool'] != 'full':
            continue
        path = row.get('path', CLOSE if row['arm'] == BASE else MAIN)
        yield e21.identity(dict(row, path=path)), dict(row, path=path)


def archive_ledgers(directory, rows):
    missing = set(rows)
    for ledger in ea.read_rows(directory/LEDGERS):
        path = ledger.get('path', CLOSE if ledger['arm'] == BASE else MAIN)
        k = e21.identity(dict(ledger, path=path))
        if k not in rows or ledger['sort'] != 'PF1' or ledger['delayed'] or ledger['pool'] != 'full':
            continue
        missing.remove(k)
        yield rows[k], dict(ledger, path=path)
    assert not missing, missing


def trade_audit(ledger, panel, features, context, orders, lines, active_days):
    totals = e21.audit(ledger, panel, features, context, orders, lines, active_days)
    arm = 'C-50' if ledger['arm'] == 'C-50' else PRIOR
    for trade in ledger['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        reason = trade['why']
        if reason in (ENTRY_STOP, 'end', 'margin_call'):
            continue
        expected = e20.weak_exit(arm, features.cloc[d, j], panel['close'][d, j], trade['fill'])
        assert (reason == e20.WEAK) == expected, (trade['code'], trade['entry'], reason)
    return totals


def main():
    started = perf_counter()
    base.require_systemd_limits()
    assert (OUT/'PREREG_CN.md').read_bytes() == (ROOT/'PREREG_CN.md').read_bytes()
    assert not any((OUT/name).exists() for name in (*OUTPUTS, 'manifest.json'))
    seals = {p: ea.reading(p/'manifest.json') for p in ARCHIVES}
    verified = {}
    for directory, seal in seals.items():
        for name in (ACCOUNTS, LEDGERS):
            file = directory/name
            verified[str(file)] = ea.Q.sha(file)
            assert verified[str(file)] == seal['outputs'][name], file

    e19_rows, e20_rows, e21_rows = (dict(archive_rows(p)) for p in ARCHIVES)
    reused = {
        ARCHIVES[0]: {k: r for k, r in e19_rows.items() if k[0] in (PRIOR, BASE)},
        ARCHIVES[2]: {k: r for k, r in e21_rows.items() if k[0] == PRIOR and k[-1] == STRESS},
    }
    sealed = {k: r for rows in reused.values() for k, r in rows.items()}
    overlap = ({k: r for k, r in e20_rows.items() if k[0] == 'C-50'}
               | {k: r for k, r in e21_rows.items() if k[0] == 'X-2c'})
    assert sealed.keys() == {k for k in EXPECTED if k[0] in (PRIOR, BASE)}
    assert len(overlap) == 26

    context, stages, panel, features, flags, original, below = prepare()
    assert all(m['pins'] == context['pins'] for m in seals.values())
    assert max(x.shape[0] for x in panel.values() if getattr(x, 'ndim', 0) == 2) == len(context['days'])
    index_inputs = {name: dict(bytes_read=index_prefix(path)[2], last=PERIOD[-1],
                               selection_sha256=ea.Q.digest(index_prefix(path)[1]))
                    for name, path in e19.INDEX_FILES.items()}
    gate_sha = ea.reading(e21.PREFLIGHT)['index_gate_sha256']
    _, _, (orders, counts) = base.supply(context, stages, panel, features, original)
    logits = ea.Preferences(context).values[0]
    spans = e19.segment_days(context)
    lines = e21.Lines(context['days'], panel)
    engines = e21.replays()
    ea.SALE_REASONS |= e21.SALE_REASONS | {e20.WEAK, *e21.ARMS.values()}
    verified[str(ROOT/'run.py')] = ea.Q.sha(ROOT/'run.py')
    verified[str(ROOT/'PREREG_CN.md')] = ea.Q.sha(ROOT/'PREREG_CN.md')
    fingerprint = ea.Q.digest([verified, index_inputs, gate_sha])
    rows, reproduced = {}, set()
    mask_hashes = seals[base.OUT]['masks']

    def save(row, ledger, source, accounts, ledgers):
        k = e21.identity(row)
        assert k == e21.identity(ledger) and k in EXPECTED and k not in rows
        assert row['mask_sha256'] == mask_hashes[str(row['seed'])]
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
        assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == PERIOD
        if row['arm'] != BASE:
            trace = [(g['day'], g['cutoff'], g['index_below']) for g in ledger['gate']]
            assert ea.Q.digest(trace) == gate_sha
            active = set(row['policy']['active_days'])
            assert active == set(e19.states(ledger['curve'], row['leverage']))
            row['vr1_audit'] = trade_audit(ledger, panel, features, context, orders, lines, active)
        row['vr1_source'] = source
        rows[k] = row
        for field in ('stops', 'competition', 'attempts', 'proof_attempts'):
            ledger.pop(field, None)
        ea.dn.write_row(accounts, row)
        ea.dn.write_row(ledgers, ledger)

    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as accounts,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        for directory, archived in reused.items():
            for row, ledger in archive_ledgers(directory, archived):
                save(row, ledger, directory.name, accounts, ledgers)
        print(f'Reused {len(rows)} sealed accounts and ledgers.', flush=True)
        for seed in SEEDS:
            mask = ea.mask_for(panel['close'].shape, seed)
            assert ea.mask_digest(mask) == mask_hashes[str(seed)] == original['masks'][str(seed)]
            for arm, level, path in product(ARMS[1:], LEVELS, PATHS):
                k = arm, level, seed, path
                simulate, run_case = engines[path]
                budget = e19.Gate('R-idx', context['days'], below)
                policy = (e20.Policy(context, flags, level, arm) if arm == 'C-50'
                          else e21.Policy(context, flags, level, arm, lines))
                case = dict(arm='E-a', fold='pooled', delayed=False, pool='full', leverage=level, seed=seed)
                stops = ea.dn.STOPS | {ENTRY_STOP} if path == STRESS else ea.dn.STOPS
                with patch.object(ea.dn, 'STOPS', stops):
                    row, ledger = run_case(context, panel, features, orders, counts, logits,
                                           policy.binding(simulate, panel, features), case, mask, fingerprint,
                                           gate=budget)
                ref = sealed[PRIOR, level, seed, MAIN]
                assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
                ledger.update(arm=arm, path=path, sort='PF1', gate=list(budget.trace.values()))
                archive_manifest = e19.Manifest.from_dict(ref['manifest'])
                actual_manifest = e19.Manifest.from_dict(row['manifest'])
                manifest = replace(actual_manifest, tool='VR1', pool=archive_manifest.pool,
                                   timing=archive_manifest.timing)
                row.update(arm=arm, path=path, sort='PF1', hard=e19.hard_lines(row), manifest=manifest.to_dict(),
                           policy=policy.audit(ledger, panel, context),
                           attribution=e19.attribution(ledger, row, panel, context, spans),
                           taste=e19.taste(ledger, features, context),
                           expectation=e19.closed_returns(ledger, spans, context))
                if k in overlap:
                    old = overlap[k]
                    assert row['ledger_sha256'] == old['ledger_sha256'], k
                    for metric in ('summary', 'trade_stats', 'likeness', 'realized', 'hard'):
                        assert row[metric] == old[metric], (k, metric)
                    reproduced.add(k)
                save(row, ledger, 'vr1', accounts, ledgers)
            print(f'Seed {seed}: {len(rows)}/{len(EXPECTED)} accounts, '
                  f'RSS {base.pools.peak_rss():.1f} MiB', flush=True)

    assert rows.keys() == EXPECTED and reproduced == overlap.keys()
    with (OUT/COMPARISONS).open('x', encoding='utf-8') as stream:
        for arm, level, seed, path in product(ARMS[1:], LEVELS, SEEDS, PATHS):
            ea.dn.write_row(stream, compare_pair(rows[arm, level, seed, path], rows[PRIOR, level, seed, path]))
    base.pools.DUMP(OUT/'manifest.json', dict(
        inputs=verified, pins=context['pins'], index_inputs=index_inputs, index_gate_sha256=gate_sha,
        period=PERIOD, masks=mask_hashes, count=len(rows), counts=Counter(r['vr1_source'] for r in rows.values()),
        reproduced=sorted(reproduced), seconds=perf_counter()-started, peak_rss_mib=base.pools.peak_rss(),
        outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS},
    ))


if __name__ == '__main__':
    main()
