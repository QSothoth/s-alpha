"""Read saved R023 accounts and selection bars; never import an account engine.

Run from the repository root with the project virtualenv Python and -B.
Only this directory is writable. All calculations are descriptive ledger joins.
"""
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import shutil
import statistics
import sys
from collections import Counter, defaultdict

for name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[name] = '1'
sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
FLOW = HERE.parents[1]
ROOT = FLOW.parents[2]
sys.path.insert(0, str(ROOT))
POOL = {'persistent_close_pdh', 'roster_close_pdh'}
STOPS = {'stop', 'gap_stop', 'close_stop', 'stop_day0'}
BLOCKS = {'native_reserve', 'max_open', 'daily_long', 'same_code', 'risk_or_gross'}


def read(path):
    with Path(path).open() as stream:
        return json.load(stream)


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def canonical(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def write(name, value):
    if shutil.disk_usage(HERE).free < 2 * 1024**3:
        raise RuntimeError('Disk free space is below 2 GiB')
    with (HERE / name).open('w') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def guard(inputs):
    def check(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo',
                     'subprocess.Popen', 'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('Offline, single-process audit')
        if event == 'import' and any(x in args[0] for x in ('wf05_engine', 'rflow_evaluator')):
            raise PermissionError('Account engines are forbidden')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(HERE):
            raise PermissionError('Writes outside audit directory: ' + str(path))
        if not writing and path.suffix in ('.npy', '.npz') and not any(
                path.is_relative_to(inputs/name) for name in ('selection-panel', 'selection-bench')):
            raise PermissionError('Only frozen selection arrays are allowed')
    sys.addaudithook(check)


def result_class(t):
    return 'big' if t['r'] >= 5 else 'small' if t['r'] >= 0 else 'loss'


def stats(rows):
    rows = list(rows)
    return dict(n=len(rows), sum_r=sum(t['r'] for t in rows),
                mean_r=statistics.mean(t['r'] for t in rows) if rows else None,
                pnl=sum(t['pnl'] for t in rows), loss_n=sum(t['r'] < 0 for t in rows),
                loss_r=sum(t['r'] for t in rows if t['r'] < 0),
                big_n=sum(t['r'] >= 5 for t in rows), end_n=sum(t['why'] == 'end' for t in rows))


def feature_stats(rows):
    rows = list(rows)
    out = {'n': len(rows)}
    for key in ('day_return', 'rvol', 'relative_turnover', 'prior_extension_e21', 'prior_extension_adr', 'close_location'):
        values = [r['features'][key] for r in rows if r['features'][key] is not None]
        out[key] = dict(n=len(values), median=statistics.median(values) if values else None)
    return out


def slot_admissible(a, by_id, removed, rules, reserve=True):
    """Saved-snapshot slot arithmetic only; no account state transition."""
    held = [h for h in a['holders'] if h['trade_id'] not in removed]
    earlier = [by_id[i] for i in removed if by_id[i]['entry'] == a['day'] and by_id[i]['side'] > 0]
    new_longs = a['new_longs'] - len(earlier)
    assert new_longs >= 0
    return (not any(h['code'] == a['code'] for h in held)
            and len(held) < rules['max_open']
            and (not reserve or a['kind'] not in POOL or len(held) < rules['max_open']-1)
            and new_longs < rules['max_new_long']
            and a['reason'] != 'risk_or_gross')


class Bars:
    def __init__(self, inputs, snapshot):
        import numpy as np
        self.np = np
        self.A = {k: np.load(inputs/'selection-panel'/f'{k}.npy', mmap_mode='r', allow_pickle=False)
                  for k in ('days', 'codes', 'close', 'open', 'high', 'low', 'volume', 'turnover')}
        self.days = list(map(str, self.A['days']))
        self.codes = list(map(str, self.A['codes']))
        assert self.days == snapshot['calendar'] and self.days[-1] == '2025-12-31'
        self.di = {d: i for i, d in enumerate(self.days)}
        self.ci = {c: j for j, c in enumerate(self.codes)}
        self.e21 = {}

    def close(self, day, code):
        value = float(self.A['close'][self.di[day], self.ci[code]])
        assert math.isfinite(value) and value > 0, (day, code)
        return value

    def features(self, day, code):
        np = self.np
        d, j = self.di[day], self.ci[code]
        if code not in self.e21:
            # One column at a time, following screens.ema's finite-value recurrence.
            value = math.nan
            ema = []
            for x in self.A['close'][:, j]:
                if math.isfinite(float(x)):
                    value = float(x) if not math.isfinite(value) else value + (float(x)-value)/11
                ema.append(value)
            self.e21[code] = ema
        c, prev = self.close(day, code), float(self.A['close'][d-1, j])
        h, low = float(self.A['high'][d, j]), float(self.A['low'][d, j])
        out = dict(day_return=c/prev-1 if prev > 0 else None,
                   prior_extension_e21=prev/self.e21[code][d-1]-1,
                   close_location=(c-low)/(h-low) if h > low else None)
        highs, lows = self.A['high'][d-20:d, j], self.A['low'][d-20:d, j]
        adr = float(np.mean(highs/lows-1)) if len(highs) == 20 and np.isfinite(highs+lows).all() and (lows > 0).all() else math.nan
        out['prior_extension_adr'] = out['prior_extension_e21']/adr if adr > 0 else None
        for field, label in (('volume', 'rvol'), ('turnover', 'relative_turnover')):
            history = self.A[field][d-20:d, j]
            value = float(self.A[field][d, j])
            mean = float(np.mean(history)) if len(history) == 20 and np.isfinite(history).all() else math.nan
            out[label] = value/mean if math.isfinite(value) and mean > 0 else None
        return {k: v if v is None or math.isfinite(v) else None for k, v in out.items()}


def retry_chains(trades, bars):
    by_code = defaultdict(list)
    for t in trades:
        if t['side'] > 0:
            by_code[t['code']].append(t)
    chains = []
    for code, rows in sorted(by_code.items()):
        rows.sort(key=lambda t: t['entry'])
        current = []
        for t in rows:
            if current and current[-1]['why'] not in STOPS:
                chains.append(current)
                current = []
            if current:
                assert current[-1]['exit'] <= t['entry']
            current.append(t)
        if current:
            chains.append(current)
    out = []
    for i, chain in enumerate(chains):
        gaps = [bars.di[b['entry']]-bars.di[a['exit']] for a, b in zip(chain, chain[1:])]
        for k, t in enumerate(chain):
            t.update(chain=i, chain_position=k+1, retry=k > 0)
            t['retry_gap'] = gaps[k-1] if k else None
            t['short_retry'] = k > 0 and gaps[k-1] <= 5
        out.append(dict(id=i, code=chain[0]['code'], trades=[t['id'] for t in chain], length=len(chain),
                        sum_r=sum(t['r'] for t in chain), holding_days=sum(t['holding_days'] for t in chain),
                        start=chain[0]['entry'], end=chain[-1]['exit'], gaps=gaps,
                        retry_days=sum(t['holding_days'] for t in chain[1:])))
    return out


def occupancy(trades, bars, active, curve):
    buckets = defaultdict(lambda: dict(holding_days=0, amount_days=0., touched_trades=set(),
                                      apportioned_pnl=0., apportioned_r=0.))
    realized, cohort = {}, {}
    for flag in (True, False):
        realized[str(flag)] = stats(t for t in trades if (t['exit'][:7] in active) == flag)
        cohort[str(flag)] = stats(t for t in trades if (t['entry'][:7] in active) == flag)
    for t in trades:
        start, end = bars.di[t['entry']], bars.di[t['exit']]
        assert end-start == t['days'], (t['id'], end-start, t['days'])
        for d in range(start, end):
            key = (t['kind'], t['result'], bars.days[d][:7] in active)
            b = buckets[key]
            b['holding_days'] += 1
            b['amount_days'] += t['entry_amount']
            b['touched_trades'].add(t['id'])
            b['apportioned_pnl'] += t['pnl']/(end-start)
            b['apportioned_r'] += t['r']/(end-start)
    rows = []
    for (kind, result, flag), b in sorted(buckets.items()):
        rows.append(dict(kind=kind, result=result, active=flag, **{
            k: len(v) if isinstance(v, set) else v for k, v in b.items()}))
    assert sum(x['holding_days'] for x in rows) == sum(t['days'] for t in trades)
    assert math.isclose(sum(x['amount_days'] for x in rows), sum(t['entry_amount']*t['days'] for t in trades))
    assert math.isclose(sum(x['apportioned_pnl'] for x in rows), sum(t['pnl'] for t in trades if t['days'] > 0), abs_tol=1e-9)
    changes = {str(flag): 0. for flag in (True, False)}
    for i, day in enumerate(curve['days']):
        prior = curve['equity'][i-1] if i else 1.
        changes[str(day[:7] in active)] += curve['equity'][i]-prior
    assert math.isclose(sum(changes.values()), curve['equity'][-1]-1., abs_tol=1e-9)
    return dict(buckets=rows, saved_curve_equity_change=changes,
                realized_exit_month=realized, entry_month_cohort=cohort,
                zero_day=stats(t for t in trades if t['days'] == 0))


def pool_quality(record, trades, bars, active):
    signals = defaultdict(set)
    for a in record.get('lifecycle_signals', []):
        signals[a['day']].add(a['code'])
    pool = [t for t in trades if t['kind'] in POOL]
    out = dict(monthly=[], active=[], grouping=[], shape=[], trades=pool,
               signals=len(record.get('lifecycle_signals', [])),
               distinct_code_days=sum(map(len, signals.values())),
               daily_signals=[dict(day=d, n=len(signals[d])) for d in record['curve']['days']])
    for month in sorted({d[:7] for d in record['curve']['days']}):
        for kind in sorted(POOL):
            out['monthly'].append(dict(month=month, kind=kind, active=month in active,
                                       **stats(t for t in pool if t['entry'].startswith(month) and t['kind'] == kind)))
    for kind in sorted(POOL | {'all'}):
        for flag in (True, False):
            out['active'].append(dict(kind=kind, active=flag, **stats(t for t in pool if
                (kind == 'all' or t['kind'] == kind) and t['entry_active'] == flag)))
    for t in pool:
        t['signal_group_size'] = len(signals[t['entry']])
    for label, lo, hi in [('1-5', 1, 5), ('6-10', 6, 10), ('11-20', 11, 20), ('21-40', 21, 40), ('41+', 41, 10**9)]:
        part = [t for t in pool if lo <= t['signal_group_size'] <= hi]
        out['grouping'].append(dict(group=label, signal_days=sum(lo <= len(v) <= hi for v in signals.values()),
                                    **stats(part)))
    for feature, bands in [('rvol', [('缺失', None, None), ('<1', 0, 1), ('1-2', 1, 2), ('>=2', 2, math.inf)]),
                           ('day_return', [('<0', -math.inf, 0), ('0-5%', 0, .05), ('5-10%', .05, .10), ('>=10%', .10, math.inf)])]:
        for label, lo, hi in bands:
            part = [t for t in pool if (t['features'][feature] is None if lo is None else
                    t['features'][feature] is not None and lo <= t['features'][feature] < hi)]
            out['shape'].append(dict(feature=feature, band=label, **stats(part)))
    out['loss_features'] = feature_stats(t for t in pool if t['r'] < 0)
    out['nonloss_features'] = feature_stats(t for t in pool if t['r'] >= 0)
    assert sum(x['n'] for x in out['monthly']) == len(pool)
    assert sum(x['n'] for x in out['grouping']) == len(pool)
    return out


def audit_account(label, record, base_trades, bars, segments, active, rules):
    from studies.trader_replication.rflow import layers
    trades = []
    target_codes = {x['key'].split(':')[0] for x in segments}
    equity = dict(zip(record['curve']['days'], record['curve']['equity']))
    for i, saved in enumerate(record['trades']):
        t = {k: saved[k] for k in ('code', 'kind', 'entry', 'exit', 'side', 'fill', 'stop', 'r',
                                   'pnl', 'ret_invested', 'why', 'days')}
        assert '2024-01-01' <= t['entry'] <= t['exit'] <= '2025-12-31'
        entry = [x for x in saved['executions'] if x['action'] == 'entry']
        assert len(entry) == 1
        t.update(id=i, result=result_class(t), target_code=t['code'] in target_codes,
                 entry_amount=entry[0]['price']*entry[0]['shares'],
                 holding_days=bars.di[t['exit']]-bars.di[t['entry']],
                 entry_active=t['entry'][:7] in active, retry=False, short_retry=False,
                 features=bars.features(t['entry'], t['code']))
        t['entry_weight'] = t['entry_amount']/equity[t['entry']]
        trades.append(t)
    if label == 'D1':
        return dict(label=label, trades=trades, quality=pool_quality(record, trades, bars, active))
    chains = retry_chains(trades, bars)
    by_id = {t['id']: t for t in trades}
    by_key = {(t['code'], t['kind'], t['entry']): t for t in trades}
    assert len(by_key) == len(trades)
    by_day = defaultdict(list)
    by_code = defaultdict(list)
    for i, a in enumerate(record['attempts']):
        assert a['positions'] == len(a['held'])
        by_day[a['day']].append((i, a))
        if a.get('side', 1) > 0 and not a['kind'].startswith(('short', 's_')):
            by_code[a['code']].append((i, a))
    def held_rows(a):
        out = []
        for h in a['held']:
            t = by_key[h['code'], h['kind'], h['entry']]
            assert t['entry'] <= a['day'] <= t['exit']
            category = ('target' if t['target_code'] else 'other' if t['why'] == 'end' else t['result'])
            out.append(dict(**h, trade_id=t['id'], side=t['side'],
                            float_r=t['side']*(bars.close(a['day'], t['code'])-t['fill'])/abs(t['fill']-t['stop']),
                            final_r=t['r'], holding_days=t['holding_days'], exit=t['exit'], why=t['why'],
                            target_code=t['target_code'], category=category, result=t['result'],
                            retry=t['retry'], entry_active=t['entry_active'], entry_amount=t['entry_amount']))
        return out

    table = layers.measure(bars.A, record, segments)
    measured = {x['key']: x for x in table['segments']}
    signal_union = defaultdict(dict)
    for a in record['attempts'] + record.get('lifecycle_signals', []):
        if a.get('side', 1) > 0 and not a['kind'].startswith(('short', 's_')):
            signal_union[a['code']][a['day'], a['kind']] = a
    rows, blocked = [], []
    for seg in segments:
        code, first, peak = seg['key'].split(':')
        gain = math.log(bars.close(peak, code)/bars.close(bars.days[bars.di[first]-1], code))
        def remaining(day):
            return max(0., math.log(bars.close(peak, code)/bars.close(day, code))/gain)
        timely = sorted({day for day, kind in signal_union[code] if first <= day <= peak and remaining(day) >= .5})
        first_day = timely[0] if timely else None
        attempts = [(i, a) for i, a in by_code[code] if first <= a['day'] <= peak and remaining(a['day']) >= .5]
        first_attempts = [dict(index=i, **a, holders=held_rows(a)) for i, a in attempts if a['day'] == first_day]
        related = [t for t in trades if t['code'] == code and t['side'] > 0 and t['entry'] <= peak and t['exit'] >= first]
        prior_day = bars.days[bars.di[first]-1]
        prior_attempts = [dict(index=i, **a, holders=held_rows(a)) for i, a in by_code[code] if a['day'] == prior_day]
        row = dict(key=seg['key'], **{k:v for k,v in measured[seg['key']].items() if k != 'key'},
                   first_timely_signal=first_day, timely_days=timely,
                   first_attempts=first_attempts, attempts_timely=len(attempts),
                   timely_reasons=dict(Counter(a['reason'] for i, a in attempts)),
                   related_trades=related, preceding_session_attempts=prior_attempts,
                   carry_in=[t['id'] for t in related if t['entry'] < first and t['exit'] >= first])
        rows.append(row)
        for i, a in attempts:
            if a['reason'] != 'filled':
                blocked.append(dict(segment=seg['key'], missed_timely_fill=not row['passed']['fill'],
                                    index=i, **a, holders=held_rows(a), features=bars.features(a['day'], a['code'])))
    assert sum(bool(r['first_timely_signal']) for r in rows) == table['annual']['all']['counts']['signal']

    # Upper bounds change only the saved snapshot's admission arithmetic, not future state.
    def admissible(a, removed, reserve=True):
        return slot_admissible(a, by_id, removed, rules, reserve)
    witnesses = {k: [] for k in ('a', 'b', 'c', 'd')}
    for a in blocked:
        if not a['missed_timely_fill']:
            continue
        earlier_ids = {by_key[x['code'], x['kind'], x['day']]['id'] for i, x in by_day[a['day']]
                       if i < a['index'] and x['reason'] == 'filled'}
        removable = {
            'a': {h['trade_id'] for h in a['holders'] if h['kind'] in POOL and not h['entry_active']},
            'b': {h['trade_id'] for h in a['holders'] if h['retry']},
            'c': set(),
            'd': {i for i in earlier_ids if not by_id[i]['target_code']},
        }
        for mechanism, ids in removable.items():
            if admissible(a, ids, reserve=mechanism != 'c') and (ids or mechanism == 'c' and a['reason'] == 'native_reserve'):
                witnesses[mechanism].append(dict(segment=a['segment'], index=a['index'], day=a['day'],
                                                reason=a['reason'], removed_ids=sorted(ids)))

    native = []
    for i, a in enumerate(record['attempts']):
        if a['reason'] != 'native_reserve':
            continue
        exact = [t for t in base_trades if t['side'] > 0 and t['code'] == a['code'] and t['entry'] == a['day']]
        later = sorted((t for t in trades if t['side'] > 0 and t['code'] == a['code'] and t['entry'] > a['day']), key=lambda t:t['entry'])
        native.append(dict(index=i, day=a['day'], code=a['code'], kind=a['kind'], positions=a['positions'],
                           new_longs=a['new_longs'], target_code=a['code'] in target_codes,
                           baseline_exact_r=exact[0]['r'] if exact else None,
                           next_actual_entry=later[0]['entry'] if later else None,
                           next_actual_r=later[0]['r'] if later else None,
                           vacant_slot_admissible=a['positions'] == rules['max_open']-1 and a['new_longs'] < rules['max_new_long']))
    eleventh = [dict(day=a['day'], positions=a['positions'], trade_id=by_key[a['code'],a['kind'],a['day']]['id'])
                for a in record['attempts'] if a['reason'] == 'filled' and a['positions'] == rules['max_open']-1]
    reserve_days = {a['day'] for a in native if a['positions'] == rules['max_open']-1}
    idle = []
    for day in sorted(reserve_days):
        eod = [t for t in trades if t['entry'] <= day < t['exit'] or t['entry'] <= day == t['exit'] and t['why'] == 'end']
        if len(eod) == rules['max_open']-1:
            idle.append(day)
    idle_set = set(idle)
    for entry in eleventh:
        entry['after_idle_reserve'] = bars.days[bars.di[entry['day']]-1] in idle_set
    order_comparisons = []
    for a in blocked:
        if not a['missed_timely_fill'] or a['reason'] not in ('max_open', 'daily_long', 'native_reserve'):
            continue
        fills = [by_key[x['code'], x['kind'], x['day']] for i, x in by_day[a['day']]
                 if i < a['index'] and x['reason'] == 'filled' and by_key[x['code'], x['kind'], x['day']]['side'] > 0]
        order_comparisons.append(dict(segment=a['segment'], index=a['index'], day=a['day'], reason=a['reason'],
                                      target=dict(code=a['code'], kind=a['kind'], priority=a['priority'], features=a['features']),
                                      prior_fills=[dict(trade_id=t['id'], code=t['code'], kind=t['kind'],
                                                        r=t['r'], features=t['features']) for t in fills]))
    retry = [t for t in trades if t['retry']]
    target_rejections = []
    for i, a in enumerate(record['attempts']):
        if a['code'] not in target_codes or a['reason'] == 'filled' or a['kind'].startswith(('s_', 'short')):
            continue
        holders = held_rows(a)
        prior_ids = [by_key[x['code'], x['kind'], x['day']]['id'] for k, x in by_day[a['day']]
                     if k < i and x['reason'] == 'filled']
        target_rejections.append(dict(index=i, day=a['day'], code=a['code'], kind=a['kind'], reason=a['reason'],
                                       held_ids=[h['trade_id'] for h in holders],
                                       retry_ids=[h['trade_id'] for h in holders if h['retry']],
                                       prior_fill_ids=prior_ids,
                                       prior_non_target_fill_ids=[k for k in prior_ids if not by_id[k]['target_code']]))
    short_bounds = []
    for a in blocked:
        ids = {h['trade_id'] for h in a['holders'] if by_id[h['trade_id']]['short_retry']}
        if a['missed_timely_fill'] and ids and admissible(a, ids):
            short_bounds.append(dict(segment=a['segment'], day=a['day'], index=a['index'], removed_ids=sorted(ids)))
    snapshot_ids = {a['index'] for a in blocked}
    unique_snapshots = {a['index']:a for a in blocked}
    gaps = [g for c in chains for g in c['gaps']]
    output = dict(label=label, layers=table, segments=rows, trades=trades, occupancy=occupancy(trades, bars, active, record['curve']),
                  quality=pool_quality(record, trades, bars, active),
                  chains=chains, chain_summary=dict(
                      length_distribution=dict(sorted(Counter(c['length'] for c in chains).items())),
                      all_long_n=sum(t['side'] > 0 for t in trades), chain_n=len(chains),
                      multi_chain_n=sum(c['length'] > 1 for c in chains), retry_stats=stats(retry),
                      retry_days=sum(t['holding_days'] for t in retry),
                      retry_amount_days=sum(t['holding_days']*t['entry_amount'] for t in retry),
                      short_retry_stats=stats(t for t in trades if t.get('short_retry')),
                      short_retry_days=sum(t['holding_days'] for t in trades if t.get('short_retry')),
                      short_retry_bound=short_bounds,
                      gap_n=len(gaps), gap_median=statistics.median(gaps) if gaps else None,
                      gap_max=max(gaps, default=None), gap_le5=sum(g<=5 for g in gaps),
                      snapshot_n=len(snapshot_ids),
                      retry_snapshot_n=sum(any(h['retry'] for h in a['holders']) for a in unique_snapshots.values()),
                      holder_occurrences=sum(len(a['holders']) for a in unique_snapshots.values()),
                      retry_holder_occurrences=sum(h['retry'] for a in unique_snapshots.values() for h in a['holders'])),
                  target_rejections=target_rejections,
                  blocked_timely=blocked, attempts_reasons=dict(Counter(a['reason'] for a in record['attempts'])),
                  attempts_by_kind={kind:dict(Counter(a['reason'] for a in record['attempts'] if a['kind']==kind))
                                    for kind in sorted({a['kind'] for a in record['attempts']})},
                  bounds=witnesses, native_reserve=native, eleventh_fills=eleventh,
                  reserve_vacant_days=len(reserve_days), reserve_idle_eod_days=idle,
                  order_comparisons=order_comparisons)
    assert len(trades) == sum(output['attempts_reasons'].get(k,0) for k in ('filled',))
    assert sum(c['length'] for c in chains) == output['chain_summary']['all_long_n']
    assert len(retry) == output['chain_summary']['all_long_n']-len(chains)
    return output


def controls():
    # Negative controls: a changed total and a swapped member must both be detected.
    sample = [{'code':'A', 'r':1}, {'code':'B', 'r':2}]
    assert canonical(sample) != canonical([{'code':'A','r':2}, {'code':'B','r':2}])
    assert canonical(sample) != canonical([{'code':'A','r':2}, {'code':'B','r':1}])
    assert result_class({'r':5}) == 'big' and result_class({'r':0}) == 'small'
    assert result_class({'r':-.01}) == 'loss'
    rules = dict(max_open=11, max_new_long=4)
    fake = {i:dict(entry='before',side=1) for i in range(11)}
    a = dict(holders=[dict(trade_id=i,code=str(i)) for i in range(10)], day='today',
             code='new', kind='persistent_close_pdh', new_longs=0, reason='native_reserve')
    assert not slot_admissible(a, fake, set(), rules)
    assert slot_admissible(a, fake, set(), rules, reserve=False)
    assert slot_admissible(a, fake, {0}, rules)
    a['holders'].append(dict(trade_id=10,code='10'))
    assert not slot_admissible(a, fake, set(), rules, reserve=False)
    assert not slot_admissible(a, fake, {0}, rules)
    a.update(new_longs=4, kind='ie47_close_pdh', reason='daily_long')
    assert not slot_admissible(a, fake, {0}, rules)
    fake[0]['entry'] = 'today'
    assert slot_admissible(a, fake, {0}, rules)
    a['code'] = '1'
    assert not slot_admissible(a, fake, {0}, rules)
    a.update(code='new', reason='risk_or_gross')
    assert not slot_admissible(a, fake, {0}, rules)


def main():
    if shutil.disk_usage(HERE).free < 2*1024**3:
        raise RuntimeError('Disk free space is below 2 GiB')
    state = read(FLOW/'state.json')
    round_state = state['rounds']['R023']
    inputs = (FLOW/round_state['input_path']).resolve()
    guard(inputs)
    controls()
    pins = {}
    for path in (FLOW/'datasets.lock.json', FLOW/'state.json'):
        pins[str(path.relative_to(ROOT))] = sha(path)
    for name in ('studies/martin_luk/rflow_lifecycle.py', 'studies/martin_luk/wf05_engine.py'):
        assert sha(ROOT/name) == round_state['code_sha256'][name], name+' source fingerprint mismatch'
        pins[name] = sha(ROOT/name)
    for key, expected in round_state['input_sha256'].items():
        if key.startswith('selection-'):
            path = inputs/key
            actual = sha(path)
            assert actual == expected, str(path)+' fingerprint mismatch'
            pins[str(path.relative_to(ROOT))] = actual
    result_path = FLOW/'rounds/R023/result.json'
    assert sha(result_path) == round_state['result_sha256']
    pins[str(result_path.relative_to(ROOT))] = sha(result_path)
    overview = read(FLOW/'overview-account-v5.json')
    source = FLOW/'rounds/R020/work/selection-account-M2.json'
    assert sha(source) == overview['account_sha256']
    base = read(source)['candidate']
    base_digest = canonical(base)
    base_trades = base['trades']
    del base
    segments = overview['segments']
    active = sorted({x['key'].split(':')[1][:7] for x in segments})
    snapshot = read(inputs/'selection-inputs.json')
    assert {x['key'] for x in snapshot['legs']} == {x['key'] for x in segments}
    bars = Bars(inputs, snapshot)
    result = read(result_path)
    pins[str(source.relative_to(ROOT))] = sha(source)
    pins[str((FLOW/'overview-account-v5.json').relative_to(ROOT))] = sha(FLOW/'overview-account-v5.json')
    expected_layers = {'v5':(26,11,9,7,4),'L4':(26,21,6,6,3),'L1':(26,21,8,7,4)}
    for label in ('L4', 'L1', 'D1'):
        path = FLOW/f'rounds/R023/work/selection-account-{label}.json'
        expected = read(FLOW/f'rounds/R023/context-{label}.json')['sources']['account_sha256']
        assert sha(path) == expected, label+' account fingerprint mismatch'
        pins[str(path.relative_to(ROOT))] = sha(path)
        account = read(path)
        assert canonical(account['baseline']) == base_digest
        if label == 'L4':
            rules = dict(result['candidates']['L4']['frozen_cache']['merge']['rules'])
            output = audit_account('v5', account['baseline'], base_trades, bars, segments, active, rules)
            assert tuple(output['layers']['annual']['all']['counts'].values()) == expected_layers['v5']
            write('audit-v5.json', output)
            del output
        rules = result['candidates'][label]['frozen_cache']['merge']['rules']
        output = audit_account(label, account['candidate'], base_trades, bars, segments, active, rules)
        counts = output['layers']['annual']['all']['counts'] if label != 'D1' else None
        if label in expected_layers:
            assert tuple(counts.values()) == expected_layers[label], (label, counts)
        write(f'audit-{label}.json', output)
        print(json.dumps(dict(label=label, layers=counts,
                              bounds={k:len({x['segment'] for x in v}) for k,v in output.get('bounds', {}).items()},
                              rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)), flush=True)
        del account, output
        gc.collect()
    # No input was modified during the audit.
    for path, expected in pins.items():
        assert sha(ROOT/path) == expected, path+' changed during audit'
    write('manifest.json', dict(inputs=pins, active_months=active, segments=len(segments),
                                controls='passed', peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
                                python=sys.executable, panel_shape=list(bars.A['close'].shape),
                                implementation_sha256={str(path.relative_to(ROOT)):sha(path) for path in
                                    (HERE/'audit.py', ROOT/'studies/trader_replication/rflow/layers.py',
                                     ROOT/'studies/trader_replication/funnel.py')}))


if __name__ == '__main__':
    main()
