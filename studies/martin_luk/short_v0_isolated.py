"""Prepare a bounded v0 replay, then run it behind the selection worker guard."""
import argparse
from collections import Counter, defaultdict
from dataclasses import fields, replace
import json
import math
from pathlib import Path
import resource
import shutil

import numpy as np

from studies.martin_luk import p3_research as p3, replicate, rflow_adapter, rflow_evaluator, wf05_engine
from studies.trader_replication.rflow import profile, rounds, worker


ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'
REPORTS = ROOT/'studies/martin_luk/reports'
CUT = '2025-12-31'
SOURCES = {
    'book': 'd1_work/master_book.json',
    'shorts': 'd1_work/master_short_entries.json',
    'metadata': 'd1_work/master_metadata.json',
    'reference': 'p4_work/a1/master/trades.json',
    'long_pool': 'd1_work/master_liquidity.npy',
    'raw': 'u1_work/panel/raw_close.npy',
    'to20': 'p3_work/market/to20.npy',
}


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False)
        stream.write('\n')


def selection_rows(path, date_key):
    """Read dated objects in the locked, chronological legacy JSON only through CUT."""
    prefix = f'  "{date_key}": "'
    rows, lines, previous = [], [], ''
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if line.startswith(' {'):
                lines = [line]
                continue
            if not lines:
                continue
            if line.startswith(prefix):
                day = line[len(prefix):len(prefix)+10]
                if day < previous:
                    raise ValueError('legacy source is not chronological')
                if day > CUT:
                    break
                previous = day
            lines.append(line)
            if line.rstrip() in (' }', ' },'):
                rows.append(json.loads(''.join(lines).rstrip().removesuffix(',')))
                lines = []
    return rows


def source_rules(path):
    lines, found = [], False
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            if line.startswith(' "rules": '):
                found = True
                lines.append(line.split(': ', 1)[1])
            elif found and line.startswith(' "stats": '):
                break
            elif found:
                lines.append(line)
    if not found:
        raise ValueError('registered rules are missing')
    return json.JSONDecoder().raw_decode(''.join(lines).lstrip())[0]


def install_guard(cfg, destination):
    denied = rflow_adapter.guarded_sources(cfg, {'candidates': {'preflight': {}}}, 'selection')
    worker.install_guard(cfg, destination, 'selection', FLOW, denied)
    blocked = {}
    for name, path in {
        'IE9_order': REPORTS/'p2a_work/market/IE9_order.json',
        'inside': REPORTS/'p3_work/market/inside.json',
        'master_book': REPORTS/SOURCES['book'],
        'historical_trades': REPORTS/SOURCES['reference'],
    }.items():
        try:
            with path.open('rb'):
                pass
        except PermissionError:
            blocked[name] = True
        else:
            raise ValueError('worker can read a forbidden source: '+name)
    return blocked


def prepare(destination):
    """Copy the retained, already-truncated preflight inputs under the worker guard."""
    cfg = profile.load(FLOW)
    pins = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    expected_panel = rounds.state(FLOW)['rounds']['R002']['input_sha256']
    evidence = read(FLOW/'short_v0_isolated_preflight.json')['manifest']
    source = FLOW/'rounds/R002/work/short-v0-isolated-2'
    names = {'book.json', 'shorts.json', 'reference.json', 'rules.json', 'market.json',
             'raw.npy', 'to20.npy', 'long_pool.npy'}
    if (evidence.get('cut') != CUT or set(evidence.get('prepared_sha256', {})) != names or
            any(pins.get(str((REPORTS/SOURCES[name]).relative_to(ROOT))) != sha
                for name, sha in evidence.get('source_sha256', {}).items()) or
            set(evidence.get('source_sha256', {})) != set(SOURCES)):
        raise ValueError('retained selection inputs do not match the recorded data lock')
    destination.mkdir(parents=True, exist_ok=False)
    blocked = install_guard(cfg, destination)
    for name in sorted(names):
        if rounds.digest(source/name) != evidence['prepared_sha256'][name]:
            raise ValueError('retained selection input changed: '+name)
    market = read(source/'market.json')
    if market['end'] != CUT or not market['calendar'] or any(day > CUT for day in market['calendar']):
        raise ValueError('retained market input exceeds the selection cutoff')
    stop = len(market['calendar'])
    if (any(row['day'] > CUT for name in ('book.json', 'shorts.json') for row in read(source/name)) or
            any(row['entry'] > CUT or row['exit'] > CUT for row in read(source/'reference.json'))):
        raise ValueError('retained trade input exceeds the selection cutoff')
    for name in ('raw', 'to20', 'long_pool'):
        if len(np.load(source/(name+'.npy'), mmap_mode='r', allow_pickle=False)) != stop:
            raise ValueError('retained array exceeds the selection cutoff: '+name)
    panel = Path(market['panel'])
    for name in ('days', 'codes', 'open', 'high', 'low', 'close'):
        path = panel/(name+'.npy')
        if rounds.digest(path) != expected_panel.get('selection-panel/'+name+'.npy'):
            raise ValueError('retained market panel differs from its recorded fingerprint: '+name)
    if list(map(str, np.load(panel/'days.npy', mmap_mode='r', allow_pickle=False))) != market['calendar']:
        raise ValueError('retained market panel has a different calendar')
    for name in sorted(names):
        shutil.copyfile(source/name, destination/name)
    save(destination/'manifest.json', evidence)
    save(destination/'prepare-guard.json', {'blocked': blocked, 'source': str(source.relative_to(ROOT))})


def identity(trade):
    return tuple(trade[key] for key in ('entry', 'exit', 'code', 'side', 'kind'))


def same_prices(a, b):
    if not math.isclose(a['fill'], b['fill'], rel_tol=1e-6, abs_tol=0):
        return False
    left, right = a.get('executions', []), b.get('executions', [])
    return len(left) == len(right) and all(
        x['time'] == y['time'] and x['action'] == y['action'] and
        math.isclose(x['price'], y['price'], rel_tol=1e-6, abs_tol=0)
        for x, y in zip(left, right))


def compare(actual, reference):
    groups = defaultdict(list)
    for row in reference:
        groups[identity(row)].append(row)
    differences, unmatched = [], []
    for row in actual:
        choices = groups[identity(row)]
        index = next((i for i, other in enumerate(choices) if same_prices(row, other)), None)
        if index is None:
            unmatched.append(identity(row))
        else:
            differences.append(abs(row['pnl']-choices.pop(index)['pnl']))
    missing = sum(map(len, groups.values()))
    same = len(actual) == len(reference) and not unmatched and not missing
    maximum = max(differences, default=0) if same else None
    return {'identity_equal': same, 'pnl_equal': same and maximum <= 1e-6,
            'max_pnl_difference': maximum, 'unmatched': len(unmatched), 'missing': missing}


def replay(destination):
    manifest = read(destination/'manifest.json')
    expected = manifest['prepared_sha256']
    if any(rounds.digest(destination/name) != digest for name, digest in expected.items()):
        raise ValueError('prepared selection inputs changed')
    cfg = profile.load(FLOW)
    blocked = install_guard(cfg, destination)
    snapshot = read(destination/'market.json')
    A = rflow_evaluator.market(snapshot)
    A.update({name: np.load(destination/(name+'.npy'), mmap_mode='r') for name in ('raw', 'to20')})
    A['market'] = 'us'
    long_pool = np.load(destination/'long_pool.npy', mmap_mode='r')
    short_pool = replicate.pool_for(A, 'U7')
    A['e8_scale'] = replicate.index_risk_scale(A, long_pool | short_pool)
    values = read(destination/'rules.json')
    if values['risk_scale'] != 'idx_pb16':
        raise ValueError('registered risk scale changed')
    allowed = {field.name for field in fields(wf05_engine.Rules)}
    rules = replace(wf05_engine.Rules(**{k: v for k, v in values.items() if k in allowed}), risk_scale='e8_scale')
    rows, short_rows = (read(destination/(name+'.json')) for name in ('book', 'shorts'))
    def signal_key(row):
        return tuple(row[k] for k in ('day', 'code', 'side', 'fill', 'stop', 'kind'))
    book_shorts = Counter(signal_key(row) for row in rows if row['side'] == -1)
    cached_shorts = Counter(map(signal_key, short_rows))
    book = p3.decode_book(rows, A)
    record, _ = rflow_evaluator.simulate(A, book, rules, {}, CUT)
    actual = [t for t in record['trades'] if t['side'] == -1 and t['entry'][:4] in ('2024', '2025')]
    reference = read(destination/'reference.json')
    result = compare(actual, reference)
    def annual(trades, year):
        selected = [t for t in trades if t['entry'].startswith(year)]
        return {'trades': len(selected), 'closed': sum(t['why'] != 'end' for t in selected),
                'pnl': sum(t['pnl'] for t in selected if t['why'] != 'end')}
    result.update(cached_signals_equal=book_shorts == cached_shorts,
                  signal_counts={'book': sum(book_shorts.values()), 'short_cache': sum(cached_shorts.values())},
                  guard_blocked=blocked,
                  annual={year: {'registered': annual(reference, year), 'replayed': annual(actual, year)}
                          for year in ('2024', '2025')},
                  peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    result['ok'] = all((result['identity_equal'], result['pnl_equal'], result['cached_signals_equal'],
                        all(blocked.values())))
    save(destination/'result.json', result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result['ok']:
        raise SystemExit(2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'replay'))
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    {'prepare': prepare, 'replay': replay}[args.action](args.destination.resolve())


if __name__ == '__main__':
    main()
