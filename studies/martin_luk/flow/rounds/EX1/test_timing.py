import unittest

import numpy as np

from studies.martin_luk.flow.rounds.DK5.test_timing import ProofAddTiming
from studies.trader_replication import system
from studies.trader_replication.contract import Timing
from studies.trader_replication.execution import ExecutionAudit
from studies.trader_replication.tests.test_system import px

from .run import OpeningOrders, dn


class DailySignalOpening(unittest.TestCase):
    def setUp(self):
        self.bars = [(10., 10.4, 9.6, 10.)] * 15 + [
            (10.5, 11., 9.5, 10.5),
            (11., 12., 8., 9.),
            (9.25, 10.5, 8., 10.),
        ]

    def replay(self, count, trial=False, fill_day=None):
        bars = self.bars[:count]
        if fill_day is not None:
            bars[16] = fill_day
        panel = px(bars)
        A = dict(panel, days=panel['dates'], adr=np.full((count, 1), 3.))
        opening = OpeningOrders(A)
        order = ((0, (1, 15, 'X')), 0, 1, 10.5, 10., 'js1_close', None)
        audit = ExecutionAudit(Timing('close', 'prior_close', 'close', 'preclose'))
        rules = system.Rules(trims=(), buy_cost=.001, sell_cost=.001)

        def at_close(d, *args):
            orders = [dn.long_order(A, d, order, 'ema', 0, structure_adr_mult=None)] if d == 15 else []
            return opening.close(d, orders)

        def at_open(d, *args):
            return opening.morning(d)

        _, _, trades = system.simulate(panel, {'e9': np.full_like(A['close'], 10.)}, rules,
            [[] for _ in bars], panel['dates'][15], panel['dates'][-1], audit=True, execution_audit=audit,
            day_book_filter=at_open, close_book_filter=at_close, conservative_close_day0=True,
            trial_weight=.015, daily_long='ema', daily_trial=trial)
        audit.validate()
        return trades, opening.trace, audit.decisions

    def test_confirmation_and_fill_are_separate_sessions(self):
        self.assertEqual(self.replay(16)[0], [])
        trades, trace, decisions = self.replay(18)
        trade, = trades
        self.assertEqual((trade['entry'], trade['fill'], trade['stop']), ('2025-01-17', 11., 9.5))
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['why']),
                         ('2025-01-17', '2025-01-18', 'close_stop'))
        self.assertEqual(trade['executions'][-1]['price'], 9.25)
        self.assertEqual((decisions[0].known.session, decisions[0].known.phase,
                          decisions[0].fill.session, decisions[0].fill.phase), (15, 'close', 16, 'open'))
        self.assertEqual(self.replay(17)[1], trace)

    def test_same_open_ignores_later_prices_and_resizes(self):
        for trial in (False, True):
            with self.subTest(trial=trial):
                original = self.replay(17, trial)[0][0]
                changed = self.replay(17, trial, fill_day=(11., 50., 2., 25.))[0][0]
                self.assertEqual(original['executions'][0], changed['executions'][0])
                notional = original['executions'][0]['shares'] * 11.
                expected = min(.015/(1+.015*.001) if trial else .30,
                               .005 / ((11.-9.5+(.011+.0095))/11.))
                self.assertAlmostEqual(notional, expected)

    def test_open_at_or_below_structure_cancels(self):
        for price in (9.4, 9.5, np.nan):
            with self.subTest(price=price):
                trades, trace, _ = self.replay(18, fill_day=(price, 12., 8., 9.))
                self.assertEqual(trades, [])
                self.assertEqual(trace[0]['reason'], 'missing_open' if np.isnan(price) else 'open_at_or_below_stop')

    def test_default_width_gate_and_missing_adr(self):
        panel = px(self.bars[:16])
        A = dict(panel, adr=np.full((16, 1), np.nan))
        order = ((0, (1, 15, 'X')), 0, 1, 10.5, 9.5, 'js1_close', None)
        self.assertIsNone(dn.long_order(A, 15, order, 'ema', 0))
        uncapped = dn.long_order(A, 15, order, 'ema', 0, structure_adr_mult=None)
        self.assertEqual(uncapped[3:5], (10.5, 9.5))

    def test_intraday_short_cannot_take_an_opening_slot_first(self):
        panel = px(self.bars)
        for key in ('open', 'high', 'low', 'close'):
            panel[key] = np.column_stack((panel[key], panel[key]))
        panel['codes'] = np.array(['US.AAA', 'US.BBB'])
        entries = [[] for _ in self.bars]
        entries[16] = [((0, (0,)), 1, -1, 11.5, 13., 'resting_short'),
                       ((0, (1,)), 0, 1, 11., 9.5, 'daily_signal_open')]
        rules = system.Rules(max_new_all=1)
        _, _, trades = system.simulate(panel, {'e9': np.full_like(panel['close'], 10.)}, rules,
            entries, panel['dates'][15], panel['dates'][-1], audit=True, trial_weight=.015, daily_long='ema')
        self.assertEqual([(t['code'], t['side']) for t in trades], [('US.AAA', 1)])


if __name__ == '__main__':
    unittest.main()
