"""Execution timing for opt-in long exits."""
import unittest
import numpy as np
from studies.martin_luk import wf05_engine as engine
from studies.martin_luk.tests.test_wf05_joint import fixture, entry, policy


def run(a, book, rules, market=None):
    px = {k: a[k] for k in ('open', 'high', 'low', 'close', 'codes')}
    px.update(dates=a['days'], turnover=a.get('turnover', np.ones_like(a['close'])))
    ema = {'e9': a.get('e9', np.full_like(a['close'], 100.)),
           'e21': a.get('e21', np.full_like(a['close'], 95.)),
           'idx_run60': np.zeros(len(a['days']), bool) if market is None else market}
    return engine.simulate(px, ema, rules, book, a['days'][0], a['days'][-1], audit=True)


class SellSwitchTests(unittest.TestCase):
    def test_winner_stop_gap_touch_and_prior_line(self):
        for opening, low, why, price in [(108., 107., 'gap_stop', 108.), (110., 108., 'stop', 108.9), (110., 109., 'end', 110.)]:
            with self.subTest(why=why):
                a, book = fixture(n=4, columns=1)
                book[0] = [entry(0)]
                a['close'][1:, 0] = 110.
                a['open'][1:, 0], a['low'][1:, 0] = 110., 109.
                a['open'][2, 0], a['low'][2, 0] = opening, low
                a['e9'] = np.array([[90.], [110.], [110.], [110.]])
                rules = policy(confirm_trail='e9', winner_ema_stop='e9')
                trade = run(a, book, rules)[2][0]
                self.assertEqual(trade['why'], why)
                self.assertAlmostEqual(trade['executions'][-1]['price'], price)

    def test_climax_history_equal_and_close_or_next_open(self):
        for next_open in (False, True):
            a, book = fixture(n=255, columns=1)
            book[240] = [entry(0)]
            a['turnover'] = np.ones_like(a['close'])
            a['close'][250:, 0] = 150.
            a['high'][250:, 0] = 151.
            a['low'][250:, 0] = 140.
            a['open'][253, 0] = 145.
            a['turnover'][251, 0] = 1.
            a['turnover'][252, 0] = 2.
            rules = policy(climax_exit=True, climax_next_open=next_open)
            trade = run(a, book, rules)[2][0]
            self.assertEqual(trade['why'], 'climax')
            self.assertEqual(trade['exit'], a['days'][253 if next_open else 252])
            self.assertEqual(trade['executions'][-1]['price'], 145. if next_open else 150.)

    def test_climax_maturity_thresholds(self):
        a, book = fixture(n=254, columns=1)
        book[240] = [entry(0)]
        a['turnover'] = np.ones_like(a['close'])
        a['close'][250:, 0], a['high'][250:, 0], a['low'][250:, 0] = 150., 151., 140.
        a['turnover'][252, 0] = 2.
        for days, r, expected in [(0, 0, 'climax'), (12, 5, 'climax'),
                                  (13, 5, 'end'), (12, 5.01, 'end')]:
            with self.subTest(days=days, r=r):
                trade = run(a, book, policy(climax_exit=True, climax_min_days=days, climax_min_r=r))[2][0]
                self.assertEqual(trade['why'], expected)

    def test_position_trim_after_cost(self):
        a, book = fixture(n=3, columns=1)
        book[0] = [((0,), 0, 1, 100., 90., 'close', None, None, .3)]
        a['close'][1:, 0] = 200.
        a['open'][1:, 0] = 200.
        a['high'][1:, 0] = 201.
        a['low'][1:, 0] = 199.
        rules = policy(risk=.1, max_position=.5, sell_cost=.01, position_trim=True)
        curve, _, trades = run(a, book, rules)
        trim = next(x for x in trades[0]['executions'] if x['action'] == 'cap_trim')
        self.assertAlmostEqual(trim['price'], 200.)
        self.assertAlmostEqual((.003-trim['shares'])*200/curve[1], .3)

class MoreSellTests(unittest.TestCase):
    def test_winner_stop_never_falls_and_e21_switches_after_5r(self):
        for mode in ('e9', 'e21'):
            a, book = fixture(n=5, columns=1)
            book[0] = [entry(0)]
            a['close'][:, 0] = [100., 110., 150., 120., 120.]
            a['open'][:, 0] = [100., 110., 150., 120., 120.]
            a['high'][:, 0] = [101., 111., 151., 121., 121.]
            a['low'][:, 0] = [99., 109., 149., 110., 110.]
            a['e9'] = np.array([[100.], [105.], [115.], [90.], [90.]])
            a['e21'] = np.array([[95.], [95.], [105.], [90.], [90.]])
            rules = policy(confirm_trail='e9', winner_ema_stop=mode, proof_trail='e21', proof_trail_r=5.)
            t = run(a, book, rules)[2][0]
            if mode == 'e9':
                self.assertEqual(t['why'], 'stop')
                self.assertAlmostEqual(t['executions'][-1]['price'], 115*.99)
            else:
                self.assertEqual(t['why'], 'end')
                self.assertAlmostEqual(t['state']['stop'], 105*.99)

    def test_aggressive_uses_prior_equity_and_market(self):
        for market, expected in [(True, .30), (False, .15)]:
            a, book = fixture(n=4, columns=2)
            book[0] = [entry(0), entry(1)]
            a['open'][1, 0] = a['low'][1, 0] = a['close'][1, 0] = 50.
            a['high'][2, 1] = 131.
            flags = np.array([False, True, market, True])
            rules = policy(risk=.1, max_gross=10., trims=(3,), drawdown_aggressive=True)
            t = next(t for t in run(a, book, rules, flags)[2] if t['code'] == 'SYN_01')
            trim = next(x for x in t['executions'] if x['action'] == 'trim')
            self.assertAlmostEqual(trim['shares'] / t['executions'][0]['shares'], expected)

    def test_defaults_match_frozen_prechange_ledger(self):
        a, book = fixture(n=4, columns=1)
        book[0] = [entry(0)]
        a['high'][1, 0], a['low'][2, 0] = 131., 89.
        expected = [{'code': 'SYN_00', 'side': 1, 'kind': 'close', 'entry': '2025-01-02',
                     'exit': '2025-01-04', 'days': 2, 'fill': 100., 'stop': 90., 'risk_pct': .1,
                     'pnl': -0.001999999999999988, 'r': -0.3999999999999976,
                     'ret': -0.03999999999999976, 'ret_invested': -0.03999999999999976,
                     'why': 'stop', 'add_tries': 0, 'executions': [
                         {'time': '2025-01-02', 'action': 'entry', 'price': 100., 'shares': .0005},
                         {'time': '2025-01-03', 'action': 'trim', 'price': 130., 'shares': .000075},
                         {'time': '2025-01-04', 'action': 'stop', 'price': 90.,
                          'shares': .00042500000000000003}]}]
        self.assertEqual(run(a, book, policy(trims=(3,)))[2], expected)

    def test_configuration_validation(self):
        from studies.martin_luk import rflow_evaluator as ev
        r = ev.configured_rules(policy(), {'trade': {'winner_ema_stop': 'e21', 'drawdown_aggressive': True,
            'climax_exit': True, 'climax_next_open': True, 'climax_min_days': 10, 'climax_min_r': 10., 'position_trim': True}})
        self.assertEqual((r.climax_min_days, r.climax_min_r), (10, 10.))
        self.assertEqual((r.winner_ema_stop, r.drawdown_aggressive, r.climax_exit, r.climax_next_open,
                          r.position_trim), ('e21', True, True, True, True))

    def test_market_run_uses_60_qqq_closes_through_yesterday(self):
        from studies.martin_luk import rflow_evaluator
        close = list(range(100, 163))
        a = {'_qqq_ohlcv': {'c': close}}
        actual = rflow_evaluator.market_run60(a)
        self.assertFalse(actual[60])
        self.assertTrue(actual[61])
        close[61] = 1
        actual = rflow_evaluator.market_run60(a)
        self.assertTrue(actual[61])
        self.assertFalse(actual[62])
        close[30] = None
        self.assertFalse(rflow_evaluator.market_run60(a)[61])

    def test_position_below_threshold_is_untouched(self):
        a, book = fixture(n=3, columns=1)
        book[0] = [entry(0)]
        trade = run(a, book, policy(position_trim=True))[2][0]
        self.assertNotIn('cap_trim', [x['action'] for x in trade['executions']])

    def test_climax_equal_record_and_insufficient_history(self):
        a, book = fixture(n=254, columns=1)
        book[240] = [entry(0)]
        a['turnover'] = np.ones_like(a['close'])
        a['close'][250:, 0], a['low'][250:, 0] = 150., 140.
        a['high'][250:, 0] = 151.
        a['turnover'][251, 0] = 2.
        a['turnover'][252, 0] = 2.
        t = run(a, book, policy(climax_exit=True))[2][0]
        self.assertEqual(t['why'], 'end')

    def test_e21_before_switch_uses_e9(self):
        a, book = fixture(n=4, columns=1)
        book[0] = [entry(0)]
        a['close'][1:, 0], a['open'][1:, 0] = 110., 110.
        a['high'][1:, 0], a['low'][1:, 0] = 111., 109.
        a['e9'] = np.array([[95.], [110.], [110.], [110.]])
        a['e21'] = np.full((4, 1), 95.)
        a['low'][2, 0] = 108.
        t = run(a, book, policy(confirm_trail='e9', winner_ema_stop='e21'))[2][0]
        self.assertEqual(t['why'], 'stop')
        self.assertAlmostEqual(t['executions'][-1]['price'], 108.9)

    def test_aggressive_drawdown_starts_after_loss_is_in_prior_close(self):
        a, book = fixture(n=4, columns=2)
        book[0] = [entry(0), entry(1)]
        a['open'][1, 0] = a['low'][1, 0] = a['close'][1, 0] = 50.
        a['high'][1, 1], a['high'][2, 1] = 131., 151.
        rules = policy(risk=.1, max_gross=10., trims=(3, 5), drawdown_aggressive=True)
        trade = next(t for t in run(a, book, rules, np.ones(4, bool))[2] if t['code'] == 'SYN_01')
        executions = trade['executions']
        fractions = [x['shares'] / executions[0]['shares'] for x in executions if x['action'] == 'trim']
        np.testing.assert_allclose(fractions, [.15, .30])

    def test_aggressive_switches_winner_back_to_e9(self):
        a, book = fixture(n=5, columns=2)
        book[0] = [entry(0), entry(1)]
        a['close'][:, 0] = [100., 110., 150., 150., 120.]
        a['open'][:, 0] = [100., 110., 150., 150., 120.]
        a['high'][:, 0] = [101., 111., 151., 151., 121.]
        a['low'][:, 0] = [99., 109., 149., 149., 118.]
        a['open'][3, 1] = a['low'][3, 1] = a['close'][3, 1] = 50.
        a['e9'] = np.full_like(a['close'], 100.)
        a['e9'][3, 0] = 120.
        a['e21'] = np.full_like(a['close'], 100.)
        flags = np.ones(5, bool)
        for enabled, reason in [(False, 'end'), (True, 'stop')]:
            rules = policy(risk=.1, max_gross=10., confirm_trail='e9', winner_ema_stop='e21',
                           drawdown_aggressive=enabled)
            t = next(t for t in run(a, book, rules, flags)[2] if t['code'] == 'SYN_00')
            self.assertEqual(t['why'], reason)
            if enabled:
                self.assertAlmostEqual(t['executions'][-1]['price'], 118.8)


if __name__ == '__main__':
    unittest.main()
