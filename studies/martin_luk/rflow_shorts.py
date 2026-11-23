"""Add the registered Z15 or the existing first-EMA50 retest to a Martin account."""
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

import numpy as np

from studies.martin_luk import luk, legacy as replicate
from studies.martin_luk.workflow import capital
from studies.trader_replication import shorts
from studies.trader_replication.martin_continue_bv import level_z15
from studies.trader_replication.martin_continue_do import choose_preopen, first_ready, order_book
from studies.trader_screens import screens


SHORT_CONFIG = {'pool': 'U7', 'gate': 'below50', 'max_new': 1, 'stop_w': 'cap',
                'trail': 'e9', 'trims': (), 'trim_day': 1, 'trim_day_frac': .5, 'max_days': 5}
MODES = frozenset(('Z15', 'F50'))


def features(A, panel):
    """Compute the original short inputs from the supplied period-limited panel."""
    n = len(A['days'])
    B = dict(A, market='us')
    for name in ('open', 'high', 'low', 'close'):
        B[name] = np.asarray(A[name], dtype=float)
    B['raw'] = np.load(Path(panel)/'raw_close.npy', mmap_mode='r')[:n]
    money = np.load(Path(panel)/'turnover.npy', mmap_mode='r')[:n]
    B['to20'] = np.full(B['close'].shape, np.nan)
    for start in range(0, B['close'].shape[1], 64):
        columns = slice(start, start+64)
        B['to20'][:, columns] = luk.rolling_mean(money[:, columns].astype(float), 20)
    B['e50'] = screens.ema(B['close'], 50)
    B['rank_pool'] = (B['raw'] >= 1) & (B['to20'] >= 2e6)
    with np.errstate(invalid='ignore', divide='ignore'):
        B['pr21'] = replicate.pct_rank(B['close']/luk.lag(B['close'], 21)-1, B['rank_pool'])
    return B


def build(A, panel, longs, rules, mode, trace=None, max_daily=1):
    if mode not in MODES:
        raise ValueError('unknown short setup')
    if isinstance(max_daily, bool) or not isinstance(max_daily, int) or max_daily < 1:
        raise ValueError('daily short limit must be a positive integer')
    if mode != 'Z15' and max_daily != 1:
        raise ValueError('daily short limit is supported only for Z15')
    B = features(A, panel)
    pool = replicate.pool_for(B, SHORT_CONFIG['pool'])
    market_gate = shorts.gate_days(B, SHORT_CONFIG['gate'])
    if mode == 'Z15':
        setup = level_z15(B, pool)
        armed = setup['armed'] & market_gate[:, None]
        rows = shorts.short_entries(B, {'Z15': dict(setup, armed=armed)}, SHORT_CONFIG)
        rows = [sorted(row, key=lambda entry: entry[0])[:max_daily] for row in rows]
        level = setup['level']
        kind = 's_Z15'
    else:
        ready = first_ready(B['close'], B['high'], B['e50'])
        slope = np.zeros_like(ready)
        slope[2:] = ((B['e9'][1:-1] < B['e9'][:-2]) & (B['e21'][1:-1] < B['e21'][:-2]))
        armed = ready & pool & slope & market_gate[:, None]
        level = replicate.prev(B['e50'])*.99
        none = np.zeros_like(armed)
        selected_z, selected_f = choose_preopen(none, armed, B['to20'])
        ordered = order_book(B, SHORT_CONFIG, selected_z, selected_f, level, level)
        rows = [[(entry[0][1], *entry[1:]) for entry in row] for row in ordered]
        kind = 's_Z50'
        if trace is not None:
            trace.update(ready=ready, slope=slope, selected=selected_f)
    eligible = armed if mode == 'Z15' else selected_f
    valid_bar = (np.isfinite(B['open']) & np.isfinite(B['high']) & (B['open'] > 0) &
                 (B['high'] > 0) & (B['high'] >= B['open']))
    A['_short_input_diagnostics'] = {
        year: {'offered_stock_days' if mode == 'Z15' else 'preselected_orders':
               int(eligible[np.char.startswith(np.asarray(A['days'], str), year)].sum()),
               'missing_or_invalid_bar': int((eligible & ~valid_bar)[
                   np.char.startswith(np.asarray(A['days'], str), year)].sum())}
        for year in sorted({str(day)[:4] for day in A['days']})}
    rules = shorts.short_rules(rules, SHORT_CONFIG, [kind])
    management = {**rules.management_by_kind, kind: {
        **rules.management_by_kind[kind], 'stop_ema_only': False, 'stop_ema_buffer': -1.,
        'arm_trail_on_entry': False, 'trail_strict': False,
        'max_position': .5 if mode == 'Z15' else .35}}
    rules = replace(rules, management_by_kind=management,
                    intraday_kinds=tuple(rules.intraday_kinds)+(kind,))
    if trace is not None:
        trace.update(pool=pool, rank_pool=B['rank_pool'], pr21=B['pr21'], to20=B['to20'],
                     e50=B['e50'], market_gate=market_gate, armed=armed, level=level)
    return shorts.combine(longs, rows), rules


def diagnostics(A, baseline, account):
    changes = defaultdict(lambda: defaultdict(float))
    for trade in account['trades']:
        for event in trade['executions']:
            if event['action'] == 'end':
                continue
            sign = 1 if event['action'] in ('entry', 'add') else -1
            changes[event['time']][trade['code']] += sign*trade['side']*event['shares']
    columns = {str(code): j for j, code in enumerate(A['codes'])}
    indices = {str(day): i for i, day in enumerate(A['days'])}
    positions, exposure = defaultdict(float), {}
    for day, equity in zip(account['curve']['days'], account['curve']['equity']):
        for code, amount in changes[day].items():
            positions[code] += amount
            if abs(positions[code]) < 1e-8:
                del positions[code]
        if equity <= 0:
            raise ValueError('nonpositive account equity')
        values = []
        for code, shares in positions.items():
            i, j = indices[day], columns[code]
            while i > 0 and not np.isfinite(A['close'][i, j]):
                i -= 1
            if not np.isfinite(A['close'][i, j]):
                raise ValueError('missing close for an open position')
            values.append((abs(shares)*float(A['close'][i, j])/equity, code))
        year = day[:4]
        annual = exposure.setdefault(year, {'max_gross': 0., 'max_gross_day': None, 'max_single': 0.,
                                            'max_single_day': None, 'max_single_code': None})
        gross = sum(value for value, _ in values)
        if gross > annual['max_gross']:
            annual.update(max_gross=gross, max_gross_day=day)
        single, code = max(values, default=(0., None))
        if single > annual['max_single']:
            annual.update(max_single=single, max_single_day=day, max_single_code=code)
    checked = capital.annual_exposure(capital.daily_exposure(account, A['days'], A['codes'], A['close']))
    if any(not np.isclose(exposure[year]['max_gross'], row['max'], rtol=1e-10, atol=1e-10)
           for year, row in checked.items()):
        raise ValueError('reconstructed gross exposure disagrees with the capital audit')
    result = {}
    for year in sorted(exposure):
        current = [t for t in account['trades'] if t['entry'].startswith(year)]
        before = [t for t in baseline['trades'] if t['entry'].startswith(year) and t['side'] == 1]
        longs = [t for t in current if t['side'] == 1]
        short = [t for t in current if t['side'] == -1]
        key = lambda trade: (trade['entry'], trade['code'], trade['kind'])
        base_keys, long_keys = Counter(map(key, before)), Counter(map(key, longs))
        amount = lambda rows: sum(t['executions'][0]['shares']*t['executions'][0]['price'] for t in rows)
        attempts = [a for a in account['attempts'] if a['day'].startswith(year) and not a['kind'].startswith('s_')
                    and any(p['kind'].startswith('s_') for p in a['held'])]
        blocked = Counter(a['reason'] for a in attempts if a['reason'] in ('max_open', 'risk_or_gross', 'same_code'))
        result[year] = {**exposure[year], 'short_entries': len(short), 'entries': len(current),
                        'short_share': len(short)/len(current) if current else None,
                        'short_closed': sum(t['why'] != 'end' for t in short),
                        'short_closed_pnl': sum(t['pnl'] for t in short if t['why'] != 'end'),
                        'long_entries_baseline': len(before), 'long_entries': len(longs),
                        'baseline_long_entries_missing': sum((base_keys-long_keys).values()),
                        'new_long_entries': sum((long_keys-base_keys).values()),
                        'long_entry_notional_baseline': amount(before), 'long_entry_notional': amount(longs),
                        'long_blocks_with_short_held': dict(blocked)}
    return result
