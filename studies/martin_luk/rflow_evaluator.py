"""Evaluate Martin's registered execution and allocation configuration changes."""
from dataclasses import asdict, fields, replace
import hashlib
import json
import math
from pathlib import Path

import numpy as np

from studies.martin_luk import e16_research, ie47_e1 as IE, p3_research as P3, rflow_adapter, rflow_daily, rflow_shorts, wf02_joint, wf03_engine, wf03_trading
from studies.martin_luk import wf05_engine, wf05_joint
from studies.martin_luk.workflow import adapter as D, capital
from studies.trader_replication import funnel
from studies.trader_replication.config import ALLOCATION_RULES
from studies.trader_replication.rflow import replay
from studies.trader_screens import screens


TRADE_SWITCHES = frozenset(('q1', 'q2', 'q3'))
ALLOCATE_SWITCHES = frozenset(('c2', 'm3', 'p30'))
ALLOCATE_FIELDS = ALLOCATION_RULES | {'max_position', 'rotate_rmax_r'}
RULE_FIELDS = frozenset(field.name for field in fields(wf05_engine.Rules))
WATCH_RETRIES = {'trend': None, 'trend30': 30}


def watch_book(A, book, picks, mode):
    if not mode or mode == 'off':
        return book
    if mode not in WATCH_RETRIES:
        raise ValueError('unsupported persistent watch')
    return e16_research.overlay_book(A, book, picks, A['e21'], width=WATCH_RETRIES[mode])[0]


def validate_plan(plan, cfg):
    if plan['line'] not in ('selection', 'trading', 'conversion', 'joint'):
        raise ValueError('Martin configuration evaluator does not support this line')
    if plan.get('credibility_checks') not in (None, ['positive_all_profiles', 'positive_without_top1']):
        raise ValueError('unsupported credibility checks')
    if list(map(str, cfg['selection_years'])) != ['2024', '2025']:
        raise ValueError('the registered Martin execution bench requires its frozen selection years')
    defaults = wf05_engine.Rules()
    for name, change in plan['candidates'].items():
        if set(change)-{'selection', 'trade', 'allocate'}:
            raise ValueError('unsupported Martin configuration section')
        selection = change.get('selection', {})
        if (set(selection)-{'gate', 'breadth', 'bands', 'stop_band', 'likelihood'} or
                selection.get('gate') not in (None, 'turnover20', 'turnover20_50', 'turnover20_60', 'turnover20_70') or
                selection.get('breadth') not in (None, 'v4')):
            raise ValueError('unsupported selection control')
        if 'likelihood' in selection:
            from studies.martin_luk import rflow_likelihood, rflow_lookalikes, rflow_coverage
            if (selection['likelihood'] not in {*rflow_likelihood.MODES, *rflow_lookalikes.MODES, *rflow_coverage.MODES} or not plan.get('selection_only')
                    or 'preference_likelihood' not in plan or selection.get('gate') or selection.get('bands')):
                raise ValueError('likelihood requires selection-only fitted constants and its own front end')
            if selection['likelihood'] in rflow_coverage.INFO_MODES:
                thresholds = plan['preference_likelihood'].get('entry_p50', {})
                if (plan.get('likelihood_fit', 'crossfit') != 'crossfit' or set(thresholds) != {'2024','2025'} or
                        any(type(v) not in (int,float) or not math.isfinite(v) for v in thresholds.values())):
                    raise ValueError('entry information requires frozen crossfit P50 thresholds')
            if selection['likelihood'] in rflow_lookalikes.MODES:
                preferences = plan.get('lookalike_preferences', {})
                if set(preferences) != {'2024', '2025'}:
                    raise ValueError('lookalike preferences require both frozen folds')
                for year in preferences:
                    for key, name, offset in (('depth', 'drawdown20_adr', -1), ('close', 'close_pos', 0)):
                        curve = preferences[year].get(key, {})
                        edges, ratios = curve.get('edges', []), curve.get('ratio', [])
                        if (curve.get('name') != name or curve.get('offset') != offset or
                                not isinstance(edges, list) or not isinstance(ratios, list) or
                                len(ratios) != len(edges) + 1 or
                                not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in edges + ratios) or
                                any(v <= 0 for v in ratios) or any(a >= b for a, b in zip(edges, edges[1:]))):
                            raise ValueError('invalid frozen lookalike preference curve')
        if 'bands' in selection:
            from studies.martin_luk import rflow_bands
            if selection['bands'] not in rflow_bands.MODES or not plan.get('selection_only'):
                raise ValueError('preference bands require a selection-only registered mode')
            if 'preference_bands' not in plan or selection.get('gate'):
                raise ValueError('preference bands require fitted constants and no gate replacement')
        if 'stop_band' in selection and selection['stop_band'] != [.02, .035]:
            raise ValueError('unsupported preference stop band')
        if selection.get('gate') == 'turnover20' and name not in plan.get('diagnostic_candidates', []):
            raise ValueError('80th percentile turnover replacement is diagnostic only')
        if selection.get('breadth') == 'v4' and name not in plan.get('diagnostic_candidates', []):
            raise ValueError('frozen original breadth is diagnostic only')
        trade, allocate = change.get('trade', {}), change.get('allocate', {})
        target=trade.get('winner_target_weight',0.)
        if (not isinstance(target,(int,float)) or isinstance(target,bool) or
                not math.isfinite(target) or not 0 <= target <= .30):
            raise ValueError('winner target weight must be between zero and 30%')
        if set(trade)-((RULE_FIELDS-ALLOCATE_FIELDS) | TRADE_SWITCHES |
                       {'max_position', 'short_mode', 'short_daily_limit', 'watch_retry', 'max_extension_adr',
                        'market_decline_risk', 'entry_priority', 'proof_pyramid'}):
            raise ValueError('unsupported trading rule or switch')
        if set(allocate)-((RULE_FIELDS & ALLOCATE_FIELDS) | ALLOCATE_SWITCHES):
            raise ValueError('unsupported allocation rule or switch')
        if set(trade) & set(allocate):
            raise ValueError('the same rule cannot occur in both sections')
        for key in (set(trade) & TRADE_SWITCHES) | (set(allocate) & ALLOCATE_SWITCHES):
            value = trade[key] if key in trade else allocate[key]
            if not isinstance(value, bool):
                raise ValueError('configuration switches must be booleans')
        if 'short_mode' in trade and (not isinstance(trade['short_mode'], str) or
                                      trade['short_mode'] not in rflow_shorts.MODES):
            raise ValueError('unsupported short setup')
        if 'watch_retry' in trade and trade['watch_retry'] not in (*WATCH_RETRIES, 'off'):
            raise ValueError('unsupported persistent watch')
        if 'short_daily_limit' in trade and (type(trade['short_daily_limit']) is not int or
                                             trade['short_daily_limit'] < 1):
            raise ValueError('daily short limit must be a positive integer')
        if 'max_extension_adr' in trade and (isinstance(trade['max_extension_adr'], bool) or
                not isinstance(trade['max_extension_adr'], (float, int)) or
                not math.isfinite(trade['max_extension_adr'])):
            raise ValueError('maximum extension must be finite')
        if 'market_decline_risk' in trade and (type(trade['market_decline_risk']) not in (int, float) or
                                               trade['market_decline_risk'] not in (0, .5)):
            raise ValueError('unsupported market decline risk')
        if 'proof_pyramid' in trade and trade['proof_pyramid'] not in ('A1', 'A2', 'B2'):
            raise ValueError('unsupported proof pyramid')
        if trade.get('winner_ema_stop', '') not in ('', 'e9', 'e21'):
            raise ValueError('unsupported winner EMA stop')
        if trade.get('progressive_feedback', '') not in ('', 'A1', 'A2', 'B2'):
            raise ValueError('unsupported progressive feedback')
        if 'entry_priority' in trade and trade['entry_priority'] != 'ema21_adr':
            raise ValueError('unsupported entry priority')
        for key, value in {**trade, **allocate}.items():
            if key in TRADE_SWITCHES | ALLOCATE_SWITCHES | {'short_mode', 'short_daily_limit', 'watch_retry',
                    'max_extension_adr', 'market_decline_risk', 'entry_priority', 'proof_pyramid'}:
                continue
            default = getattr(defaults, key)
            if isinstance(default, bool) and not isinstance(value, bool):
                raise ValueError('boolean rule requires a boolean')
            if isinstance(default, (int, float)) and not isinstance(default, bool) and (
                    isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
                raise ValueError('numeric rule requires a finite number')
            if key == 'pool_breadth_min' and (type(value) is not int or value < 0):
                raise ValueError('pool breadth minimum requires a nonnegative integer')
            if isinstance(default, str) and not isinstance(value, str):
                raise ValueError('text rule requires a string')
            if isinstance(default, (list, tuple)) and not isinstance(value, (list, tuple)):
                raise ValueError('list rule requires a list')
            if isinstance(default, dict) and not isinstance(value, dict):
                raise ValueError('mapping rule requires an object')
    return True


def configured_rules(base, change):
    trade, allocate = dict(change.get('trade', {})), dict(change.get('allocate', {}))
    trade.pop('short_mode', None)
    trade.pop('short_daily_limit', None)
    trade.pop('watch_retry', None)
    trade.pop('max_extension_adr', None)
    trade.pop('market_decline_risk', None)
    trade.pop('entry_priority', None)
    pyramid = trade.pop('proof_pyramid', None)
    if pyramid:
        trade.update(proof_add_signal='proof_a' if pyramid[0] == 'A' else 'proof_b',
                     proof_add_max=int(pyramid[1]))
    trade_flags = {key: trade.pop(key) for key in TRADE_SWITCHES if key in trade}
    allocate_flags = {key: allocate.pop(key) for key in ALLOCATE_SWITCHES if key in allocate}
    wf03_fields = {field.name for field in fields(wf03_engine.Rules)}
    common = wf03_engine.Rules(**{key: value for key, value in asdict(base).items() if key in wf03_fields})
    proposed = wf03_trading.trading_rules(common, **trade_flags)
    for flag, field in (('q1', 'proof_stop'), ('q2', 'confirmed_close_stop'), ('q3', 'proof_confirm_signal')):
        if flag in trade_flags:
            trade[field] = getattr(proposed, field)
    if allocate_flags:
        proposed = wf05_joint.rules(common, q2=trade_flags.get('q2', base.confirmed_close_stop), **allocate_flags)
        if 'c2' in allocate_flags:
            allocate.update(rotate_below=proposed.rotate_below, rotate_min_days=proposed.rotate_min_days)
        if 'm3' in allocate_flags:
            allocate.update(rotate_rmax_r=proposed.rotate_rmax_r, rotate_min_days=proposed.rotate_min_days)
        if 'p30' in allocate_flags:
            allocate['max_position'] = proposed.max_position
    rules = replace(base, **trade, **allocate)
    if rules.pdh_entry and 'ie47_pdh' not in rules.intraday_kinds:
        rules = replace(rules, intraday_kinds=tuple(rules.intraday_kinds)+('ie47_pdh',))
    return rules


def pdh_book(A, picks):
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    columns = {code: j for j, code in enumerate(codes)}
    book, metadata, watching = [[] for _ in days], {}, {}
    for d in range(1, len(days)):
        for rank, code in enumerate(picks.get(days[d-1], ())):
            if code not in columns:
                raise ValueError('IE47 pick not on the common panel: '+code)
            watching[columns[code]] = (d-1, d-1+IE.E6['E6c']['observe'], rank)
        for j, (born, expiry, rank) in list(watching.items()):
            if d > expiry:
                del watching[j]
                continue
            opening, high, prior_high, prior_low, adr = (A[k][t, j] for k, t in
                (('open', d), ('high', d), ('high', d-1), ('low', d-1), ('adr', d-1)))
            if not np.isfinite((opening, high, prior_high, prior_low, adr)).all() or min(
                    opening, high, prior_high, prior_low, adr) <= 0 or high < prior_high:
                continue
            del watching[j]
            cap = min(.05, float(adr)/200)
            if cap < .01:
                continue
            fill = float(max(opening, prior_high))
            stop = float(min(max(prior_low, fill*(1-cap)), fill*.99))
            book[d].append(((rank, born, codes[j]), j, 1, fill, stop, 'ie47_pdh', None, None, .30))
            metadata[codes[j], days[d]] = {'origin': days[d], 'observed': days[born], 'attempt': 1}
        book[d].sort(key=lambda e: e[0])
    return book, metadata


def market(snapshot):
    panel = Path(snapshot['panel'])
    stop = len(snapshot['calendar'])
    A = {key: np.load(panel/f'{key}.npy', mmap_mode='r') for key in ('days', 'codes', 'open', 'high', 'low', 'close')}
    A = {key: value if key == 'codes' else value[:stop] for key, value in A.items()}
    if list(map(str, A['days'])) != snapshot['calendar']:
        raise ValueError('market and frozen calendar differ')
    A['adr'] = np.full(A['close'].shape, np.nan)
    for start in range(0, A['close'].shape[1], 64):
        part = slice(start, start+64)
        with np.errstate(all='ignore'):
            A['adr'][:, part] = screens.rolling(
                A['high'][:, part].astype(float)/A['low'][:, part].astype(float)-1, 20, 'mean')*100
    A['e9'], A['e21'], A['e50'] = (screens.ema(A['close'], n) for n in (9, 21, 50))
    A['_focus_picks'] = {snapshot['calendar'][int(k)]: v for k, v in snapshot.get('picks', {}).items()}
    A['e8_scale'] = IE.regime_scale(snapshot['qqq'], snapshot['counts'], IE.E8['E8c'])
    A['_qqq_ohlcv'] = snapshot.get('qqq_ohlcv')
    A['_stage_panel'] = {key: np.load(panel/f'{key}.npy', mmap_mode='r')[:stop]
                         for key in ('open', 'high', 'low', 'close', 'volume', 'turnover')}
    return A


def proof_signal(A, name):
    close = A['close']
    result = np.zeros(close.shape, dtype=bool)
    if name == 'proof_a':
        result[1:] = (close[1:] > A['high'][:-1]) & (close[1:] > A['e9'][1:])
    elif name == 'proof_b':
        for start in range(0, close.shape[1], 64):
            part = slice(start, start + 64)
            result[19:, part] = close[19:, part] > screens.rolling(close[:, part], 19, 'max')[18:-1]
    else:
        raise ValueError('unsupported proof signal')
    return result


def market_run60(A):
    """QQQ above its EMA50 for 60 sessions through the previous close."""
    from studies.trader_replication import standard_indicators as SI
    close = np.array([np.nan if v is None else v for v in A['_qqq_ohlcv']['c']], dtype=float)
    above = close > SI.ema(close, 50)
    result = np.zeros(len(close), dtype=bool)
    count = 0
    for d in range(1, len(close)):
        count = count + 1 if above[d-1] else 0
        result[d] = count >= 60
    return result


def replay_native(snapshot, cfg, leverage='L2.8', *, timing_audit=None):
    if max(snapshot['calendar']) != snapshot['end'] or snapshot['end'] > '2025-12-31':
        raise ValueError('Native replay requires a physically bounded selection snapshot')
    A = market(snapshot)
    picks = {snapshot['calendar'][int(key)]: value for key, value in snapshot['picks'].items()}
    base = wf05_engine.Rules(**{key: value for key, value in snapshot['merge_rules'].items() if key in RULE_FIELDS})
    base = capital.candidate_rules(base, cfg['capital'], leverage)
    book, _, rules, metadata = wf02_joint.build(A, picks, base)
    book = watch_book(A, book, picks, snapshot.get('merge_watch_retry'))
    book, traces = rflow_daily.entry_overlays(A, book, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    A['_focus_picks'] = picks
    if snapshot.get('short_mode'):
        book, rules = rflow_shorts.build(A, snapshot['panel'], book, rules, snapshot['short_mode'],
                                         max_daily=snapshot.get('short_daily_limit', 1))
    record, track = simulate(A, book, rules, metadata, snapshot['end'], timing_audit=timing_audit)
    return record, track, rules, A, book


def evaluate_js1(context, theta, leverage='L2.8', level=2, fold='2024', window=None,
                 compact=False, train_mask=None, *, timing_audit=None):
    """Evaluate an enabled JS1 plan with the same account used for rflow candidates."""
    from studies.martin_luk.flow import js1_system
    js1_system.resources()
    A, book, rules, metadata, gate, regime, dynamic = js1_system.execution_inputs(
        context, theta, leverage, level, fold, window, train_mask)
    record, _ = simulate(A, book, rules, metadata, window[1] if window else context['snap']['end'],
                         day_book_filter=gate.morning, close_book_filter=gate.close,
                         conservative_close_day0=True, compact_attempts=compact, joint_policy=dynamic,
                         trial_weight=.015, timing_audit=timing_audit)
    return record, rules, gate, A, regime


def execution_timing():
    from studies.trader_replication.contract import Timing
    from studies.trader_replication.execution import ExecutionAudit
    return ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))


def simulate(A, book, rules, metadata, end, *, close_book_filter=None,
             day_book_filter=None, conservative_close_day0=False, compact_attempts=False, joint_policy=None,
             trial_weight=0., timing_audit=None, daily_long='', daily_proof=False, daily_trial=False):
    """Return a cleaned account and diagnostics.

    JS1's compact_attempts mode leaves the diagnostic track in its original
    Python/numpy representation; its caller discards it. The account retains
    the same cleaning contract in both modes.
    """
    from studies.martin_luk import rflow_focus, rflow_lifecycle
    from studies.trader_replication.execution import rank_before_fill
    if rules.fresh_ignition_order:
        rank_before_fill('close', 'close')
    audit = timing_audit if timing_audit is not None else execution_timing()
    source_book = book
    book = rflow_focus.build(A, book, A.get('_focus_picks', {}), rules)
    book = rflow_lifecycle.build(A, book, A.get('_focus_picks', {}), rules)
    ema = {key: A[key] for key in ('e9', 'e21', 'e8_scale')}
    for key in (rules.exit_signal, rules.trim_signal, rules.trim_signal2):
        if key:
            signal = A[key]
            if signal.shape != A['close'].shape or signal.dtype != np.bool_:
                raise ValueError('completed-close management signal must be a boolean market panel')
            ema[key] = signal
    if rules.yield_mature_winner:
        ema['adr'] = A['adr']
    if rules.drawdown_aggressive:
        ema['idx_run60'] = market_run60(A)
    if rules.block_market_stage or rules.block_peer_stage or rules.tailwind_cap:
        from studies.martin_luk import r14_stage
        ema['market_stage'], ema['peer_stage'] = r14_stage.entry_stages(A, book, peers=rules.block_peer_stage)
    if rules.stage_accelerator:
        from studies.martin_luk import r14_stage
        cache = A.get('_acceleration_cache')
        key = (rules.focus_pullback, rules.nominated_pullback, rules.persistent_watch, rules.historical_roster)
        if cache is None or cache[0] is not source_book or cache[1] != key:
            cache = (source_book, key, r14_stage.acceleration(A, A['_stage_panel'], book))
            A['_acceleration_cache'] = cache
        ema['stage_accelerator'] = cache[2]
    if rules.proof_confirm_signal == 'wf03_confirm':
        ema['wf03_confirm'] = wf03_trading.confirm_signal(A)
    if rules.proof_add_signal:
        ema[rules.proof_add_signal] = proof_signal(A, rules.proof_add_signal)
    ema['always'] = np.broadcast_to(True, A['close'].shape)
    track = {'entry_attempts': []}
    if daily_long:
        track['daily_long_stops'] = []
    if compact_attempts:
        track['compact_attempts'] = True
    token = funnel._EXECUTING.set(True)
    try:
        px = P3.px(A)
        px.update(rflow_lifecycle.inputs(A, A.get('_focus_picks', {}), rules))
        if rules.climax_exit or joint_policy is not None:
            px['turnover'] = A['_stage_panel']['turnover']
        if '_entry_rank' in A:
            px['entry_rank'] = A['_entry_rank']
        curve, days, trades = wf05_engine.simulate(px, ema, rules, book,
                                                    '2024-01-02', end, audit=True, track=track,
                                                    close_book_filter=close_book_filter,
                                                    day_book_filter=day_book_filter,
                                                    conservative_close_day0=conservative_close_day0,
                                                    joint_policy=joint_policy, execution_audit=audit,
                                                    trial_weight=trial_weight, daily_long=daily_long,
                                                    daily_proof=daily_proof, daily_trial=daily_trial)
    finally:
        funnel._EXECUTING.reset(token)
    for trade in trades:
        trade.update(metadata.get((trade['code'], trade['entry']), {'attempt': 1, 'origin': trade['entry']}))
    record = dict(curve=dict(days=days, equity=curve), trades=trades, attempts=track['entry_attempts'])
    if rules.yield_mature_winner:
        record['mature_yields'] = track.get('mature_yields', [])
    if 'focus_book' in track:
        record['focus_signals'] = [dict(day=str(A['days'][d]), code=str(A['codes'][e[1]]),
            kind=e[5], fill=e[3], stop=e[4]) for d, row in track.pop('focus_book').items()
            for e in row if e[5] in rflow_focus.KINDS]
    if 'lifecycle_book' in track:
        record['lifecycle_signals'] = [dict(day=str(A['days'][d]), code=str(A['codes'][e[1]]),
            kind=e[5], fill=e[3], stop=e[4]) for d, row in track.pop('lifecycle_book').items()
            for e in row if e[5] in rflow_lifecycle.KINDS]
    clean_track = track if compact_attempts else D.clean(track)
    clean_track['timing'] = audit
    return D.clean(record), clean_track


def measured_record(A, snapshot, picks, rules, book, record, legs, cfg, turnover_selection=False):
    if 'focus_signals' in record:
        book = [list(row) for row in book]
        dates = {str(day): d for d, day in enumerate(A['days'])}
        columns = {str(code): j for j, code in enumerate(A['codes'])}
        for row in record['focus_signals']:
            book[dates[row['day']]].append(((0,), columns[row['code']], 1, row['fill'], row['stop'], row['kind'], None))
    years = list(map(str, cfg['selection_years']))
    chosen = [leg for leg in legs if str(A['days'][leg['first']])[:4] in years]
    possible = {int(key): names for key, names in snapshot['upstream_order'].items()}
    indexed = {i: picks.get(str(day), []) for i, day in enumerate(A['days'][:-1])}
    measured = funnel.measure(A, record, rules, indexed, chosen,
        pool=D.CandidatePool(A['codes'], possible), raw=book, filtered=book, offered=book,
        states=np.asarray(snapshot['states']), cards=cfg['behaviour_card'],
        tolerance=cfg['hard_lines']['behaviour_tolerance'], entry_delay=1)
    matching = cfg.get('user', {}).get('matching', {})
    minimum, full = matching.get('coverage_min_weight', .10), matching.get('coverage_full_capture', .5)
    effective = funnel.effective_coverage(A, record, chosen,
        min_weight=minimum, full_capture=full)
    weights = [row['coverage']['peak_weight'] for row in measured['per_leg'] if row['coverage']['peak_held'] is True]
    def annual_row(year):
        stats = measured['annual'][year]['account']
        held = sum(row['year'] == year and row['coverage']['peak_held'] is True
                   for row in measured['per_leg'])
        unknown = sum(row['year'] == year and row['coverage']['peak_held'] is None
                      for row in measured['per_leg'])
        pending = sum(snapshot['pending_legs'].get(year, {}).values())
        trades = [trade for trade in record['trades'] if trade['entry'].startswith(year)]
        sides = [trade.get('side') for trade in trades]
        segment_ids = sorted(row['key'] for row in measured['per_leg'] if row['year'] == year)
        segments = [item for leg, item in zip(chosen, effective) if str(A['days'][leg['first']]).startswith(year)]
        available = bool(segments) and all(item['score'] is not None for item in segments)
        invested = funnel.trade_stats(trades, invested=True)['payoff_invested']
        return {'peak_held': None if unknown else held, 'peak_unknown': unknown,
                'peak_pending': pending, 'segment_ids': segment_ids,
                'segments': len(segment_ids),
                'return': stats['return'], 'win': stats['win'], 'payoff': stats['payoff'],
                'payoff_invested': invested,
                'effective_coverage': sum(item['score'] for item in segments)/len(segments) if available else None,
                'capture_full_count': sum(item['capture'] >= full for item in segments)
                    if available else None,
                'trades': stats['n'], 'closed': stats['closed'],
                'short_share': sum(side == -1 for side in sides)/len(sides)
                if sides and all(side in (-1, 1) for side in sides) else None}
    result = D.clean({'annual': {year: annual_row(year) for year in years},
        'selection': {'behaviour_within': sum(measured['annual'][year]['behaviour_gap']['within'] for year in years),
                      'peak_weight_median': float(np.median(weights)) if weights else None},
        'per_leg_diagnostic': [{'key': row['key'], 'layer': row.get('layer'), 'reason': row.get('reason'),
                                'peak_held': row['coverage']['peak_held'], **detail}
                               for row, detail in zip(measured['per_leg'], effective)],
        'uses_bar_turnover_selection': turnover_selection})
    stats = {year: measured['annual'][year]['account'] for year in years}
    return result, D.clean(stats)


def bench_record(A, snapshot, change, legs, cfg):
    A = dict(A)
    A.pop('_roster', None)
    panel = Path(snapshot['bench_panel'])
    for key in ('open', 'high', 'low', 'close', 'adr', 'e9', 'e21'):
        A[key] = np.load(panel/f'{key}.npy', mmap_mode='r')
    base = wf05_engine.Rules(**{key: value for key, value in snapshot['trading_rules'].items() if key in RULE_FIELDS})
    base = capital.candidate_rules(base, cfg['capital'], cfg['capital']['acceptance_profile'])
    rules = configured_rules(base, {'trade': change.get('trade', {})})
    offered = {int(key): names for key, names in snapshot['combined'].items()}
    book = wf03_trading.entry_book(A, offered)
    picks = {snapshot['calendar'][index]: names for index, names in offered.items()}
    A['_focus_picks'] = picks
    if rules.focus_pullback or rules.nominated_pullback:
        A['e50'] = screens.ema(A['close'], 50)
    if rules.pdh_entry:
        book, _ = pdh_book(A, picks)
    watch = change.get('trade', {}).get('watch_retry', snapshot.get('trading_watch_retry'))
    book = watch_book(A, book, picks, watch)
    limit = change.get('trade', {}).get('max_extension_adr')
    if limit is not None:
        book, _ = rflow_daily.filter_extension(A, book, limit)
    overlay = {**snapshot.get('trading_entry_overlay', {}),
               **{key: value for key, value in change.get('trade', {}).items()
                  if key in ('market_decline_risk', 'entry_priority')}}
    book, traces = rflow_daily.entry_overlays(A, book, overlay, snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    record, _ = simulate(A, book, rules, {}, snapshot['end'])
    inputs = {'calendar': snapshot['calendar'], 'legs': legs,
              'behaviour_card': cfg['behaviour_card'], 'tolerance': cfg['hard_lines']['behaviour_tolerance']}
    result = replay.bench_score(record, rules, inputs, snapshot['bench_prices'], {'label': snapshot['states']})
    stats = {str(year): funnel.trade_stats([trade for trade in record['trades']
                                           if trade['entry'].startswith(str(year))])
             for year in cfg['selection_years']}
    return rflow_adapter.add_pending(result, snapshot['pending_legs']), D.clean(asdict(rules)), D.clean(stats)


def scorecard(A, record, rules, track, cfg, legs, end):
    calendar = list(map(str, A['days']))
    coverage = funnel.holding_coverage(A, record, rules, legs)
    prior, annual = 1., {}
    for year in (*map(str, cfg['selection_years']), str(cfg['holdout']['year'])):
        eq = [value for day, value in zip(record['curve']['days'], record['curve']['equity']) if day.startswith(year)]
        cutoff = max(map(str, cfg['selection_years']))+'-12-31' if year in cfg['selection_years'] else end
        selected = [dict(trade, why='end') if trade['exit'] > cutoff else trade
                    for trade in record['trades'] if trade['entry'].startswith(year)]
        stats = funnel.trade_stats(selected)
        gap = funnel.behaviour_gap(stats, cfg['behaviour_card'].get(year, {}), cfg['hard_lines']['behaviour_tolerance'])
        rows = [row for row, leg in zip(coverage, legs) if calendar[leg['first']].startswith(year)]
        exposure = [value for day, value in zip(record['curve']['days'], track['gross']) if day.startswith(year)]
        calls = [call for call in track.get('margin_calls', []) if call['signal_day'].startswith(year)]
        sales = [sale for call in track.get('margin_calls', []) for sale in call.get('sales', [])
                 if sale['day'].startswith(year)]
        factors, previous = [], prior
        for equity in eq:
            factors.append(equity/previous)
            previous = equity
        path = np.cumprod(factors)
        drawdown = float(np.max(1.-path/np.maximum.accumulate(np.r_[1., path])[1:])) if len(path) else None
        annual[year] = dict(peak_held=sum(row['peak_held'] is True for row in rows),
            early_buy=sum(row['covered'] for row in rows), segments=len(rows),
            **{'return': eq[-1]/prior-1}, win=stats['win'], payoff=stats['payoff'],
            trades=stats['n'], closed=stats['closed'], days=stats['days'], max_gross=max(exposure),
            short_share=(sum(trade.get('side') == -1 for trade in selected)/len(selected)
                         if selected and all(trade.get('side') in (-1, 1) for trade in selected) else None),
            mean_gross=float(np.mean(exposure)), max_drawdown=drawdown,
            behaviour_within=gap['within'] if gap['sourced'] else None,
            behaviour_sourced=gap['sourced'] if gap['sourced'] else None,
            margin_calls=len(calls), margin_sales=len(sales),
            margin_sold_value=sum(sale['value'] for sale in sales), margin_sold_pnl=sum(sale['pnl'] for sale in sales))
        prior = eq[-1]
    return annual


def evaluate(plan, candidate, phase, cfg):
    runtime, change = plan['_rflow'], plan['candidates'][candidate]
    snapshot = D.read(Path(runtime['inputs'])/f'{phase}-inputs.json')
    gate = change.get('selection', {}).get('gate')
    if phase == 'holdout' and (gate or snapshot.get('selection_gate')):
        daily = Path(runtime['work'])/'holdout-daily'
        rflow_daily.cut_support(D.ROOT/'data/trader-data-v1', daily, snapshot['end'])
        snapshot['daily_support'] = str(daily)
        if snapshot.get('selection_gate'):
            snapshot.update(rflow_daily.selection(snapshot, rflow_daily.gate_percentile(snapshot['selection_gate'])))
    baseline_snapshot = snapshot
    baseline_A = market(snapshot)
    legs = snapshot['legs']
    baseline_picks = {snapshot['calendar'][int(key)]: value for key, value in snapshot['picks'].items()}
    base = wf05_engine.Rules(**{key: value for key, value in snapshot['merge_rules'].items() if key in RULE_FIELDS})
    base = capital.candidate_rules(base, cfg['capital'], cfg['capital']['acceptance_profile'])
    baseline_book, _, base, baseline_metadata = wf02_joint.build(baseline_A, baseline_picks, base)
    prior_watch = snapshot.get('merge_watch_retry')
    watch = change.get('trade', {}).get('watch_retry', prior_watch)
    baseline_long_book = watch_book(baseline_A, baseline_book, baseline_picks, prior_watch)
    base_overlay = snapshot.get('merge_entry_overlay', {})
    baseline_long_book, base_traces = rflow_daily.entry_overlays(baseline_A, baseline_long_book,
                                                                base_overlay, snapshot)
    if 'entry-extension' in base_traces:
        baseline_A['_entry_rank'] = base_traces['entry-extension']
    turnover_selection = gate is not None
    band_mode = change.get('selection', {}).get('bands')
    likelihood = change.get('selection', {}).get('likelihood')
    if likelihood:
        from studies.martin_luk import rflow_likelihood as L, rflow_lookalikes as K, rflow_coverage as C
        cube = L.build_features(snapshot, runtime['work'])
        if likelihood in C.MODES:
            selected = C.select(cube, baseline_A, plan['preference_likelihood'], likelihood,
                                baseline_long_book, plan.get('likelihood_fit', 'crossfit'))
        else:
            selected = K.select(cube, snapshot['calendar'], list(map(str, baseline_A['codes'])),
                            plan['preference_likelihood'], likelihood, plan.get('likelihood_fit', 'crossfit'),
                            plan.get('lookalike_preferences'))
        replacement = {'picks': selected}
        snapshot = dict(snapshot, **replacement)
        A = dict(baseline_A)
        picks = {snapshot['calendar'][int(key)]: value for key, value in selected.items()}
        if likelihood in C.INFO_MODES:
            candidate_long_book, metadata = C.information_book(A, picks, baseline_long_book,
                baseline_metadata, cube, plan['preference_likelihood'], likelihood)
        else:
            candidate_long_book, metadata = L.entry_book(A, picks, base)
        del cube
        with (Path(runtime['work'])/f'selection-picks-{candidate}.json').open('x', encoding='utf-8') as stream:
            json.dump(replacement, stream, ensure_ascii=False, allow_nan=False)
    elif band_mode:
        from studies.martin_luk import rflow_bands
        settings = plan['preference_bands']
        cube = rflow_bands.features(snapshot, runtime['work'],
            Path(runtime['work'])/'band-options.npy', settings['option_sha256'])
        selected = rflow_bands.select(cube, snapshot['calendar'], list(map(str, baseline_A['codes'])),
            settings, band_mode, plan.get('bands_fit', 'crossfit'), snapshot['selection_profile'])
        del cube
        replacement = {'picks': selected}
        # Market breadth, the short arm and all risk controls retain their v5 inputs.
        snapshot = dict(snapshot, **replacement)
        A = dict(baseline_A)
        picks = {snapshot['calendar'][int(key)]: value for key, value in selected.items()}
        long_book, metadata = rflow_bands.entry_book(A, picks, base, band_mode)
        candidate_long_book = watch_book(A, long_book, picks, watch)
        with (Path(runtime['work'])/f'selection-picks-{candidate}.json').open('x', encoding='utf-8') as stream:
            json.dump(replacement, stream, ensure_ascii=False, allow_nan=False)
    elif turnover_selection:
        replacement = rflow_daily.selection(snapshot, rflow_daily.gate_percentile(gate))
        snapshot = dict(snapshot, **replacement)
        A = market(snapshot)
        if change['selection'].get('breadth') == 'v4':
            A['e8_scale'] = baseline_A['e8_scale']
        picks = {snapshot['calendar'][int(key)]: value for key, value in snapshot['picks'].items()}
        long_book, _, _, metadata = wf02_joint.build(A, picks, base)
        candidate_long_book = watch_book(A, long_book, picks, watch)
        if phase == 'selection':
            with (Path(runtime['work'])/f'selection-picks-{candidate}.json').open('x', encoding='utf-8') as stream:
                json.dump(replacement, stream, ensure_ascii=False, allow_nan=False)
    else:
        A, picks, metadata, long_book = dict(baseline_A), baseline_picks, baseline_metadata, baseline_book
        if change.get('trade', {}).get('pdh_entry'):
            long_book, metadata = pdh_book(A, picks)
        candidate_long_book = watch_book(A, long_book, picks, watch)
    if change.get('selection', {}).get('stop_band'):
        from studies.martin_luk import rflow_bands
        candidate_long_book = rflow_bands.narrow_book(candidate_long_book, change['selection']['stop_band'])
    limit = change.get('trade', {}).get('max_extension_adr')
    if limit is not None:
        candidate_long_book, _ = rflow_daily.filter_extension(A, candidate_long_book, limit)
    overlay = {**base_overlay, **{key: value for key, value in change.get('trade', {}).items()
                                 if key in ('market_decline_risk', 'entry_priority')}}
    candidate_long_book, traces = rflow_daily.entry_overlays(A, candidate_long_book, overlay, snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    long_rules = configured_rules(base, change)
    rules = long_rules
    mode = change.get('trade', {}).get('short_mode', snapshot.get('short_mode'))
    prior_limit = snapshot.get('short_daily_limit', 1)
    short_limit = change.get('trade', {}).get('short_daily_limit', prior_limit)
    book = candidate_long_book
    if mode:
        book, rules = rflow_shorts.build(A, snapshot['panel'], candidate_long_book, rules, mode,
                                        max_daily=short_limit)
    short_inputs = A.get('_short_input_diagnostics')
    capital.check_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    if phase == 'selection':
        frozen_cache = {}
        baseline = None
        if mode:
            baseline_book, baseline_rules = baseline_long_book, base
            if snapshot.get('short_mode'):
                baseline_book, baseline_rules = rflow_shorts.build(
                    baseline_A, baseline_snapshot['panel'], baseline_long_book, base,
                    baseline_snapshot['short_mode'], max_daily=prior_limit)
            baseline, _ = simulate(baseline_A, baseline_book, baseline_rules, baseline_metadata, baseline_snapshot['end'])
            replayed, _ = measured_record(baseline_A, baseline_snapshot, baseline_picks,
                                          baseline_rules, baseline_book, baseline, legs, cfg)
            for year, expected in runtime['reference']['annual'].items():
                for key, value in expected.items():
                    actual = replayed['annual'][year][key]
                    if isinstance(value, float):
                        if actual is None or not math.isclose(actual, value, rel_tol=0, abs_tol=1e-6):
                            raise ValueError('current baseline replay differs: '+year+' '+key)
                    elif actual != value:
                        raise ValueError('current baseline replay differs: '+year+' '+key)
        record, risk_track = simulate(A, book, rules, metadata, snapshot['end'])
        measured, stats = measured_record(A, snapshot, picks, rules, book, record, legs, cfg, turnover_selection)
        if plan.get('credibility_checks'):
            from copy import deepcopy
            from studies.martin_luk import rflow_credibility
            from studies.trader_replication.rflow import scoring
            if scoring.accept_by_score(measured, runtime['reference'], cfg)['status'] == 'eligible':
                evidence = {'profiles': {'L2.8': {'candidate': deepcopy(measured),
                    'reference': runtime['reference']}},
                    'increment_without_top1': rflow_credibility.without_top(record, baseline)}
                for profile_name in ('L1', 'L2'):
                    trial_rules = capital.candidate_rules(rules, cfg['capital'], profile_name, 'weakest_first')
                    trial, _ = simulate(A, book, trial_rules, metadata, snapshot['end'])
                    trial_measured, _ = measured_record(A, snapshot, picks, trial_rules, book, trial, legs, cfg)
                    base_policy = capital.candidate_rules(baseline_rules, cfg['capital'], profile_name, 'weakest_first')
                    base_account, _ = simulate(baseline_A, baseline_book, base_policy, baseline_metadata, snapshot['end'])
                    base_measured, _ = measured_record(baseline_A, baseline_snapshot, baseline_picks,
                        base_policy, baseline_book, base_account, legs, cfg)
                    evidence['profiles'][profile_name] = {'candidate': trial_measured, 'reference': base_measured}
                measured['credibility'] = evidence
        if plan['line'] == 'trading':
            bench, bench_rules, bench_stats = bench_record(A, snapshot, change, legs, cfg)
            frozen_cache['trading'] = {'reference': bench, 'rules': bench_rules, 'behaviour_stats': bench_stats,
                                       'short_mode': mode}
        result = {'record': measured, 'reference': runtime['reference']}
        if baseline is not None:
            result['diagnostics'] = rflow_shorts.diagnostics(A, baseline, record)
            result['short_input_diagnostics'] = short_inputs
        with (Path(runtime['work'])/f'selection-account-{candidate}.json').open('x', encoding='utf-8') as stream:
            keys = ('long_risks', 'risk_defense', 'progressive_tier', 'gross') + (
                ('open',) if rules.persistent_watch or rules.historical_roster else ())
            detail = {key: risk_track[key] for key in keys if key in risk_track}
            if 'timing' in risk_track:
                detail['timing'] = asdict(risk_track['timing'])
            json.dump({'baseline': baseline, 'candidate': record, 'risk_track': detail},
                      stream, ensure_ascii=False, allow_nan=False)
        identity = runtime['round']+'_'+candidate
        changed = {{'trade': 'trading', 'allocate': 'conversion', 'selection': 'selection'}[section]
                   for section in change}
        changed.add('merge')
        result['components'] = {line: {'version': identity, 'status': 'frozen_component'} for line in changed}
        if plan['line'] in ('joint', 'trading'):
            result['line_references'] = {}
            if 'trading' in changed:
                if plan['line'] == 'joint':
                    bench, bench_rules, bench_stats = bench_record(A, snapshot, change, legs, cfg)
                result['line_references']['trading'] = bench
                frozen_cache['trading'] = {'reference': bench, 'rules': bench_rules, 'behaviour_stats': bench_stats,
                                           'short_mode': mode}
            if 'conversion' in changed:
                result['line_references']['conversion'] = result['record']
        for line in changed & {'conversion', 'merge'}:
            frozen_cache[line] = {'reference': measured, 'rules': D.clean(asdict(long_rules)), 'behaviour_stats': stats,
                                  'short_mode': mode}
        if 'selection' in changed and turnover_selection:
            selection_path = Path(runtime['work'])/f'selection-picks-{candidate}.json'
            with selection_path.open('rb') as stream:
                selection_hash = hashlib.file_digest(stream, 'sha256').hexdigest()
            frozen_cache['selection'] = {'reference': measured, 'rules': D.clean(asdict(long_rules)),
                                         'behaviour_stats': stats, 'selection_gate': gate,
                                         'selection_data': {'path': f"rounds/{runtime['round']}/work/{selection_path.name}",
                                                            'sha256': selection_hash}}
        for line, details in frozen_cache.items():
            stored_watch = (change.get('trade', {}).get('watch_retry', snapshot.get('trading_watch_retry'))
                            if line == 'trading' else watch)
            if stored_watch and stored_watch != 'off':
                details['watch_retry'] = stored_watch
            if short_limit != 1:
                details['short_daily_limit'] = short_limit
            if line in ('trading', 'conversion', 'merge') and overlay:
                details['entry_overlay'] = overlay
        result['frozen_cache'] = frozen_cache
        return result
    if phase != 'holdout':
        raise ValueError('unknown evaluation phase')
    annual = {}
    for name in ('L1', 'L2', 'L2.8'):
        policy = capital.candidate_rules(rules, cfg['capital'], name, 'weakest_first')
        record, track = simulate(A, book, policy, metadata, snapshot['end'])
        annual[name] = scorecard(A, record, policy, track, cfg, legs, snapshot['end'])
        with (Path(runtime['work'])/f'holdout-account-{name}.json').open('x', encoding='utf-8') as stream:
            json.dump({'record': record, 'rules': asdict(policy)}, stream, ensure_ascii=False, allow_nan=False)
    identity = runtime['round']+'_'+candidate
    components = {key: value for key, value in runtime['components'].items() if key != 'merge'}
    for section in change:
        components[{'trade': 'trading', 'allocate': 'conversion', 'selection': 'selection'}[section]] = identity
    version = {'version': runtime['version'], 'name': identity, 'role': '合并通过', 'components': components,
               'capital_profile': cfg['capital']['acceptance_profile'], 'scorecard': annual}
    return {'return': annual[cfg['capital']['acceptance_profile']][str(cfg['holdout']['year'])]['return'],
            'version_entry': version}
