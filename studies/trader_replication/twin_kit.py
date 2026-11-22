"""v5 digital-twin kit for traders on the shared stock engine (CF.Flanders and its subclasses: Minervini,
Qullamaggie, ...): the preference fit on the selection period, the real-trade funnel, the exposure breathing summary,
the same-panel causal prefix check and the one-time holdout run.  skills/trader-replication v5.1.

Each trader keeps one spec, studies/<id>/reports/v5_chosen.json:

    {"chosen_config": {...},                          # the configuration the board runs (systems.py)
     "fit": {"features": [...], "liquidity": ["to20", 20e6], "start": "2023-06-01", "end": "2025-12-31"},
     "legacy": ["r0b.json", null],                    # (report, short key) of the version it replaces
     "selection": ["2024-01-02", "2025-12-31"], "diagnostic_start": "2024-01-02"}

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.trader_replication.twin_kit fit <id>        # writes reports/v5_preference.json (panel cut at
                                                              # fit.end: no later row is read)
    TWIN_OUT=/tmp/x.json $PY -m studies.trader_replication.twin_kit select <id>   # selection-period replays
                                                              # (panel cut at its end)
    $PY -m studies.trader_replication.twin_kit final <id>      # once, after the config is frozen: 2026 frozen + live,
                                                              # HOLDOUT_LEDGER.jsonl, reports/v5_twin_summary.json
    $PY -m studies.trader_replication.twin_kit refresh <id>    # the same frozen spec recomputed (no ledger entry)
    $PY -m studies.trader_replication.twin_kit audit <id>      # engine gate + selection diagnosis (no 2026 look)

Every panel here is read with update=False: nothing is fetched.
"""
from __future__ import annotations

import gc
import hashlib
import importlib
import json
import os
import resource
import sys
import time
from pathlib import Path

import numpy as np

from studies import trader_data as TD
from studies.trader_replication import preference as P, study as ST, system as Y

ROOT = Path(__file__).resolve().parents[2]
START = '2024-01-02'
SELECTION_END = '2025-12-31'
FROZEN_END = '2026-10-16'
CUTS = ('2026-08-14', '2026-10-16')


def panel(market='us', mode='frozen', upto=None):
    """The A dict of studies.trader_replication.panels.arrays, read without any update (cached bars only)."""
    import os as _os
    from studies.trader_screens import screens as S
    p = TD.load(market, mode=mode, upto=upto, update=False)
    F = S.Feat(p, market)
    F.listing = _os.environ.get('TRADER_LISTING') == '1'
    A = dict(days=p['days'], codes=p['codes'], market=market, F=F,
             open=F.o, high=F.h, low=F.l, close=F.c, turnover=F.turnover, raw=F.raw, volume=F.v)
    A['to20'], A['adr'], A['has'], A['digest'] = F.to20, F.adr, np.isfinite(F.c), p['digest']
    return A


def study_of(trader):
    return importlib.import_module(f'studies.{trader}.replicate').STUDY


def spec_path(trader):
    return ROOT / 'studies' / trader / 'reports' / 'v5_chosen.json'


def spec(trader):
    return json.loads(spec_path(trader).read_text(encoding='utf-8'))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=float).encode()).hexdigest()


def rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


# ----- the trader's dated longs -----
def located(st, A, first, last, exact_only=False):
    """His dated (exact, or chart-matched) US longs with entry_date in [first, last] that are on the panel:
    [(trade, column, first window row, last window row, entry row)]."""
    from . import fidelity as Fi
    trades = [t for t in st.trades() if t.side == 'long' and t.dated and first <= t.entry_date <= last
              and (t.precision == 'exact' or not exact_only)]
    loc = Fi.locate(trades, A['days'], A['codes'], prefix=ST.PREFIX[A['market']], has=A['has'])[0]
    out = []
    for t, j, a, b in loc:
        d = int(np.searchsorted(A['days'], t.entry_date))
        if d < len(A['days']) and str(A['days'][d]) == t.entry_date:
            out.append((t, j, a, b, d))
    return out


# ----- preference -----
def fit(trader, write=True):
    """Fit UnimodalPreference on the panel cut at fit.end: positives are his dated longs entered in
    [fit.start, fit.end], measured on the session before entry; the reference rows are the other names of the
    research rank pool on those same sessions.  Threshold (pre-registered): pref_min = 0 when >= 75% of the
    positives score >= 0, else the largest multiple of 0.25 at or below the positives' 25th percentile."""
    sp = spec(trader)
    f = sp['fit']
    st = study_of(trader)
    A = panel('us', 'frozen', upto=f['end'])
    if str(A['days'][-1]) > f['end']:
        raise AssertionError('the fit panel reaches past fit.end')
    names = list(f['features'])
    cols = [st.feature(A, n) for n in names]
    loc = [x for x in located(st, A, f['start'], f['end']) if x[4] >= 1]
    rows = sorted({x[4] - 1 for x in loc})
    pos_set = {(x[4] - 1, x[1]) for x in loc}
    F = A['F']
    X, pos = [], []
    for r in rows:
        js = np.flatnonzero(F.rank_pool[r] | np.isin(np.arange(F.c.shape[1]), [j for (rr, j) in pos_set if rr == r]))
        X.append(np.stack([c[r, js] for c in cols], axis=1))
        pos.append(np.array([(r, j) in pos_set for j in js]))
    X, pos = np.concatenate(X), np.concatenate(pos)
    model = P.UnimodalPreference(liquidity=tuple(f['liquidity'])).fit(X, pos, names)
    s = P.score(X, model)
    ps = s[pos & np.isfinite(s)]
    share0 = float(np.mean(ps >= 0)) if len(ps) else 0.0
    thr = 0.0 if share0 >= .75 else float(np.floor(np.percentile(ps, 25) / .25) * .25)
    model['fit'] = dict(start=f['start'], end=f['end'], panel_last_day=str(A['days'][-1]), data=A['digest'],
                        trades=sorted(x[0].id for x in loc), sessions=len(rows),
                        below_liquidity=int(np.sum(pos & ~np.isfinite(s))),
                        threshold_rule='0 if >= 75% of positives score >= 0, else floor(P25 / 0.25) * 0.25',
                        pref_min=thr, pass_rate=P.pass_rate(s, pos, thr), pass_rate_at_0=share0)
    if write:
        path = st.reports / 'v5_preference.json'
        text = json.dumps(model, indent=1, sort_keys=True, ensure_ascii=False) + '\n'
        path.write_text(text, encoding='utf-8')
        print(trader, 'preference', path, len(text.encode()), 'bytes', json.dumps(model['fit']['pass_rate']),
              'pref_min', thr, 'positives', model['positives'], 'liquid-floor misses', model['fit']['below_liquidity'])
    return model


# ----- replay and measures -----
def replay(st, cfg, A, start, end, track=None):
    entries, rules, mask, pool = st.build(A, cfg)
    ema = st.ema_inputs(A, pool, rules)
    curve, dates, tr = Y.simulate(st.px(A), ema, rules, entries, start, end, audit=True, track=track)
    return dict(entries=entries, rules=rules, pool=pool, curve=np.asarray(curve), dates=[str(d) for d in dates],
                trades=tr)


def metrics(A, run, start, end):
    from .compare import metrics as M
    d0 = int(np.searchsorted(A['days'], start))
    d1 = int(np.searchsorted(A['days'], end, side='right'))
    days = A['days'][d0:d1]
    return M(run['curve'], days, run['trades'], run['entries'], d0, d1)


def funnel(st, cfg, A, run, loc):
    """Per dated long of his: in the kind pool on a day of his window (as of the prior close), an armed causal
    order (pattern known the night before), reserved (cfg orders), offered to the engine (triggered entries),
    bought by the account; plus the same-pool random expectation of 'bought'."""
    base = ST.lag(st.pool(A, cfg))
    v5 = A.get('v5', {})
    kinds = A.get('kind_pools', {})
    inpool = base.copy()
    for m in kinds.values():
        inpool |= m
    armed = np.zeros(base.shape, bool)
    for k, info in v5.items():
        armed |= info['armed']
    offered = {(d, e[1]) for d, lst in enumerate(run['entries']) for e in lst if e[2] > 0}
    bought_set = {(t['code'], t['entry']) for t in run['trades'] if t['side'] > 0}
    n_bought = np.zeros(len(A['days']))
    for t in run['trades']:
        if t['side'] > 0:
            n_bought[int(np.searchsorted(A['days'], t['entry']))] += 1
    size = np.maximum(inpool.sum(1), 1)
    rows, expect = [], 0.0
    for t, j, a, b, d in loc:
        w = range(a, b + 1)
        row = dict(id=t.id, ticker=t.ticker, day=t.entry_date, precision=t.precision,
                   pool=bool(any(inpool[x, j] for x in w)), armed=bool(any(armed[x, j] for x in w)),
                   offered=bool(any((x, j) in offered for x in w)),
                   bought=bool(any((str(A['codes'][j]), str(A['days'][x])) in bought_set for x in w)))
        rows.append(row)
        p_miss = 1.0
        for x in w:
            p_miss *= 1 - min(1.0, n_bought[x] / size[x]) if inpool[x, j] else 1.0
        expect += 1 - p_miss
    n = len(rows)
    count = {k: sum(r[k] for r in rows) for k in ('pool', 'armed', 'offered', 'bought')}
    return dict(n=n, **count, random_expect=round(expect, 2), rows=rows)


def exposure(track, dates, max_gross, start, end):
    from .exposure import summarize_exposure
    g = np.asarray(track.get('gross', []), float)
    idx = [i for i, d in enumerate(dates) if start <= d <= end]
    return summarize_exposure(g[idx] if len(g) == len(dates) else g, max_gross)


def gross_ceiling(g, max_gross, drift=.05):
    """Closing gross against the ceiling: entries and adds are sized inside max_gross (engine room), so a close
    above it comes from the positions' moves after their fills (above 1x a fall raises gross / equity); ok when no
    close is more than `drift` above it.  audit() checks the adds themselves."""
    g = g[np.isfinite(g)]
    above = g > max_gross + 1e-9
    return dict(max_gross=float(max_gross), max_close=float(g.max()) if len(g) else None,
                days_above=int(above.sum()), share_above=float(above.mean()) if len(g) else None,
                drift_allowed=drift, ok=bool(len(g) and g.max() <= max_gross * (1 + drift)))


def gross_by_year(track, dates):
    g = np.asarray(track.get('gross', []), float)
    out = {}
    for y in sorted({d[:4] for d in dates}):
        sel = np.array([d[:4] == y for d in dates])
        if len(g) == len(dates) and sel.any():
            out[y] = dict(median=float(np.median(g[sel])), p90=float(np.percentile(g[sel], 90)), max=float(g[sel].max()))
    return out


def prefix(st, cfg, mode, cut, end=None):
    """Same panel, two lengths: the replay on the panel cut at `cut` against the full panel's replay read up to
    `cut`: the largest equity difference over the common days and whether the trades closed by `cut` match."""
    A = panel('us', mode, upto=cut)
    short = replay(st, cfg, A, START, cut)
    del A
    gc.collect()
    A = panel('us', mode)
    full = replay(st, cfg, A, START, end or str(A['days'][-1]))
    del A
    gc.collect()
    k = len(short['curve'])
    diff = float(np.max(np.abs(short['curve'] - full['curve'][:k])))

    def closed(tr):
        return sorted((t['code'], t['entry'], t['exit'], round(t['ret'], 12)) for t in tr
                      if t['why'] != 'end' and t['exit'] <= cut)
    a, b = closed(short['trades']), closed(full['trades'])
    return dict(mode=mode, cut=cut, full_last=full['dates'][-1], max_equity_diff=diff, closed_trades=len(a),
                closed_equal=a == b, ok=diff == 0.0 and a == b)


def legacy(sp):
    """(study, configuration) of the registered version this twin replaces (systems.py, versions=True)."""
    from . import systems as SY
    x = SY.get(sp['legacy_id'])
    return x.study, x.config


def wrapped(trader):
    from .shorts import wrap
    return wrap(study_of(trader))


def summarize(name, A, run, start, end, loc, st, cfg, track=None):
    m = metrics(A, run, start, end)
    fn = funnel(st, cfg, A, run, loc)
    out = dict(name=name, period=[start, end], metrics={k: m[k] for k in (
        'total', 'by_year', 'maxdd', 'trades', 'per_year', 'win', 'payoff', 'avg_win', 'avg_loss', 'days_win',
        'days_loss', 'pnl_top10', 'stop_width', 'entry_weight', 'open_mean', 'candidates_day')},
        funnel={k: v for k, v in fn.items() if k != 'rows'}, funnel_rows=fn['rows'])
    if track is not None:
        out['exposure'] = exposure(track, run['dates'], run['rules'].max_gross, start, end)
        out['gross_by_year'] = gross_by_year(track, run['dates'])
    return out


def select(trader, configs=None):
    """Selection-period replays (panel cut at the selection end, so no later bar exists): the legacy version and
    the candidate(s); his dated longs of the selection period as the capture set."""
    sp = spec(trader)
    s0, s1 = sp['selection']
    A = panel('us', 'frozen', upto=s1)
    if str(A['days'][-1]) > s1:
        raise AssertionError('selection panel reaches past its end')
    out = {}
    cands = configs or {'v5': sp['chosen_config']}
    cands = {'legacy': legacy(sp), **{k: (wrapped(trader), v) for k, v in cands.items()}}
    for name, (st, cfg) in cands.items():
        for start in sorted({s0, sp.get('diagnostic_start', s0)}):
            t0 = time.time()
            track = {}
            A.pop('v5', None)
            run = replay(st, cfg, A, start, s1, track)
            loc = located(st, A, start, s1)
            r = summarize(name, A, run, start, s1, loc, st, cfg, track)
            r['seconds'] = round(time.time() - t0, 1)
            out[f'{name}@{start}'] = r
            mm = r['metrics']
            print(f"{trader} {name}@{start}: total {mm['total']:+.3f} years "
                  f"{ {y: round(v, 3) for y, v in mm['by_year'].items()} } trades {mm['trades']} win {mm['win']} "
                  f"payoff {mm['payoff']} days_win {mm['days_win']} maxdd {mm['maxdd']:.2f} funnel {r['funnel']} "
                  f"gross {r.get('exposure', {}).get('median')}/{r.get('exposure', {}).get('p90')}/"
                  f"{r.get('exposure', {}).get('max')} {r['seconds']}s rss {rss_mib():.0f}MiB", flush=True)
            gc.collect()
    return out


def final(trader, draws=50, record=True):
    """Once, after v5_chosen.json is frozen: the twin and the version it replaces on the frozen release
    (2024-01-02 .. 2026-10-16) and on the cached live panel (.. its last day); his dated longs of the selection
    period and of 2026 kept apart; the L1 control (gross 1.0x, no winner margin); the same-pool random-entry
    placebo; the same-panel causal prefix at CUTS; the manifest timing; HOLDOUT_LEDGER.jsonl; v5_twin_summary.json."""
    from . import systems as SY
    from .contract import holdout
    sp = spec(trader)
    cfg = sp['chosen_config']
    cdig = digest(cfg)
    x = SY.get(trader)
    if digest(x.config) != cdig:
        raise AssertionError('systems.py does not run v5_chosen.json')
    out = dict(trader=trader, version=x.version, config_digest=cdig, spec_rounds=sp.get('rounds', []),
               preference=json.loads((study_of(trader).reports / 'v5_preference.json').read_text(encoding='utf-8'))['fit'])
    s0, s1 = sp['selection']
    h0 = '2026-01-02'
    lst, lcfg = legacy(sp)
    st = x.study
    l1 = dict(cfg, rule_opts={**cfg['rule_opts'], 'max_gross': 1.0, 'winner_only_leverage': False})
    for mode in ('frozen', 'live'):
        t_load = time.time()
        A = panel('us', mode)
        load_s = time.time() - t_load
        end = str(A['days'][-1])
        res = {}
        for name, (stx, c) in (('v5', (st, cfg)), ('legacy', (lst, lcfg)), ('L1', (st, l1))):
            t0 = time.time()
            A.pop('v5', None)
            track = {}
            run = replay(stx, c, A, START, end, track)
            sec = time.time() - t0
            r = dict(seconds=round(sec, 2), panel_load_seconds=round(load_s, 2))
            for label, a, b in (('selection', s0, s1), ('holdout', h0, min(end, '2026-12-31'))):
                loc = located(stx, A, a, b)
                fn = funnel(stx, c, A, run, loc)
                r[f'capture_{label}'] = {k: v for k, v in fn.items() if k != 'rows'}
                r[f'capture_{label}_rows'] = fn['rows']
                loc_x = located(stx, A, a, b, exact_only=True)
                fx = funnel(stx, c, A, run, loc_x)
                r[f'capture_{label}_exact'] = {k: v for k, v in fx.items() if k != 'rows'}
            m = metrics(A, run, START, end)
            r['metrics'] = {k: m[k] for k in ('total', 'by_year', 'maxdd', 'trades', 'per_year', 'win', 'payoff',
                                              'avg_win', 'avg_loss', 'days_win', 'days_loss', 'pnl_top10',
                                              'stop_width', 'entry_weight', 'open_mean')}
            for label, a, b in (('2024', '2024-01-02', '2024-12-31'), ('2025', '2025-01-02', '2025-12-31'),
                                ('2026', h0, end)):
                sub = dict(run, trades=[t for t in run['trades'] if a <= t['entry'] <= b])
                cl = [t for t in sub['trades'] if t['why'] != 'end']
                ret = np.array([t['ret'] for t in cl]) if cl else np.zeros(0)
                win = ret > 0
                r.setdefault('years', {})[label] = dict(
                    ret=m['by_year'].get(label), trades=len(cl), win=float(win.mean()) if len(ret) else None,
                    payoff=float(ret[win].mean() / -ret[~win].mean()) if win.any() and (~win).any() else None,
                    days_win=float(np.mean([t['days'] for t, w in zip(cl, win) if w])) if win.any() else None,
                    days_loss=float(np.mean([t['days'] for t, w in zip(cl, win) if not w])) if (~win).any() else None)
            r['exposure'] = exposure(track, run['dates'], run['rules'].max_gross, START, end)
            r['exposure_2026'] = exposure(track, run['dates'], run['rules'].max_gross, h0, end)
            r['gross_by_year'] = gross_by_year(track, run['dates'])
            g = np.asarray(track.get('gross', []), float)
            r['gross_ceiling'] = gross_ceiling(g, run['rules'].max_gross)
            diag = sp.get('diagnostic_start', s0)
            if mode == 'frozen' and diag < START:      # his dated longs before the board's start (own replay)
                A.pop('v5', None)
                drun = replay(stx, c, A, diag, s1)
                fn = funnel(stx, c, A, drun, located(stx, A, diag, s1))
                r['capture_diagnostic'] = dict(start=diag, end=s1, **{k: v for k, v in fn.items() if k != 'rows'})
                r['capture_diagnostic_rows'] = fn['rows']
                del drun
            if mode == 'frozen' and name in ('v5', 'legacy') and draws:
                t1 = time.time()
                pool = run['pool']
                ema = stx.ema_inputs(A, pool, run['rules'])
                r['placebo'] = Y.placebo_rank(stx.px(A), ema, run['rules'], run['entries'], START, end, pool,
                                              draws=draws, seed=1)
                r['placebo']['draws'] = draws
                r['placebo']['seconds'] = round(time.time() - t1, 1)
            res[name] = r
            mm = r['metrics']
            print(trader, mode, name, f"total {mm['total']:+.3f}", {k: round(v, 3) for k, v in mm['by_year'].items()},
                  'win', mm['win'], 'sel', r['capture_selection'], 'hold', r['capture_holdout'],
                  'gross', r['exposure'].get('median'), r['exposure'].get('p90'), r['exposure'].get('max'),
                  'placebo', r.get('placebo', {}).get('rank'), f'{sec:.1f}s', flush=True)
            del run
            gc.collect()
        out[mode] = dict(last_day=end, data=A['digest'], **res)
        del A
        gc.collect()
    out['prefix'] = [prefix(st, cfg, 'live', cut) for cut in CUTS]
    out['timing_problems'] = x.manifest('us', (START, out['live']['last_day']), 'live').timing.problems()
    out['rss_mib'] = rss_mib()
    print(trader, 'prefix', out['prefix'], 'timing', out['timing_problems'], flush=True)
    if record:
        led = holdout.Ledger(trader)
        if led.entries():       # the 2026 dates were replayed under an earlier configuration of this twin already
            by = 'claude batch A1c'
            note = (f'v5.2 boundary fix (A1c), config {cdig[:16]} unchanged: a buy-stop triggers at >= its pivot or '
                    f'trigger (this also enters the sig_all add signal) and an open_first short limit fills at an open at '
                    f'or above it; checked on the selection period (<= {SELECTION_END}) before this run; 2026 had been '
                    f'replayed under earlier versions of this ledger, so this is a historical review, not a first validation')
        else:
            by = 'claude batch A1'
            note = (f'v5 {x.version} config {cdig[:16]} written before any 2026 replay; the 2026 dates were shown '
                    f'before by the earlier board version ({sp["legacy_id"]}), so this is not a first validation')
        led.record(h0, out['frozen']['last_day'], 'historical_review', by, 'trader-data-v1', note)
        led.record('2026-10-19', out['live']['last_day'], 'historical_review', by, 'trader-data-v1+live', note)
    path = study_of(trader).reports / 'v5_twin_summary.json'
    path.write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')
    return out


def audit(trader):
    """On the frozen spec, without a new look at 2026 results: the engineering gate (gate.check_fills,
    check_lookahead, check_win against the trader's own ceiling) on the frozen release; every close add made on a
    day whose close gross is inside max_gross; and the selection-period diagnosis (panel cut at the selection end)
    of where his dated longs stop: per trade the engine's reason, the nightly armed breadth before the reservation
    (armed_per_night: "每晚预留前武装数", not orders: at most cfg orders of them are reserved) and his names' rank.
    Stored in reports/v5_twin_summary.json under 'gate' and 'diagnosis'."""
    from collections import Counter
    from . import gate as G, systems as SY
    sp = spec(trader)
    cfg = sp['chosen_config']
    path = study_of(trader).reports / 'v5_twin_summary.json'
    summary = json.loads(path.read_text(encoding='utf-8'))
    if summary['config_digest'] != digest(cfg):
        raise SystemExit('the spec changed since its final run')
    st = SY.get(trader).study
    A = panel('us', 'frozen')
    track = {}
    run = replay(st, cfg, A, START, FROZEN_END, track)
    g = np.asarray(track['gross'], float)
    di = {d: i for i, d in enumerate(run['dates'])}
    adds = [(t['code'], e['time'][:10]) for t in run['trades'] for e in t['executions'] if e['action'] == 'add']
    over = [a for a in adds if g[di[a[1]]] > run['rules'].max_gross + 1e-9]
    gate = dict(fills=G.check_fills(A, run['trades']),
                win_rate=G.check_win(run['trades'], G.max_win_for(trader)),
                adds=dict(n=len(adds), on_days_closing_above_cap=len(over), examples=over[:5]))
    gate['fills'] = {k: v for k, v in gate['fills'].items() if k != 'bad'} | {'bad': gate['fills']['bad'][:3]}
    del run, track, g
    gc.collect()
    cuts = []                                    # one cut at a time, the full replay freed first (4 GB host)
    for cut in G.CUTS:
        cuts += G.check_lookahead(st, cfg, 'us', full=A, cuts=(cut,))['cuts']
        A.pop('v5', None)
        gc.collect()
    gate['lookahead'] = dict(ok=all(c['ok'] for c in cuts), cuts=cuts)
    del A
    gc.collect()
    s0, s1 = sp['selection']
    start = min(s0, sp.get('diagnostic_start', s0))
    A = panel('us', 'frozen', upto=s1)
    track = {'entry_attempts': [], 'compact_attempts': True}
    run = replay(st, cfg, A, start, s1, track)
    loc = located(st, A, start, s1)
    prio = st.priority(A, cfg)
    armed = np.zeros(prio.shape, bool)
    for k, info in A['v5'].items():
        if info['pivot'] is not None:
            armed |= info['armed']
    F = A['F']
    p = cfg.get('pool', {})
    with np.errstate(invalid='ignore'):
        why_out = dict(turnover=ST.lag(F.to20 < p.get('turnover', 20e6)), price=ST.lag(F.raw < p.get('price', 5.0)),
                       adr=ST.lag(F.adr < p.get('adr', 3.0)), above50=ST.lag(F.c <= F.sma(50)) if p.get('above50', True)
                       else np.zeros(prio.shape, bool), pref=ST.lag(~(st.pref_raw(A, cfg) >= cfg.get('pref_min', -np.inf))))
    pool = ST.lag(st.pool(A, cfg))
    by_key = {}
    for a in track['entry_attempts']:
        by_key.setdefault((a['code'], a['day']), []).append(a['reason'])
    rows, reasons = [], Counter()
    for t, j, a, b, d in loc:
        code = str(A['codes'][j])
        days = [str(A['days'][x]) for x in range(a, b + 1)]
        engine = sorted({r for day in days for r in by_key.get((code, day), [])})
        ranks = []
        for x in range(a, b + 1):
            if armed[x, j]:
                js = np.flatnonzero(armed[x])
                pr = np.where(np.isfinite(prio[x, js]), prio[x, js], np.inf)
                ranks.append(int(np.sum(pr < prio[x, j])) + 1)
        stage = ('bought' if 'filled' in engine else 'engine:' + '/'.join(engine) if engine
                 else 'armed_not_reserved' if ranks else 'pool_no_pattern' if any(pool[x, j] for x in range(a, b + 1))
                 else 'out_of_pool:' + '/'.join(k for k, m in why_out.items() if any(m[x, j] for x in range(a, b + 1))))
        reasons[stage.split(':')[0] if stage.startswith('out_of_pool') else stage] += 1
        rows.append(dict(id=t.id, ticker=t.ticker, day=t.entry_date, stage=stage, best_rank=min(ranks) if ranks else None))
    breadth = armed[int(np.searchsorted(A['days'], start)):].sum(1)
    summary['gate'] = gate
    summary['diagnosis'] = dict(start=start, end=s1, n=len(rows), stages=dict(reasons),
                                reserved_per_night_max=cfg.get('orders'),
                                armed_per_night=dict(median=float(np.median(breadth)), p90=float(np.percentile(breadth, 90))),
                                engine_reasons=dict(Counter(a['reason'] for a in track['entry_attempts'])), rows=rows)
    path.write_text(json.dumps(summary, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')
    print(trader, 'gate', {k: v.get('ok') for k, v in gate.items() if isinstance(v, dict)}, gate['adds'],
          gate['win_rate'], 'diagnosis', dict(reasons), '每晚预留前武装数', summary['diagnosis']['armed_per_night'],
          f"每晚最多预留 {cfg['orders']} 只" if cfg.get('orders') else '不限预留', flush=True)
    for r in rows:
        print('  ', r, flush=True)
    return summary


def main(argv):
    cmd, trader = argv[1], argv[2]
    if cmd == 'fit':
        fit(trader)
    elif cmd == 'select':
        res = select(trader)
        out = os.environ.get('TWIN_OUT')
        if not out:
            raise SystemExit('set TWIN_OUT to the file for the selection replays (kept out of the repository)')
        path = Path(out)
        path.write_text(json.dumps(res, indent=1, default=float, ensure_ascii=False), encoding='utf-8')
    elif cmd == 'final':
        final(trader)
    elif cmd == 'audit':
        audit(trader)
    elif cmd == 'refresh':                       # the same frozen spec recomputed (no new ledger entry)
        if digest(spec(trader)['chosen_config']) != json.loads(
                (study_of(trader).reports / 'v5_twin_summary.json').read_text(encoding='utf-8'))['config_digest']:
            raise SystemExit('the spec changed since its final run: that is a new look, not a refresh')
        final(trader, record=False)
    else:
        raise SystemExit(f'unknown command {cmd}')


if __name__ == '__main__':
    main(sys.argv)
