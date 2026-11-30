"""Selection-only ARK study. Run `select` before `review` in the same output directory."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import sys

from studies import trader_data as td
from studies.trader_data.dataset import FolderDataset
from studies.trader_replication.contract import Manifest, Timing, compare, profile

from . import account, behaviour, ledger, recognition

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
TAG = 'trader-data-v1'
TRADER = 'ark_invest'
STUDY_START, STUDY_END = '2023-01-03', '2024-12-31'
FINAL_PERIOD = ('2025-01-02', '2026-10-16')
MIN_FREE = 2 * 1024**3


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=float, allow_nan=False) + '\n',
                    encoding='utf-8')


def write_rows(path, rows):
    with path.open('w', encoding='utf-8') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, default=str, allow_nan=False) + '\n')


def fingerprint():
    # Only dependencies on the paths this study actually runs, independent of the parallel account branch.
    files = [HERE / f'{name}.py' for name in ('ledger', 'behaviour', 'account', 'recognition', 'run')]
    files += [ROOT / 'studies' / name for name in (
        'trader_data/__init__.py', 'trader_data/dataset.py', 'trader_data/panel.py', 'trader_data/symbols.py',
        'trend_breakout/panel.py', 'trader_replication/fidelity.py', 'trader_replication/contract/manifest.py',
    )]
    digests = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    return {'sha256': hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest(), 'files': digests}


def data_through(end):
    base = td.dataset('us', mode='frozen', version=TAG)
    return FolderDataset(base.root, base.market, end=end)


def manifest(p, sources, code, start, end, kind, metric):
    pool_id = 'us-v1-prior-20d-return-and-turnover-disclosure-t-plus-2'
    hindsight = kind == 'hindsight'
    timing = Timing('unknown', 'prior_close', 'close') if metric == 'account' else (
        Timing('prior_close', 'prior_close', 'open') if metric == 'recognition' else Timing())
    sessions = p['days'][(p['days'] >= start) & (p['days'] <= end)]
    return Manifest(TRADER, f'ark1.{metric}', 'stock',
                    {'id': pool_id if kind == 'rolling_known' else f'us-v1-{kind}-{metric}', 'kind': kind},
                    {'tag': TAG, 'digest': p['digest']}, (str(sessions[0]), str(sessions[-1])), timing=timing,
                    hints={'tickets': hindsight, 'dates': hindsight}, ledger=ledger.ledger_digest(sources),
                    costs=('constant_weight_points_zero_cost' if metric == 'account' else 'no_account_or_costs'),
                    code=code['sha256'])


def install_audit(ds, allowed):
    opened = Counter()
    group = ds.sub.absolute()
    raw = ledger.RAW.absolute()
    approved = {p.absolute() for p in allowed}
    market = {group / name for name in ('universe.json', 'bars_raw.csv.gz', 'actions.csv.gz')}
    if any(p.resolve() != p for p in approved):
        raise ValueError('ARK allowlist must point to regular files at the declared raw paths')
    market_actual = {p.resolve() for p in market}

    def audit(event, args):
        if event not in ('open', 'os.listdir', 'os.scandir') or not isinstance(args[0], (str, bytes)):
            return
        path = Path(os.path.abspath(os.fsdecode(args[0])))
        if path == raw or raw in path.parents:
            if event != 'open' or path not in approved or args[2] & os.O_ACCMODE != os.O_RDONLY:
                raise PermissionError(f'outside ARK raw allowlist: {event} {path}')
            opened[str(path)] += 1
        elif path in market or path in market_actual:
            if event != 'open' or args[2] & os.O_ACCMODE != os.O_RDONLY:
                raise PermissionError(f'frozen data is read-only: {event} {path}')
            opened[str(path)] += 1

    sys.addaudithook(audit)
    return opened


def resource_check(out):
    free = shutil.disk_usage(out).free
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if free < MIN_FREE or rss * 1024 >= 1_200_000_000 or os.sched_getaffinity(0) != {0}:
        raise RuntimeError(f'ARK1 resource limit: disk {free} bytes, peak RSS {rss} KiB, CPU {os.sched_getaffinity(0)}')
    return {'disk_available_bytes': free, 'peak_rss_kib': rss, 'affinity': sorted(os.sched_getaffinity(0))}


def select(out, ds, code):
    p = ds.panel()
    rows, sources = ledger.load_year(2023, p['codes'])
    liquidity = behaviour.prior_liquidity(p['turnover'])
    past = behaviour.price_profile(rows, p, liquidity)['2023']
    calibrated = recognition.calibrate(rows, p['days'], past)
    m = manifest(p, sources, code, STUDY_START, ds.end, 'rolling_known', 'recognition')
    results = {variant: {'manifest': m.to_dict(), 'result': recognition.score(
        rows, p, liquidity, 2023, {**calibrated, 'variant': variant})} for variant in recognition.VARIANTS}
    a, b = (results[k]['result'] for k in ('recent_price', 'recent'))
    ordering = compare((m, a), (m, b), lambda x: x['all']['recall'])
    if ordering['kind'] != 'promotable':
        raise ValueError(f'incomparable selection candidates: {ordering}')
    qualified = [k for k, v in results.items() if (v['result']['all']['lift_frozen'] or 0) > 1]
    winner = max(qualified, key=lambda k: results[k]['result']['all']['recall'], default='recent')
    prereg = (HERE / 'notes' / 'PREREG_ARK1_CN.md').read_bytes()
    frozen = {'candidate': {k: v for k, v in calibrated.items() if k != 'evidence'} | {'variant': winner},
              'code': code, 'prereg_sha256': hashlib.sha256(prereg).hexdigest(),
              'selection_manifest': m.to_dict(), 'passed_selection_gate': bool(qualified),
              'final_period_reserved': FINAL_PERIOD, 'final_run': False}
    write_json(out / 'SELECTION_2023.json', {'sources': sources, 'calibration_evidence': calibrated['evidence'],
                                            'results': results, 'comparison': ordering, 'winner': winner})
    write_json(out / 'FROZEN_CANDIDATE.json', frozen)
    print(f'Frozen {winner} using 2023 only', flush=True)


def raw_trade_bars(ds, rows):
    need = {(t.code, t.date) for t in rows if t.code}
    return {(c, d): (v[3], v[2], v[1]) for c, d, v in ds.rows() if (c, d) in need}


def write_profile(out, summary):
    prev = profile.load(TRADER)
    prev['version'] = 'P1-ARK1'
    prev['scoring']['standard'] = 'ark-system-check-v1'
    source = prev['sources']['ledger']
    prev['sources']['ledger'] = {k: source[k] for k in ('path', 'funds', 'fields', 'note')} | {
        'selection': {'digest': summary['account']['manifest']['ledger'], 'files': len(summary['sources']),
                      'rows': summary['reach']['total_rows'], 'span': [STUDY_START, STUDY_END]}}
    prev['sources']['data'].pop('reach', None)
    prev['sources']['data']['reach_2023_2024'] = {k: summary['reach'][k] for k in
                                                ('total_codes', 'matched_weight_share', 'categories')}
    prev['unknowns'] = [s for s in prev['unknowns'] if not s.startswith('多只基金')]
    prev['unknowns'].append('成交实际披露时间（认票暂用成交日后第二个交易日的开盘为首个可用时点）')
    frozen = summary['recognition']['config']
    prev['mechanisms'] = [
        {'id': 'ark1_trade_weight_replay', 'layer': 'execution', 'status': 'active', 'evidence': [
            {'kind': 'user_directive', 'ref': '/root/replication-jobs/task-ark1.md §3(a)'},
            {'kind': 'exec_assumption', 'ref': 'notes/PREREG_ARK1_CN.md', 'proxy': '成交日原始收盘和固定权重百分点',
             'impact': '零期初下卖单未覆盖差额单列，无持仓漂移或净值收益'}]},
        {'id': f'ark1_{frozen["variant"]}', 'layer': 'selection', 'status': 'exploration', 'evidence': [
            {'kind': 'ledger_stat', 'ref': '/root/replication-jobs/ark1/SELECTION_2023.json#calibration_evidence',
             'n': summary['trades']['2023']['activity']['n']},
            {'kind': 'exec_assumption', 'ref': 'notes/PREREG_ARK1_CN.md', 'proxy': '成交通知按 T+2 开盘可用',
             'impact': '原档无披露时间，实际信息集可能更窄或更宽'}]},
    ]
    prev['targets'] = {}
    for interval, metrics in summary['trades'].items():
        for target, value in metrics.items():
            n = value.get('n') if 'n' in value else (
                sum(v['n'] for v in value.values()) if target == 'runs' else value['all']['n'])
            prev['targets'][f'{target}_{interval}'] = evidence_target(value, f'trades.{interval}.{target}', n)
    for year, directions in summary['prices']['result'].items():
        for side, metrics in directions.items():
            for metric, results in metrics.items():
                for horizon, value in results.items():
                    name = f'{metric}_{year}_{side}_{horizon}d'
                    prev['targets'][name] = evidence_target(value, f'prices.result.{year}.{side}.{metric}.{horizon}',
                                                           value['n'])
    write_json(out / 'TRADER_PROFILE.json', prev)
    profile.load(TRADER, out / 'TRADER_PROFILE.json')


def evidence_target(value, key, n):
    ref = f'/root/replication-jobs/ark1/RESULTS_2023_2024.json#{key}'
    evidence = {'kind': 'ledger_stat', 'ref': ref, 'n': n}
    return {'value': value, 'n': n, 'evidence': [evidence]}


def review(out, ds, code):
    frozen = read_json(out / 'FROZEN_CANDIDATE.json')
    if frozen['code'] != code or frozen['final_run'] is not False or frozen['final_period_reserved'] != list(FINAL_PERIOD):
        raise ValueError('frozen selection or code identity differs')
    select_result = read_json(out / 'SELECTION_2023.json')
    selection_code_hash = hashlib.sha256((out / 'FROZEN_CANDIDATE.json').read_bytes()).hexdigest()
    known = read_json(HERE / 'notes' / 'UNMATCHED_CODES.json')
    p = ds.panel()
    earlier, sources = ledger.load_year(2023, p['codes'])
    if sources != select_result['sources']:
        raise ValueError('2023 source files changed after selection')
    later, more_sources = ledger.load_year(2024, p['codes'])
    rows = earlier + later
    sources += more_sources
    reach = ledger.reach(rows, known)
    trades = {key: behaviour.trades_profile(subset) for key, subset in (
        ('2023', earlier), ('2024', later), ('2023_2024', rows))}
    liq = behaviour.prior_liquidity(p['turnover'])
    prices = behaviour.price_profile(rows, p, liq)
    replay, journal = account.replay(rows, raw_trade_bars(ds, rows))
    write_rows(out / 'LEDGER_2023_2024.jsonl', (asdict(t) | {
        'unmatched_reason': None if t.code else ledger.unmatched_reason(t, known)} for t in rows))
    write_rows(out / 'ACCOUNT_2023_2024.jsonl', journal)
    write_rows(out / 'UNMATCHED_CODES.jsonl', ({'code': c, **x} for c, x in reach['unmatched'].items()))
    recognition_manifest = manifest(p, sources, code, '2024-01-01', STUDY_END, 'rolling_known', 'recognition')
    if recognition_manifest.problems():
        raise ValueError(recognition_manifest.problems())
    results = {'sources': sources, 'frozen_candidate_file_sha256': selection_code_hash, 'reach': reach,
               'trades': trades, 'manifest': manifest(p, sources, code, STUDY_START, STUDY_END,
                                                    'frozen_universe', 'ledger_profile').to_dict(),
               'prices': {'manifest': manifest(p, sources, code, STUDY_START, STUDY_END,
                                               'frozen_universe', 'price_profile').to_dict(), 'result': prices},
               'account': {'manifest': manifest(p, sources, code, STUDY_START, STUDY_END, 'hindsight', 'account').to_dict(),
                           'result': replay},
               'recognition': {'manifest': recognition_manifest.to_dict(), 'config': frozen['candidate'],
                               'result': recognition.score(rows, p, liq, 2024, frozen['candidate'])}}
    write_json(out / 'RESULTS_2023_2024.json', results)
    write_profile(out, results)
    print('Completed the 2024 diagnostic and 2023–24 profile', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('select', 'review'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    start = resource_check(out)
    if args.phase == 'select':
        sentinel = out / 'FROZEN_CANDIDATE.json'
        years, end = (2023,), '2023-12-31'
    else:
        sentinel = out / 'RESULTS_2023_2024.json'
        years, end = ledger.YEARS, STUDY_END
        if not (out / 'FROZEN_CANDIDATE.json').is_file():
            parser.error('select must freeze the candidate before review')
    if sentinel.exists():
        parser.error(f'would replace completed phase artifact {sentinel}')
    ds = data_through(end)
    opened = install_audit(ds, [p for y in years for p in ledger.paths(y)])
    try:
        action = select if args.phase == 'select' else review
        action(out, ds, fingerprint())
    finally:
        write_json(out / f'OPENS_{args.phase.upper()}.json', dict(sorted(opened.items())))
        write_json(out / f'RESOURCES_{args.phase.upper()}.json', {'start': start, 'end': resource_check(out)})


if __name__ == '__main__':
    main()
