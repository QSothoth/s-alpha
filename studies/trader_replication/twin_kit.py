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
    $PY -m studies.trader_replication.twin_kit diagnose <id>   # selection period: engine checks, pools, where his
                                                              # dated longs stop (nothing written)
    $PY -m studies.trader_replication.twin_kit final <id> [frozen|live|prefix]
                                                              # once, after the config is frozen: 2026 frozen + live,
                                                              # HOLDOUT_LEDGER.jsonl, reports/v5_twin_summary.json
                                                              # (the stages may run as three commands, in that order)
    $PY -m studies.trader_replication.twin_kit refresh <id>    # the same frozen spec recomputed (no ledger entry)
    $PY -m studies.trader_replication.twin_kit audit <id>      # engine gate + selection diagnosis (no 2026 look)

Every panel here is read with update=False: nothing is fetched.

Memory (paseo.service throttles at 1.8 GB for everything in it): one panel at a time; a panel's derived-feature
cache is bounded (least recently used out, recomputed when read again) and dropped as soon as a build's decisions
are made, before the account is simulated.  The values are the same: only what is kept changes.
"""
from __future__ import annotations

import ctypes
import gc
import hashlib
import json
import os
import resource
import sys
import time
from pathlib import Path

import numpy as np

from studies import trader_data as TD
from studies.trader_replication import preference as P, study as ST, system as Y, systems as SY

ROOT = Path(__file__).resolve().parents[2]
START = '2024-01-02'
SELECTION_END = '2025-12-31'
FROZEN_END = '2026-10-16'
CUTS = ('2026-08-14', '2026-10-16')
STAGES = ('frozen', 'live', 'prefix')      # of final()
CACHE_BYTES = 110 << 20                   # derived features kept per panel
COSTLY = ('v5_pref', 'high52_or_listing', 'low52_or_listing')      # the slowest to compute again: out last
_BOUNDED_FIT = False                      # set only inside fit(): load pre-adjustment bounded dataset through upto


class FeatureCache(dict):
    """Feat's cache of derived arrays, least recently used out past `limit` bytes (an array under two keys counts
    once), the COSTLY ones only when nothing else is left.  Every value is a function of its key and the panel's
    bars, so a dropped one is only computed again."""

    def __init__(self, limit=CACHE_BYTES):
        super().__init__()
        self.limit = limit

    def __getitem__(self, key):
        value = super().pop(key)
        super().__setitem__(key, value)
        return value

    def __setitem__(self, key, value):
        super().pop(key, None)
        super().__setitem__(key, value)
        while len(self) > 1 and sum({id(v): getattr(v, 'nbytes', 0) for v in self.values()}.values()) > self.limit:
            others = [k for k in self if k != key]
            cheap = [k for k in others if (k[0] if isinstance(k, tuple) else k) not in COSTLY]
            super().pop((cheap or others)[0])


def libc():
    try:
        out = ctypes.CDLL(None)
        return out if hasattr(out, 'malloc_trim') else None
    except (OSError, TypeError):
        return None


def tune_malloc():
    """glibc: give each large array its own mapping, so a freed one leaves the process."""
    c = libc()
    if c is not None:
        c.mallopt(-3, 8 << 20)            # M_MMAP_THRESHOLD: a panel of floats (~27 MB), not one of booleans (~3 MB)


def release(A=None):
    """Drop a panel's derived-feature cache (recomputed when read again) and return freed memory to the system."""
    if A is not None:
        A['F']._c.clear()
    gc.collect()
    c = libc()
    if c is not None:
        c.malloc_trim(0)


def panel(market='us', mode='frozen', upto=None):
    """The A dict of studies.trader_replication.panels.arrays, read without any update (cached bars only)."""
    import os as _os
    from studies.trader_screens import screens as S
    if _BOUNDED_FIT and TD.resolve_mode(mode) == 'frozen' and upto is not None:
        p = TD.frozen(market, end=upto).panel()
    else:
        p = TD.load(market, mode=mode, upto=upto, update=False)
    F = S.Feat(p, market)
    F.p, F._c = {}, FeatureCache()        # Feat keeps its own copies of the bars: the raw panel arrays can go
    F.listing = _os.environ.get('TRADER_LISTING') == '1'
    b_mode = 'frozen' if (_BOUNDED_FIT and TD.resolve_mode(mode) == 'frozen' and upto is not None) else TD.resolve_mode(mode)
    A = dict(days=p['days'], codes=p['codes'], market=market, mode=b_mode, F=F,
             open=F.o, high=F.h, low=F.l, close=F.c, turnover=F.turnover, raw=F.raw, volume=F.v)
    A['to20'], A['adr'], A['has'], A['digest'] = F.to20, F.adr, np.isfinite(F.c), p['digest']
    if market == 'us':
        if TD.benchmarks.BENCHMARKS.is_dir():
            end_day = str(A['days'][-1]) if len(A['days']) else None
            A['benchmarks'], A['benchmarks_digest'] = TD.load_benchmarks(A['days'], mode=b_mode, end=end_day)
        else:
            A['benchmarks_missing'] = str(TD.benchmarks.BENCHMARKS)
    return A


def study_of(trader):
    return SY.load_study(trader)


def spec_path(trader):
    return P.safe_subpath(ROOT, 'studies', trader, 'reports', 'v5_chosen.json')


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
    """Fit UnimodalPreference on the bounded dataset cut at fit.end before forward adjustment: positives are his dated
    longs entered in [fit.start, fit.end], measured on the session before entry; the reference rows are the other names
    of the research rank pool on those same sessions.  Threshold (pre-registered): pref_min = 0 when >= 75% of the
    positives score >= 0, else the largest multiple of 0.25 at or below the positives' 25th percentile."""
    with SY.source_only_trader(trader):
        return _fit_impl(trader, write=write)


def _fit_impl(trader, write=True):
    global _BOUNDED_FIT
    sp = spec(trader)
    f = sp['fit']
    sel = sp.get('selection')
    if isinstance(sel, list) and len(sel) == 2 and f['end'] > sel[1]:
        raise ValueError(f'{trader}: fit.end ({f["end"]}) extends past selection end ({sel[1]})')
    st = study_of(trader)
    pref_name = sp.get('chosen_config', {}).get('pref_model')
    target_name = pref_name if isinstance(pref_name, str) and pref_name else 'v5_preference.json'
    target = P.resolve_pref_path(st.reports, target_name) if write else None
    prev_bounded, _BOUNDED_FIT = _BOUNDED_FIT, True
    try:
        A = panel('us', 'frozen', upto=f['end'])
    finally:
        _BOUNDED_FIT = prev_bounded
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
    liq = tuple(f['liquidity']) if f.get('liquidity') else None
    if f.get('mode') == 'rank_logistic':
        model = P.RankLogisticPreference(
            penalty=float(f.get('penalty', 0.05)),
            n_knots=int(f.get('n_knots', 41)),
            stage_columns=tuple(f.get('stage_columns', ())),
            stage_interactions=bool(f.get('stage_interactions', False)),
            nb_features=tuple(f.get('nb_features', ())),
            nb_unimodal=bool(f.get('nb_unimodal', True)),
            nb_smoothing=float(f.get('nb_smoothing', 1.0)),
            liquidity=liq,
        ).fit(X, pos, names)
    else:
        model = P.UnimodalPreference(liquidity=liq).fit(X, pos, names)
    s = P.score(X, model)
    ps = s[pos & np.isfinite(s)]
    share0 = float(np.mean(ps >= 0)) if len(ps) else 0.0
    thr = 0.0 if share0 >= .75 else float(np.floor(np.percentile(ps, 25) / .25) * .25)
    model['fit'] = dict(start=f['start'], end=f['end'], panel_last_day=str(A['days'][-1]), data=A['digest'],
                        bounded=True, trades=sorted(x[0].id for x in loc), sessions=len(rows),
                        below_liquidity=int(np.sum(pos & ~np.isfinite(s))),
                        threshold_rule='0 if >= 75% of positives score >= 0, else floor(P25 / 0.25) * 0.25',
                        pref_min=thr, pass_rate=P.pass_rate(s, pos, thr), pass_rate_at_0=share0)
    if write:
        text = json.dumps(model, indent=1, sort_keys=True, ensure_ascii=False) + '\n'
        target.write_text(text, encoding='utf-8')
        print(trader, 'preference', target, len(text.encode()), 'bytes', json.dumps(model['fit']['pass_rate']),
              'pref_min', thr, 'positives', model['positives'], 'liquid-floor misses', model['fit']['below_liquidity'])
    return model


# ----- replay and measures -----
def replay(st, cfg, A, start, end, track=None):
    tid = getattr(st, 'id', '') or getattr(getattr(st, 'base', None), 'id', '')
    origin_root = SY.study_origin_root(st)
    with SY.source_only_trader(tid, root=origin_root):
        st = SY.ensure_fresh_study(st)
        entries, rules, mask, pool = st.build(A, cfg)
        ema = st.ema_inputs(A, pool, rules)
        px = st.px(A)
        release(A)                               # the decisions are made
        curve, dates, tr = Y.simulate(px, ema, rules, entries, start, end, audit=True, track=track)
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
    for k, m in kinds.items():
        if not k.startswith('s_'):               # his longs: a short's own pool is not where a long can come from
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


def prefix(st, cfg, mode, cuts, end=None):
    """Same panel, two lengths: the replay on the panel cut at each of `cuts` against the full panel's replay read
    up to that cut: the largest equity difference over the common days and whether the trades closed by it match."""
    def account(upto, last=None):
        A = panel('us', mode, upto=upto)
        run = replay(st, cfg, A, START, last or str(A['days'][-1]))
        return {k: run[k] for k in ('curve', 'dates', 'trades')}

    def closed(tr, cut):
        return sorted((t['code'], t['entry'], t['exit'], round(t['ret'], 12)) for t in tr
                      if t['why'] != 'end' and t['exit'] <= cut)

    shorts = {}
    for cut in cuts:
        shorts[cut] = account(cut, cut)
        release()
    full = account(None, end)
    release()
    out = []
    for cut, short in shorts.items():
        k = len(short['curve'])
        diff = float(np.max(np.abs(short['curve'] - full['curve'][:k])))
        a, b = closed(short['trades'], cut), closed(full['trades'], cut)
        out.append(dict(mode=mode, cut=cut, full_last=full['dates'][-1], max_equity_diff=diff, closed_trades=len(a),
                        closed_equal=a == b, ok=diff == 0.0 and a == b))
    return out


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
    out = {}
    cands = configs or {'v5': sp['chosen_config']}
    cands = {'legacy': legacy(sp), **{k: (wrapped(trader), v) for k, v in cands.items()}}
    for name, (st, cfg) in cands.items():
        for start in sorted({s0, sp.get('diagnostic_start', s0)}):
            t0 = time.time()
            A = panel('us', 'frozen', upto=s1)
            if str(A['days'][-1]) > s1:
                raise AssertionError('selection panel reaches past its end')
            track = {}
            run = replay(st, cfg, A, start, s1, track)
            loc = located(st, A, start, s1)
            r = summarize(name, A, run, start, s1, loc, st, cfg, track)
            r['sides'] = by_side(run['trades'])
            r['seconds'] = round(time.time() - t0, 1)
            out[f'{name}@{start}'] = r
            mm = r['metrics']
            print(f"{trader} {name}@{start}: total {mm['total']:+.3f} years "
                  f"{ {y: round(v, 3) for y, v in mm['by_year'].items()} } trades {mm['trades']} win {mm['win']} "
                  f"payoff {mm['payoff']} avg {mm['avg_win']}/{mm['avg_loss']} days {mm['days_win']}/{mm['days_loss']} "
                  f"open {mm['open_mean']} top10 {mm['pnl_top10']} maxdd {mm['maxdd']:.2f} sides {r['sides']} "
                  f"funnel {r['funnel']} gross {r.get('exposure', {}).get('median')}/{r.get('exposure', {}).get('p90')}/"
                  f"{r.get('exposure', {}).get('max')} {r['seconds']}s rss {rss_mib():.0f}MiB", flush=True)
            del A, run
            release()
    return out


def by_side(trades):
    out = {}
    for side, name in ((1, 'long'), (-1, 'short')):
        tr = [t for t in trades if t['side'] == side]
        out[name] = dict(trades=sum(t['why'] != 'end' for t in tr), open_at_end=sum(t['why'] == 'end' for t in tr),
                         pnl=float(sum(t['pnl'] for t in tr)))
    return out


def year_row(m, trades, a, b, label):
    cl = [t for t in trades if a <= t['entry'] <= b and t['why'] != 'end']
    ret = np.array([t['ret'] for t in cl]) if cl else np.zeros(0)
    win = ret > 0
    return dict(ret=m['by_year'].get(label), trades=len(cl), win=float(win.mean()) if len(ret) else None,
                payoff=float(ret[win].mean() / -ret[~win].mean()) if win.any() and (~win).any() else None,
                avg_win=float(ret[win].mean()) if win.any() else None,
                avg_loss=float(ret[~win].mean()) if (~win).any() else None,
                days_win=float(np.mean([t['days'] for t, w in zip(cl, win) if w])) if win.any() else None,
                days_loss=float(np.mean([t['days'] for t, w in zip(cl, win) if not w])) if (~win).any() else None)


def board_replay(sp, mode, name, stx, c, draws):
    """One version on a panel of its own, 2024-01-02 to the panel's last day: what final() keeps of it."""
    t_load = time.time()
    A = panel('us', mode)
    load_s = time.time() - t_load
    end = str(A['days'][-1])
    s0, s1 = sp['selection']
    h0 = '2026-01-02'
    t0 = time.time()
    track = {}
    run = replay(stx, c, A, START, end, track)
    sec = time.time() - t0
    r = dict(seconds=round(sec, 2), panel_load_seconds=round(load_s, 2))
    for label, a, b in (('selection', s0, s1), ('holdout', h0, min(end, '2026-12-31'))):
        for suffix, exact in (('', False), ('_exact', True)):
            fn = funnel(stx, c, A, run, located(stx, A, a, b, exact_only=exact))
            r[f'capture_{label}{suffix}'] = {k: v for k, v in fn.items() if k != 'rows'}
            if not exact:
                r[f'capture_{label}_rows'] = fn['rows']
    m = metrics(A, run, START, end)
    r['metrics'] = {k: m[k] for k in ('total', 'by_year', 'maxdd', 'trades', 'per_year', 'win', 'payoff',
                                      'avg_win', 'avg_loss', 'days_win', 'days_loss', 'pnl_top10',
                                      'stop_width', 'entry_weight', 'open_mean')}
    r['years'] = {label: year_row(m, run['trades'], a, b, label) for label, a, b in (
        ('2024', '2024-01-02', '2024-12-31'), ('2025', '2025-01-02', '2025-12-31'), ('2026', h0, end))}
    r['sides'] = by_side(run['trades'])
    max_gross = run['rules'].max_gross
    r['exposure'] = exposure(track, run['dates'], max_gross, START, end)
    r['exposure_2026'] = exposure(track, run['dates'], max_gross, h0, end)
    r['gross_by_year'] = gross_by_year(track, run['dates'])
    r['gross_ceiling'] = gross_ceiling(np.asarray(track.get('gross', []), float), max_gross)
    if mode == 'frozen' and name in ('v5', 'legacy') and draws:
        t1 = time.time()
        pool = run['pool']
        ema = stx.ema_inputs(A, pool, run['rules'])
        px = stx.px(A)
        release(A)
        r['placebo'] = Y.placebo_rank(px, ema, run['rules'], run['entries'], START, end, pool, draws=draws, seed=1)
        r['placebo']['draws'] = draws
        r['placebo']['seconds'] = round(time.time() - t1, 1)
        del pool, ema, px
    info = dict(last_day=end, data=A['digest'])
    del run, A
    release()
    diag = sp.get('diagnostic_start', s0)
    if mode == 'frozen' and diag < START:         # his dated longs before the board's start (own replay, on a panel
        A = panel('us', mode, upto=s1)            # of its own, cut at the selection end)
        drun = replay(stx, c, A, diag, s1)
        fn = funnel(stx, c, A, drun, located(stx, A, diag, s1))
        dm = metrics(A, drun, diag, s1)
        r['capture_diagnostic'] = dict(start=diag, end=s1, **{k: v for k, v in fn.items() if k != 'rows'})
        r['capture_diagnostic_rows'] = fn['rows']
        r['diagnostic_years'] = {y: year_row(dm, drun['trades'], f'{y}-01-01', f'{y}-12-31', y)
                                 for y in sorted(dm['by_year'])}
        del drun, A
    out = dict(info, row=r)
    print(sp['trader'], mode, name, f"total {m['total']:+.3f}", {k: round(v, 3) for k, v in m['by_year'].items()},
          'win', m['win'], 'sel', r['capture_selection'], 'hold', r['capture_holdout'],
          'gross', r['exposure'].get('median'), r['exposure'].get('p90'), r['exposure'].get('max'),
          'placebo', r.get('placebo', {}).get('rank'), f'{sec:.1f}s rss {rss_mib():.0f}MiB', flush=True)
    release()
    return out


def pref_meta(reports_dir, cfg):
    """Return (pref_digest, pref_info) for cfg['pref_model'], strictly inside non-symlinked reports_dir."""
    import hashlib
    pref_name = cfg.get('pref_model') if isinstance(cfg, dict) else None
    if not pref_name:
        return None, None
    if isinstance(pref_name, dict):
        raw = json.dumps(pref_name, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
        model = pref_name
    else:
        ppath = P.resolve_pref_path(reports_dir, pref_name)
        raw = ppath.read_bytes()
        model = json.loads(raw.decode('utf-8'))
    pdig = hashlib.sha256(raw).hexdigest()
    info = (dict(mode='quote_intervals', declaration=model.get('declaration'), columns=model.get('columns'))
            if model.get('mode') == 'quote_intervals' else model.get('fit'))
    return pdig, info


def summary_matches(out, reports_dir, sp):
    """True iff an existing v5_twin_summary.json matches chosen_config, every era config, and every preference JSON."""
    cfg = sp['chosen_config']
    if out.get('config_digest') != digest(cfg):
        return False
    pdig, _ = pref_meta(reports_dir, cfg)
    if out.get('pref_digest') != pdig:
        return False
    era_cfgs = {k: digest(c) for k, c in sp.get('eras', {}).items() if isinstance(c, dict)}
    if era_cfgs != (out.get('era_config_digests') or {}):
        return False
    era_digs = {k: pref_meta(reports_dir, c)[0] for k, c in sp.get('eras', {}).items()
                if isinstance(c, dict) and c.get('pref_model')}
    if era_digs != (out.get('era_pref_digests') or {}):
        return False
    return True


def log_look(trader, sp, version, cdig, start, end, tag, *, pdig=None):
    """The ledger line of a look at 2026, written before the replay that makes it; a configuration looks once at
    each range (final), later recomputations of the same configuration are `refresh`."""
    from .contract import holdout
    led = holdout.Ledger(trader)
    rows = led.entries()
    base_key = f'config {cdig[:16]}'
    key = base_key + (f' pref {pdig[:12]}' if pdig else '')

    def _same_config(note):
        return key in note or (base_key in note and ' pref ' not in note)

    if any(r['start'] == start and _same_config(r['note']) for r in rows):
        raise SystemExit(f'{trader}: this configuration already had its final look from {start}: use refresh')
    if any(not _same_config(r['note']) for r in rows):
        note = (f'{version} {key}: 2026 had been replayed under earlier configurations in this ledger, '
                f'so this is a historical review, not a first validation')
    else:
        note = (f'{version} {key} written before any 2026 replay of it, run once; the 2026 dates were '
                f'shown before by the earlier board version ({sp["legacy_id"]}), so this is a historical review, not '
                f'a first validation')
    led.record(start, end, 'historical_review', f"claude {sp.get('batch', 'batch A1')}", tag, note)


def final(trader, draws=50, record=True, stages=STAGES):
    """Once, after v5_chosen.json is frozen: the twin and the version it replaces on the frozen release
    (2024-01-02 .. 2026-10-16) and on the cached live panel (.. its last day); his dated longs of the selection
    period and of 2026 kept apart; the L1 control (gross 1.0x, no winner margin); the same-pool random-entry
    placebo; the same-panel causal prefix at CUTS; the manifest timing; HOLDOUT_LEDGER.jsonl; v5_twin_summary.json.
    stages: a command has ten minutes, so frozen, live and prefix may run as three commands, in that order."""
    from . import systems as SY
    sp = spec(trader)
    cfg = sp['chosen_config']
    cdig = digest(cfg)
    x = SY.get(trader)
    if digest(x.config) != cdig:
        raise AssertionError('systems.py does not run v5_chosen.json')
    st = x.study
    reports_dir = study_of(trader).reports
    pdig, pinfo = pref_meta(reports_dir, cfg)
    era_cfgs = {k: digest(c) for k, c in sp.get('eras', {}).items() if isinstance(c, dict)}
    era_digs = {k: pref_meta(reports_dir, c)[0] for k, c in sp.get('eras', {}).items()
                if isinstance(c, dict) and c.get('pref_model')}
    path = P.resolve_pref_path(reports_dir, 'v5_twin_summary.json')
    if 'frozen' in stages:
        out = dict(trader=trader, version=x.version, config_digest=cdig, pref_digest=pdig,
                   spec_rounds=sp.get('rounds', []), preference=pinfo)
        if era_cfgs:
            out['era_config_digests'] = era_cfgs
        if era_digs:
            out['era_pref_digests'] = era_digs
    else:
        out = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        if not summary_matches(out, reports_dir, sp) or any(s not in out for s in STAGES[:STAGES.index(stages[0])]):
            raise SystemExit('the earlier stages of this configuration have not run')
    lst, lcfg = legacy(sp)
    l1 = dict(cfg, rule_opts={**cfg['rule_opts'], 'max_gross': 1.0, 'winner_only_leverage': False})
    for mode in ('frozen', 'live'):
        if mode not in stages:
            continue
        if record:
            if mode == 'frozen':
                log_look(trader, sp, x.version, cdig, '2026-01-02', FROZEN_END, 'trader-data-v1', pdig=pdig)
            else:
                A = panel('us', 'live')
                last = str(A['days'][-1])
                del A
                release()
                log_look(trader, sp, x.version, cdig, '2026-10-19', last, 'trader-data-v1+live', pdig=pdig)
        res = {}
        for name, (stx, c) in (('v5', (st, cfg)), ('legacy', (lst, lcfg)), ('L1', (st, l1))):
            got = board_replay(sp, mode, name, stx, c, draws)
            res[name] = got['row']
        out[mode] = dict(last_day=got['last_day'], data=got['data'], **res)
        out['rss_mib'] = max(out.get('rss_mib', 0.0), rss_mib())
        path.write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')
    if 'prefix' in stages:
        out['prefix'] = prefix(st, cfg, 'live', CUTS)
        out['timing_problems'] = x.manifest('us', (START, out['live']['last_day']), 'live').timing.problems()
        out['rss_mib'] = max(out.get('rss_mib', 0.0), rss_mib())
        print(trader, 'prefix', out['prefix'], 'timing', out['timing_problems'], flush=True)
        path.write_text(json.dumps(out, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')
    return out


def pool_check(A, run):
    """R03 on the panel itself: entries outside their kind's placebo pool or outside the whole placebo pool, and
    armed orders outside their kind's pool."""
    kinds = A['kind_pools']
    n, out_kind, out_pool = {}, {}, {}
    for d, lst in enumerate(run['entries']):
        for e in lst:
            j, k = e[1], e[5]
            n[k] = n.get(k, 0) + 1
            out_kind[k] = out_kind.get(k, 0) + int(not (k in kinds and kinds[k][d, j]))
            out_pool[k] = out_pool.get(k, 0) + int(not run['pool'][d, j])
    armed = {k: int((info['armed'] & ~kinds[k]).sum()) for k, info in A.get('v5', {}).items()}
    return dict(ok=not (any(out_kind.values()) or any(out_pool.values()) or any(armed.values())), entries=n,
                outside_kind_pool=out_kind, outside_placebo_pool=out_pool, armed_outside_kind_pool=armed)


def lookahead(st, cfg, cut):
    """gate.check_lookahead's comparison with one panel in memory at a time."""
    from . import gate as G
    tid = getattr(st, 'id', '') or getattr(getattr(st, 'base', None), 'id', '')

    def decided(upto):
        A = panel('us', 'frozen', upto=upto)
        days = A['days']
        k = int(np.searchsorted(days, cut, side='right')) - 1
        origin_root = SY.study_origin_root(st)
        with SY.source_only_trader(tid, root=origin_root):
            fresh_st = SY.ensure_fresh_study(st)
            ent, rules, arrays, mask, pool = G.decisions(fresh_st, A, cfg, k)
        release(A)
        out = ent, rules, {n: np.array(v) for n, v in arrays.items()}, np.array(mask), np.array(pool)
        return days, out

    days, first = decided(None)
    release()
    _, second = decided(cut)
    release()
    diff = G.differences(days, first, second)
    return dict(cut=cut, ok=not diff, diff=diff)


def diagnose(trader, st, cfg, sp):
    """Where his dated longs of the selection period stop (panel cut at its end).  Each trade's stage is the first
    that holds over the days of his window:

        bought                        the account bought it
        engine:<reasons>              offered and refused for these reasons
        already_held                  armed while the account held it (or refused only because it held it)
        offered_not_evaluated[:month] triggered, but the engine had stopped the day's list ([:month] the month cap)
        reserved_skipped_at_open      reserved, but the open ruled it out (gap_atr: too far over the pivot to be
                                      chased; lod_atr: so far under it that a touch is too far over the day's low)
        reserved_not_triggered        reserved the night before (reserve()), the day never traded at its pivot
        armed_not_reserved            armed, but outside the night's reservation
        ep_gap_not_triggered          an EP gap whose day never traded up to the buffered buy-stop
        pool_no_pattern               in the main pool, nothing armed
        out_of_pool:<conditions>      outside the main pool, by the pool's own conditions (study.pool_misses)

    Also, on that selection replay, the engine checks that need no 2026 bar (fills, pools, win rate)."""
    from collections import Counter
    from . import gate as G
    s0, s1 = sp['selection']
    start = min(s0, sp.get('diagnostic_start', s0))
    A = panel('us', 'frozen', upto=s1)
    track = {'entry_attempts': [], 'compact_attempts': True}
    run = replay(st, cfg, A, start, s1, track)
    checks = dict(fills=G.check_fills(A, run['trades']), pools=pool_check(A, run),
                  win_rate=G.check_win(run['trades'], G.max_win_for(trader)))
    loc = located(st, A, start, s1)
    prio = st.priority(A, cfg)
    v5 = A['v5']
    none = np.zeros(prio.shape, bool)
    armed, gaps, skipped = none.copy(), none.copy(), none.copy()
    for info in v5.values():
        if info['pivot'] is None:
            gaps |= info['armed']
        else:
            armed |= info['armed']
            skipped |= info.get('skipped', none)
    reserved = st.reserve(A, cfg, dict.fromkeys(v5), prio)
    ep_pool = v5['ep_c']['pool'] if 'ep_c' in v5 else none
    pool = ST.lag(st.pool(A, cfg))
    misses = {k: ST.lag(m) for k, m in st.pool_misses(A, cfg).items()}
    attempts, month_days, spans = {}, set(), {}
    for a in track['entry_attempts']:
        if a['reason'] == 'month':
            month_days.add(a['day'])
        if not a['kind'].startswith('s_'):
            attempts.setdefault((a['code'], a['day']), []).append(a['reason'])
    for t in run['trades']:
        spans.setdefault(t['code'], []).append((t['entry'], t['exit']))
    rows, reasons = [], Counter()
    for t, j, a, b, d in loc:
        code = str(A['codes'][j])
        w = range(a, b + 1)
        day = {x: str(A['days'][x]) for x in w}
        engine = {r for x in w for r in attempts.get((code, day[x]), [])}
        ranks = []
        for x in w:
            if armed[x, j]:
                js = np.flatnonzero(armed[x])
                pr = np.where(np.isfinite(prio[x, js]), prio[x, js], np.inf)
                ranks.append(int(np.sum(pr < prio[x, j])) + 1)
        held = any(e < day[x] <= q for x in w if armed[x, j] or gaps[x, j] for e, q in spans.get(code, ()))
        kept = [x for x in w if armed[x, j] and (reserved is None or j in reserved[x])]
        offered = [x for x in w if any(e[1] == j and e[2] > 0 for e in run['entries'][x])]
        if 'filled' in engine:
            stage = 'bought'
        elif engine - {'same_code'}:
            stage = 'engine:' + '/'.join(sorted(engine - {'same_code'}))
        elif engine or held:
            stage = 'already_held'
        elif offered:
            stage = 'offered_not_evaluated' + (':month' if any(day[x] in month_days for x in offered) else '')
        elif any(skipped[x, j] for x in kept):
            stage = 'reserved_skipped_at_open'
        elif kept:
            stage = 'reserved_not_triggered'
        elif ranks:
            stage = 'armed_not_reserved'
        elif any(gaps[x, j] for x in w):
            stage = 'ep_gap_not_triggered'
        elif any(pool[x, j] for x in w):
            stage = 'pool_no_pattern'
        else:
            stage = 'out_of_pool:' + '/'.join(k for k, m in misses.items() if any(m[x, j] for x in w))
        reasons['out_of_pool' if stage.startswith('out_of_pool') else stage] += 1
        rows.append(dict(id=t.id, ticker=t.ticker, day=t.entry_date, stage=stage, best_rank=min(ranks) if ranks else None,
                         main_pool=bool(any(pool[x, j] for x in w)), ep_pool=bool(any(ep_pool[x, j] for x in w))))
    breadth = armed[int(np.searchsorted(A['days'], start)):].sum(1)
    out = dict(start=start, end=s1, n=len(rows), stages=dict(reasons), reserved_per_night_max=cfg.get('orders'),
               armed_per_night=dict(median=float(np.median(breadth)), p90=float(np.percentile(breadth, 90))),
               engine_reasons=dict(Counter(a['reason'] for a in track['entry_attempts'])), rows=rows)
    del A, run
    release()
    return out, checks


def show(trader, cfg, diagnosis, checks):
    print(trader, 'checks', {k: v.get('ok') for k, v in checks.items() if isinstance(v, dict) and 'ok' in v},
          'pools', checks.get('pools'), 'win', checks.get('win_rate'), 'diagnosis', diagnosis['stages'],
          '每晚预留前武装数', diagnosis['armed_per_night'],
          f"每晚最多预留 {cfg['orders']} 只" if cfg.get('orders') else '不限预留',
          'engine', diagnosis['engine_reasons'], f'rss {rss_mib():.0f}MiB', flush=True)
    for r in diagnosis['rows']:
        print('  ', r, flush=True)


def audit(trader):
    """On the frozen spec, without a new look at 2026 results: the engineering gate (gate.check_fills, the
    look-ahead comparison, check_win against the trader's own ceiling, R03 pool_check) on the frozen release; every
    close add made on a day whose close gross is inside max_gross; and the selection-period diagnosis (diagnose(),
    panel cut at the selection end): per trade where it stops, the nightly armed breadth before the reservation
    (armed_per_night: "每晚预留前武装数", not orders: at most cfg orders of them are reserved) and his names' rank.
    Stored in reports/v5_twin_summary.json under 'gate' and 'diagnosis'."""
    from . import gate as G, systems as SY
    sp = spec(trader)
    cfg = sp['chosen_config']
    reports_dir = study_of(trader).reports
    path = P.resolve_pref_path(reports_dir, 'v5_twin_summary.json')
    summary = json.loads(path.read_text(encoding='utf-8'))
    if not summary_matches(summary, reports_dir, sp):
        raise SystemExit('the spec changed since its final run')
    if 'prefix' not in summary:
        raise SystemExit('final has not run all its stages')
    st = SY.get(trader).study
    A = panel('us', 'frozen')
    track = {}
    run = replay(st, cfg, A, START, FROZEN_END, track)
    g = np.asarray(track['gross'], float)
    di = {d: i for i, d in enumerate(run['dates'])}
    adds = [(t['code'], e['time'][:10]) for t in run['trades'] for e in t['executions'] if e['action'] == 'add']
    over = [a for a in adds if g[di[a[1]]] > run['rules'].max_gross + 1e-9]
    per_trade = [sum(e['action'] == 'add' for e in t['executions']) for t in run['trades']]
    gate = dict(fills=G.check_fills(A, run['trades']),
                win_rate=G.check_win(run['trades'], G.max_win_for(trader)),
                pools=pool_check(A, run),
                adds=dict(n=len(adds), max_per_position=max(per_trade, default=0), on_days_closing_above_cap=len(over),
                          examples=over[:5]))
    gate['fills'] = {k: v for k, v in gate['fills'].items() if k != 'bad'} | {'bad': gate['fills']['bad'][:3]}
    del run, track, g, A
    release()
    cuts = [lookahead(st, cfg, cut) for cut in G.CUTS]
    gate['lookahead'] = dict(ok=all(c['ok'] for c in cuts), cuts=cuts)
    diagnosis, _ = diagnose(trader, st, cfg, sp)
    summary['gate'] = gate
    summary['diagnosis'] = diagnosis
    summary['audit_rss_mib'] = rss_mib()
    path.write_text(json.dumps(summary, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')
    show(trader, cfg, diagnosis, gate)
    print(trader, 'adds', gate['adds'], 'lookahead', gate['lookahead'], flush=True)
    return summary


def main(argv):
    cmd, trader = argv[1], argv[2]
    tune_malloc()
    if cmd == 'fit':
        fit(trader)
    elif cmd == 'select':
        res = select(trader)
        out = os.environ.get('TWIN_OUT')
        if not out:
            raise SystemExit('set TWIN_OUT to the file for the selection replays (kept out of the repository)')
        path = Path(out)
        path.write_text(json.dumps(res, indent=1, default=float, ensure_ascii=False), encoding='utf-8')
    elif cmd == 'diagnose':
        sp = spec(trader)
        show(trader, sp['chosen_config'], *diagnose(trader, wrapped(trader), sp['chosen_config'], sp))
    elif cmd == 'final':
        if len(argv) > 3 and argv[3] not in STAGES:
            raise SystemExit(f'stage {argv[3]!r}: one of {STAGES}')
        final(trader, stages=(argv[3],) if len(argv) > 3 else STAGES)
    elif cmd == 'audit':
        audit(trader)
    elif cmd == 'refresh':                       # the same frozen spec recomputed (no new ledger entry)
        sp = spec(trader)
        reports_dir = study_of(trader).reports
        done = json.loads(P.resolve_pref_path(reports_dir, 'v5_twin_summary.json').read_text(encoding='utf-8'))
        if not summary_matches(done, reports_dir, sp):
            raise SystemExit('the spec changed since its final run: that is a new look, not a refresh')
        final(trader, record=False)
    else:
        raise SystemExit(f'unknown command {cmd}')


if __name__ == '__main__':
    main(sys.argv)
