"""Synthetic R023 lifecycle, roster windows and close-time account admission."""
from dataclasses import replace
import unittest

import numpy as np

from studies.martin_luk import rflow_evaluator as E, rflow_lifecycle as L
from studies.martin_luk.tests.test_wf05_joint import entry, fixture, policy


class LifecycleTimingTests(unittest.TestCase):
    def market(self, n=75, columns=4):
        a, book = fixture(n=n, columns=columns)
        a.update(adr=np.full_like(a['close'], 8.), e9=np.full_like(a['close'], 100.),
                 e21=np.full_like(a['close'], 99.), e50=np.full_like(a['close'], 90.),
                 e8_scale=np.ones(n))
        a['_focus_picks'] = {str(a['days'][1]): [str(a['codes'][0])]}
        a['close'][8, :], a['high'][8, :] = 102., 103.
        return a, book

    def replay(self, a, book, **changes):
        return E.simulate(a, book, policy(**changes), {}, str(a['days'][-1]))

    def test_stop_then_rebuy_without_cooldown_at_signal_close(self):
        a, book = self.market()
        book[2] = [entry(0, stop=95.)]
        a['low'][4, 0] = 94.
        a['low'][8, 0] = 90.
        record, _ = self.replay(a, book, persistent_watch=True, probe_stop_1r=True)
        trades = [t for t in record['trades'] if t['code'] == a['codes'][0]]
        self.assertEqual([t['kind'] for t in trades], ['close', L.WATCH])
        self.assertEqual(trades[0]['why'], 'stop')
        self.assertEqual((trades[1]['entry'], trades[1]['fill']), (a['days'][8], 102.))
        self.assertAlmostEqual(trades[1]['stop'], 102*.96)
        self.assertNotEqual(trades[1]['why'], 'stop_day0')
        a['close'][9:], a['low'][9:] = 500., 1.
        second, _ = self.replay(a, book, persistent_watch=True, probe_stop_1r=True)
        self.assertEqual([r for r in record['attempts'] if r['day'] <= a['days'][8]],
                         [r for r in second['attempts'] if r['day'] <= a['days'][8]])

    def test_expiry_at_sixty_and_fill_renewal(self):
        a, book = self.market()
        a['close'][61:63, 0], a['high'][61:63, 0] = [102., 104.], [103., 105.]
        # Nomination on 1: day 61 is included, day 62 is outside without fills.
        built = L.build(a, book, a['_focus_picks'], policy(persistent_watch=True))
        self.assertTrue(L.resolve(built[61], 61, {0: 1}))
        self.assertFalse(L.resolve(built[62], 62, {0: 1}))
        self.assertTrue(L.resolve(built[62], 62, {0: 4}))
        a['close'][61, 0] = 100.
        a['high'][61, 0] = 101.
        a['close'][8, 0], a['high'][8, 0] = 100., 101.
        record, _ = self.replay(a, book, persistent_watch=True)
        self.assertFalse(any(t['day'] == a['days'][62] for t in record['lifecycle_signals']))
        a['e9'][8, 0] = a['e21'][8, 0]
        built = L.build(a, book, a['_focus_picks'], policy(persistent_watch=True))
        self.assertFalse(any(e[5] == L.WATCH for e in built[8]))

    def test_native_watch_roster_order_and_dedup(self):
        a, book = self.market()
        book[8] = [entry(0, fill=102.), entry(3, fill=102.)]
        a['_roster'] = np.ones_like(a['close'], dtype=bool)
        rows = L.build(a, book, a['_focus_picks'], policy(persistent_watch=True, historical_roster=True))[8]
        chosen = sorted(L.resolve(rows, 8, {0: 1, 1: 1}))
        self.assertEqual([(e[1], e[5]) for e in chosen], [(0, 'close'), (3, 'close'), (1, L.ROSTER), (2, L.ROSTER)])
        # Explicit same-name competing candidates must resolve to watch before roster.
        watch = (rows[-1][0], 1, *rows[-1][2:5], L.WATCH, *rows[-1][6:])
        chosen = sorted(L.resolve([*rows, watch], 8, {0: 1, 1: 1}))
        self.assertEqual([e[5] for e in chosen], ['close', 'close', L.WATCH, L.ROSTER])

    def test_reserve_blocks_watch_and_roster_but_native_uses_last_slot(self):
        for kind in (L.WATCH, L.ROSTER):
            a, book = self.market()
            book[2] = [entry(0)]
            book[8] = [((*entry(1, fill=102.)[:5], kind, *entry(1)[6:]))]
            _, track = self.replay(a, book, reserve_native_slot=True)
            self.assertEqual(next(t for t in track['entry_attempts'] if t['kind'] == kind)['reason'], 'native_reserve')
            book[8] = [entry(1, fill=102.)]
            record, _ = self.replay(a, book, reserve_native_slot=True)
            self.assertTrue(any(t['code'] == a['codes'][1] for t in record['trades']))

    def test_roster_close_fill_same_code_and_future_independence(self):
        a, book = self.market()
        a['_roster'] = np.zeros_like(a['close'], dtype=bool)
        a['_roster'][8, 1] = True
        record, _ = self.replay(a, book, historical_roster=True, max_open=3)
        trade = record['trades'][0]
        self.assertEqual((trade['kind'], trade['entry'], trade['fill']), (L.ROSTER, a['days'][8], 102.))
        self.assertEqual(trade['executions'][0]['price'], 102.)
        a['low'][8, 1] = 1.
        a['close'][9:], a['high'][9:] = 500., 501.
        changed, _ = self.replay(a, book, historical_roster=True, max_open=3)
        self.assertEqual(record['attempts'][0], changed['attempts'][0])
        book[2] = [entry(1)]
        # Keep the original position alive through the close signal.
        a['low'][8, 1] = 99.
        held, _ = self.replay(a, book, historical_roster=True, max_open=3)
        self.assertEqual(next(t for t in held['attempts'] if t['kind'] == L.ROSTER)['reason'], 'same_code')

    def test_nomination_on_signal_day_waits_until_next_session(self):
        a, book = self.market()
        a['_focus_picks'] = {str(a['days'][8]): [str(a['codes'][0])]}
        record, _ = self.replay(a, book, persistent_watch=True)
        self.assertFalse(record['lifecycle_signals'])

    def test_one_stop_sizing_retains_cap_and_proof_budget(self):
        a, book = self.market()
        book[2] = [entry(0, stop=95.)]
        for cap, expected in ((.5, .1), (.07, .07)):
            record, _ = self.replay(a, book, probe_hard_mult=2., stop_sizing_1r=True, max_position=cap)
            trade = record['trades'][0]
            self.assertAlmostEqual(trade['executions'][0]['shares']*100, expected)
            self.assertAlmostEqual(trade['risk_budget'], .01)
        record, _ = self.replay(a, book, probe_hard_mult=2.)
        self.assertAlmostEqual(record['trades'][0]['executions'][0]['shares']*100, .05)

    def test_report_attribution_reconciles_marks_without_end_sale_fee(self):
        from studies.martin_luk.flow.r023_report import attribution
        from dataclasses import asdict
        a, book = self.market()
        book[2] = [entry(0)]
        a['close'][3:, 0] = 102.
        rec, _ = self.replay(a, book)
        rec['curve']['days'].insert(0, '2024-12-31')
        rec['curve']['equity'].insert(0, 1.)
        rules = asdict(policy())
        # Cost-free fixture: the whole gain is inside this segment.
        result = attribution(a, rec, rules, [dict(code=str(a['codes'][0]), first=2, peak=len(a['days'])-1)])
        row = result['2025']
        self.assertAlmostEqual(row['inside_return'], rec['curve']['equity'][-1]-1)
        self.assertAlmostEqual(row['outside_return'], 0.)
        self.assertAlmostEqual(row['financing_residual'], 0.)

    def test_rotate_only_weakest_current_loser(self):
        for losing in (False, True):
            a, book = self.market()
            book[2] = [entry(0), entry(1)]
            a['close'][3:, :2] = [101., 102.]
            if losing:
                a['close'][7:, :2] = [99., 98.]
            book[8] = [entry(2, fill=102.)]
            record, _ = self.replay(a, book, rotate_rmax_r=3., rotate_min_days=3, rotate_losers_only=True)
            rotated = [t for t in record['trades'] if t['why'] == 'rotate']
            self.assertEqual([t['code'] for t in rotated], [a['codes'][1]] if losing else [])


class RosterWindowTests(unittest.TestCase):
    def roster_panel(self, n=400):
        c = np.full((n, 1), 100.)
        return dict(close=c, high=c*1.05, low=c, adr=np.full_like(c, 5.),
                    _stage_panel={'turnover': np.full_like(c, 5e7)})

    def test_exact_sixty_gain_and_250_10_endpoint_boundaries(self):
        a = self.roster_panel()
        a['close'][100] = 250.
        result = L.roster(a)
        self.assertFalse(result[109, 0])
        self.assertTrue(result[110, 0])
        self.assertTrue(result[350, 0])
        self.assertFalse(result[351, 0])
        a['close'][40] = 101.
        self.assertFalse(L.roster(a)[110, 0])

    def test_prior_liquidity_and_truncation_causality(self):
        a = self.roster_panel()
        a['close'][100] = 250.
        first = L.roster(a)
        cut = {k: (v[:111].copy() if isinstance(v, np.ndarray) else
                   {'turnover': v['turnover'][:111].copy()}) for k,v in a.items()}
        np.testing.assert_array_equal(first[:111], L.roster(cut))
        a['adr'][109] = 3.99
        self.assertFalse(L.roster(a)[110, 0])
        a['adr'][109] = 4.
        self.assertTrue(L.roster(a)[110, 0])
        a['_stage_panel']['turnover'][109] = 0.
        self.assertFalse(L.roster(a)[110, 0])
