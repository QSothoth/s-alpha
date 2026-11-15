"""R040 bounded, offline RU reconstruction and preregistered behavior fitting."""
from collections import Counter, defaultdict
from dataclasses import asdict, replace
import argparse
import gc
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import resource
import shutil
import statistics
import sys
import time

import numpy as np

from studies.martin_luk.flow import r039_ladder as L, r029_diagnose as INPUT

P, R, X = L.P, L.R, L.X
OUT = P.FLOW / 'rounds/R040'
LEDGER_ALLOWED = False
YEARS = ('2024', '2025')


def read(path):
    return json.loads(Path(path).read_text())


def write(name, value):
    assert shutil.disk_usage(OUT).free >= 2 * 1024**3, 'Disk below 2 GiB'
    path = OUT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n')


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def guard(directory, extra_arrays=()):
    arrays = (directory.resolve(), (P.FLOW / 'rounds/R028/work').resolve(),
              (P.FLOW / 'rounds/PREF_BANDS/work').resolve(), *extra_arrays)
    def audit(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen',
                     'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('Offline single-process research')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(OUT):
            raise PermissionError('Only R040 outputs are writable: ' + str(path))
        if not writing:
            if path.name == 'trades.csv' and not LEDGER_ALLOWED:
                raise PermissionError('Ledger only through R036 bounded reader')
            if 'holdout' in str(path).lower() or path.name in ('2026.json', '2026.csv'):
                raise PermissionError('Holdout locked')
            if path.is_relative_to(R.P.ROOT / 'data') and path != P.ETF.resolve():
                raise PermissionError('Only frozen selection copies')
            if path.suffix in ('.npy', '.npz') and not any(path.is_relative_to(p) for p in arrays):
                raise PermissionError('Array outside selection allowlist')
    sys.addaudithook(audit)


def setup():
    global LEDGER_ALLOWED
    OUT.mkdir(exist_ok=True)
    started = time.perf_counter()
    directory, snap = INPUT.inputs()
    guard(directory)
    assert snap['end'] == max(snap['calendar']) == '2025-12-31'
    pins = read(P.FLOW / 'rounds/R036_EXEC/preflight.json')['frozen_inputs']
    for name, value in pins.items():
        assert sha(directory / name) == value, name
    LEDGER_ALLOWED = True
    try:
        rows, ledger_sha = P.ledger()
    finally:
        LEDGER_ALLOWED = False
    assert ledger_sha == read(P.FLOW / 'rounds/R039/diagnosis_checks.json')['selection_ledger_sha256']
    cfg = R.profile.load(P.FLOW, selection_only=True)
    A = R.E.market(snap)
    sources = L.books(A, snap, cfg, 'L2.8')
    context = dict(A=A, snap=snap, cfg=cfg, rows=rows, pins=pins, ledger_sha=ledger_sha,
                   sources=sources)
    print(json.dumps(dict(event='setup', seconds=time.perf_counter()-started,
                         rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)), flush=True)
    return context


def behavior(A, ac, year):
    own = [t for t in ac['trades'] if t['entry'].startswith(year)]
    closed = [t for t in own if t['why'] != 'end']
    def invested(t):
        return sum(e['price']*e['shares'] for e in t['executions'] if e['action'] in ('entry', 'add'))
    returns = [(t, t['pnl']/invested(t)) for t in closed]
    avg = lambda xs: statistics.fmean(xs) if xs else None
    wins = [(t, v) for t, v in returns if v > 0]
    losses = [(t, v) for t, v in returns if v <= 0]
    changes = defaultdict(list)
    for t in ac['trades']:
        for e in t['executions']:
            if e['action'] != 'end':
                changes[e['time']].append((t['code'], e['shares']*(1 if e['action'] in ('entry', 'add') else -1)))
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    di = {str(d): i for i, d in enumerate(A['days'])}
    held = defaultdict(float)
    singles, gross, counts, admission = [], [], [], []
    for day, equity in zip(ac['curve']['days'], ac['curve']['equity']):
        for code, amount in changes[day]:
            held[code] += amount
        held = defaultdict(float, {c: s for c, s in held.items() if s > 1e-9})
        if not day.startswith(year):
            continue
        weights = []
        for code, size in held.items():
            d, j = di[day], ci[code]
            while not math.isfinite(float(A['close'][d, j])):
                d -= 1
            weights.append(size*float(A['close'][d, j])/equity)
        singles.append(max(weights, default=0.))
        gross.append(sum(weights))
        counts.append(len(weights))
    groups = {}
    for label, subset in (('gap_stop', [(t,v) for t,v in losses if t['why']=='gap_stop']),
                          ('other', [(t,v) for t,v in losses if t['why']!='gap_stop']),
                          ('added', [(t,v) for t,v in losses if any(e['action']=='add' for e in t['executions'])]),
                          ('unadded', [(t,v) for t,v in losses if not any(e['action']=='add' for e in t['executions'])])):
        groups[label] = dict(n=len(subset), mean_loss=avg([v for _,v in subset]),
                            loss_sum=sum(v for _,v in subset))
    longs = [t for t in own if t['side'] > 0]
    return dict(entries=len(own), closed=len(closed), long_entries=len(longs),
                win_rate=len(wins)/len(closed) if closed else 0.,
                mean_win=avg([v for _,v in wins]), mean_loss=avg([v for _,v in losses]),
                holding_win=avg([t['days'] for t,_ in wins]), holding_loss=avg([t['days'] for t,_ in losses]),
                concurrent_mean=avg(counts), concurrent_peak=max(counts, default=0),
                single_peak=max(singles, default=0.), gross_peak=max(gross, default=0.), gross_mean=avg(gross),
                stop_width_mean=avg([abs(t['fill']-t['stop'])/t['fill'] for t in longs]),
                stop_width_median=statistics.median([abs(t['fill']-t['stop'])/t['fill'] for t in longs]) if longs else None,
                loss_groups=groups, attempts=dict(Counter(a['reason'] for a in ac['attempts'] if a['day'].startswith(year))))


def baseline(context, lev, save=True):
    A, snap, cfg = (context[k] for k in ('A', 'snap', 'cfg'))
    book, meta, base, picks = context['sources']['U']
    rules = R.capital.candidate_rules(X.policy(base, 'PE'), cfg['capital'], lev)
    A['_focus_picks'] = picks
    offered = P.execution_book(A, book, rules, 'D25')
    gate = L.RetryList(A, rules, retention=20)
    started = time.perf_counter()
    ac, track = R.E.simulate(A, offered, rules, meta, snap['end'], close_book_filter=gate)
    replay_seconds = time.perf_counter() - started
    resolved = [gate.resolved.get(d, []) for d in range(len(offered))]
    row = P.summarize(A, snap, cfg, ac, rules, resolved)
    expected = read(P.FLOW / 'rounds/R039/execution.json')['RU'][lev]['2']
    for key in ('score', 'measured', 'annual', 'layers', 'peak_gross'):
        if key in expected:
            differences = list(P.D.D.D.Q.differences(row[key], expected[key]))
            assert not differences, (lev, key, differences[:3])
    independent = Path('/root/replication-jobs/r039-audit/independent') / f'B_RU-{lev}-2_account.json'
    reference = read(independent)
    if 'account' in reference:
        reference = reference['account']
    # The independent implementation deliberately names its identical retry route differently.
    reference = json.loads(json.dumps(reference).replace('"audit_watch_retry"', json.dumps(L.KIND)))
    differences = list(P.D.D.D.Q.differences(json.loads(json.dumps(ac)), reference))
    assert not differences, (lev, differences[:10], list(reference)[:5])
    row['behavior'] = {y: behavior(A, ac, y) for y in YEARS}
    row['reconstruction'] = dict(account_sha256=digest(ac), independent_sha256=sha(independent),
                                 all_account_fields_match=True, all_saved_score_fields_match=True,
                                 independent_kind_alias={'audit_watch_retry': L.KIND},
                                 replay_seconds=replay_seconds)
    if save:
        write(f'work/RU-{lev}-level2.json', dict(account=ac, rules=asdict(rules)))
    print(lev, row['score']['score'], row['reconstruction'], flush=True)
    del ac, track
    gc.collect()
    return row


def diagnosis():
    context = setup()
    rows = {lev: baseline(context, lev) for lev in ('L1', 'L2', 'L2.8')}
    write('diagnosis.json', rows)
    write('diagnosis_checks.json', dict(frozen_inputs=context['pins'], selection_ledger_sha256=context['ledger_sha'],
          source_sha256={n: sha(R.P.ROOT/n) for n in ('studies/martin_luk/flow/r040_search.py',
              'studies/martin_luk/wf05_engine.py', 'studies/martin_luk/flow/r039_ladder.py')},
          peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024, g1={}, holdout=None))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('diagnosis',))
    globals()[parser.parse_args().action]()
