"""Mark Minervini's v5 twin (studies/mark_minervini/reports/V5_TWIN_CN.md): the shared v5 checks plus his own."""
import json
import unittest

from studies.trader_replication import gate as G, twin_kit as K
from studies.trader_replication.tests.v5_shared import TwinChecks


class Twin(TwinChecks, unittest.TestCase):
    trader = 'mark_minervini'

    def test_his_win_ceiling_is_his_own(self):
        self.assertEqual(G.max_win_for('mark_minervini'), .55)
        self.assertEqual(G.max_win_for('martin_luk'), .35)
        self.assertEqual(G.max_win_for('no_such_trader'), G.MAX_WIN)
        self.assertEqual(G.max_win_for('mark_minervini', 'mark_minervini'), .55)
        self.assertEqual(G.max_win_for('mark_minervini', 'mark_minervini_r0b'), G.MAX_WIN)   # legacy keeps 0.35

    def test_signal_adds_and_resting_book_follow_the_selected_caps(self):
        rules = self.cfg['rule_opts']
        if self.spec.get('p3a'):
            self.assertEqual((self.cfg['orders'], self.cfg['pilot'], rules['max_open']), (25, .1, 12))
            self.assertEqual(rules['add_signal_max'], 2)
        else:
            self.assertEqual(rules['add_signal_max'], 1)

    def test_causal_kinds_only_and_no_close_entry(self):
        self.assertEqual(self.cfg['entry'], 'causal_stop')
        self.assertTrue(set(self.cfg['setups']) <= {'vcp_c', 'pp_c', 'brk_c'})
        self.assertLessEqual(self.cfg['max_stop'], .08)          # his hard 8%

    def test_legacy_r0b_is_kept(self):
        from studies.trader_replication import systems as SY
        x = SY.get('mark_minervini_r0b')
        st = K.study_of('mark_minervini')
        want = json.loads((st.reports / 'r0b.json').read_text(encoding='utf-8'))['chosen_config']
        self.assertEqual(x.config, want)
        self.assertEqual(x.manifest('us', ('2024-01-02', '2026-10-16'), 'frozen').timing.fill, 'close')


if __name__ == '__main__':
    unittest.main()
