import unittest

from studies.trader_replication.system import Rules

from .gate import Gate


class GateTest(unittest.TestCase):
    def test_index_paths_use_previous_session_and_base_leverage(self):
        days = ['2025-01-02', '2025-01-03', '2025-01-06', '2025-01-07']
        below = {'QQQ': [True, True, False, True], 'IWM': [True, False, False, True]}
        for leverage, expected in ((2.8, [(1., 2), (1.8, 5), (2.8, 5)]),
                                   (1., [(1., 2), (1., 5), (1., 5)])):
            gate = Gate('R-idx', days, below)
            base = Rules(max_gross=leverage, max_new_all=5, max_new_long=5)
            seen = []
            for d in range(1, 4):
                allotted = gate.start(d, [], base)
                self.assertEqual(allotted.max_new_long, allotted.max_new_all)
                seen.append((allotted.max_gross, allotted.max_new_all))
            self.assertEqual(seen, expected)

    def test_feedback_warmup_win_threshold_money_and_recovery(self):
        days = ['2025-01-02', '2025-01-03', '2025-01-06', '2025-01-07', '2025-01-08', '2025-01-09']
        below = {'QQQ': [False]*len(days), 'IWM': [False]*len(days)}

        def trade(day, pnl, *, side=1, reason='ema9'):
            return dict(side=side, why=reason, pnl=pnl, exit=day)

        gate = Gate('R-fb', days, below)
        base = Rules(max_gross=2.8, max_new_all=5, max_new_long=5)
        history = [trade(days[0], -.1)]*9
        self.assertEqual(gate.start(1, history, base).max_new_all, 5)
        history.extend([trade(days[1], 5.), trade(days[1], 5., side=-1), trade(days[1], 5., reason='end')])
        self.assertEqual(gate.start(2, history, base).max_new_all, 2)
        self.assertEqual(gate.trace[2]['feedback'], '仅胜率弱')
        history.append(trade(days[2], .2))
        self.assertEqual(gate.start(3, history, base).max_gross, 2.8)
        history.append(trade(days[3], -10.))
        self.assertEqual(gate.start(4, history, base).max_gross, 1.)
        self.assertEqual(gate.trace[4]['feedback'], '仅损益弱')
        with self.assertRaises(AssertionError):
            gate.start(5, [*history, trade(days[5], 1.)], base)

    def test_combined_uses_tighter_limits(self):
        days = ['2025-01-02', '2025-01-03']
        gate = Gate('R-both', days, {'QQQ': [True, False], 'IWM': [False, False]})
        base = Rules(max_gross=2.8, max_new_all=5, max_new_long=5)
        history = [dict(side=1, why='low', pnl=-.1, exit=days[0])]*10
        chosen = gate.start(1, history, base)
        self.assertEqual((chosen.max_gross, chosen.max_new_all), (1., 2))


if __name__ == '__main__':
    unittest.main()
