"""Daily-bar protective orders use known stops and preserve real opening gaps."""
from dataclasses import replace
import unittest

from studies.martin_luk.tests.test_wf05_joint import entry, policy, run
from studies.martin_luk.tests.test_wf01_joint import panel


def replay(**changes):
    a = panel([(100., 101., 99., 100.), (101., 105., 100., 104.),
               (103., 106., 97., 102.), (103., 104., 102., 103.)], columns=1)
    if changes.pop('gap', False):
        a['open'][2, 0] = a['low'][2, 0] = 90.
    rules = policy(max_open=1, probe_hard_mult=1., stop_sizing_1r=True,
        proof_risk=True, proof_stop='fill', proof_target_mult=4., confirmed_close_stop=True,
        add_signal='always', add_signal_profit=True, **changes)
    book = [[entry(0, stop=95.)], [], [], []]
    return a, rules, run(a, book, rules)[2][0]


class ProtectiveStopTests(unittest.TestCase):
    def test_confirmed_intraday_stop_uses_prior_close_line(self):
        a, rules, before = replay()
        book = [[entry(0, stop=95.)], [], [], []]
        after = run(a, book, replace(rules, confirmed_close_stop=False))[2][0]
        self.assertEqual(before['why'], 'end')
        self.assertEqual((after['exit'], after['why'], after['executions'][-1]['price']),
                         (a['days'][2], 'stop', 100.))

    def test_added_position_is_limited_to_initial_r_including_fees(self):
        a, rules, trade = replay(added_risk_1r=True, buy_cost=.0005, sell_cost=.0005)
        self.assertAlmostEqual(trade['r'], -1., places=9)
        self.assertEqual((trade['exit'], trade['why']), (a['days'][2], 'stop'))
        self.assertGreater(trade['executions'][1]['stop'], 100.)
        # The confirmation day's earlier low cannot stop an order set at its close.
        self.assertEqual(trade['executions'][1]['time'], a['days'][1])
        original = run(a, [[entry(0, stop=95.)], [], [], []], replace(rules, added_risk_1r=False))[2][0]
        self.assertEqual(trade['executions'][1]['shares'], original['executions'][1]['shares'])

    def test_gap_keeps_actual_open_and_can_exceed_one_r(self):
        a, _, trade = replay(added_risk_1r=True, gap=True)
        self.assertEqual((trade['exit'], trade['why'], trade['executions'][-1]['price']),
                         (a['days'][2], 'gap_stop', 90.))
        self.assertLess(trade['r'], -1.)

    def test_future_bars_do_not_change_prior_executions(self):
        a, rules, trade = replay(added_risk_1r=True)
        for key in ('open', 'high', 'low', 'close'):
            a[key][3:] *= 9
        changed = run(a, [[entry(0, stop=95.)], [], [], []], rules)[2][0]
        self.assertEqual(trade['executions'], changed['executions'])


if __name__ == '__main__':
    unittest.main()
