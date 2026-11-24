"""Dan Zanger v5: the day's volume confirms a breakout under the pre-close proxy and never ranks it, the strength
rule is in the random pool, and margin only serves profitable positions."""
import unittest

import numpy as np

from studies.dan_zanger import replicate as R
from studies.trader_replication import gate, systems as SY
from studies.trader_replication.contract import Timing
from studies.trader_replication.tests.v5_shared import synthetic_panel
from studies.trader_replication.tests.wave_b_shared import PERIOD, WaveBTwin, arrays

LOOSE = dict(filter='', strength='rs20', base=dict(days=10, depth=60., vol=.5, chase=.3),
             pool=dict(turnover=1e6, adr=0., above50=False))


class Twin(WaveBTwin, unittest.TestCase):
    trader, legacy_id = 'dan_zanger', 'dan_zanger_r13'

    def test_rank_is_the_prior_close_and_the_old_rank_is_flagged(self):
        timing = SY.get('dan_zanger').manifest('us', PERIOD, 'frozen').timing
        self.assertEqual((timing.signal_inputs, timing.rank_inputs, timing.fill, timing.proxy),
                         ('close', 'prior_close', 'close', 'preclose'))
        old = SY.get('dan_zanger_r13').manifest('us', PERIOD, 'frozen').timing
        self.assertIn('ranking read at close cannot order fills at close', old.problems())
        self.assertTrue(Timing('close', 'prior_close', 'close').problems(), 'the proxy must be declared')

    def test_the_days_volume_never_ranks(self):
        p, A = synthetic_panel(N=40)
        d = 300
        base = R.STUDY.priority(A, self.cfg)[d]
        old = R.STUDY.priority(A, dict(self.cfg, priority='rvol'))[d]
        q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
        q['volume'][d] *= np.linspace(.2, 5, 40)
        q['turnover'][d] = q['volume'][d] * q['close'][d]
        q['close'][d] *= 1.01
        B = arrays(q)
        np.testing.assert_array_equal(base, R.STUDY.priority(B, self.cfg)[d])
        self.assertFalse(np.array_equal(old, R.STUDY.priority(B, dict(self.cfg, priority='rvol'))[d]))

    def test_every_entry_is_inside_its_pool_with_the_strength_rule(self):
        cfg = {**self.cfg, **LOOSE}
        _, A = synthetic_panel(N=60)
        entries, rules, mask, pool = R.STUDY.build(A, cfg)
        strong = R.STUDY.strength_ok(A, cfg)
        n = 0
        for d, row in enumerate(entries):
            for e in row:
                n += 1
                self.assertTrue(A['kind_pools'][e[5]][d, e[1]] and pool[d, e[1]], (d, e[:6]))
        self.assertGreater(n, 0)
        for m in A['kind_pools'].values():
            self.assertFalse((m & ~strong).any())

    def test_margin_and_position_caps_follow_the_registered_version(self):
        _, A = synthetic_panel(N=12)
        rules = R.STUDY.build(A, self.cfg)[1]
        if self.spec.get('p3a'):
            self.assertIs(rules.winner_only_leverage, False)
            max_fee = max(costs[0] for costs in R.study.COSTS.values())
            self.assertEqual(rules.max_position, .30 / (1 + .30 * max_fee))
            self.assertEqual((rules.max_gross, rules.max_open), (2.0, 6))
            self.assertEqual(rules.max_new_all, 4)
            self.assertTrue(rules.gross_cost and rules.strict_batch_gross)
        else:
            self.assertTrue(rules.winner_only_leverage)
            self.assertEqual((rules.max_gross, rules.max_open, rules.max_position), (2.0, 4, .5))
        self.assertEqual(rules.max_new_long, 4)
        self.assertGreater(rules.add_r, 0)
        if self.spec.get('p3a'):
            return
        for mode in ('frozen', 'live'):
            r = self.summary()[mode]['v5']
            self.assertEqual(r['gross_ceiling']['days_above'], 0)
            self.assertLess(r['exposure']['median'], 1.0)
            self.assertGreater(r['exposure']['zero_days_frac'], 0)

    def test_gate_passed_and_the_board_keeps_three_markets(self):
        self.assertTrue(all(g['ok'] for g in self.summary()['gate'].values()))
        self.assertEqual(gate.max_win_for('dan_zanger'), .35)
        self.assertEqual(SY.get('dan_zanger').markets, ('us', 'hk', 'cn'))
        self.assertEqual([x.id for x in SY.board('hk')], ['dan_zanger'])


if __name__ == '__main__':
    unittest.main()
