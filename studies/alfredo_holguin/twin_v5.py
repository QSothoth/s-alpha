"""Alfredo Holguin's v5 twin (reports/v5_chosen.json): the preference fit on his 2025 selection-period trades, the
selection replay, the 2026 review after the freeze, the causal prefix, and the plain-stock proxy of the same sales
beside the option account (the user's 2026-11-18 view: our option pricing is not exact).

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"
    $PY -m studies.alfredo_holguin.twin_v5 fit                      # writes reports/v5_preference.json
    $PY -m studies.alfredo_holguin.twin_v5 select                   # the panel ends 2025-12-31
    $PY -m studies.alfredo_holguin.twin_v5 final frozen|live|prefix      # in this order, once
    $PY -m studies.alfredo_holguin.twin_v5 refresh frozen|live|prefix    # the same spec, no new look

The fit reads the symbol and entry day of rows entered by fit.end and nothing else: a later row is dropped on its
date before any other field is used, and the panel and option arrays end with fit.end.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import sys

import numpy as np

from studies.alfredo_holguin import replicate as H
from studies import trader_data as TD
from studies.trader_data import symbols
from studies.trader_replication import preference as PR, twin_kit as K
from studies.trader_replication.exposure import summarize_exposure

TRADER = 'alfredo_holguin'
LEGACY = ('err7.json', 'OWN180Y')
HOLDOUT, LIVE_START = '2026-01-02', '2026-10-19'
HIS_END = '2026-05-29'          # the last week of his table
DRAWS = 20
COST = .0005                    # the stock proxy's cost each way (study.COSTS US)


class Twin(H.Holguin):
    """The board's study on bounded panels read with update=False."""

    def panel(self, mode, upto=None):
        return K.panel('us', mode or 'frozen', upto)

    def dataset(self, mode):
        return TD.dataset('us', mode or 'frozen')


def write(path, value):
    path.write_text(json.dumps(value, indent=1, default=float, ensure_ascii=False) + '\n', encoding='utf-8')


def entered_by(path, first, last):
    """[(symbol, entry day)] of the rows entered in [first, last]; any other row is dropped on its date alone."""
    out = []
    with open(path, encoding='utf-8') as f:
        rows = csv.reader(f)
        head = next(rows)
        day, sym = head.index('date_entered'), head.index('symbol')
        for r in rows:
            d = r[day][:10]
            if d and first <= d <= last:
                out.append((r[sym], d))
    return out


def fit(write_file=True):
    """UnimodalPreference on the panel cut at fit.end: positives are his (name, entry day) pairs measured on the
    session before entry, the reference the other liquid names of those sessions.  Threshold (pre-registered):
    pref_min = 0 when >= 75% of the positives score >= 0, else their 25th percentile floored to a 0.25 step."""
    f = K.spec(TRADER)['fit']
    if f['end'] > '2025-12-31':
        raise ValueError('the fit may not read past 2025-12-31')
    st = Twin()
    st.mode, st.upto = 'frozen', f['end']
    A = st.data()
    days, codes = [str(d) for d in A['days']], A['codes_s']
    if days[-1] > f['end']:
        raise AssertionError('the fit panel reaches past fit.end')
    di, ci = {d: i for i, d in enumerate(days)}, {c: j for j, c in enumerate(codes)}
    trades = entered_by(H.HERE / 'notes' / 'trades_holguin.csv', f['start'], f['end'])
    pos_set, unmatched, last = set(), 0, ''
    for sym, d in trades:
        c = symbols.match(sym, codes)
        if c is None or not di.get(d):
            unmatched += 1
            continue
        pos_set.add((di[d] - 1, ci[c]))
        last = max(last, d)
    names = list(f['features'])
    cols = [st.feature(A, n) for n in names]
    F = A['F']
    X, pos = [], []
    rows = sorted({r for r, _ in pos_set})
    for r in rows:
        mine = {j for rr, j in pos_set if rr == r}
        js = sorted(set(np.flatnonzero(F.rank_pool[r]).tolist()) | mine)
        X.append(np.stack([c[r, js] for c in cols], axis=1))
        pos.append(np.array([j in mine for j in js]))
    X, pos = np.concatenate(X), np.concatenate(pos)
    model = PR.UnimodalPreference(liquidity=tuple(f['liquidity'])).fit(X, pos, names)
    s = PR.score(X, model)
    ps = s[pos & np.isfinite(s)]
    share0 = float(np.mean(ps >= 0))
    thr = 0.0 if share0 >= .75 else float(np.floor(np.percentile(ps, 25) / .25) * .25)
    model['fit'] = dict(start=f['start'], end=f['end'], panel_last_day=days[-1], last_entry=last,
                        data=A['digest'], ledger_rows=len(trades), unmatched=unmatched, name_days=len(pos_set),
                        sessions=len(rows), below_liquidity=int(np.sum(pos & ~np.isfinite(s))),
                        threshold_rule='0 if >= 75% of positives score >= 0, else floor(P25 / 0.25) * 0.25',
                        pref_min=thr, pass_rate=PR.pass_rate(s, pos, thr), pass_rate_at_0=share0)
    if write_file:
        path = st.reports / 'v5_preference.json'
        text = json.dumps(model, indent=1, sort_keys=True) + '\n'
        path.write_text(text, encoding='utf-8')
        print('preference', len(text.encode()), 'bytes', model['fit'], flush=True)
    return model


def stock_proxy(A, dates, trades, frac, cap=1.0):
    """The same sales as plain stock (sell put = buy the stock): bought at the sale day's open with frac of the
    equity of the close before (inside cap x equity), sold at the expiry close, marked at each close."""
    c, o = A['close'], A['open']
    col = {code: j for j, code in enumerate(A['codes_s'])}
    di = {str(d): i for i, d in enumerate(A['days'])}
    by_day = {}
    for t in trades:
        by_day.setdefault(t['entry'], []).append(t)
    cash, eq, held, curve, rets, last = 1.0, 1.0, [], [], [], {}
    for day in [str(x) for x in dates]:
        d = di[day]
        invested = sum(n * last[j] for j, n, *_ in held)
        for t in by_day.get(day, []):
            j = col[t['code']]
            amount = min(frac * eq, cap * eq - invested)
            if not (np.isfinite(o[d, j]) and o[d, j] > 0 and amount > 1e-9):
                continue
            cash -= amount * (1 + COST)
            invested += amount
            last[j] = float(o[d, j])
            held.append((j, amount / last[j], last[j], None if t['why'] == 'open' else t['exit']))
        keep = []
        for j, n, p0, out in held:
            if np.isfinite(c[d, j]):
                last[j] = float(c[d, j])
            if out == day:
                cash += n * last[j] * (1 - COST)
                rets.append(last[j] * (1 - COST) / (p0 * (1 + COST)) - 1)
            else:
                keep.append((j, n, p0, out))
        held = keep
        eq = cash + sum(n * last[j] for j, n, *_ in held)
        curve.append(eq)
    r = np.asarray(rets)
    win = r > 0
    return np.asarray(curve), dict(trades=len(r), win=float(win.mean()) if len(r) else None,
                                   avg_win=float(r[win].mean()) if win.any() else None,
                                   avg_loss=float(r[~win].mean()) if (~win).any() else None)


def week_distribution(returns):
    r = np.asarray(returns, float)
    if not len(r):
        return dict(weeks=0)
    q = np.percentile(r, [5, 25, 50, 75, 95])
    return dict(weeks=int(len(r)), up=int((r > 0).sum()), down=int((r < 0).sum()), worst=float(r.min()),
                best=float(r.max()), p05=float(q[0]), p25=float(q[1]), median=float(q[2]), p75=float(q[3]),
                p95=float(q[4]), compound=float(np.prod(1 + r) - 1))


def account_weeks(curve, dates, first, last):
    """Weekly returns (by ISO week) of the weeks whose last session lies in [first, last]."""
    out, prev = [], 1.0
    wk = [dt.date.fromisoformat(str(d)).isocalendar()[:2] for d in dates]
    for i in range(len(dates)):
        if i == len(dates) - 1 or wk[i] != wk[i + 1]:
            if first <= str(dates[i]) <= last:
                out.append(curve[i] / prev - 1)
            prev = curve[i]
    return out


def by_year(curve, dates):
    return H.stats(curve, dates, [])['by_year']


def sales_digest(curve, trades):
    import hashlib
    h = hashlib.sha256(np.asarray(curve, float).tobytes())
    h.update(json.dumps(trades, sort_keys=True, default=float).encode())
    return h.hexdigest()[:16]


def replay(cfg, mode, upto=None, draws=0):
    """One configuration 2024-01-02 to the panel's last day, its stock proxy and (draws) random entries."""
    st = Twin()
    st.mode, st.upto = mode, upto
    A = st.data()
    end = str(A['days'][-1])
    if upto and end > upto:
        raise AssertionError('the panel reaches past its cut')
    track = {}
    curve, dates, trades = st.simulate(cfg, K.START, end, track=track)
    dates = [str(d) for d in dates]
    row = H.stats(curve, dates, trades)
    closed = [t for t in trades if t['why'] != 'open']
    held = [np.busday_count(t['entry'], t['exit']) for t in closed]
    row.update(days_mean=float(np.mean(held)) if held else None, open_at_end=len(trades) - len(closed),
               per_year=len(closed) / (len(dates) / 252), digest=sales_digest(curve, trades))
    row['years'] = {}
    for y in sorted(row['by_year']):
        cl = [t for t in closed if t['entry'][:4] == y]
        row['years'][y] = dict(ret=row['by_year'][y], trades=len(cl),
                               win=float(np.mean([t['ret'] > 0 for t in cl])) if cl else None,
                               assigned=float(np.mean([bool(t['pay']) for t in cl])) if cl else None)
    g = np.asarray(track['gross'])
    entry = np.asarray(track['entry_gross'])
    row['exposure'] = summarize_exposure(g, cfg['cap'])
    row['gross_ceiling'] = dict(K.gross_ceiling(g, cfg['cap']), max_after_sales=float(entry.max()),
                                sales_days_above=int((entry > cfg['cap'] + 1e-9).sum()))
    pcurve, proxy = stock_proxy(A, dates, trades, cfg['frac'], cfg['cap'])
    peak = np.maximum.accumulate(np.concatenate([[1.0], pcurve]))[1:]
    row['stock_proxy'] = dict(proxy, total=float(pcurve[-1] - 1), by_year=by_year(pcurve, dates),
                              maxdd=float(np.max(1 - pcurve / peak)))
    his = st.his_weeks()
    periods = [('2025', '2025-01-01', '2025-12-31')]
    if end > '2025-12-31':
        periods += [('2026_01_05', HOLDOUT, HIS_END), ('2026', HOLDOUT, end)]
    row['weeks'], row['fidelity'] = {}, {}
    for name, a, b in periods:
        got = dict(option=week_distribution(account_weeks(curve, dates, a, b)),
                   stock_proxy=week_distribution(account_weeks(pcurve, dates, a, b)))
        if b <= HIS_END:
            got['him'] = week_distribution([v for k, v in sorted(his.items()) if a <= k <= b])
            row['fidelity'][name] = st.fidelity(A, trades, (a, b))
        row['weeks'][name] = got
    base = A if not cfg.get('calendar') else st.scheduled(A)
    if cfg.get('pref_model'):
        screen = st.screen(base, cfg)
        days = [str(d) for d in A['days']]
        score, _ = st.preference(base, cfg)
        liquid = np.isfinite(score)
        priced = np.isfinite(A['iv']) & (A['iv'] > 0)
        passed = np.nan_to_num(score, nan=-np.inf) >= cfg['pref_min']
        i0 = days.index(dates[0])
        n = screen[i0:].sum(1)
        row['candidates'] = dict(min=int(n.min()), median=float(np.median(n)), max=int(n.max()),
                                 sessions_without=int((n == 0).sum()), next_session=int(screen[-1].sum()),
                                 next_session_preferred_before_iv=int(passed[-1].sum()))
        cover = {}
        for day in ('2026-10-16', '2026-10-23', '2026-10-26', '2026-11-20'):
            if day in days:
                i = days.index(day)
                cover[day] = dict(liquid=int(liquid[i].sum()), liquid_with_iv=int((liquid[i] & priced[i]).sum()),
                                  preferred=int(passed[i].sum()), preferred_with_iv=int(screen[i].sum()))
        row['iv_coverage'] = cover
        row['funnel'] = funnel(st, base, cfg, trades, periods[0][1], periods[0][2])
    if draws:
        rng = np.random.default_rng(1)
        pl = np.array([st.simulate(cfg, K.START, end, placebo=rng)[0][-1] - 1 for _ in range(draws)])
        row['placebo'] = dict(median=float(np.median(pl)), rank=float((pl < row['total']).mean()), draws=draws,
                              pool='the same eligible puts of the day, drawn at random')
    info = dict(last_day=end, data=A['digest'])
    st.release()
    del A, base
    K.release()
    return info, row


def funnel(st, A, cfg, trades, first, last):
    """His (name, entry day) pairs of the selection period: liquid, inside the preference, priced (eligible), sold
    by the twin that day; the expectation of random picks from the day's eligible names."""
    days, codes = [str(d) for d in A['days']], A['codes_s']
    di, ci = {d: i for i, d in enumerate(days)}, {c: j for j, c in enumerate(codes)}
    pairs = set()
    for sym, day in entered_by(H.HERE / 'notes' / 'trades_holguin.csv', first, last):
        c = symbols.match(sym, codes)
        if c and di.get(day):
            pairs.add((di[day], ci[c]))
    score, _ = st.preference(A, cfg)
    screen = st.screen(A, cfg)
    sold = {(di[t['entry']], ci[t['code']]) for t in trades}
    per_day = {}
    for d, _ in sold:
        per_day[d] = per_day.get(d, 0) + 1
    n = dict(pairs=len(pairs), liquid=0, preferred=0, eligible=0, sold=0)
    expect = 0.0
    for d, j in pairs:
        n['liquid'] += bool(np.isfinite(score[d - 1, j]))
        n['preferred'] += bool(score[d - 1, j] >= cfg['pref_min'])
        n['eligible'] += bool(screen[d - 1, j])
        n['sold'] += (d, j) in sold
        if screen[d - 1, j]:
            expect += min(1.0, per_day.get(d, 0) / screen[d - 1].sum())
    return dict(n, random_expect=round(expect, 1))


def show(where, name, row):
    print(TRADER, where, name, f"total {row['total']:+.3f}", {y: round(v, 3) for y, v in row['by_year'].items()},
          f"dd {row['maxdd']:.3f} n {row['trades']} win {row['win']}", 'stock', row['stock_proxy'],
          'placebo', row.get('placebo'), 'gross', row['exposure'].get('median'), row['exposure'].get('max'),
          row.get('candidates'), row.get('funnel'), f'rss {K.rss_mib():.0f}MiB', flush=True)


def select():
    sp = K.spec(TRADER)
    end = sp['selection'][1]
    out = dict(end=end)
    for name, cfg in (('legacy', H.STUDY.config(*LEGACY)), ('v5', sp['chosen_config'])):
        _, row = replay(cfg, 'frozen', end, DRAWS if name == 'v5' else 0)
        out[name] = dict(row, config_digest=K.digest(cfg))
        show('select', name, row)
    write(H.Holguin.reports / 'v5_selection.json', out)
    return out


def prefix(cfg, mode, cuts):
    """The replay on the panel cut at each of `cuts` against the full panel's read up to that cut: equity, the
    closed sales and every sale made by then."""
    def account(upto=None):
        st = Twin()
        st.mode, st.upto = mode, upto
        A = st.data()
        curve, dates, trades = st.simulate(cfg, K.START, str(A['days'][-1]))
        st.release()
        del A
        K.release()
        return curve, [str(d) for d in dates], trades

    short = {cut: account(cut) for cut in cuts}
    curve, dates, trades = account()
    out = []
    for cut, (c, ds, tr) in short.items():
        k = len(c)
        key = lambda t: (t['code'], t['entry'], t['expiry'], t['K'], t['prem'], t['n'])
        closed = lambda ts: sorted(key(t) + (t['exit'], t['pay']) for t in ts if t['why'] != 'open' and t['exit'] <= cut)
        sold = lambda ts: sorted(key(t) for t in ts if t['entry'] <= cut)
        diff = float(np.max(np.abs(c - curve[:k])))
        a, b = closed(tr), closed(trades)
        same = sold(tr) == sold(trades)
        out.append(dict(mode=mode, cut=cut, full_last=dates[-1], max_equity_diff=diff, closed_trades=len(a),
                        closed_equal=a == b, sales=len(sold(tr)), sales_equal=same, same_dates=ds == dates[:k],
                        ok=diff == 0.0 and a == b and same and ds == dates[:k]))
    return out


def final(stage, record=True):
    from studies.trader_replication import systems as SY
    sp = K.spec(TRADER)
    cfg = sp['chosen_config']
    cdig = K.digest(cfg)
    x = SY.get(TRADER)
    if K.digest(x.config) != cdig:
        raise AssertionError('systems.py does not run v5_chosen.json')
    path = H.Holguin.reports / 'v5_twin_summary.json'
    if stage == 'frozen':
        out = dict(trader=TRADER, version=x.version, registered=True, config_digest=cdig,
                   spec_rounds=sp.get('rounds', []), preference=json.loads(
                       (H.Holguin.reports / cfg['pref_model']).read_text(encoding='utf-8'))['fit'])
    else:
        out = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        if out.get('config_digest') != cdig or any(s not in out for s in K.STAGES[:K.STAGES.index(stage)]):
            raise SystemExit('the earlier stages of this configuration have not run')
    if stage == 'prefix':
        out['prefix'] = prefix(cfg, 'live', K.CUTS)
        out['timing_problems'] = x.manifest('us', (K.START, out['live']['last_day']), 'live').timing.problems()
        print(TRADER, 'prefix', out['prefix'], out['timing_problems'], flush=True)
    else:
        if record:
            if stage == 'frozen':
                K.log_look(TRADER, sp, x.version, cdig, HOLDOUT, K.FROZEN_END, 'trader-data-v1')
            else:
                A = K.panel('us', 'live')
                last = str(A['days'][-1])
                del A
                K.release()
                K.log_look(TRADER, sp, x.version, cdig, LIVE_START, last, 'trader-data-v1+live')
        rows = {}
        for name, c in (('v5', cfg), ('legacy', H.STUDY.config(*LEGACY))):
            info, row = replay(c, stage, draws=DRAWS if stage == 'frozen' and name == 'v5' else 0)
            rows[name] = dict(row, config_digest=K.digest(c))
            show(stage, name, row)
        out[stage] = dict(info, **rows)
    out['rss_mib'] = max(out.get('rss_mib', 0.0), K.rss_mib())
    write(path, out)
    return out


def main(argv):
    cmd = argv[1]
    K.tune_malloc()
    if cmd == 'fit':
        fit()
    elif cmd == 'select':
        select()
    elif cmd in ('final', 'refresh'):
        if argv[2] not in K.STAGES:
            raise SystemExit(f'stage {argv[2]!r}: one of {K.STAGES}')
        if cmd == 'refresh':
            done = json.loads((H.Holguin.reports / 'v5_twin_summary.json').read_text(encoding='utf-8'))
            if done['config_digest'] != K.digest(K.spec(TRADER)['chosen_config']):
                raise SystemExit('the spec changed since its final run: that is a new look, not a refresh')
        final(argv[2], record=cmd == 'final')
    else:
        raise SystemExit(f'unknown command {cmd}')


if __name__ == '__main__':
    main(sys.argv)
