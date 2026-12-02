"""One trader system on one market, as of the newest day of the data: the single implementation behind both the
comparison (frozen data) and live running (the trader-screens board on live data).

Besides the account it states intents, read from bars through that day alone and never sent anywhere:
`pending_orders` (what rests for the next session), each holding's stop in force and the exits and adds waiting for
the next open, and the exposure path.  Nothing here places an order (custody alone may).

run(system, market, mode) replays the registered configuration (systems.py) with the research engine from START to
the newest day and returns the account, the last `days` sessions' buys, sells and offered-but-not-taken entries,
and the open positions with their exit levels read straight from the engine (stop, armed trail and its line, next
partial, next add).  `check` compares the replay cut at the freeze day with the comparison report (frozen release,
same code): on live data the part up to the freeze day must not move.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.trader_replication.runner us [live|frozen] [system ...]
"""
from __future__ import annotations

from collections import defaultdict, deque
import json
import sys
from pathlib import Path

import numpy as np

from . import panels, study as ST, system as Y, systems as SY
from .twin_kit import FeatureCache, release

OUT = Path(__file__).resolve().parent / 'reports'
CACHE_BYTES = 240 << 20            # derived features kept per panel: under 1 GB a trader without recomputing much
WHY = {'stop': '跌破止损', 'gap_stop': '跳空跌破止损', 'trim': '按 R 分批', 'trail': '收盘跌破跟踪线',
       'signal': '信号离场', 'signal_trim': '信号分批', 'signal_trim2': '信号分批', 'day_trim': '到期分批',
       'stop_day0': '当天止损', 'time': '持有到期', 'no_follow': '没有延续',
       'trail_wide': '收盘跌破慢线', 'defence': '账户回撤防守离场', 'stale': '迟迟没走出来',
       'winner_trim': '赢家分批', 'margin_call': '保证金不足减仓'}
WHY_SHORT = {'stop': '涨破止损回补', 'gap_stop': '跳空涨破止损回补', 'trim': '按 R 回补一部分', 'trail': '收盘站上跟踪线回补',
             'stop_day0': '当天止损回补', 'time': '持有到期回补', 'no_follow': '没有延续回补',
             'target': '到达目标线回补'}


def bounded_history(days, values, until, window=60):
    """At most window + 1 observed closes through until; incomplete histories stay unavailable."""
    end = int(np.searchsorted(np.asarray(days, dtype=str), until, side='right'))
    start = max(0, end - window - 1)
    tail = np.asarray(values[start:end], dtype=float)
    if not len(tail) or not np.all(np.isfinite(tail) & (tail > 0)):
        return dict(days=[], values=[])
    return dict(days=[str(d) for d in days[start:end]], values=tail.tolist())


def years_until(curve, dates, until):
    """Calendar-year returns counting only days up to `until` (years the data covers up to then)."""
    out, prev = {}, 1.0
    for y in sorted({str(d)[:4] for d in dates if str(d) <= until}):
        idx = [i for i, d in enumerate(dates) if str(d)[:4] == y and str(d) <= until]
        out[y] = float(curve[idx[-1]] / prev - 1)
        prev = curve[idx[-1]]
    return out


def forward(curve, dates, trades, freeze):
    """After the freeze day: equity change from the freeze-day close, drawdown, trades opened after it."""
    k = int(np.searchsorted(dates, freeze, side='right')) - 1
    new = [t for t in trades if t['entry'] > freeze]
    if k < 0 or k >= len(dates) - 1:
        return dict(since=freeze, days=0, ret=0.0, maxdd=0.0, trades=len(new))
    seg = np.asarray(curve[k:])
    return dict(since=str(dates[k]), days=len(dates) - 1 - k, ret=float(seg[-1] / seg[0] - 1),
                maxdd=float(np.max(1 - seg / np.maximum.accumulate(seg))), trades=len(new))


def reference(system, market):
    """The comparison report's numbers for this system, when they were made with the same configuration and the
    same code (compare.code_digest); otherwise None (no reference: the check is 'missing', never 'passed')."""
    path = getattr(system, 'comparison', None) or OUT / 'compare.json'
    if not path.exists():
        return None
    from .compare import code_digest, config_digest
    rows = json.loads(path.read_text(encoding='utf-8'))
    # a renamed version (martin_luk -> martin_luk_r74) keeps its row under the trader's key; the config and code
    # digests below still have to match, so another version of the same trader cannot pass for it
    entry = rows.get(system.id) or rows.get(getattr(system, 'trader', '') or system.id, {})
    r = entry.get('markets', {}).get(market)
    trader_key = getattr(system, 'trader', '') or system.id
    config = SY.effective_config(system, market)
    pref_model = config.get('pref_model') if isinstance(config, dict) else None
    st_obj = None
    if hasattr(system, 'study'):
        try:
            st_obj = system.study
        except Exception:
            st_obj = None
    _, orig_mod, orig_root = SY.study_origin(st_obj)
    try:
        scoped = code_digest(trader_key, pref_model=pref_model, entry_module=orig_mod, root=orig_root)
    except ValueError:
        return None
    except TypeError:                                   # tests that patch code_digest with a 0-arg mock
        expected = {code_digest()}
    else:
        from . import compare as _cmp
        custom_pref = isinstance(pref_model, str) and pref_model and pref_model != 'v5_preference.json'
        custom_origin = (orig_mod not in (None, 'replicate')) or (
            orig_root is not None and orig_root.resolve() != _cmp.ROOT.resolve()
        )
        expected = {scoped} if (custom_pref or custom_origin) else {scoped, code_digest()}
    if not r or r['run']['config_digest'] != config_digest(config) \
            or r['run'].get('code_digest') not in expected:
        return None
    return r


def stage(t, e):
    """When an execution happened inside its day: 'open' (gap stop), 'intraday' (any entry filled before the close,
    at the open print or at its level later; stop, R partial, target, a same-day stop) or 'close'."""
    a = e['action']
    if a == 'entry':
        return 'intraday' if t.get('intraday') else 'close'
    if a == 'gap_stop':
        return 'open'
    return 'intraday' if a in ('stop', 'trim', 'target', 'stop_day0') else 'close'


def next_session_orders(st, cfg, A, rules, track, pending=True):
    """(orders, scope): the engine's reserved resting orders, else what the study lists for the next session
    (study.with_next_session); scope says whether it lists them and which setups are decided only in that session.
    pending=False lists nothing (the provisional pre-close panel's last bar is unfinished)."""
    if not pending:
        return [], dict(listed=False, source='provisional', conditional=[])
    if getattr(rules, 'resting', ''):
        # amount is in units of the replay's starting equity: the weight is the intent
        orders = [{k: v for k, v in x.items() if k != 'amount'} for x in track['pending_orders']]
        scope = dict(listed=True, source='engine', conditional=track.get('conditional_orders', []))
        if rotation := track.get('pending_rotation'):
            scope['rotation'] = rotation
        return orders, scope
    if not A:
        return [], dict(listed=False, source='study', conditional=[])
    ahead = ST.with_next_session(A)
    ahead['F']._c = FeatureCache(CACHE_BYTES)
    A.clear()                                   # one panel at a time: the last session's is not read again
    release()
    orders, conditional = st.next_orders(ahead, cfg)
    del ahead
    for x in orders:
        x.pop('rank', None)
        cap = min(rules.max_position, x.pop('cap', rules.max_position))
        if x['price'] and x['stop'] is not None:
            width = abs(x['price'] - x['stop']) / x['price']
            x['weight_max'] = float(min(cap, rules.risk / width)) if width > 0 else float(cap)
        else:
            x['weight_max'] = float(cap)
    return orders, dict(listed=True, source='study', conditional=conditional)


def run(system, market, mode=None, days=1, A=None, *, execution_audit=None, pending=None):
    """pending: list the study's orders for the next session (a second pass over the setups).  The default is yes,
    except on the provisional pre-close panel (trader_screens.intraday.shared): its last bar is unfinished and
    there is no time for it.  Everything else is reported either way."""
    trader_id = (getattr(system, 'trader', '') or getattr(system, 'id', '')).split('@')[0]
    with SY.source_only_trader(trader_id):
        return _run_impl(system, market, mode=mode, days=days, A=A, execution_audit=execution_audit, pending=pending)


def _run_impl(system, market, mode=None, days=1, A=None, *, execution_audit=None, pending=None):
    st, cfg = system.study, SY.effective_config(system, market)
    if pending is None:
        pending = not getattr(panels.load, 'provisional', False)
    owned = A is None                           # loaded here: its bars may be freed once the replay is reported
    A = dict(st.arrays(market, mode=mode)) if owned else A      # our own dict: a study may share the one it returns
    if owned and getattr(A.get('F'), '_c', None) is not None:
        kept, A['F']._c = A['F']._c, FeatureCache(CACHE_BYTES)      # bounded: only what is kept changes
        A['F'].p = {}                           # Feat holds its own float copies; the loaded panel can go
        for key in list(kept):
            A['F']._c[key] = kept.pop(key)
    trace = {}
    entries, rules, mask, pool = st.build(A, cfg, trace)
    skipped = trace.get('limit_up') or []
    del trace
    ema = st.ema_inputs(A, pool, rules)
    dates, codes = A['days'], [str(c) for c in A['codes']]
    T = len(dates) - 1
    options = {'execution_audit': execution_audit} if execution_audit is not None else {}
    track = dict(phases=[], positions=[], budgets=[], pending_orders=[], proof_adds=[])
    px = st.px(A)
    base_study = SY._unwrap_study(st)
    if pending and isinstance(base_study, ST.SetupStudy) and getattr(rules, 'resting', '') \
            and len(px['resting_orders']) == len(dates):
        ahead = ST.with_next_session(A)
        row, track['conditional_orders'] = base_study.next_orders(ahead, cfg, engine=True)
        del ahead
        px = dict(px, resting_orders=[*px['resting_orders'], row])
    curve, cdates, tr = Y.simulate(px, ema, rules, entries, SY.START, str(dates[T]), audit=True, track=track,
                                   **options)
    del px
    phases = defaultdict(deque)
    for x in track['phases']:
        phases[x['code'], x['entry'], x['day'], x['action']].append(x['phase'])
    standing = {(x['code'], x['entry']): x for x in track['positions']}

    def happened(t, e):
        seen = phases[t['code'], t['entry'], e['time'][:10], e['action']]
        return seen.popleft() if seen else stage(t, e)
    equity = float(curve[-1])
    di = {str(d): i for i, d in enumerate(cdates)}
    window = [str(d) for d in dates[max(T - days + 1, 0):T + 1]]
    col = {c: j for j, c in enumerate(codes)}

    def prev_eq(day):
        k = di[day]
        return float(curve[k - 1]) if k > 0 else 1.0

    buys, sells, opened = [], [], set()
    for t in tr:
        opened.add((t['code'], t['entry']))
        ex = t['executions']
        d0 = int(np.searchsorted(dates, t['entry']))
        t['intraday'] = t['kind'] in rules.intraday_kinds or not t['fill'] == A['close'][d0, col[t['code']]]
        if t['entry'] in window:
            buys.append(dict(code=t['code'], day=t['entry'], setup=t['kind'], side=t['side'], price=t['fill'],
                             stop=t['stop'], weight=ex[0]['shares'] * ex[0]['price'] / prev_eq(t['entry']),
                             stage=happened(t, ex[0])))
        for e in ex:
            if e['action'] in ('entry', 'end') or e['time'][:10] not in window:
                continue
            if e['action'] == 'add':
                buys.append(dict(code=t['code'], day=e['time'][:10], setup='加码', side=t['side'], price=e['price'],
                                 stop=None, stage=happened(t, e),
                                 weight=e['shares'] * e['price'] / prev_eq(e['time'][:10])))
                continue
            why = (WHY if t['side'] > 0 else WHY_SHORT).get(e['action'], e['action'])
            sells.append(dict(code=t['code'], day=e['time'][:10], why=why, side=t['side'], stage=happened(t, e),
                              price=e['price'], ret=t['side'] * (e['price'] / t['fill'] - 1),
                              full=e is [x for x in ex if x['action'] != 'end'][-1] and t['why'] != 'end'))
    wanted = []
    for day in window:
        d = int(np.searchsorted(dates, day))
        for e in sorted(entries[d], key=lambda e: e[0]):
            c = codes[e[1]]
            if (c, day) not in opened:
                wanted.append(dict(code=c, day=day, setup=e[5], side=int(e[2]), price=float(e[3]), stop=float(e[4])))
        for e in (skipped[d] if d < len(skipped) else []):      # A-share limit-up closes: not bought (shorts.py)
            wanted.append(dict(code=codes[e[1]], day=day, setup=e[5], side=int(e[2]), price=float(e[3]),
                               stop=float(e[4]), limit_up=True))
    holdings = []
    for t in (t for t in tr if t['why'] == 'end'):
        s, j = t['state'], col[t['code']]
        sd = t['side']
        sig2 = (dict(trim_signal2=rules.trim_signal2, trim_signal2_frac=rules.trim_signal2_frac)
                if sd > 0 and rules.trim_signal2 and not s.get('sig2_done') else {})
        seen = np.flatnonzero(np.isfinite(A['close'][:T + 1, j]))   # the engine's valuation: the last close it has
        close = float(A['close'][seen[-1], j]) if len(seen) else t['fill']
        trail_name = '' if s.get('stop_ema_only') else (
            rules.trail_after_trim if rules.trail_after_trim and s.get('trims') else s['trail'])    # as the engine
        now = standing.get((t['code'], t['entry']), {})
        shown = ''                              # close_trail needs no arming: it is in force from the first close
        if sd > 0 and isinstance(rules, Y.AccountRules) and (rules.close_trail or rules.close_trail_wide):
            shown = trail_name = now.get('close_line') or rules.close_trail
        line = ema.get(trail_name) if trail_name else None
        trail_active = bool(trail_name and (shown or s['armed'] or st.trail_always_active))
        trail_missing = trail_active and (line is None or not np.isfinite(line[T, j]))
        R = abs(t['fill'] - t['stop'])
        holdings.append(dict(code=t['code'], entry_day=t['entry'], setup=t['kind'], side=sd, fill=t['fill'],
                             close=close, close_day=str(dates[seen[-1]]) if len(seen) else t['entry'],
                             tradable=bool(np.isfinite(A['close'][T, j])), ret=sd * (close / t['fill'] - 1),
                             r_now=sd * (close - t['fill']) / R if R else None,
                             stop=s['stop'], trail=float(line[T, j]) if trail_active and not trail_missing else None,
                             trail_unavailable=trail_missing,
                             trail_name=trail_name, next_trim=s['next_trim'], trim_frac=s['trim_frac'],
                             next_add=s['next_add'], day_trim_pending=s['day_trim_pending'] and sd > 0,
                             trim_day=s['trim_day'], trim_day_frac=s['trim_day_frac'],
                             trim_day_profit=s['trim_day_profit'], next_target=s.get('next_target'),
                             target_name=s.get('target_name', ''), max_days=s.get('max_days', 0),
                             short_trim_day_pending=s.get('short_trim_day_pending', False),
                             short_trim_day=s.get('short_trim_day', 0), short_trim_day_frac=s.get('short_trim_day_frac', 0),
                             trim_signal=s.get('trim_signal', ''), trim_signal_frac=s.get('trim_signal_frac', 0),
                             breakeven=s.get('breakeven'),
                             stop_in_force=now.get('stop_in_force'), close_stop=now.get('close_stop'),
                             exit_pending=[dict(x, why=(WHY if sd > 0 else WHY_SHORT).get(x['why'], x['why']))
                                           for x in now.get('exit_pending', ())],
                             add_pending=bool(now.get('add_pending')),
                             **sig2, weight=s['shares'] * close / equity, days=int(T - int(np.searchsorted(dates, t['entry'])))))
    gate = st.market_gate(A, cfg)
    closed = [t for t in tr if t['why'] != 'end']
    wins = [t for t in closed if t['ret'] > 0]
    peak = np.maximum.accumulate(np.concatenate([[1.0], curve]))[1:]
    out = dict(id=system.id, name=system.name, version=system.version, status=system.status, label=system.label,
               style=getattr(system, 'style', ''), market=market, data=A.get('digest'), last_day=str(dates[T]), days=days,
               equity_history=bounded_history(cdates, curve, str(dates[T])),
               strategy=system.strategy, buys=buys, sells=sells, wanted=wanted, holdings=holdings,
               gate_today=None if gate is None else bool(gate[T]),
               account=dict(since=SY.START, ret=equity - 1, maxdd=float(np.max(1 - curve / peak)),
                            trades=len(closed), win=len(wins) / len(closed) if closed else None,
                            exposure=float(sum(h['weight'] for h in holdings)),
                            short_exposure=float(sum(h['weight'] for h in holdings if h['side'] < 0))),
               freeze=system.freeze, registered=getattr(system, 'registered', ''),
               forward=forward(curve, cdates, tr, system.freeze))
    gross = track.get('gross', [])
    ceilings = {x['day']: x for x in track['budgets']}
    out['exposure_path'] = [dict(day=day, gross=float(gross[di[day]]),
                                 **{k: ceilings[day][k] for k in ('state', 'entry_gross', 'add_gross', 'max_open',
                                                                  'max_new_all', 'index_gross') if day in ceilings})
                            for day in window if day in di and di[day] < len(gross)]
    if '' in ceilings:
        out['next_budget'] = {k: v for k, v in ceilings[''].items() if k != 'day'}
    if gross:
        out['account']['gross_today'] = float(gross[-1])
    ref = reference(system, market)
    if ref is None:
        out['check'] = dict(ok=None, status='missing')
    else:
        mine = years_until(curve, cdates, system.freeze)
        ok = all(abs(mine.get(y, np.nan) - v) < 1e-9 for y, v in ref['by_year'].items())
        out['check'] = dict(ok=ok, status='passed' if ok else 'failed', replay=mine, research=ref['by_year'])
    F, bars = A.get('F'), {}
    if pending and getattr(st, 'lists_orders', False) and getattr(F, 'c', None) is not None \
            and not cfg.get('common', {}).get('next_day'):
        bars = {k: A[k] for k in ('days', 'codes', 'market', 'F')}
        if 'benchmarks' in A:
            bars['benchmarks'] = A['benchmarks']
    if getattr(F, '_c', None) is not None:      # the decisions are made: room for the next session's row
        F._c.clear()
        if owned:
            F.p = {}
    if owned:
        A.clear()                               # with the arrays the build hung on it
    del A, F, entries, mask, pool, ema
    release()
    out['pending_orders'], out['pending_scope'] = next_session_orders(st, cfg, bars, rules, track, pending)
    if rules.rotate:
        out['rotations'] = [x for x in track.get('rotations', ()) if x['day'] in window]
    release()
    return out


def main(argv):
    """runner <market> [frozen|live] [id or id@era ...]: the board's systems on that market (every registered
    version when ids are given, e.g. martin_luk_r74), each through run() -- the same resolution as the board."""
    market = argv[1]
    mode = argv[2] if len(argv) > 2 else None
    names = argv[3:]
    for x in [SY.get(n) for n in names] if names else SY.board(market, versions=True):
        if market not in x.markets:
            continue
        r = run(x, market, mode)
        print(r['name'], r['label'], r['last_day'], f"account {r['account']['ret']:+.3f}",
              'buys', [b['code'] for b in r['buys']], 'sells', [s['code'] for s in r['sells']],
              'holdings', len(r['holdings']), 'check', r.get('check', {}).get('ok'), flush=True)


if __name__ == '__main__':
    main(sys.argv)
