"""Prepare a bounded v0 replay, then run it behind the selection worker guard."""
import argparse
from collections import Counter, defaultdict
from dataclasses import fields, replace
import json
import math
from pathlib import Path
import resource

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


def prepare(destination):
    """Trusted preparation reads locked sources and emits only selection-period inputs."""
    cfg = profile.load(FLOW)
    pins = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    paths = {key: REPORTS/name for key, name in SOURCES.items()}
    for path in paths.values():
        if pins.get(str(path.relative_to(ROOT))) != rounds.digest(path):
            raise ValueError('v0 source differs from the approved data lock')
    source = FLOW/'rounds/R002/inputs'
    expected = rounds.state(FLOW)['rounds']['R002']['input_sha256']
    for path in source.rglob('selection-*'):
        if path.is_file() and rounds.digest(path) != expected.get(str(path.relative_to(source))):
            raise ValueError('R002 selection input differs from its recorded fingerprint')
        if path.is_dir():
            for child in path.rglob('*'):
                if child.is_file() and rounds.digest(child) != expected.get(str(child.relative_to(source))):
                    raise ValueError('R002 selection array differs from its recorded fingerprint')
    snapshot = read(source/'selection-inputs.json')
    if snapshot['end'] != CUT:
        raise ValueError('wrong selection cutoff')
    destination.mkdir(parents=True, exist_ok=False)
    save(destination/'market.json', {key: snapshot[key] for key in ('end', 'calendar', 'panel', 'qqq', 'counts')})
    stop = len(snapshot['calendar'])
    for name in ('raw', 'to20', 'long_pool'):
        values = np.load(paths[name], mmap_mode='r')[:stop]
        output = np.lib.format.open_memmap(destination/(name+'.npy'), mode='w+', dtype=values.dtype,
                                           shape=values.shape)
        for start in range(0, stop, 64):
            output[start:start+64] = values[start:start+64]
        output.flush()
        del output
    for name in ('book', 'shorts'):
        save(destination/(name+'.json'), selection_rows(paths[name], 'day'))
    reference = [row for row in selection_rows(paths['reference'], 'exit') if row['side'] == -1
                 and row['entry'][:4] in ('2024', '2025') and row['exit'] <= CUT]
    save(destination/'reference.json', reference)
    save(destination/'rules.json', source_rules(paths['metadata']))
    save(destination/'manifest.json', {'source_sha256': {name: pins[str(path.relative_to(ROOT))]
                                                        for name, path in paths.items()},
                                       'prepared_sha256': rounds.input_fingerprints(destination),
                                       'cut': CUT})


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
            blocked[name] = False
    if not all(blocked.values()):
        raise ValueError('worker can read a forbidden source')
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
