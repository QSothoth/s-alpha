"""Qullamaggie's v5 twin (studies/qullamaggie/reports/V5_TWIN_CN.md): the shared v5 checks plus his own."""
import json
import unittest

from studies.trader_replication import gate as G, twin_kit as K
from studies.trader_replication.tests.v5_shared import TwinChecks


class Twin(TwinChecks, unittest.TestCase):
    trader = 'qullamaggie'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # a 60-name random panel has no top-2% leaders and few ADR >= 4% names: loosen those for the synthetic checks
        cls.synthetic = dict(strength_by_kind={'brk_c': ['st50']}, pool=dict(cls.cfg['pool'], adr=2.0), pref_min=-99.0)

    def test_s01_breakeven_restored_and_light_is_a_risk_scale(self):
        ro = self.cfg['rule_opts']
        self.assertTrue(ro['trim_day_breakeven'])
        self.assertNotIn('breakeven_r', ro)
        self.assertEqual(ro['risk_scale'], 'lighthalf')
        self.assertEqual(self.cfg['filter'], '')
        if self.spec.get('p3a'):
            self.assertEqual(ro['trim_day_frac'], 1/3)
            self.assertIs(ro['winner_only_leverage'], False)
        self.assertEqual(G.max_win_for('qullamaggie'), .35)      # M1-gate-sync: back to his own 25% era, the default
        self.assertEqual(G.max_win_for('qullamaggie', 'qullamaggie'), .35)
        self.assertEqual(G.max_win_for('qullamaggie', 'qullamaggie_r11'), G.MAX_WIN)     # a legacy id keeps 0.35

    def test_era_resolves(self):
        from studies.trader_replication import systems as SY
        self.assertEqual(SY.get('qullamaggie@2023-26').id, 'qullamaggie')
        self.assertEqual({e['id'] for e in self.profile['eras']}, {'2013-21', '2023-26'})

    def test_short_side_is_the_frozen_s7(self):
        st = K.study_of('qullamaggie')
        p1b = json.loads((st.reports / 'p1.json').read_text(encoding='utf-8'))['configs']['P1B']
        self.assertTrue(self.cfg['short']['open_first'])         # v5.2: the open short ahead of the later limit
        self.assertEqual({k: v for k, v in self.cfg['short'].items() if k != 'open_first'}, p1b['short'])

    def test_breakout_orders_are_armed_only_for_leaders(self):
        """strength_by_kind arms brk_c only where the prior close's 1/3/6-month strength is >= 98%."""
        from studies.trader_replication.tests.v5_shared import synthetic_panel
        from studies.trader_screens import screens as S
        st = K.wrapped('qullamaggie')
        _, A = synthetic_panel()
        st.build(A, self.cfg)
        armed = A['v5']['brk_c']['armed']
        strong = S.lag(S.strength(A['F'])) >= .98
        self.assertFalse((armed & ~strong).any())
        self.assertFalse((A['kind_pools']['brk_c'] & ~strong).any())     # R03: its placebo pool is leaders too

    def test_legacy_r11_is_kept(self):
        from studies.trader_replication import systems as SY
        x = SY.get('qullamaggie_r11')
        self.assertEqual(x.config['rule_opts']['breakeven_r'], 0.0)
        self.assertEqual(x.config['filter'], 'light')


if __name__ == '__main__':
    unittest.main()
