"""Verify the v5 twin against the sealed research runs and write the board's comparison record (run by hand).

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python"
    $PY -m studies.martin_luk.v5_verify            # -> reports/v5_compare.json, reports/v5_twin_summary.json

Checks (references read from /root/replication-jobs, only here):
  1. inputs: regime and U-nb-11 score grid vs the sealed caches (selection grid 2024-25 on frozen data, the 2026
     live evaluation's grids on live data);
  2. accounts, bit for bit: ledger sha256 of 2024-25 seeds 0-2 (hl1 fast-pooled MW-b / SK+WC) and of the
     2026-01-02..2026-11-20 seeds 0-10 (eval-2026-live ledgers), plus the 11-seed means;
  3. causal prefix: on the live panel, the account to 2026-10-16 equals the account to 2026-11-20 cut at
     2026-10-16 (0.00e+00); the frozen panel's account to 2026-10-16 is compared too and its difference reported
     (live re-adjusts earlier prices after later corporate actions, so the two panels differ in their history);
  4. the scorecard numbers: by year, trades, win rate, payoff, holding, exposure breathing; L1 control;
  5. his 2024-25 dated longs through in_pool -> setup_pending -> funded_reserved -> triggered -> filled (in-sample:
     the model was fitted on 2024-25), and which raw U-nb-11 interval ratios are not unimodal.
"""
from __future__ import annotations

from collections import defaultdict
import gc
import gzip
import json
from pathlib import Path
import resource
from statistics import fmean, median
import sys
from time import perf_counter

import numpy as np

from studies.martin_luk import twin_v5 as V

JOBS = Path('/root/replication-jobs')
REPORTS = V.ROOT / 'studies/martin_luk/reports'
CUT = '2026-10-16'
LIVE_END = '2026-11-20'
SEEDS = tuple(range(11))


def log(*a):
    print(*a, flush=True)


def rss():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def load(mode):
    from studies import trader_data as TD
    raw = TD.load('us', mode=mode, update=False)
    panel = V.prepare(raw)
    panel['digest'] = raw['digest']
    asset, refs = V.load_asset()
    bars, _ = V.benchmark_bars(panel['days'], asset)
    t0 = perf_counter()
    data = V.inputs(panel, bars, asset, refs, log=log)
    log(f'[{mode}] inputs {data.source} in {perf_counter() - t0:.1f}s, RSS {rss():.0f} MiB')
    return panel, bars, asset, data


def grid_diff(a, b):
    both = np.isfinite(a) & np.isfinite(b)
    return dict(max_abs=float(np.max(np.abs(a[both] - b[both]))) if both.any() else 0.,
                mask_diff=int(np.count_nonzero(np.isfinite(a) != np.isfinite(b))), cells=int(both.sum()))


def input_parity(mode, panel, data):
    days = [str(d) for d in panel['days']]
    out = {}
    if mode == 'frozen':
        ref = np.load(JOBS / 'eval-2026/cache/regime_2023_2026.npz')
        n = days.index('2025-12-31') + 1
        d24 = days.index('2024-01-02')
        old = np.load(JOBS / 'sl7/pooled-U-nb-11.npy', mmap_mode='r')
        assert old.shape == (n, len(panel['codes']))
        out['scores_2024_25_vs_selection_grid'] = grid_diff(data.scores[d24:n], np.asarray(old[d24:n]))
        changed = 0
        for d in range(d24, n):
            a, b = data.scores[d], np.asarray(old[d])
            fin = np.flatnonzero(np.isfinite(a) & np.isfinite(b))
            if len(fin) and not np.array_equal(fin[np.argsort(-a[fin], kind='stable')],
                                               fin[np.argsort(-b[fin], kind='stable')]):
                changed += 1
        out['scores_2024_25_rank_order_changed_sessions'] = changed
        out['scores_2024_25_sessions'] = n - d24
        span = slice(d24, n)
    else:
        ref = np.load(JOBS / 'eval-2026-live/regime_2023_2026_live.npz')
        old = np.load(JOBS / 'eval-2026-live/scores-U-nb-11-live.npy', mmap_mode='r')
        d0 = days.index('2025-12-29')
        out['scores_2026_vs_live_grid'] = grid_diff(data.scores[d0:len(days)], np.asarray(old[d0:]))
        span = slice(days.index('2024-01-02'), len(days))
    for k in ('stock_score', 'theme_score'):
        a, b = getattr(data, k)[span], ref[k][span]
        out[f'{k}_max_abs'] = float(np.nanmax(np.abs(a - b)))
        out[f'{k}_nan_equal'] = bool(np.array_equal(np.isnan(a), np.isnan(b)))
    act = lambda s, t: (s >= -.5) | (t >= -.5)
    out['active_mismatches'] = int(np.count_nonzero(act(data.stock_score[span], data.theme_score[span])
                                                    != act(ref['stock_score'][span], ref['theme_score'][span])))
    log(f'[{mode}] input parity {out}')
    return out


def digest(account):
    from studies.martin_luk.flow.r040_search import digest as d
    return d([account.trades, account.curve])


def trade_stats(account, panel, start, end):
    """Closed long trades entered in [start, end] and exited by end, with the reference report's measures."""
    di = {str(d): i for i, d in enumerate(panel['days'])}
    trades = [t for t in account.trades if start <= t['entry'] <= end]
    closed = [t for t in trades if t['exit'] <= end and t['why'] != 'end']

    def invested(t):
        inv = sum(e['shares'] * e['price'] for e in t['executions'] if e['action'] in ('entry', 'add'))
        return t['pnl'] / inv if inv > 0 else 0.

    wins = [t for t in closed if t['pnl'] > 0]
    losses = [t for t in closed if t['pnl'] <= 0]
    mw = fmean(map(invested, wins)) if wins else 0.
    ml = fmean(map(invested, losses)) if losses else 0.
    hold = [di[t['exit']] - di[t['entry']] + 1 for t in closed]
    pnl = sorted((t['pnl'] for t in closed), reverse=True)
    total = sum(p for p in pnl if p > 0)
    return dict(entries=len(trades), closed=len(closed), win=len(wins) / len(closed) if closed else None,
                avg_win=mw, avg_loss=ml, payoff=mw / abs(ml) if ml < 0 else None,
                hold_median=float(median(hold)) if hold else None,
                hold_win_median=float(median([di[t['exit']] - di[t['entry']] + 1 for t in wins])) if wins else None,
                top10_share=float(sum(pnl[:10]) / total) if total > 0 else None,
                adds=sum(e['action'] == 'add' for t in trades for e in t['executions']))


def window(account, start, end):
    days, eq = account.curve['days'], np.asarray(account.curve['equity'])
    idx = [i for i, d in enumerate(days) if start <= d <= end]
    base = eq[idx[0] - 1] if idx[0] > 0 else 1.
    seg = np.r_[base, eq[idx]]
    gross = np.asarray(account.track['gross'])[idx]
    opened = np.asarray(account.track['open'])[idx]
    from studies.trader_replication.exposure import summarize_exposure
    return dict(ret=float(seg[-1] / seg[0] - 1), maxdd=float(np.max(1 - seg / np.maximum.accumulate(seg))),
                exposure=summarize_exposure(gross, 2.8), open_mean=float(opened.mean()), open_max=int(opened.max()))


def tiers(account, start, end):
    from collections import Counter
    rows = [g for g in account.gate.trace.values() if start <= g['day'] <= end]
    return dict(Counter(g.get('budget_tier') for g in rows)), dict(Counter(str(g['max_gross']) for g in rows))


LEDGER = V.ROOT / 'studies/martin_luk/notes/trades.csv'


def his_longs():
    """His dated long trades of the 2024-25 selection period only (2026 rows are the holdout: never read here)."""
    import csv
    out = []
    with LEDGER.open(encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            day = row['entry_date'] or ''
            if row['side'] == 'long' and '2024-01-01' <= day <= '2025-12-31':
                out.append(dict(code=f"US.{row['ticker']}", day=day, lo=row['window_lo'] or day,
                                hi=min(row['window_hi'] or day, '2025-12-31')))
    return out


def funnel(panel, data, bars, asset, account, features, r74_trades=None, reserved=None):
    """His dated 2024-25 longs through the board account's stages, each inside his window and each on the same
    session as the stage before it:
        in_pool          the liquid watch pool (watch & prior 20-day turnover >= the floor);
        setup_pending    in the pending book (near the 9 EMA with a recent setup; a candidate, not yet an order);
        funded_reserved  money reserved for its resting order the night before (funded_prefix, by score);
        triggered        the session crossed the prior high, so the order went to the engine (an entry attempt);
        filled           bought.
    `reserved` is {session index: reserved names} recorded from the queue (record_reservations); against the
    same-pool random expectation (entries per day / pending names per day)."""
    from types import SimpleNamespace
    from studies.martin_luk.flow.lab.cache import prior_liquidity
    from studies.martin_luk.flow.rounds.PF0 import features as pf0
    days = [str(d) for d in panel['days']]
    di = {d: i for i, d in enumerate(days)}
    col = {str(c): j for j, c in enumerate(panel['codes'])}
    regime = SimpleNamespace(stock_score=data.stock_score, theme_score=data.theme_score)
    market = pf0.states(np.mean([pf0.stage(**bars[k])[0] for k in ('QQQ', 'SPY')], axis=0))
    pending = account.book[0]
    reserved = reserved or {}
    floor = asset['account']['liquidity_floor']
    bought = {(t['code'], t['entry']) for t in account.trades}
    attempted = {(a['code'], a['day']) for a in account.track['entry_attempts']}
    entries = defaultdict(int)
    for t in account.trades:
        entries[t['entry']] += 1
    r74 = {(t['code'], t['entry']) for t in (r74_trades or []) if t['side'] > 0}
    stages = ('in_pool', 'setup_pending', 'funded_reserved', 'triggered', 'filled')
    rows = []
    for x in his_longs():
        span = [d for d in days if x['lo'] <= d <= x['hi']]
        j = col.get(x['code'])
        row = dict(x, on_panel=j is not None and bool(span), r74=False, bought_any=False, random=0.,
                   **{s: False for s in stages})
        if row['on_panel']:
            for d in span:
                k = di[d]
                f = features.eligible(panel, regime, market, k, asset['account']['limits'])
                reached = [bool(f['watch'][j] & prior_liquidity(panel['turnover'], k, floor)[j]),
                           j in pending.get(k, {}), j in reserved.get(k, ()), (x['code'], d) in attempted,
                           (x['code'], d) in bought]
                for s, ok in zip(stages, np.logical_and.accumulate(reached)):
                    row[s] |= bool(ok)
                row['bought_any'] |= (x['code'], d) in bought
                row['r74'] |= (x['code'], d) in r74
                if j in pending.get(k, {}):
                    row['random'] = max(row['random'], min(1., entries.get(d, 0) / max(1, len(pending[k]))))
        rows.append(row)
    total = lambda key: sum(bool(r[key]) for r in rows)
    return dict(measurable=len(rows), on_panel=total('on_panel'), **{s: total(s) for s in stages},
                bought=total('bought_any'), r74_bought=total('r74') if r74_trades is not None else None,
                random_expected=float(sum(r['random'] for r in rows)), rows=rows,
                note='stages chained on the same session inside his window; bought = any fill inside the window')


class record_reservations:
    """Record the names the board queue reserves money for each session (ar4.BudgetQueue.reserve, unchanged)."""

    def __init__(self, log):
        self.log = log

    def __enter__(self):
        from studies.martin_luk.flow.lab import ar4
        self.orig = original = ar4.BudgetQueue.reserve
        log = self.log

        def reserve(queue, d, *args, **kwargs):
            out = original(queue, d, *args, **kwargs)
            log[d] = set(out)
            return out
        ar4.BudgetQueue.reserve = reserve

    def __exit__(self, *exc):
        from studies.martin_luk.flow.lab import ar4
        ar4.BudgetQueue.reserve = self.orig


def raw_ratio_shapes(asset):
    """The frozen U-nb-11 interval columns whose raw five-bin log ratios are not unimodal (the fit uses the raw
    ratios, no unimodal projection)."""
    from studies.trader_replication.preference import is_unimodal
    return {name: dict(log_ratio=[round(float(v), 3) for v in spec['log_ratio']], unimodal=bool(is_unimodal(spec['log_ratio'])))
            for name, spec in asset['model']['peaks'].items()}


def r74_rows(mode, periods, keep_trades=False):
    """The legacy board version R74 + S7 (martin_luk_r74) on the same data, through runner.run's own simulate."""
    from studies import trader_data as TD
    from studies.trader_replication import panels, system as Y, systems as SY
    x = SY.get('martin_luk_r74')
    st, cfg = x.study, x.config
    with mock_load(TD):
        A = st.arrays('us', mode=mode)
    entries, rules, mask, pool = st.build(A, cfg, {})
    ema = st.ema_inputs(A, pool, rules)
    dates = [str(d) for d in A['days']]
    curve, cdates, tr = Y.simulate(st.px(A), ema, rules, entries, SY.START, dates[-1], audit=True)
    cdates = [str(d) for d in cdates]
    curve = np.asarray(curve, float)
    di = {d: i for i, d in enumerate(dates)}
    out = {}
    for key, (a, b) in periods.items():
        if b > dates[-1]:
            continue
        idx = [i for i, d in enumerate(cdates) if a <= d <= b]
        base = curve[idx[0] - 1] if idx[0] > 0 else 1.
        seg = np.r_[base, curve[idx]]
        closed = [t for t in tr if a <= t['entry'] <= b and t['exit'] <= b and t['why'] != 'end']
        longs = [t for t in closed if t['side'] > 0]
        wins = [t for t in closed if t['ret'] > 0]
        losses = [t for t in closed if t['ret'] <= 0]
        mw = fmean(t['ret'] for t in wins) if wins else 0.
        ml = fmean(t['ret'] for t in losses) if losses else 0.
        out[key] = dict(ret=float(seg[-1] / seg[0] - 1), maxdd=float(np.max(1 - seg / np.maximum.accumulate(seg))),
                        closed=len(closed), longs=len(longs), shorts=len(closed) - len(longs),
                        win=len(wins) / len(closed) if closed else None, avg_win=mw, avg_loss=ml,
                        payoff=mw / abs(ml) if ml < 0 else None,
                        hold_median=float(median([di[t['exit']] - di[t['entry']] + 1 for t in closed])) if closed else None)
    del entries, mask, pool, A
    return (out, tr) if keep_trades else out


class mock_load:
    """Read the stored live sessions only (no calendar call) while the R74 study loads its panel."""

    def __init__(self, TD):
        self.TD = TD

    def __enter__(self):
        from studies.trader_replication import panels
        self.orig = panels.load
        panels.load = lambda market, upto=None, mode=None: self.TD.load(market, mode=mode, upto=upto, update=False)

    def __exit__(self, *exc):
        from studies.trader_replication import panels
        panels.load = self.orig


def main():
    t_all = perf_counter()
    summary = dict(parity={}, accounts={}, scorecard={})

    # ---------------- frozen panel: 2024-25 parity, continuous account to 2026-10-16
    panel, bars, asset, data = load('frozen')
    summary['parity']['inputs_frozen'] = input_parity('frozen', panel, data)
    from studies.martin_luk.flow.lab import engine
    features = engine.Features(panel)
    books = {}
    hl1 = json.loads((JOBS / 'hl1/fast-pooled.json').read_text(encoding='utf-8'))['rows']['MW-b / SK+WC']
    sel = json.loads((JOBS / 'eval-2026-live/selection_2425_11seed.json').read_text(encoding='utf-8'))
    rows, compounds = {}, []
    for seed in SEEDS:
        t0 = perf_counter()
        acc = V.simulate(panel, data, bars, asset, ('2024-01-02', '2025-12-31'), seed, features=features, books=books)
        sha = digest(acc)
        compounds.append(acc.curve['equity'][-1] - 1)
        ref = hl1.get(str(seed), {}).get('ledger_sha256')
        rows[seed] = dict(sha256=sha, reference=ref, exact=None if ref is None else sha == ref,
                          compound=compounds[-1])
        log(f'[2024-25] seed {seed}: {compounds[-1]:+.4f} sha {"=" if sha == ref else "?" if ref is None else "!="} '
            f'{perf_counter() - t0:.1f}s RSS {rss():.0f}')
    ref_mean = sel['pooled']['MW-b+SKWC']['compound']
    summary['parity']['accounts_2024_25'] = dict(
        seeds=rows, mean=fmean(compounds), reference_mean=ref_mean, mean_diff=abs(fmean(compounds) - ref_mean),
        exact_seeds=[s for s, r in rows.items() if r['exact']], reference='hl1/fast-pooled.json MW-b / SK+WC; '
        'eval-2026-live/selection_2425_11seed.json pooled MW-b+SKWC')
    reserved = {}
    with record_reservations(reserved):
        board_frozen = V.simulate(panel, data, bars, asset, (V.START, CUT), 0, features=features, books=books)
    l1_frozen = V.simulate(panel, data, bars, asset, (V.START, CUT), 0, features=features, books=books,
                           variant='L1+SKWC')
    frozen_by_year = V.by_year(board_frozen)
    r74_frozen, r74_trades = r74_rows('frozen', dict(y2024=('2024-01-02', '2024-12-31'),
                                                     y2025=('2025-01-02', '2025-12-31'),
                                                     y2026_oct16=('2026-01-02', CUT)), keep_trades=True)
    summary['funnel_2024_25'] = funnel(panel, data, bars, asset, board_frozen, features, r74_trades, reserved)
    summary['raw_ratio_shapes'] = raw_ratio_shapes(asset)
    log(f"[funnel 2024-25] { {k: v for k, v in summary['funnel_2024_25'].items() if k != 'rows'} }")
    del features, books, r74_trades, reserved
    frozen_panel_days = [str(d) for d in panel['days']]
    frozen_trades = board_frozen.trades
    frozen_curve = board_frozen.curve
    summary['accounts']['frozen'] = dict(by_year=frozen_by_year, last=frozen_panel_days[-1],
                                         sha256=digest(board_frozen))
    del panel, data
    gc.collect()

    # ---------------- live panel: 2026 parity, prefix invariance, continuous account to 2026-11-20
    panel, bars, asset, data = load('live')
    summary['parity']['inputs_live'] = input_parity('live', panel, data)
    features = engine.Features(panel)
    books = {}
    ref_tapes = {}
    with gzip.open(JOBS / 'eval-2026-live/ledgers_live_2026_1120.jsonl.gz', 'rt', encoding='utf-8') as f:
        for line in f:
            r = json.loads(line)
            if r['name'] == 'MW-b+SKWC' and r['leverage'] == 'L2.8' and r['period'] == ['2026-01-02', LIVE_END]:
                ref_tapes[r['seed']] = r['sha256']
    rows, rets_nov, rets_oct = {}, [], []
    for seed in SEEDS:
        t0 = perf_counter()
        acc = V.simulate(panel, data, bars, asset, ('2026-01-02', LIVE_END), seed, features=features, books=books)
        sha = digest(acc)
        eq = dict(zip(acc.curve['days'], acc.curve['equity']))
        rets_nov.append(eq[LIVE_END] - 1)
        rets_oct.append(eq[CUT] - 1)
        rows[seed] = dict(sha256=sha, reference=ref_tapes.get(seed), exact=sha == ref_tapes.get(seed))
        log(f'[2026 live] seed {seed}: {rets_nov[-1]:+.4f} sha {"=" if rows[seed]["exact"] else "!="} '
            f'{perf_counter() - t0:.1f}s RSS {rss():.0f}')
    ev = json.loads((JOBS / 'eval-2026-live/evaluation_live_2026_1120.json').read_text(encoding='utf-8'))
    summary['parity']['accounts_2026_live'] = dict(
        seeds=rows, mean_oct=fmean(rets_oct), mean_nov=fmean(rets_nov),
        reference_mean_oct=ev['summary_oct']['MW-b+SKWC__L2.8']['ret_mean'],
        reference_mean_nov=ev['summary_nov']['MW-b+SKWC__L2.8']['ret_mean'],
        exact_seeds=[s for s, r in rows.items() if r['exact']],
        reference='eval-2026-live/ledgers_live_2026_1120.jsonl.gz, evaluation_live_2026_1120.json')

    board = V.simulate(panel, data, bars, asset, (V.START, LIVE_END), 0, features=features, books=books)
    to_cut = V.simulate(panel, data, bars, asset, (V.START, CUT), 0, features=features, books=books)
    n = len(to_cut.curve['days'])
    eq_diff = float(np.max(np.abs(np.asarray(board.curve['equity'][:n]) - np.asarray(to_cut.curve['equity']))))
    from studies.martin_luk.flow.r040_search import digest as dg
    closed_cut = [t for t in to_cut.trades if t['why'] != 'end']
    closed_full = [t for t in board.trades if t['exit'] <= CUT and t['why'] != 'end']
    same_closed = dg(closed_cut) == dg(closed_full)
    log(f'[prefix live] ..{CUT} vs ..{LIVE_END}: eq_diff={eq_diff:.2e}, closed {len(closed_cut)} same={same_closed}')
    # the frozen panel's account against the live one (different price history; reported, not asserted)
    k = min(len(frozen_curve['days']), n)
    fz = np.asarray(frozen_curve['equity'][:k])
    lv = np.asarray(board.curve['equity'][:k])
    frozen_closed = {(t['code'], t['entry'], t['exit']) for t in frozen_trades if t['why'] != 'end'}
    live_closed = {(t['code'], t['entry'], t['exit']) for t in closed_full}
    first = next((d for d, a, b in zip(frozen_curve['days'], fz, lv) if a != b), None)
    summary['parity']['prefix'] = dict(
        live_cut_vs_live_full=dict(eq_diff=eq_diff, closed=len(closed_cut), closed_identical=same_closed),
        frozen_vs_live=dict(eq_max_abs=float(np.max(np.abs(fz - lv))), first_diverging_day=first,
                            ret_frozen_at_cut=float(fz[-1] - 1), ret_live_at_cut=float(lv[-1] - 1),
                            closed_frozen=len(frozen_closed), closed_live=len(live_closed),
                            closed_common=len(frozen_closed & live_closed)))
    log(f'[prefix frozen vs live] {summary["parity"]["prefix"]["frozen_vs_live"]}')
    l1 = V.simulate(panel, data, bars, asset, (V.START, LIVE_END), 0, features=features, books=books,
                    variant='L1+SKWC')

    # ---------------- scorecard rows (board account, seed 0, continuous from 2024-01-02)
    periods = dict(y2024=('2024-01-02', '2024-12-31'), y2025=('2025-01-02', '2025-12-31'),
                   y2026_oct16=('2026-01-02', CUT), y2026_nov20=('2026-01-02', LIVE_END),
                   live_month=('2026-10-19', LIVE_END))
    card = {}
    for name, acc in (('v5', board), ('L1', l1)):
        card[name] = {}
        for key, (a, b) in periods.items():
            card[name][key] = dict(window(acc, a, b), **trade_stats(acc, panel, a, b))
            if name == 'v5':
                card[name][key]['tiers'], card[name][key]['gross_caps'] = tiers(acc, a, b)
    card['v5_frozen_to_cut'] = {key: dict(window(board_frozen, a, b), **trade_stats(board_frozen, panel, a, b))
                                for key, (a, b) in periods.items() if b <= CUT}
    card['l1_frozen_by_year'] = V.by_year(l1_frozen)
    del features, books, data
    gc.collect()
    card['r74'] = dict(frozen=r74_frozen, live=r74_rows('live', periods))
    summary['scorecard'] = card
    summary['accounts']['live'] = dict(by_year=V.by_year(board), last=LIVE_END, sha256=digest(board))

    # ---------------- comparison record for the board check
    compare = dict(
        system='martin_luk', version='v5 MW-b+SKWC (L2.8)', code_digest=V.code_digest(), seed=0, start=V.START,
        modes=dict(frozen=dict(until=CUT, by_year=frozen_by_year, data=summary['accounts']['frozen']['sha256']),
                   live=dict(until=LIVE_END, by_year=summary['accounts']['live']['by_year'],
                             data=summary['accounts']['live']['sha256'])),
        note='by_year: calendar-year returns of the board account (seed 0, from 2024-01-02) cut at until, '
             'per data mode; runner check compares the replay with these to 1e-9')
    (REPORTS / 'v5_compare.json').write_text(json.dumps(compare, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    summary['seconds'] = perf_counter() - t_all
    summary['peak_rss_mib'] = rss()
    (REPORTS / 'v5_twin_summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1,
                                                              default=float) + '\n', encoding='utf-8')
    log(f'[done] {summary["seconds"]:.0f}s peak RSS {summary["peak_rss_mib"]:.0f} MiB')


if __name__ == '__main__':
    main()
