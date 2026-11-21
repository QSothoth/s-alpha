"""Martin Luk v5 twin: MW-b + SK+WC at L2.8 (dynamic winner margin), the registered `martin_luk` board system.

One account from 2024-01-02 to the newest session of the panel, on the frozen research engine
(studies/martin_luk/flow/lab: engine.simulate, ar4.Exposure('MW-b') + BudgetQueue, hl1.StopManager) with:

    selection  pooled U-nb-11 (2024-25 fit, reports/v5_mw_b_skwc_asset.json + the sha-pinned exact reference ranks
               data/martin-luk-v5-model/refs.npz), scored on session d from the bars of d-1 only;
    universe   UniverseHook(liquidity_floor=65M prior 20-day turnover; ep=False as frozen in FZ7 and the 2026 live
               evaluation) over the JS1 regime (stock / theme scores, recomputed here from the panel:
               cap_stock_state + cap_clusters + js_regime.prepare);
    entries    funded_prefix resting orders above the prior high, stop at the prior low, 0.5% risk, trial 15%;
    exposure   MW-b: new entries <= 1.0x (1.8x with a confirmed winner and normal feedback), proof add-ons to 2.8x;
    exits      planned stop kept (SK), no weak-close sale (WC off), 9 / 21 EMA close exits, one proof add (30%).

Inputs that depend only on the panel, the benchmark ETFs and the frozen model (regime, score grid) are cached outside
git under data/cache/martin_v5/<panel_digest>_<bench_digest>_<model_digest>.npz (model_digest: the asset and refs
files, the scoring code and SCORE_VERSION).  A provisional panel (today's partial bar appended) reuses
the finished panel's cache: the score of session d reads d-1, so today's row is the cached "next" row.

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.martin_luk.twin_v5 run [frozen|live]           # board result summary
    $PY -m studies.martin_luk.twin_v5 build [frozen|live]         # warm the cache only
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date
import gc
import hashlib
import json
from pathlib import Path
import sys
from time import perf_counter

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
ASSET = ROOT / 'studies/martin_luk/reports/v5_mw_b_skwc_asset.json'
COMPARE = ROOT / 'studies/martin_luk/reports/v5_compare.json'
CACHE = ROOT / 'data/cache/martin_v5'
CACHE_KEEP = 4                       # newest cache files kept
CACHE_VERSION = 'v5-1'
SCORE_VERSION = 'v5-score-1'         # bump when a scoring rule changes outside the files model_digest hashes
DATA_DOC = 'docs/DATA.md (附录：Martin Luk v5 复刻模型与基准 live 叠加层)'
ETFS = ('QQQ', 'IWM', 'SPY', 'SMH', 'XLF', 'XLE', 'XLU', 'GDX', 'JETS', 'IBIT')
START = '2024-01-02'
SCORE_FROM = '2024-01-02'            # first session scored (features of 2023-12-29)
KEYS = ('open', 'high', 'low', 'close', 'volume', 'turnover', 'raw_close')


def _sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


# ---------------------------------------------------------------- frozen model

def load_asset():
    asset = json.loads(ASSET.read_text(encoding='utf-8'))
    refs_path = ROOT / asset['refs']['path']
    if not refs_path.exists():
        raise FileNotFoundError(f'{refs_path} (frozen U-nb-11 reference ranks, sha256 {asset["refs"]["sha256"]}) '
                                f'is missing: it is a local derived file outside git, see {DATA_DOC}')
    if _sha(refs_path) != asset['refs']['sha256']:
        raise ValueError(f'{refs_path}: checksum differs from the asset')
    with np.load(refs_path, allow_pickle=False) as z:
        refs = [z[f'r{i:02d}'] for i in range(len(asset['model']['technical']))]
    h = hashlib.sha256()
    for r in refs:
        h.update(len(r).to_bytes(8, 'little'))
        h.update(r.tobytes())
    if h.hexdigest() != asset['model']['reference_sha256']:
        raise ValueError('Reference ranks differ from the frozen fit')
    return asset, refs


# ---------------------------------------------------------------- panel and benchmarks

def prepare(raw):
    """The engine's panel: the seven bar fields plus 9 / 21 / 50 EMAs and the 20-day ADR (as the reference run)."""
    from studies.trader_screens import screens
    panel = {k: raw[k] for k in KEYS}
    panel['days'], panel['codes'] = raw['days'], raw['codes']
    with np.errstate(all='ignore'):
        panel['e9'], panel['e21'], panel['e50'] = (screens.ema(panel['close'], n) for n in (9, 21, 50))
        panel['adr'] = np.full(panel['close'].shape, np.nan, dtype=np.float64)
        for start in range(0, panel['close'].shape[1], 64):
            sl = slice(start, start + 64)
            panel['adr'][:, sl] = screens.rolling(
                panel['high'][:, sl].astype(float) / panel['low'][:, sl].astype(float) - 1.0, 20, 'mean') * 100.0
    return panel


def benchmark_bars(days, asset):
    """The ten ETFs on the panel's sessions: frozen release first, then the append-only OpenD rows
    (supplemental.benchmark_ohlc live overlay, cut at the panel's days -- the same rows in both data modes, since SPY
    and the sector ETFs are not in the frozen release).  2023-25 prefixes must match the frozen fit's sha256."""
    from studies.trader_data import supplemental
    bars, sources = {}, {}
    for sym in ETFS:
        bars[sym], src = supplemental.benchmark_ohlc(f'US.{sym}', days, mode='live')
        sources.update(src)
    pins = asset['index_prefix_sha256']
    days = [str(d) for d in days]
    if days[0] == pins['from_'] and pins['until'] in days:
        n = days.index(pins['until']) + 1
        for sym, expected in pins['values'].items():
            got = hashlib.sha256(np.stack([bars[sym][k][:n] for k in ('close', 'high', 'low')]).tobytes()).hexdigest()
            if got != expected:
                raise ValueError(f'{sym}: 2023-25 benchmark prefix differs from the frozen fit')
    return bars, sources


def _digest(arrays, days, codes, extra=''):
    h = hashlib.sha256(CACHE_VERSION.encode())
    h.update(extra.encode())
    h.update('\n'.join(map(str, days)).encode())
    h.update('\n'.join(map(str, codes)).encode())
    for a in arrays:
        a = np.ascontiguousarray(a)
        h.update(str(a.dtype).encode())
        h.update(a.tobytes())
    return h.hexdigest()[:16]


def panel_digest(panel, n=None):
    n = len(panel['days']) if n is None else n
    return _digest([panel[k][:n] for k in KEYS], panel['days'][:n], panel['codes'])


def bench_digest(bars, n):
    return _digest([bars[s][k][:n] for s in ETFS for k in ('close', 'high', 'low')], [], ETFS)


SCORING_FUNCTIONS = ('prepare', 'cap_stock_state', 'cap_components', 'cap_clusters_all', 'build_regime',
                     'build_scores')


def model_digest():
    """The frozen model and the code the cached arrays are computed with: the asset and refs files, the modules
    build_regime / build_scores import and the source of this file's scoring functions (not the whole file, so the
    board and account code can change without a rebuild)."""
    import ast
    from studies.martin_luk.flow import js_regime
    from studies.martin_luk.flow.lab import cache, sl6_fit, sl7
    from studies.martin_luk.flow.rounds.DK1 import structure
    from studies.martin_luk.flow.rounds.PF0 import features as pf0
    from studies.trader_replication import fast_indicators as fi, standard_indicators as si
    from studies.trader_screens import screens
    from studies.trend_breakout import chan
    asset = json.loads(ASSET.read_text(encoding='utf-8'))
    h = hashlib.sha256(SCORE_VERSION.encode())
    h.update(_sha(ASSET).encode())
    h.update(asset['refs']['sha256'].encode())          # load_asset checks the refs file against it
    for m in (js_regime, cache, sl6_fit, sl7, structure, pf0, fi, si, screens, chan):
        h.update(_sha(m.__file__).encode())
    source = Path(__file__).read_text(encoding='utf-8')
    defs = {n.name: ast.get_source_segment(source, n) for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)}
    for name in SCORING_FUNCTIONS:                       # read from the file: unaffected by patched functions
        h.update(defs[name].encode())
    return h.hexdigest()[:16]


# ---------------------------------------------------------------- regime (CAP1 + JS1)

def cap_stock_state(high, low, close, adr):
    """CAP1 cap_state.stock_states (study/capacity-20261115), exact."""
    from studies.trader_replication import standard_indicators as si
    from studies.trend_breakout.chan import chan_stock
    h, l, c, adr = (np.asarray(v, float) for v in (high, low, close, adr))
    fast, mid, slow = (si.ema(c, n) for n in (9, 21, 50))
    buy3, _, buy2, _, caps, support = chan_stock(h, l, lookback=52, min_gap=4)
    out = np.full(len(c), np.nan, np.float32)
    pivot_high = pivot_low = np.nan
    high_id = low_id = broken_high = broken_low = -1
    bias = 0
    peak = np.nan
    pulling = False
    w = 2
    for d in range(len(c)):
        if d >= 2 * w:
            p = d - w
            peers_h = np.r_[h[p - w:p], h[p + 1:d + 1]]
            peers_l = np.r_[l[p - w:p], l[p + 1:d + 1]]
            if np.isfinite(h[p]) and np.isfinite(peers_h).all() and (h[p] > peers_h).all():
                pivot_high, high_id = h[p], p
            if np.isfinite(l[p]) and np.isfinite(peers_l).all() and (l[p] < peers_l).all():
                pivot_low, low_id = l[p], p
        if not np.isfinite(c[d] + h[d] + l[d] + adr[d] + fast[d] + mid[d] + slow[d]) or min(c[d], adr[d]) <= 0:
            continue
        unit = c[d] * adr[d] / 100.0
        up = high_id != broken_high and np.isfinite(pivot_high) and c[d] > pivot_high
        down = low_id != broken_low and np.isfinite(pivot_low) and c[d] < pivot_low
        if up:
            if bias != 1:
                peak = h[d]
                pulling = False
            bias = 1
            broken_high = high_id
        elif down:
            bias = -1
            broken_low = low_id
        peak = h[d] if not np.isfinite(peak) else max(peak, h[d])
        touches = l[d] <= fast[d] + 0.25 * unit and c[d] >= mid[d] - 0.25 * unit
        pull = fast[d] > mid[d] and ((peak - c[d]) / unit >= 1.0 and touches or buy2[d] or buy3[d])
        if pulling and c[d] >= peak - 0.5 * unit:
            pulling = False
        if pull and not pulling:
            pulling = True
        if down or (bias < 0 and c[d] < mid[d]) or (c[d] < slow[d] and fast[d] < mid[d]) or (
                np.isfinite(support[d]) and c[d] < support[d] and bias == 1):
            state = 4
        elif up or (np.isfinite(caps[d]) and c[d] > caps[d] and (buy2[d] or buy3[d])):
            state = 1
        elif pulling and fast[d] > mid[d]:
            state = 2
        elif fast[d] > mid[d] > slow[d] and (c[d] - fast[d]) / unit > 2.0:
            state = 3
        elif fast[d] > mid[d] > slow[d] and c[d] >= mid[d]:
            state = 1
        else:
            state = 0
        out[d] = state
    return out


def cap_components(returns, ids):
    """CAP1 correlation groups (>= 0.65), exact."""
    ids = np.asarray(ids, int)
    x = np.asarray(returns[:, ids], float)
    valid = np.isfinite(x).all(axis=0)
    ids, x = ids[valid], x[:, valid]
    if not len(ids):
        return []
    x -= x.mean(axis=0)
    scale = np.sqrt((x * x).sum(axis=0))
    keep = scale > 0
    ids, x, scale = ids[keep], x[:, keep], scale[keep]
    x /= scale
    parent = np.arange(len(ids))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for start in range(0, len(ids), 64):
        corr = x[:, start:start + 64].T @ x
        for row, col in zip(*np.where(corr >= 0.65)):
            a = start + row
            if col > a:
                ra, rb = root(a), root(col)
                parent[rb] = ra
    groups = {}
    for k, j in enumerate(ids):
        groups.setdefault(root(k), []).append(int(j))
    return [tuple(v) for v in groups.values() if len(v) >= 2]


def cap_clusters_all(days, close, liquidity, eligible):
    """CAP1 cluster strength / upgrade age / membership, rebuilt each new ISO week from d-1, exact."""
    n_days, n_stocks = close.shape
    c_strength = np.full((n_days, n_stocks), np.nan, np.float32)
    c_days = np.full((n_days, n_stocks), np.nan, np.float32)
    membership = np.empty((n_days, n_stocks), np.int32)
    groups = []
    old_week = None
    previous_strength = {}
    ages = {}
    for d, day in enumerate(days):
        week = date.fromisoformat(str(day)).isocalendar()[:2]
        if d >= 61 and week != old_week:
            candidates = np.flatnonzero(eligible[d - 1] & np.isfinite(liquidity[d - 1]))
            ids = sorted(candidates, key=lambda j: (-float(liquidity[d - 1, j]), j))[:768]
            with np.errstate(invalid='ignore', divide='ignore'):
                returns = close[d - 60:d] / close[d - 61:d - 1] - 1.0
            groups = cap_components(returns, ids)
            old_week = week
        members = {j for g in groups for j in g}
        all_groups = groups + [(j,) for j in range(n_stocks) if j not in members]
        with np.errstate(invalid='ignore', divide='ignore'):
            strength = close[d] / close[d - 5] - 1.0 if d >= 5 else np.full(n_stocks, np.nan)
        next_strength, next_ages = {}, {}
        for group in all_groups:
            ids = np.array(group)
            valid = np.isfinite(strength[ids])
            if not valid.any():
                continue
            ids = ids[valid]
            value = float(np.median(strength[ids]))
            key = tuple(group)
            upgraded = value > 0 and value > previous_strength.get(key, np.inf)
            age = ages.get(key, 0) + 1 if upgraded else 0
            c_strength[d, ids] = value
            c_days[d, ids] = age
            next_strength[key], next_ages[key] = value, age
        previous_strength, ages = next_strength, next_ages
        mem = np.arange(n_stocks, dtype=np.int32)
        for group in groups:
            mem[list(group)] = min(group)
        membership[d] = mem
    return c_strength, c_days, membership


def build_regime(panel, bars, log=print):
    """JS1 stock / theme scores on every session of the panel (causal: session d reads bars up to d)."""
    from studies.martin_luk.flow import js_regime
    from studies.trader_screens import screens
    t0 = perf_counter()
    days = [str(d) for d in panel['days']]
    n, m = panel['close'].shape
    c, h, l, o, v, t, raw_c = (panel[k] for k in ('close', 'high', 'low', 'open', 'volume', 'turnover', 'raw_close'))
    money_complete = np.full((n, m), np.nan, np.float32)
    adr_prior_pct = np.full((n, m), np.nan, np.float32)
    basic = np.zeros((n, m), dtype=bool)
    with np.errstate(all='ignore'):
        for start in range(0, m, 64):
            sl = slice(start, start + 64)
            mc = screens.rolling(np.asarray(t[:, sl], float), 20, 'mean') / 1e6
            money_complete[:, sl] = mc.astype(np.float32)
            adr_c = screens.rolling(np.asarray(h[:, sl], float) / np.asarray(l[:, sl], float) - 1.0, 20, 'mean') * 100.0
            adr_p = np.vstack([np.full((1, adr_c.shape[1]), np.nan), adr_c[:-1]])
            adr_prior_pct[:, sl] = adr_p.astype(np.float32)
            rc_lag = np.vstack([np.full((1, adr_c.shape[1]), np.nan), np.asarray(raw_c[:-1, sl], float)])
            mc_lag = np.vstack([np.full((1, adr_c.shape[1]), np.nan), mc[:-1]])
            cf, hf, lf, of, vf = (np.asarray(x[:, sl], float) for x in (c, h, l, o, v))
            basic[:, sl] = ((rc_lag >= 2.0) & (mc_lag >= 10.0) &
                            np.isfinite(cf + hf + lf + of + vf) & (lf > 0) & (vf > 0))
    cap_state = np.empty((n, m), np.float32)
    for j in range(m):
        cap_state[:, j] = cap_stock_state(h[:, j], l[:, j], c[:, j], adr_prior_pct[:, j])
    del adr_prior_pct
    gc.collect()
    log(f'[v5 regime] cap_state {perf_counter() - t0:.0f}s')
    c_strength, c_days, membership = cap_clusters_all(days, c, money_complete, basic)
    del money_complete, basic
    gc.collect()
    log(f'[v5 regime] clusters {perf_counter() - t0:.0f}s')
    index_qi = {}
    for code in ('QQQ', 'IWM'):
        b = bars[code]
        with np.errstate(all='ignore'):
            adr = screens.rolling((b['high'] / b['low'] - 1.0)[:, None], 20, 'mean')[:, 0] * 100.0
        index_qi[code] = dict(close=b['close'], high=b['high'], low=b['low'], adr=adr)
    A_reg = dict(close=panel['close'], high=panel['high'], low=panel['low'], adr=panel['adr'],
                 e9=panel['e9'], e21=panel['e21'], e50=panel['e50'], codes=panel['codes'])
    rc = js_regime.prepare(A_reg, dict(cap_state=cap_state, cap_cluster_strength=c_strength, cap_cluster_days=c_days),
                           membership, indexes=index_qi)
    del cap_state, c_strength, c_days, membership
    gc.collect()
    log(f'[v5 regime] done {perf_counter() - t0:.0f}s')
    return np.asarray(rc.stock_score), np.asarray(rc.theme_score)


# ---------------------------------------------------------------- U-nb-11 scores

def build_scores(panel, bars, asset, refs, log=print, score_from=SCORE_FROM):
    """U-nb-11 logits on every session from score_from to one session past the panel (the 'next' row), each from
    the 37 features of the prior session, only where the stock is eligible and >= 65M prior 20-day turnover."""
    from studies.martin_luk.flow.lab import cache, sl6_fit, sl7
    from studies.martin_luk.flow.rounds.DK1.structure import week_ends
    from studies.martin_luk.flow.rounds.PF0 import features as pf0
    from studies.trader_replication import fast_indicators as fi, standard_indicators as si
    from studies.trader_screens import screens
    t0 = perf_counter()
    model = asset['model']
    columns = list(model['columns'])
    assert not set(columns) & pf0.WEEKLY            # no completed-week input: every row is causal on d-1
    floor = float(asset['account']['liquidity_floor'])
    days = [str(d) for d in panel['days']]
    T, m = len(days), len(panel['codes'])
    selected = [columns.index(name) for name in sl6_fit.INTERVAL if name in columns]
    ratios = [np.asarray(model['peaks'][columns[i]]['log_ratio'], dtype=float) for i in selected]
    params = np.asarray(model['params'], dtype=float)
    liq_sq = bool(model['liquidity_square'])
    start_d = days.index(score_from) if score_from in days else int(np.searchsorted(days, score_from))
    ixs = np.arange(start_d, T + 1, dtype=np.int64)          # index T = the session after the panel
    p = ixs - 1
    week = week_ends(days)
    completed = week[np.searchsorted(week, p, side='right') - 1]
    p_map = dict(o=panel['open'], h=panel['high'], l=panel['low'], c=panel['close'],
                 v=panel['volume'], t=panel['turnover'], raw_c=panel['raw_close'])
    turnover = panel['turnover']
    with np.errstate(all='ignore'):
        tv20 = np.full((T, m), np.nan, np.float64)
        for s in range(0, m, 64):
            tv20[:, s:s + 64] = screens.rolling(np.asarray(turnover[:, s:s + 64], float), 20, 'mean')
    rows_by = []
    elig_by = []
    for d, t_idx in zip(ixs, p):
        elig = pf0.eligible(p_map, int(t_idx), tv20)
        liquid = cache.prior_liquidity(turnover, int(d), floor)
        rows_by.append(np.flatnonzero(elig & liquid))
        elig_by.append(int(elig.sum()))
    del tv20
    offsets = np.r_[0, np.cumsum(list(map(len, rows_by)))]
    width = int(offsets[-1])
    lookup = np.full((len(ixs), m), -1, np.int32)
    for i, cols in enumerate(rows_by):
        lookup[i, cols] = np.arange(offsets[i], offsets[i + 1])
    log(f'[v5 scores] {len(columns)} cols x {width} rows ({len(columns) * width * 4 / 2**20:.0f} MiB), '
        f'{len(ixs)} sessions {days[ixs[0]]}..next')
    values = np.full((len(columns), width), np.nan, np.float32)
    fidx = {name: i for i, name in enumerate(columns)}
    qqq = bars['QQQ']['close']
    cal = fi.prepare_calendar(days)
    stock_fields = [k for k in columns if k not in pf0.CROSS | {'market_stage', 'etf_stage'}]
    std_names = tuple(k for k in stock_fields if k in pf0.STANDARD and k not in pf0.CROSS)
    for j in range(m):
        used = np.flatnonzero(lookup[:, j] >= 0)
        if not len(used):
            continue
        arrays = {k: np.asarray(p_map[k][:, j], float) for k in pf0.BARS}
        c_s, h_s, l_s = arrays['c'], arrays['h'], arrays['l']
        with np.errstate(all='ignore'):
            vals = fi.per_stock(arrays, qqq, names=std_names, calendar_ctx=cal)
            ret = 100.0 * (si.divide(c_s, si.lag(c_s, 60)) - 1.0)
            hist = np.full(len(c_s), np.nan)
            for t_i in sorted(set(int(x) for x in p[used])):
                part = ret[max(0, t_i - 250):t_i - 9]
                if np.isfinite(part).any():
                    hist[t_i] = np.nanmax(part)
            vals.update(best_prior60_gain_pct=hist, low20_lift=si.divide(c_s, si.roll(c_s, 20, 'min')) - 1.0,
                        stock_stage=pf0.states(pf0.stage(c_s, h_s, l_s)[0]))
        out_rows = lookup[used, j]
        for k in stock_fields:
            lagged = completed if k in pf0.WEEKLY else p
            values[fidx[k], out_rows] = vals[k][lagged[used]]
        if j % 500 == 0:
            log(f'[v5 scores] stock {j}/{m} {perf_counter() - t0:.0f}s')
    co = panel['close']
    etfs = np.column_stack([bars[k]['close'] for k in pf0.ETF])
    etf_states = np.stack([pf0.states(pf0.stage(**bars[k])[0]) for k in pf0.ETF])
    market = pf0.states(np.mean([pf0.stage(**bars[k])[0] for k in ('QQQ', 'SPY')], axis=0))
    cross_names = tuple(sorted(k for k in columns if k in pf0.CROSS))
    for i, (prior, cols) in enumerate(zip(p, rows_by, strict=True)):
        if not len(cols):
            continue
        lo = max(0, int(prior) - 252)
        sl = slice(int(offsets[i]), int(offsets[i + 1]))
        win = slice(lo, int(prior) + 1)
        with np.errstate(all='ignore'):
            xs = fi.cross_section(co[win].T, panel['high'][win].T, panel['low'][win].T,
                                  rows=cols, block_size=64, names=cross_names)
        for k in cross_names:
            values[fidx[k], sl] = xs[k]
        values[fidx['market_stage'], sl] = market[prior]
        values[fidx['etf_stage'], sl], _ = pf0.etf_stage(co[:, cols], etfs, etf_states, int(prior))
        if i % 100 == 0:
            log(f'[v5 scores] cross {i}/{len(ixs)} {perf_counter() - t0:.0f}s')
    grid = np.full((T + 1, m), np.nan, np.float32)
    for i, d in enumerate(ixs):
        cols = rows_by[i]
        if not len(cols):
            continue
        raw = values[:, offsets[i]:offsets[i + 1]]
        nb = sl7.logits(raw, refs, params, liq_sq, selected, ratios)
        grid[int(d), cols] = nb.astype(np.float32, copy=False)
    del values, lookup
    gc.collect()
    log(f'[v5 scores] done {perf_counter() - t0:.0f}s')
    return grid


# ---------------------------------------------------------------- cache

@dataclass
class Inputs:
    stock_score: np.ndarray
    theme_score: np.ndarray
    scores: np.ndarray               # (len(days) + 1, m): row d from d-1; the last row is the next session
    key: str
    source: str                      # 'cache' | 'built' | 'cache+provisional'
    benchmarks: dict = field(default_factory=dict)


def _cache_path(pkey, bkey, mkey=None):
    return CACHE / f'{pkey}_{bkey}_{mkey or model_digest()}.npz'


def _prune():
    files = sorted(CACHE.glob('*.npz'), key=lambda f: f.stat().st_mtime, reverse=True)
    for f in files[CACHE_KEEP:]:
        f.unlink()


def inputs(panel, bars, asset, refs, *, log=print, use_cache=True):
    """(regime, score grid) for the panel.  A panel whose newest session has no benchmark bars yet (the provisional
    pre-close panel, or a finished one before the ETF files are refreshed) reuses the cache of the panel one session
    shorter: the new session's score row is that cache's "next" row (features of d-1) and its regime row is never
    read (the engine reads d-1).  Without that cache it stops instead of building on incomplete benchmarks."""
    n = len(panel['days'])
    pkey, bkey, mkey = panel_digest(panel), bench_digest(bars, n), model_digest()
    path = _cache_path(pkey, bkey, mkey)
    if use_cache and path.exists():
        with np.load(path, allow_pickle=False) as z:
            return Inputs(z['stock_score'], z['theme_score'], z['scores'], path.stem, 'cache')
    complete = all(np.isfinite(bars[s][k][-1]) for s in ETFS for k in ('close', 'high', 'low'))
    if not complete:
        prev = _cache_path(panel_digest(panel, n - 1), bench_digest(bars, n - 1), mkey) if n > 1 else None
        if not (use_cache and prev is not None and prev.exists()):
            missing = [s for s in ETFS if not np.isfinite(bars[s]['close'][-1])]
            raise RuntimeError(f'v5 twin: no benchmark bars on {panel["days"][-1]} for {missing} and no cached '
                               f'inputs for the panel through {panel["days"][-2] if n > 1 else "-"}: build them after '
                               f'the close (twin_v5 build live) or refresh data/martin-luk-benchmarks-live')
        with np.load(prev, allow_pickle=False) as z:
            pad = np.full((1, len(panel['codes'])), np.nan)
            stock = np.vstack([z['stock_score'], pad.astype(z['stock_score'].dtype)])
            theme = np.vstack([z['theme_score'], pad.astype(z['theme_score'].dtype)])
            scores = np.vstack([z['scores'], pad.astype(np.float32)])
        return Inputs(stock, theme, scores, prev.stem, 'cache+provisional')
    t0 = perf_counter()
    stock, theme = build_regime(panel, bars, log=log)
    scores = build_scores(panel, bars, asset, refs, log=log)
    if use_cache:
        CACHE.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp.npz')
        np.savez(tmp, stock_score=stock, theme_score=theme, scores=scores)
        tmp.replace(path)
        _prune()
    log(f'[v5] inputs built in {perf_counter() - t0:.0f}s')
    return Inputs(stock, theme, scores, path.stem, 'built')


# ---------------------------------------------------------------- the account

def _manager_class():
    from studies.martin_luk.flow.lab import hl1

    @dataclass(frozen=True)
    class RecordingStopManager(hl1.StopManager):
        """hl1.StopManager unchanged; it also keeps each position's last-seen state and close decision so the
        board can show the trail line in force and an exit waiting for the next open."""
        seen: dict = field(default_factory=dict, repr=False, compare=False)

        def decision(self, q, d, panel, features, defending, prior_entry):
            result = super().decision(q, d, panel, features, defending, prior_entry)
            self.seen[(q.j, q.d0)] = dict(q=q, day=d, decision=result, defending=bool(defending))
            return result

    return RecordingStopManager


VARIANTS = ('MW-b+SKWC', 'L1+SKWC')     # the board account; the L1 diagnostic control (U-nb-L1+SKWC)


def recipe(asset, variant='MW-b+SKWC'):
    """The candidate exactly as run_live_2026_1120.py builds it: MW-b+SKWC (board) or U-nb-L1+SKWC (control)."""
    from studies.martin_luk.flow.lab import ar4
    from studies.martin_luk.flow.lab.engine import EntryQueueHook, GateHook, ManagerHook, UniverseHook
    from studies.martin_luk.flow.lab.replay import Candidate
    acc = asset['account']
    if variant not in VARIANTS:
        raise ValueError(f'variant {variant!r} not in {VARIANTS}')
    board = variant == 'MW-b+SKWC'
    hook = ManagerHook(weak_close='off')
    if board:
        hook = replace(hook, proof_targets=tuple(acc['proof_targets']))
    base = Candidate(variant, model='U-nb-11', gate=GateHook(),
                     universe=UniverseHook(liquidity_floor=float(acc['liquidity_floor']), ep=bool(acc['ep'])),
                     queue=EntryQueueHook(), manager=hook)
    manager = _manager_class()(**asdict(base.manager), keep_planned_stop=bool(acc['keep_planned_stop']))
    assert asdict(base.queue) == asdict(EntryQueueHook(mode=acc['queue']))
    queue = ar4.BudgetQueue(**asdict(base.queue)) if board else base.queue
    return replace(base, manager=manager, queue=queue)


@dataclass
class Account:
    curve: dict
    trades: list
    gate: object
    track: dict
    manager: object
    book: tuple
    cash_error: float


def simulate(panel, inputs_, bars, asset, period, seed=0, *, features=None, books=None, variant='MW-b+SKWC'):
    """One account over period (first, last session), the reference run's ledger and gate checks included."""
    from types import SimpleNamespace
    from studies.martin_luk import rflow_evaluator as evaluator
    from studies.martin_luk.flow.lab import ar4, engine
    from studies.martin_luk.flow.lab.replay import account_rules, check_ledger
    from studies.martin_luk.flow.rounds.PF0 import features as pf0
    from studies.trader_replication import standard_indicators as si
    days = [str(d) for d in panel['days']]
    codes = [str(c) for c in panel['codes']]
    di, ci = {d: i for i, d in enumerate(days)}, {c: i for i, c in enumerate(codes)}
    n = len(days)
    regime = SimpleNamespace(stock_score=inputs_.stock_score[:n], theme_score=inputs_.theme_score[:n])
    ctx = dict(days=days, codes=codes, di=di, ci=ci, regime_cache=regime)
    features = features or engine.Features(panel)
    below = {}
    for name in ('QQQ', 'IWM'):
        price = bars[name]['close']
        line = si.ema(price, 50)
        below[name] = np.where(np.isfinite(price) & np.isfinite(line), price < line, np.nan)
    market_stage = pf0.states(np.mean([pf0.stage(**bars[k])[0] for k in ('QQQ', 'SPY')], axis=0))
    rec = recipe(asset, variant)
    acc = asset['account']
    sessions = range(di[period[0]], di[period[1]] + 1)
    key = (period[0], period[1])
    if books is not None and key in books:
        pending, completed, ep = books[key]
    else:
        pending, completed, ep = rec.universe.build(panel, features, regime, market_stage, sessions,
                                                    acc['limits'])
        if books is not None:
            books[key] = pending, completed, ep
    exposure = None
    if variant == 'MW-b+SKWC':
        rules = account_rules(acc['leverage'], risk=rec.queue.risk)
        exposure = ar4.Exposure(acc['exposure'], panel['e9'], False)
        rec = replace(rec, gate=replace(rec.gate, customize=exposure.observe_gate))
    else:
        rules = account_rules('L1', risk=rec.queue.risk)
    audit = evaluator.execution_timing()
    mask = mask_for(panel['close'].shape, seed)
    curve, trades, gate, track = engine.simulate(
        panel, features, pending, ep, ctx, below, None, inputs_.scores[:n], mask, rules, period,
        gate_hook=rec.gate, universe=rec.universe, ranker=rec.ranker, queue=rec.queue, manager=rec.manager,
        audit=audit, regime=exposure)
    tape = dict(curve=curve, trades=trades, margin=track['margin'], gate=list(gate.trace.values()))
    cash_err, _ = check_ledger(tape, panel, ctx, track, audit, rules, rec)
    gate.audit(tape, track, rules, di)
    if len(audit.path_unknown) or not cash_err < 1e-8:
        raise AssertionError('v5 account failed the execution timing or cash ledger check')
    return Account(curve, trades, gate, track, rec.manager, (pending, completed, ep), cash_err)


def mask_for(shape, seed):
    """The seed's random 2% entry mask, bit for bit the one of the replays (studies/martin_luk/flow/lab/ms1_helpers.py,
    moved there from the untracked round MS1/measure.py; same PCG64 rows); seed 0 masks nothing."""
    if seed == 0:
        return None
    rng = np.random.default_rng(1000 + seed)
    mask = np.empty(shape, dtype=bool)
    for row in mask:
        row[:] = rng.random(shape[1]) < .02
    return mask


def by_year(account):
    """Calendar-year returns of the account (the last year to its last session)."""
    from studies.trader_replication import runner as RN
    days = account.curve['days']
    return RN.years_until(np.asarray(account.curve['equity']), days, days[-1])


# ---------------------------------------------------------------- board result (runner.run shape)

WHY = {'stop': '跌破止损', 'gap_stop': '跳空跌破止损', 'entry_day_prior_low': '当天跌破昨低止损',
       'signal_low': '收盘跌破止损', 'ema9': '收盘跌破 9 EMA', 'ema21': '收盘跌破 21 EMA',
       'top_drawdown': '账户回撤防守：收盘跌破 9 EMA', 'stale': '5 天没走出来',
       'climax_trim': '放量冲顶减仓', 'extension_trim': '远离 9 EMA 减仓', 'margin_call': '保证金不足减仓',
       'weak_close': '弱收盘'}
SETUP = {'A': '突破昨高（挂单）', 'B': 'EP 跳空（开盘）'}


def _stage(phase):
    return {'open': 'open', 'intraday': 'intraday'}.get(phase, 'close')


def board_result(system, panel, account, inputs_, bars, days=1, mode=None):
    """runner.run's dict for the board: the last `days` sessions' buys / sells, unfilled orders, holdings with the
    stop and close-exit line in force for the next session, the account and its check."""
    from studies.trader_replication import runner as RN
    dates = [str(d) for d in panel['days']]
    codes = [str(c) for c in panel['codes']]
    col = {c: j for j, c in enumerate(codes)}
    T = len(dates) - 1
    cdays = account.curve['days']
    curve = np.asarray(account.curve['equity'], float)
    ci = {d: i for i, d in enumerate(cdays)}
    window = dates[max(T - days + 1, 0):T + 1]
    equity = float(curve[-1])

    def prev_eq(day):
        k = ci[day]
        return float(curve[k - 1]) if k > 0 else 1.0

    phase = {(a['day'], a['code']): a['phase'] for a in account.track['entry_attempts'] if a['reason'] == 'filled'}
    buys, sells = [], []
    for t in account.trades:
        ex = t['executions']
        setup = SETUP.get(t['channel'], t['channel'])
        if t['entry'] in window:
            buys.append(dict(code=t['code'], day=t['entry'], setup=setup, side=t['side'], price=t['fill'],
                             stop=t['stop'], weight=ex[0]['shares'] * ex[0]['price'] / prev_eq(t['entry']),
                             stage=_stage(phase.get((t['entry'], t['code'])))))
        exits = [e for e in ex if e['action'] not in ('entry', 'add', 'end')]
        for e in ex:
            if e['time'] not in window or e['action'] in ('entry', 'end'):
                continue
            if e['action'] == 'add':
                buys.append(dict(code=t['code'], day=e['time'], setup='加码', side=t['side'], price=e['price'],
                                 stop=None, stage='open', weight=e['shares'] * e['price'] / prev_eq(e['time'])))
                continue
            sells.append(dict(code=t['code'], day=e['time'], why=WHY.get(e['action'], e['action']), side=t['side'],
                              stage='intraday' if e['action'] in ('stop', 'entry_day_prior_low') else 'open',
                              price=e['price'], ret=t['side'] * (e['price'] / t['fill'] - 1),
                              full=bool(exits) and e is exits[-1] and t['why'] != 'end'))
    pending = account.book[0]
    scores = inputs_.scores
    opened = {(t['code'], t['entry']) for t in account.trades}
    wanted = []
    for day in window:
        d = dates.index(day)
        held = {t['code'] for t in account.trades if t['entry'] < day <= t['exit']}     # held at the open
        names = sorted(pending.get(d, {}), key=lambda j: -scores[d, j] if np.isfinite(scores[d, j]) else np.inf)
        for j in names:
            c = codes[j]
            if (c, day) in opened or c in held:
                continue
            channel = pending[d][j]
            if channel == 'B':
                price, stop = account.book[2][d][j]
            else:
                price, stop = float(panel['high'][d - 1, j]), float(panel['low'][d - 1, j])
            wanted.append(dict(code=c, day=day, setup=SETUP.get(channel, channel), side=1, price=float(price),
                               stop=float(stop), score=float(scores[d, j]) if np.isfinite(scores[d, j]) else None))
    seen = account.manager.seen
    e9, e21, low = panel['e9'], panel['e21'], panel['low']
    holdings = []
    for t in (t for t in account.trades if t['why'] == 'end'):
        j = col[t['code']]
        d0 = dates.index(t['entry'])
        info = seen.get((j, d0))
        q = info['q'] if info else None
        ema21 = bool(q and q.daily_exit_ema21)
        confirmed = bool(q and q.ema_stop_confirmed)
        defending = bool(info and info['defending'] and info['day'] == T)
        stop0 = float(t['stop'])
        stop = account.manager.overnight_stop(q, low[d0, j]) if q is not None else stop0
        trail_name = 'ema9' if (defending or not ema21) else 'ema21'
        line = e9 if trail_name == 'ema9' else e21
        seen_rows = np.flatnonzero(np.isfinite(panel['close'][:T + 1, j]))
        close = float(panel['close'][seen_rows[-1], j]) if len(seen_rows) else t['fill']
        risk = abs(t['fill'] - stop0)
        shares = t['state']['shares']
        pending_exit = info['decision'][0] if info and info['day'] == T and info['decision'] else None
        adds = sum(e['action'] == 'add' for e in t['executions'])
        targets = account.manager.proof_targets
        holdings.append(dict(
            code=t['code'], entry_day=t['entry'], setup=SETUP.get(t['channel'], t['channel']), side=t['side'],
            fill=t['fill'], close=close, close_day=dates[seen_rows[-1]] if len(seen_rows) else t['entry'],
            tradable=bool(np.isfinite(panel['close'][T, j])), ret=close / t['fill'] - 1,
            r_now=(close - t['fill']) / risk if risk else None, stop=float(stop), stop_initial=stop0,
            stop_raised=bool(confirmed and stop > stop0), trail=float(line[T, j]), trail_name=trail_name,
            next_trim=None, trim_frac=0., next_add=(t['fill'] + risk) if adds < len(targets) else None,
            day_trim_pending=False, trim_day=0, trim_day_frac=0., trim_day_profit=0., next_target=None,
            target_name='', max_days=0, short_trim_day_pending=False, short_trim_day=0, short_trim_day_frac=0,
            trim_signal='', trim_signal_frac=0, breakeven=None,
            exit_pending=WHY.get(pending_exit, pending_exit) if pending_exit else None,
            weight=shares * close / equity, days=int(T - d0)))
    closed = [t for t in account.trades if t['why'] != 'end']
    wins = [t for t in closed if t['pnl'] > 0]
    peak = np.maximum.accumulate(np.concatenate([[1.0], curve]))[1:]
    item = account.gate.trace[T]
    gross = account.track['gross']
    from studies.trader_replication.exposure import summarize_exposure
    out = dict(id=system.id, name='Martin Luk', version=system.version, status=system.status, label=system.label,
               style=system.style, market='us', data=panel.get('digest'), last_day=dates[T], days=days,
               equity_history=RN.bounded_history(cdays, curve, dates[T]), strategy=system.strategy,
               buys=buys, sells=sells, wanted=wanted, holdings=holdings,
               gate_today=bool(item['max_new'] > 0),
               gate_detail=dict(index_below=item['index_below'], feedback=item['feedback'],
                                budget_tier=item.get('budget_tier'), entry_gross=item.get('entry_gross'),
                                max_gross=item['max_gross'], max_new=item['max_new'], confirmed=item.get('confirmed')),
               account=dict(since=account.curve['days'][0], ret=equity - 1, maxdd=float(np.max(1 - curve / peak)),
                            trades=len(closed), win=len(wins) / len(closed) if closed else None,
                            exposure=float(sum(h['weight'] for h in holdings)), short_exposure=0.,
                            gross_today=float(gross[-1]), exposure_breathing=summarize_exposure(gross, 2.8)),
               freeze=system.freeze, registered=getattr(system, 'registered', ''),
               forward=RN.forward(curve, cdays, account.trades, system.freeze),
               inputs=dict(source=inputs_.source, key=inputs_.key))
    out['check'] = check(curve, cdays, mode)
    return out


def code_digest():
    """The twin's code and frozen inputs: a stored comparison only counts for the same digest."""
    from studies.martin_luk.flow.lab import ar4, engine, hl1
    h = hashlib.sha256()
    for path in (Path(__file__), ASSET, Path(engine.__file__), Path(ar4.__file__), Path(hl1.__file__)):
        h.update(_sha(path).encode())
    h.update(model_digest().encode())                   # refs, scoring modules and SCORE_VERSION
    return h.hexdigest()[:16]


def check(curve, cdays, mode):
    """Compare the calendar-year returns up to the stored cut with v5_compare.json for the same data mode."""
    from studies import trader_data as TD
    from studies.trader_replication import runner as RN
    if not COMPARE.exists():
        return dict(ok=None, status='missing')
    record = json.loads(COMPARE.read_text(encoding='utf-8'))
    ref = record.get('modes', {}).get(TD.resolve_mode(mode))
    if not ref or record.get('code_digest') != code_digest():
        return dict(ok=None, status='missing')
    mine = RN.years_until(curve, cdays, ref['until'])
    diff = max((abs(mine.get(y, np.nan) - v) for y, v in ref['by_year'].items()), default=0.)
    ok = bool(diff < 1e-9)
    return dict(ok=ok, status='passed' if ok else 'failed', replay=mine, research=ref['by_year'],
                until=ref['until'], max_diff=float(diff))


def run(system, market, mode=None, days=1, A=None, *, log=None):
    """systems.System.board_run: the registered v5 account on the newest panel (A = the provisional panel)."""
    from studies.trader_replication import panels
    if market != 'us':
        raise ValueError('The v5 twin runs on US data only')
    log = log or (lambda *a: print(*a, file=sys.stderr, flush=True))
    raw = A if A is not None else panels.load('us', mode=mode)
    panel = prepare(raw)
    panel['digest'] = raw.get('digest')
    asset, refs = load_asset()
    bars, _ = benchmark_bars(panel['days'], asset)
    last = str(panel['days'][-1])
    for sym in ('QQQ', 'IWM'):
        if not np.isfinite(bars[sym]['close'][-2]):
            raise RuntimeError(f'US.{sym} has no bar on {panel["days"][-2]}: refresh data/martin-luk-benchmarks-live')
    data = inputs(panel, bars, asset, refs, log=log)
    account = simulate(panel, data, bars, asset, (START, last))
    return board_result(system, panel, account, data, bars, days=days, mode=mode)


def main(argv):
    from studies import trader_data as TD
    from studies.trader_replication import systems as SY
    action = argv[1] if len(argv) > 1 else 'run'
    mode = argv[2] if len(argv) > 2 else 'frozen'
    raw = TD.load('us', mode=mode, update=False)
    if action == 'build':
        panel = prepare(raw)
        asset, refs = load_asset()
        bars, _ = benchmark_bars(panel['days'], asset)
        inputs(panel, bars, asset, refs)
        return
    t0 = perf_counter()
    r = run(SY.get('martin_luk'), 'us', mode, 1, A=raw)
    print(r['label'], r['last_day'], f"account {r['account']['ret']:+.3f}", 'buys', [b['code'] for b in r['buys']],
          'sells', [s['code'] for s in r['sells']], 'holdings', [h['code'] for h in r['holdings']],
          'check', r['check'].get('status'), f'{perf_counter() - t0:.1f}s', flush=True)


if __name__ == '__main__':
    main(sys.argv)
