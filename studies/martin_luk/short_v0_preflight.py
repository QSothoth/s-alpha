"""Replay v0's cached account through the rflow evaluator and audit its short side."""
import argparse
from collections import Counter
from dataclasses import fields, replace
import hashlib
import json
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk import p3_research as p3, legacy as replicate, rflow_evaluator, wf05_engine
from studies.trader_replication.rflow import rounds


ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'
REPORTS = ROOT/'studies/martin_luk/reports'
CUT = '2025-12-31'
SOURCES = ('d1_work/master_metadata.json', 'd1_work/master_liquidity.npy',
           'd1_work/master_book.json', 'd1_work/master_short_entries.json',
           'p4_work/a1/master/trades.json')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def key(trade):
    return (trade['entry'], trade['code'], trade['exit'], trade['kind'], trade['fill'])


def annual(trades, year):
    rows = [trade for trade in trades if trade['entry'].startswith(year) and trade['side'] == -1]
    return {'trades': len(rows), 'closed': sum(trade['why'] != 'end' for trade in rows),
            'pnl': sum(trade['pnl'] for trade in rows if trade['why'] != 'end')}


def replay(snapshot_path):
    pins = {item['path']: item['sha256'] for item in read(FLOW/'datasets.lock.json')['artifacts']}
    for source in SOURCES:
        path = REPORTS/source
        if digest(path) != pins[str(path.relative_to(ROOT))]:
            raise ValueError('v0 cached source does not match the approved data lock')
    snapshot = read(snapshot_path)
    if snapshot['end'] != CUT:
        raise ValueError('this check requires selection data through 2025-12-31')
    expected_inputs = rounds.state(FLOW)['rounds']['R002']['input_sha256']
    if rounds.input_fingerprints(snapshot_path.parent) != expected_inputs:
        raise ValueError('selection input files differ from the recorded R002 snapshot')
    A = rflow_evaluator.market(snapshot)
    historical = p3.market(stop=len(A['days']))
    if not np.array_equal(A['days'], historical['days']) or not np.array_equal(A['codes'], historical['codes']):
        raise ValueError('rflow and v0 calendars or symbols differ')
    for name in ('raw', 'to20', 'market'):
        A[name] = historical[name]
    short_pool = replicate.pool_for(A, 'U7')
    long_pool = np.load(REPORTS/'d1_work/master_liquidity.npy', mmap_mode='r')[:len(A['days'])]
    A['e8_scale'] = replicate.index_risk_scale(A, long_pool | short_pool)
    metadata = read(REPORTS/'d1_work/master_metadata.json')
    if metadata['rules']['risk_scale'] != 'idx_pb16':
        raise ValueError('v0 risk-scale source changed')
    allowed = {field.name for field in fields(wf05_engine.Rules)}
    rules = wf05_engine.Rules(**{k: v for k, v in metadata['rules'].items() if k in allowed})
    rules = replace(rules, risk_scale='e8_scale')  # Same v0 array; evaluator's input name differs.
    source_rows = [row for row in read(REPORTS/'d1_work/master_book.json') if row['day'] <= CUT]
    short_rows = [row for row in read(REPORTS/'d1_work/master_short_entries.json') if row['day'] <= CUT]
    def signal_key(row):
        return tuple(row[k] for k in ('day', 'code', 'side', 'fill', 'stop', 'kind'))
    book_shorts = Counter(signal_key(row) for row in source_rows if row['side'] == -1)
    cached_shorts = Counter(map(signal_key, short_rows))
    book = p3.decode_book(source_rows, A)
    record, _ = rflow_evaluator.simulate(A, book, rules, {}, CUT)
    actual = [t for t in record['trades'] if t['side'] == -1 and t['entry'][:4] in ('2024', '2025')]

    # The registered account is read only after the replay; it is not a strategy input.
    reference = [t for t in read(REPORTS/'p4_work/a1/master/trades.json')
                 if t['side'] == -1 and t['entry'][:4] in ('2024', '2025') and t['exit'] <= CUT]
    reference.sort(key=key)
    actual.sort(key=key)
    ref_keys, actual_keys = Counter(map(key, reference)), Counter(map(key, actual))
    matched = ref_keys == actual_keys
    same_pnl = matched and all(abs(a['pnl']-b['pnl']) <= 1e-10 for a, b in zip(actual, reference))
    result = {'cached_signals_equal': book_shorts == cached_shorts,
              'signal_counts': {'book': sum(book_shorts.values()), 'short_cache': sum(cached_shorts.values())},
              'identity_equal': matched, 'pnl_equal': same_pnl,
              'annual': {year: {'registered': annual(reference, year), 'replayed': annual(actual, year)}
                         for year in ('2024', '2025')},
              'missing_trade_keys': list((ref_keys-actual_keys).elements())[:10],
              'extra_trade_keys': list((actual_keys-ref_keys).elements())[:10],
              'max_pnl_difference': max((abs(a['pnl']-b['pnl']) for a, b in zip(actual, reference)), default=0)
              if matched else None,
              'peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    result['ok'] = result['cached_signals_equal'] and matched and same_pnl
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('snapshot', type=Path)
    args = parser.parse_args()
    result = replay(args.snapshot.resolve())
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if not result['ok']:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
