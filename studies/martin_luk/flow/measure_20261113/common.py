"""Read-only inputs and causal daily-bar measurements for the fixed 2026-11-13 brief."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import resource
import sys

for _name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ[_name] = '1'
sys.dont_write_bytecode = True

import numpy as np

HERE = Path(__file__).resolve().parent
FLOW = HERE.parent
ROOT = FLOW.parents[2]
INPUT = FLOW/'cache/inputs/928972f258a80744285fe4b22375f0bc40711c56097a8dd3dab4b9fe48306f75'
PANEL = INPUT/'selection-panel'
OUT = HERE/'out'
REPORT = FLOW/'MEASURE_20261113_CN.md'
CEIL = Path('/root/replication-jobs/ceil.json')
ACCOUNT = FLOW/'rounds/R020/work/selection-account-M2.json'
YEARS = ('2024', '2025', 'all')


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read(path):
    with Path(path).open(encoding='utf-8') as stream:
        return json.load(stream)


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, np.ndarray)):
        return [clean(v) for v in value]
    if isinstance(value, np.generic):
        return clean(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def write(name, value):
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT/(name+'.json')
    text = json.dumps(clean(value), ensure_ascii=False, allow_nan=False, separators=(',', ':'))+'\n'
    if len(text.encode()) >= 5_000_000:
        raise ValueError('output exceeds 5 MB: '+name)
    path.write_text(text, encoding='utf-8')


def guard():
    """Enforce offline, single-process execution and restrict data reads and all writes."""
    allowed = {FLOW/'overview-account-v5.json', FLOW/'overview-diagnosis.json',
               FLOW/'rounds/R020_DIAGNOSE_V4/results.json', ACCOUNT,
               FLOW/'frozen/merge/R020_M2.json', INPUT/'selection-inputs.json', CEIL,
               ROOT/'data/martin-luk-cache/industry.json',
               ROOT/'studies/martin_luk/reports/s0_work/picks/IE47.json'}
    folders = (PANEL, INPUT/'daily', FLOW/'selection_support', OUT)

    def audit(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo',
                     'subprocess.Popen', 'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('measurement is offline and single-process')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not (path.is_relative_to(OUT) or path == REPORT):
            raise PermissionError('measurement output boundary: '+str(path))
        if not writing and path.is_relative_to(ROOT) and path.suffix in ('.json', '.jsonl', '.npy', '.npz', '.gz', '.csv'):
            if path not in allowed and not any(path.is_relative_to(p) for p in folders):
                raise PermissionError('unapproved measurement input: '+str(path))
    sys.addaudithook(audit)


def resources():
    status = Path('/proc/self/status').read_text()
    threads = int(next(x.split(':')[1] for x in status.splitlines() if x.startswith('Threads:')))
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
    if threads != 1 or rss >= 900:
        raise RuntimeError(f'resource boundary: threads={threads}, peak RSS={rss:.1f} MiB')
    return dict(python=sys.executable, threads=threads, peak_rss_mib=rss,
                meminfo=Path('/proc/meminfo').read_text())


def ema(values, span):
    values = np.asarray(values, float)
    out = np.full_like(values, np.nan)
    previous = np.full(values.shape[1:], np.nan)
    alpha = 2/(span+1)
    for d, x in enumerate(values):
        previous = np.where(np.isnan(previous), x,
                            np.where(np.isnan(x), previous, alpha*x+(1-alpha)*previous))
        out[d] = previous
    return out


def mean20(values):
    """wide.py's NaN-as-zero, fixed-denominator mean, in a bounded stock block."""
    values = np.asarray(values, float)
    out = np.full_like(values, np.nan)
    total = np.nancumsum(np.nan_to_num(values), axis=0)
    out[19:] = (total[19:]-np.concatenate((np.zeros_like(total[:1]), total[:-20])))/20
    return out


def features(panel):
    shape = panel['close'].shape
    out = {name: np.full(shape, np.nan) for name in ('adr', 'to20', 'e9', 'e21')}
    for j in range(0, shape[1], 32):
        sl = slice(j, j+32)
        with np.errstate(all='ignore'):
            out['adr'][:, sl] = mean20(panel['high'][:, sl].astype(float)/panel['low'][:, sl]-1)
        out['to20'][:, sl] = mean20(panel['turnover'][:, sl])
        for n in (9, 21):
            out['e'+str(n)][:, sl] = ema(panel['close'][:, sl], n)
    return out


def load():
    p = {n: np.load(PANEL/(n+'.npy'), mmap_mode='r', allow_pickle=False)
         for n in ('days', 'codes', 'open', 'high', 'low', 'close', 'turnover', 'raw_close', 'volume')}
    if p['close'].shape != (752, 3433) or str(p['days'][0]) != '2023-01-03' or str(p['days'][-1]) != '2025-12-31':
        raise ValueError('brief panel description differs; stop this measurement')
    overview = read(FLOW/'overview-account-v5.json')
    if overview['cutoff'] != '2025-12-31' or len(overview['segments']) != 28:
        raise ValueError('brief v5 description differs; stop this measurement')
    return p, features(p), overview


def signals(p, f):
    rows = []
    for d, day in enumerate(p['days']):
        if not '2024-01-01' <= day <= '2025-12-31':
            continue
        js = np.flatnonzero((f['adr'][d-1] >= .05) & (f['to20'][d-1] >= 1e8)
                            & (p['close'][d] > p['high'][d-1]))
        for j in js:
            rows.append(dict(d=d, j=int(j), day=str(day), code=str(p['codes'][j]),
                             gain_adr=float((float(p['close'][d, j])/float(p['close'][d-1, j])-1)/f['adr'][d-1, j]),
                             rvol=float(p['turnover'][d, j]/f['to20'][d-1, j])))
    return rows


def timely(p, overview, rows):
    di = {str(d): i for i, d in enumerate(p['days'])}
    ci = {str(c): j for j, c in enumerate(p['codes'])}
    lookup = {(r['d'], r['j']): k for k, r in enumerate(rows)}
    result = []
    for s in overview['segments']:
        code, a, b = s['key'].split(':')
        j, first, peak = ci[code], di[a], di[b]
        gain = math.log(float(p['close'][peak, j])/float(p['close'][first-1, j]))
        indices = [lookup[(d, j)] for d in range(first, peak+1) if (d, j) in lookup
                   and math.log(float(p['close'][peak, j])/float(p['close'][d, j]))/gain >= .5]
        result.append(dict(key=s['key'], indices=indices, first=first, peak=peak, j=j, gain=gain))
    return result


def initial_stop(fill, low, adr, version='words'):
    if version == 'words':
        return max(low, fill*(1-min(adr/2, .05)))
    from studies.martin_luk.rflow_focus import close_stop
    return close_stop(fill, low, adr*100)


def trial(p, f, d, j, version='words'):
    """No entry-session management. Stop precedes the completed-close EMA exit."""
    fill, low, adr = float(p['close'][d, j]), float(p['low'][d, j]), float(f['adr'][d-1, j])
    if not np.isfinite((fill, low, adr)).all() or fill <= 0 or adr <= 0:
        return dict(excluded='invalid_entry')
    stop = initial_stop(fill, low, adr, version)
    if stop is None:
        return dict(excluded='legacy_cap_below_1pct')
    risk = fill-stop
    if risk <= 0:
        return dict(excluded='nonpositive_R')
    result = dict(width=risk/fill, position=.005/(risk/fill), mfe_r=0., mfe_censored=False)
    last = len(p['days'])-1
    stop_day = None
    for k in range(d+1, min(last, d+60)+1):
        if p['low'][k, j] <= stop:
            stop_day = k
            break
        c = p['close'][k, j]
        if np.isfinite(c):
            result['mfe_r'] = max(result['mfe_r'], (float(c)-fill)/risk)
    result['mfe_censored'] = stop_day is None and d+60 > last
    for n in (9, 21):
        exit_day, price, why = last, float(p['close'][last, j]), 'end'
        gap = False
        for k in range(d+1, last+1):
            if p['low'][k, j] <= stop:
                if not np.isfinite(p['open'][k, j]):
                    raise ValueError(f'missing stop-session open: {p["days"][k]} {p["codes"][j]}')
                exit_day, price, why = k, min(float(p['open'][k, j]), stop), 'stop'
                gap = p['open'][k, j] < stop
                break
            if p['close'][k, j] < f['e'+str(n)][k, j]:
                exit_day, price, why = k, float(p['close'][k, j]), 'ema'
                break
        if not np.isfinite(price):
            raise ValueError(f'missing final settlement: {p["codes"][j]}')
        result['X'+str(n)] = dict(r=(price-fill)/risk, ret=price/fill-1, days=exit_day-d,
                                  exit=exit_day, why=why, gap=bool(gap), price=price)
    return result


def table(headers, rows):
    return ['| '+' | '.join(headers)+' |', '|'+'|'.join('---' for _ in headers)+'|',
            *['| '+' | '.join(map(str, row))+' |' for row in rows], '']


def fmt(x, percent=False, digits=2):
    if x is None:
        return '缺失'
    return f'{x*100:.{digits}f}%' if percent else f'{x:.{digits}f}'


def provenance(paths):
    return {str(Path(p).relative_to(ROOT)) if Path(p).is_relative_to(ROOT) else str(p): sha(p)
            for p in paths}


def verify():
    """Run the two required unittest suites sequentially and record their actual results."""
    import unittest
    suites = (
        ('measure timing', 'studies.martin_luk.tests.test_measure_20261113',
         unittest.defaultTestLoader.loadTestsFromName('studies.martin_luk.tests.test_measure_20261113')),
        ('custody', 'discover -s custody/tests', unittest.defaultTestLoader.discover(str(ROOT/'custody/tests'))))
    result = {'python':sys.executable,'suites':{},'code_sha256':provenance([
        *sorted(HERE.glob('*.py')),ROOT/'studies/martin_luk/tests/test_measure_20261113.py'])}
    for name,command,suite in suites:
        print('unittest '+command,flush=True)
        run = unittest.TextTestRunner(stream=sys.stdout,verbosity=1).run(suite)
        result['suites'][name] = dict(command=sys.executable+' -m unittest '+command,
            tests=run.testsRun,failures=len(run.failures),errors=len(run.errors),
            skipped=len(run.skipped),ok=run.wasSuccessful())
    write('verification',result)
    if not all(s['ok'] for s in result['suites'].values()):
        raise SystemExit(1)


if __name__ == '__main__' and sys.argv[1:] == ['--verify']:
    verify()
