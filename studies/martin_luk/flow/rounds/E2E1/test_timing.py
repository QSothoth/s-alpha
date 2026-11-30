"""Check the daily policy against executable next-session fills."""
from datetime import date, timedelta
from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow.rounds.DN1.run import evaluator
from studies.trader_replication import system

from .engine import engine, manager


class TimingTest(unittest.TestCase):
    def test_completed_bars_schedule_open_actions(self):
        warm = 15

        def col(values):
            return np.array([values[0]]*warm + values, dtype=np.float32)[:, None]

        dates = np.array([(date(2025, 1, 2) + timedelta(days=d)).isoformat() for d in range(warm+8)])
        panel = dict(dates=dates, codes=['stock'],
                     open=col([100, 99, 100, 107, 111, 102, 98, 98]),
                     high=col([104, 102, 107, 112, 112, 103, 99, 99]),
                     low=col([98, 95, 96, 106, 100, 98, 97, 97]),
                     close=col([100, 100, 106, 111, 102, 99, 98, 98]),
                     e9=col([99, 99, 102, 104, 105, 104, 103, 102]),
                     e21=col([97, 97, 98, 99, 101, 101, 101, 100]),
                     volume=col([100]*8))
        features = SimpleNamespace(adr=col([.08]*8), v20=col([100]*8),
                                   high20=col([112]*8), cloc=col([.7]*8))
        trace = []
        panel['e2e1_manage'] = manager(panel, features, trace)
        rules = system.Rules(trims=(), trail='', risk=.005, gross_cost=True)
        proof = system.DailyProof(targets=(.25,), risk_fraction=None, freeze_stop=True)
        timing = evaluator.execution_timing()
        orders = lambda day, *_: [((0,), 0, 1, 100., 95., 'A', None, None, .30)] if day == warm+1 else []
        _, _, trades = engine()(panel, {k: panel[k] for k in ('e9', 'e21')}, rules, [],
                                 dates[warm+1], dates[-1], audit=True, trial_weight=.15, daily_trial=True,
                                 daily_long='ema', daily_proof=proof, close_book_filter=orders,
                                 execution_audit=timing)
        trade, = trades
        self.assertEqual([(e['action'], e['time'], e['price']) for e in trade['executions']],
                         [('entry', dates[warm+1], 100.), ('add', dates[warm+3], 107.), ('ema21', dates[warm+6], 98.)])
        self.assertEqual(trade['executions'][1]['stop'], 95.)
        self.assertEqual([t['d'] for t in trace if t['exit']], [warm+5])
        self.assertTrue(trace[-1]['ema21'])
        self.assertFalse(timing.path_unknown)

    def test_stale_only_below_or_at_entry_before_proof(self):
        close = np.array([[103.], [100.]])
        panel = dict(close=close, high=close, e9=close-1, e21=close-2)
        policy = manager(panel, None, None)
        q = system.Pos(0, 1, 'A', -5, 100., 90., 90., 1., 1.)
        self.assertIsNone(policy(q, 0))
        self.assertEqual(policy(q, 1), ('stale', 1.))
        q.ema_stop_confirmed = True
        self.assertIsNone(policy(q, 1))


if __name__ == '__main__':
    unittest.main()
