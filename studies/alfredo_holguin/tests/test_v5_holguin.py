"""Alfredo Holguin v5: preference intervals fitted to 2025-12-31 and no ledger at run time (the 2026-11-24 cliff),
ranking from the prior close, the known exchange calendar, and puts struck on the prices quoted that day."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from studies.alfredo_holguin import replicate as R, twin_v5 as T
from studies.trader_options import pricing
from studies.trader_replication import systems as SY, twin_kit as K
from studies.trader_replication.tests.wave_b_shared import PERIOD, WaveBTwin, arrays
from studies.trend_breakout import panel as factors_panel

START = '2026-03-02'
CFG = K.spec('alfredo_holguin')['chosen_config']
MODEL = json.loads((R.Holguin.reports / 'v5_preference.json').read_text(encoding='utf-8'))


def liked(name):
    """A value inside the peak bin of one of his fitted intervals."""
    lo, hi = MODEL['features'][name]['sweet_spot']
    return float(lo) if lo is not None else float(np.nextafter(hi, -np.inf))


class Synthetic(R.Holguin):
    """Liquid large caps sitting in his intervals (plus one small cap), on a made-up panel (unit tests only)."""

    def __init__(self, end='2026-12-31', names=20, priced=None, split=None, events=None, opens=None):
        super().__init__()
        self.args = dict(end=end, names=names, priced=priced, split=split, events=events or {}, opens=opens)

    def feature(self, A, name):
        out = np.full(A['close'].shape, liked(name))
        if name == 'to20':
            out[:] = max(liked(name), MODEL['liquidity'][1])
            out[:, -1] = 1e6                                # the small cap
        if name == 'iv':
            out = A['iv']
        return out

    def data(self):
        if self._A is None:
            self._A = self.make(**self.args)
        return self._A

    @staticmethod
    def make(end, names, priced, split, events, opens):
        days = np.array(R.scheduled_sessions('2025-06-30', 560))
        N = names + 1
        rng = np.random.default_rng(3)
        r = rng.normal(.0005, .018, (len(days), N))         # drawn over the whole range, then cut: one history
        quoted = np.linspace(80, 420, N) * np.exp(np.cumsum(r, axis=0))
        gap = np.exp(rng.normal(0, .006, quoted.shape))
        T_ = int(np.searchsorted(days, end, side='right'))
        days, quoted, gap = days[:T_], quoted[:T_], gap[:T_]
        o = quoted * gap
        if opens is not None:
            o[opens] *= np.exp(rng.normal(0, .004, N))
        h, l = np.maximum(o, quoted) * 1.012, np.minimum(o, quoted) / 1.012
        f, raw = np.ones(quoted.shape), quoted.copy()
        if split:                                           # a 1:n split on that day: the quote drops by the ratio
            f[:, 0] = split[1]                              # from then on and the forward adjustment scales every
            raw[days >= split[0], 0] *= split[1]            # earlier bar by it, so the adjusted series is continuous
        v = np.full(quoted.shape, 1e7)
        p = dict(days=days, codes=np.array([f'US.BIG{j:02d}' for j in range(names)] + ['US.SMALL']), open=o * f,
                 high=h * f, low=l * f, close=quoted * f, volume=v, turnover=v * quoted, raw_close=raw,
                 digest='synthetic')
        A = arrays(p)
        F = A['F']
        iv = np.full(quoted.shape, max(liked('iv'), .45))
        if priced is not None:
            iv[:, priced:] = np.nan
        A.update(iv=iv, optvol20=np.full(quoted.shape, 1e6), codes_s=[str(c) for c in p['codes']],
                 expiry=R.week_expiries(days), earn=events, mode=None, upto=None)
        A['exp_date'] = R.expiry_dates(days, A['expiry'])
        A['earn_idx'] = {}
        for j, code in enumerate(A['codes_s']):
            got = pricing.reactions(days, events.get(code, []))
            if got:
                A['earn_idx'][j] = got
        if split:                                           # price -> ratio x price on its ex-date
            A['actions'] = lambda: {A['codes_s'][0]: [(split[0], split[1], 0.0)]}
        with np.errstate(invalid='ignore', divide='ignore'):
            A['trend'] = (F.c - F.sma(200)) / F.atr14
        return A


def run(cfg=CFG, start=START, **kwargs):
    st = Synthetic(**kwargs)
    A = st.data()
    track = {}
    curve, days, trades = st.simulate(cfg, start, str(A['days'][-1]), track=track)
    return dict(st=st, A=A, curve=np.asarray(curve), days=[str(d) for d in days], trades=trades, track=track)


def contract(t):
    return (t['code'], t['entry'], t['expiry'], float(t['K']), round(float(t['prem']), 8))


class Cliff(unittest.TestCase):
    """His ledger ends 2026-05-28: the old name list still has two names as of 2026-11-24 and none from 11-25 (what
    may be sold trails it by a session); the preference does not empty."""

    def test_live_after_2026_11_25_keeps_selling_without_reading_the_ledger(self):
        refuse = mock.Mock(side_effect=AssertionError('the twin read his ledger'))
        for priced, least in ((None, 20), (4, 4)):          # every IV; only about a fifth of the names priced
            with mock.patch.object(R.Holguin, 'his_names_mask', refuse), \
                    mock.patch.object(R.Holguin, 'his_trades', refuse), \
                    mock.patch.object(R.csv, 'DictReader', refuse), mock.patch.object(R.csv, 'reader', refuse):
                got = run(priced=priced)
                st, A = got['st'], got['A']
                eligible = st.eligible(st.scheduled(A), CFG)
            late = np.flatnonzero(A['days'] >= '2026-11-25')
            self.assertGreater(len(late), 20)
            self.assertEqual(eligible[late].sum(1).min(), least, priced)
            self.assertFalse(eligible[:, -1].any(), 'a small cap under the 200M floor')
            sold = {t['entry'] for t in got['trades'] if t['entry'] >= '2026-11-25'}
            self.assertGreaterEqual(len(sold), 8, priced)   # four names at two puts each fill two days a week

    def test_the_old_list_is_empty_there(self):
        days = np.array(['2026-11-20', '2026-11-24', '2026-11-25', '2026-11-27', '2026-12-31'])
        codes = sorted({'US.' + t['symbol'].upper() for t in R.STUDY.his_trades()})
        mask = R.STUDY.his_names_mask(dict(days=days, codes=np.array(codes)), 180)
        self.assertGreater(mask[0].sum(), 0)
        self.assertEqual(sorted(np.array(codes)[mask[1]]), ['US.MRVL', 'US.MU'])
        self.assertEqual(mask[2:].sum(), 0)
        self.assertEqual(R.lag(mask).sum(1)[2:].tolist(), [2, 0, 0])    # tradable: the mask of the session before

    def test_the_configuration_cannot_take_his_names(self):
        self.assertFalse({'his_roll', 'names'} & set(CFG))
        st = Synthetic(end='2026-04-30')
        for extra in (dict(his_roll=180), dict(names=['TSLA'])):
            with self.assertRaises(ValueError):
                st.eligible(st.scheduled(st.data()), dict(CFG, **extra))


class Causal(unittest.TestCase):
    def test_a_panel_cut_on_any_weekday_replays_the_full_panel(self):
        full = run()
        for cut in ('2026-04-01', '2026-04-02', '2026-08-13', '2026-08-14', '2026-10-15', '2026-11-25'):
            short = run(end=cut)
            np.testing.assert_array_equal(short['curve'], full['curve'][:len(short['curve'])], cut)
            self.assertEqual(sorted(map(contract, short['trades'])),
                             sorted(contract(t) for t in full['trades'] if t['entry'] <= cut), cut)

    def test_the_legacy_panel_end_dropped_thursdays_sales(self):
        cfg = {k: v for k, v in CFG.items() if k != 'calendar'}
        cut = '2026-10-08'                                  # a Thursday with room under the collateral cap
        short, full = run(cfg, end=cut), run(cfg)
        self.assertFalse([t for t in short['trades'] if t['entry'] == cut])
        self.assertTrue([t for t in full['trades'] if t['entry'] == cut])

    def test_a_report_after_the_newest_session_is_seen(self):
        day = '2026-10-13'                                  # a Tuesday: the expiry is Friday the 16th
        events = {f'US.BIG{j:02d}': [('2026-10-15', 'AFTER')] for j in range(20)}
        got = run(end=day, start=day, events=events)
        self.assertEqual(got['trades'], [])
        self.assertTrue(run(end=day, start=day)['trades'])

    def test_the_open_never_ranks(self):
        day = '2026-06-10'
        A = Synthetic().data()
        d = int(np.searchsorted(A['days'], day))
        base, moved = run(start=day, end=day), run(start=day, end=day, opens=d)
        self.assertEqual([t['code'] for t in base['trades']], [t['code'] for t in moved['trades']])
        self.assertNotEqual([t['S0'] for t in base['trades']], [t['S0'] for t in moved['trades']])

    def test_a_later_split_does_not_rewrite_the_puts(self):
        day, split = '2026-11-20', ('2026-11-20', .125)
        plain, after = run(names=1), run(names=1, split=split)
        before = lambda got: [t for t in got['trades'] if t['entry'] < day]
        a, b = before(plain), before(after)
        self.assertTrue([t for t in a if t['exit'] >= day], 'no put is held through the split')
        self.assertEqual([contract(t) for t in a], [contract(t) for t in b])
        for x, y in zip(a, b):                              # settled on the adjusted contract: the same cash
            self.assertAlmostEqual(x['ret'], y['ret'], 10)
        k = plain['days'].index(day)
        np.testing.assert_allclose(plain['curve'][:k], after['curve'][:k], rtol=1e-10)
        cfg = {key: v for key, v in CFG.items() if key != 'quoted'}
        old = run(cfg, names=1), run(cfg, names=1, split=split)
        self.assertGreater(abs(old[0]['curve'][k - 1] - old[1]['curve'][k - 1]), 1e-6, 'the test cannot see the old bug')

    def test_sales_never_pass_the_collateral_cap_and_the_daily_limit(self):
        got = run()
        self.assertLessEqual(max(got['track']['entry_gross']), CFG['cap'] + 1e-9)
        per_day = {}
        for t in got['trades']:
            per_day[t['entry']] = per_day.get(t['entry'], 0) + 1
        self.assertEqual(max(per_day.values()), CFG['max_new'])

    def test_exchange_calendar(self):
        for year, closed in ((2025, '04-18 07-04 12-25'), (2026, '04-03 06-19 07-03 11-26 12-25'),
                             (2027, '01-01 03-26 06-18 07-05 12-24')):
            got = {str(d) for d in R.nyse_holidays(year)}
            for day in closed.split():
                self.assertIn(f'{year}-{day}', got)
        self.assertEqual(R.scheduled_sessions('2026-11-20', 7), ['2026-11-23', '2026-11-24', '2026-11-25', '2026-11-27'])


class PreOpen(unittest.TestCase):
    """The 9:30 strike, premium and size against that day's close, in both of the panel's float32 bases."""
    DAY = '2026-10-12'
    FACTOR = 0.12500000444532774                            # a later 1:8 as the cached action stores it

    def sale(self, raw_close=48.0, adjusted_from=None, opening=50.0, atr=1.0, factor=None, cfg=CFG):
        st = Synthetic(names=1)
        F, days = st.data()['F'], list(st.data()['days'])
        d, f = days.index(self.DAY), self.FACTOR if factor is None else factor
        bar = lambda x: float(np.float32(x * f))
        F.o[:d + 1, 0] = bar(opening)
        F.c[:d, 0], F.raw[:d, 0] = bar(opening), opening
        F.h[:d, 0], F.l[:d, 0] = bar(opening + atr), bar(opening)
        F.h[d, 0], F.l[d, 0] = bar(opening + 12), bar(opening - 14)         # the same range for every close tried
        F.c[d, 0] = bar(raw_close if adjusted_from is None else adjusted_from)
        F.raw[d, 0] = float(np.float32(raw_close))
        F._c.clear()
        _, _, trades = st.simulate(cfg, self.DAY, self.DAY)
        self.assertEqual(len(trades), 1)
        return {k: trades[0][k] for k in ('K', 'S0', 'prem', 'n', 'm')}

    def test_a_cent_or_ten_dollars_on_the_close_moves_nothing_at_the_open(self):
        base = self.sale()
        self.assertEqual(base['K'], 48.0)
        for move in (.01, -.01, 10., -10.):
            self.assertEqual(self.sale(48 + move), base, move)                      # both columns
            self.assertEqual(self.sale(48 + move, adjusted_from=48.), base, move)   # raw_close alone
            self.assertEqual(self.sale(48., adjusted_from=48 + move), base, move)   # close alone

    def test_the_test_sees_the_old_read_of_the_close(self):
        def same_day(st, A):
            with np.errstate(invalid='ignore', divide='ignore'):
                return A['F'].raw / A['F'].c

        with mock.patch.object(R.Holguin, 'quote_scale', same_day), mock.patch.object(R, 'QUOTE_TIE', 0.0):
            self.assertEqual((self.sale(48.00)['K'], self.sale(48.01)['K']), (48.0, 47.0))

    def test_the_next_days_dividend_cannot_carry_the_close_into_the_strike(self):
        """Its factor holds this close, so every bar up to this day is rounded again when the close differs."""
        closes = np.round([47.95, 47.96, 47.97, 47.98, 47.99, 48., 48.01, 48.02, 48.03, 38., 58.], 2)
        strikes = lambda: {self.sale(x, factor=(x - .25) / x)['K'] for x in closes}
        self.assertEqual(strikes(), {48.0})
        with mock.patch.object(R, 'QUOTE_TIE', 0.0):
            self.assertEqual(strikes(), {47.0, 48.0}, 'the test cannot see the rounding')

    def test_an_open_on_a_grid_threshold_takes_the_upper_grid(self):
        for opening, atr, strike in ((25., .5, 24.), (100., 2., 95.), (250., 4., 240.)):
            got = {self.sale(opening, opening=opening, atr=atr, factor=f)['K']
                   for f in (1., self.FACTOR, .9947916666666666, .3333333333333333, .9817)}
            self.assertEqual(got, {strike}, opening)

    def test_no_day_reads_its_own_close(self):
        st = Synthetic(names=2)
        A = st.data()
        F = A['F']
        d = len(A['days']) - 5
        before = st.quote_scale(A).copy()
        del A['_quote_scale']
        F.c[d], F.raw[d] = np.nan, 1e9
        np.testing.assert_array_equal(st.quote_scale(A)[:d + 1], before[:d + 1])

    def test_the_scale_is_the_panels_own_factor(self):
        """A split, two actions on a day without a bar, a dividend: factors' mapping, gaps carried forward."""
        days = np.array(R.scheduled_sessions('2026-01-01', 60))
        raw = np.linspace(80, 120, len(days))
        raw[10:] /= 4
        raw[20:22] = np.nan                                 # halted
        has = np.isfinite(raw)
        acts = [(str(days[10]), .25, 0.), (str(days[20]), 1., -.5), (str(days[21]), .5, 0.), (str(days[30]), 1., -1.)]
        f = np.full(len(days), np.nan)
        f[has] = factors_panel.factors(raw[has], days[has], acts)
        F = type('F', (), {})()
        F.raw, F.o, F.c = raw[:, None], (raw * f * 1.01)[:, None], (raw * f)[:, None]
        got = R.Holguin().quote_scale(dict(F=F, days=days, codes_s=['US.X'], actions=lambda: {'US.X': acts}))[:, 0]
        np.testing.assert_allclose(got[1:][has[1:]], 1 / f[1:][has[1:]], rtol=1e-14)
        self.assertEqual((got[0], got[20], got[21]), (1.0, got[19], got[19]))
        plain = R.Holguin().quote_scale(dict(F=F, days=days, codes_s=['US.X']))[:, 0]
        self.assertAlmostEqual(plain[10], raw[9] / F.c[9, 0], 12)       # no actions: the bar before, step 1


class Fit(unittest.TestCase):
    def test_rows_after_the_fit_end_are_dropped_on_their_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 't.csv'
            with path.open('w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow(['date_entered', 'symbol'])
                w.writerows([('2025-12-31T09:40:00', 'AAA'), ('2026-01-02T09:40:00', 'BBB'), ('', 'CCC'),
                             ('2024-12-23T10:00:00', 'DDD')])
            self.assertEqual(T.entered_by(path, '2024-12-23', '2025-12-31'),
                             [('AAA', '2025-12-31'), ('DDD', '2024-12-23')])

    def test_asset_is_small_and_ends_with_the_selection_period(self):
        self.assertLess((R.Holguin.reports / 'v5_preference.json').stat().st_size, 20_000)
        fit = MODEL['fit']
        for key in ('end', 'panel_last_day', 'last_entry'):
            self.assertLessEqual(fit[key], '2025-12-31', key)
        self.assertEqual(MODEL['columns'], ['to20', 'optvol20', 'iv', 'trend', 'adr20', 'raw_close'])
        self.assertEqual(MODEL['liquidity'], ['to20', 200e6])
        self.assertEqual(CFG['pref_min'], fit['pref_min'])

    def test_refit_reproduces_the_asset(self):
        """Needs the frozen releases (daily bars and option statistics); the panel is cut at fit.end."""
        from studies.trader_replication import panels
        if not ((panels.DATASET / 'us').exists() and pricing.DATA.exists()):
            self.skipTest('frozen releases not unpacked')
        self.assertEqual(json.loads(json.dumps(T.fit(write_file=False), sort_keys=True)), MODEL)


class Twin(WaveBTwin, unittest.TestCase):
    trader, legacy_id = 'alfredo_holguin', 'alfredo_holguin_err7'

    def test_registered_system_runs_the_frozen_spec_with_a_causal_contract(self):
        # Archived off systems.py on 2026-11-22 (unified stock-only board pivot).
        for retired in (self.trader, self.legacy_id):
            with self.assertRaises(KeyError):
                SY.get(retired)

    def test_option_book_is_archived_off_stock_board(self):
        self.assertEqual(self.profile['instrument']['replicated_as'], 'option')
        self.assertTrue(self.profile['directive_conflict'])
        self.assertFalse({self.trader, self.legacy_id} & {x.id for x in SY.board(versions=True)})

    def test_the_code_fix_was_logged_as_a_historical_review(self):
        from studies.trader_replication.contract import holdout
        code = self.spec['rounds'][-1]['code']
        rows = [r for r in holdout.Ledger(self.trader).entries() if code in r['note']]
        self.assertEqual(sorted(r['start'] for r in rows), ['2026-01-02', '2026-10-19'])
        self.assertEqual({r['purpose'] for r in rows}, {'historical_review'})

    def test_stored_review(self):
        s = self.summary()
        for mode in ('frozen', 'live'):
            r = s[mode]['v5']
            self.assertEqual(r['gross_ceiling']['sales_days_above'], 0)
            self.assertEqual(r['candidates']['sessions_without'], 0)
            self.assertGreater(r['candidates']['next_session'], 0)
            self.assertIn('stock_proxy', r)
        self.assertEqual(s['frozen']['v5']['trades'], 2255)
        for year in ('2024', '2025'):                       # one history on both panels (quoted prices)
            self.assertAlmostEqual(s['frozen']['v5']['by_year'][year], s['live']['v5']['by_year'][year], 6)


if __name__ == '__main__':
    unittest.main()
