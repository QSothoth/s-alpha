"""Check AR4's entry budget at the native execution boundary."""
from dataclasses import replace
import unittest

import numpy as np

from studies.martin_luk.flow.lab import ar4, engine, replay
from studies.martin_luk.rflow_evaluator import execution_timing


class ExposureTest(unittest.TestCase):
    def test_next_open_sizes_against_entry_cap(self):
        days = ['2024-01-01', '2024-01-02', '2024-01-03']
        codes = ['A', 'B', 'C', 'D', 'E']
        context = dict(days=days, codes=codes, di={day: i for i, day in enumerate(days)})
        price = np.full((3, 5), 10.)
        lows = np.array([[9., 9., 9., 9., 9.], [9.5, 9.5, 9.5, 9., 9.], [9.5] * 5])
        panel = dict(open=price, close=price, low=lows, high=price + .5, e9=price - 1., e21=price - 1.)
        book = {0: dict.fromkeys(range(3), 'A'), 1: dict.fromkeys((3, 4), 'A')}
        regime = ar4.Exposure('MW-a', panel['e9'])
        rules = replay.account_rules('L2.8', risk=.1)
        _, _, gate, track = engine.simulate(
            panel, None, book, {}, context, {'QQQ': [False]*3, 'IWM': [False]*3}, None,
            None, None, rules, (days[1], days[2]),
            gate_hook=engine.GateHook(customize=regime.observe_gate), universe=engine.UniverseHook(),
            ranker=engine.RankerHook('code_order'), queue=ar4.BudgetQueue(mode='next_open', trial_weight=.26),
            manager=engine.ManagerHook(proof_targets=(.30,)), audit=execution_timing(), regime=regime,
        )
        self.assertEqual(track['new'], [3, 1])
        filled, refused = [a for a in track['entry_attempts'] if a['day'] == days[2]]
        self.assertEqual((filled['reason'], refused['reason']), ('filled', 'risk_or_gross'))
        gross = (filled['gross'] + filled['amount']) / (filled['equity'] - filled['amount']*rules.buy_cost)
        self.assertAlmostEqual(gross, 1.)
        self.assertEqual((gate.trace[2]['entry_gross'], gate.trace[2]['max_gross']), (1., 2.8))

    def test_cold_feedback_keeps_proof_budget_and_smooth_does_not_pause(self):
        regime = ar4.Exposure('MW-b', [[9.]])
        rules = replay.account_rules('L2.8')
        winner = engine.Pos(0, 1, 'daily_signal_open', 0, 10., 9., 9., .01, .01)
        for status, gross, slots in [('未满十笔', 1., 7), ('正常', 1.8, 8), ('仅损益弱', 1., 5)]:
            with self.subTest(status=status):
                regime.observe_gate(dict(feedback=status), 2.8, 5)
                live, _ = regime.start(1, rules, {0: winner}, [11.])
                self.assertEqual((live.entry.max_gross, live.entry.max_open, live.max_gross), (gross, slots, 2.8))
        regime = ar4.Exposure(ar4.SMOOTH, [[9.] * 6])
        regime.observe_gate(dict(feedback='正常'), 1., 2)
        live, _ = regime.start(1, replace(rules, max_gross=1., max_new_all=2), dict.fromkeys(range(6), winner),
                               [10.] * 6)
        self.assertEqual((live.entry.max_gross, live.entry.max_open, live.entry.max_new_all), (1., 5, 2))
        self.assertEqual(live.proof.max_gross, 1.)
