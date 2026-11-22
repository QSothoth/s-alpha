"""Emanuela Elias v5: two eras as stock proxies, registered under versions=True only, decided at the close."""
import unittest

import numpy as np

from studies.emanuela_elias import swing
from studies.trader_replication import systems as SY, twin_kit as K
from studies.trader_replication.tests.v5_shared import synthetic_panel
from studies.trader_replication.tests.wave_b_shared import PERIOD, WaveBTwin, arrays


class Twin(WaveBTwin, unittest.TestCase):
    trader = 'emanuela_elias'

    def test_both_eras_resolve_and_stay_off_the_default_board(self):
        eras = {e['id'] for e in self.profile['eras']}
        self.assertEqual(eras, {'2025_swing_key_level', '2026_active_trim_risk_reset'})
        a = SY.get('emanuela_elias@2025_swing_key_level')
        b = SY.get('emanuela_elias@2026_active_trim_risk_reset')
        self.assertEqual((a.id, b.id), ('emanuela_elias_2025', 'emanuela_elias'))
        self.assertFalse({a.id, b.id} & {x.id for x in SY.board()})
        for x in (a, b):
            self.assertEqual(x.instrument, 'stock_proxy')
            self.assertEqual(x.markets, ('us',))
            self.assertEqual(x.manifest('us', PERIOD, 'frozen').timing.problems(), [])
        with self.assertRaises(KeyError):
            SY.get('emanuela_elias@2024')

    def test_the_2026_era_keeps_no_residual(self):
        new, old = self.cfg['rule_opts'], self.spec['eras']['2025_swing_key_level']['rule_opts']
        self.assertEqual((new['trims'], new['trim_frac'], old['trims']), ([2, 4], .5, [2]))
        self.assertNotIn('opt', self.cfg)
        self.assertEqual({k: v for k, v in new.items() if k != 'trims'}, {k: v for k, v in old.items() if k != 'trims'})

    def test_later_bars_decide_nothing(self):
        cfg = dict(self.cfg, pool=dict(price=1.0, turnover=1e6))
        p, A = synthetic_panel(N=40)
        cut = 310
        q = {k: (v[:cut] if isinstance(v, np.ndarray) and v.ndim and k != 'codes' else v) for k, v in p.items()}
        full = swing.STUDY.build(A, cfg)
        short = swing.STUDY.build(arrays(q), cfg)
        self.assertTrue(any(short[0]))
        self.assertEqual(short[0], full[0][:cut])
        np.testing.assert_array_equal(short[3], full[3][:cut])

    def test_no_fill_passes_the_ceiling(self):
        import json
        audit = json.loads((swing.STUDY.reports / 'v5_exposure_audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['config_digest'], K.digest(self.cfg))
        for mode in ('frozen', 'live'):
            self.assertEqual(audit[mode]['fills_above'], [])
            self.assertLessEqual(audit[mode]['max_at_fill']['gross'], 1.5 + 1e-9)

    def test_both_eras_are_in_the_holdout_ledger(self):
        from studies.trader_replication.contract import holdout
        notes = [r['note'] for r in holdout.Ledger(self.trader).entries()]
        for cfg in (self.cfg, *self.spec['eras'].values()):
            self.assertEqual(sum(f'config {K.digest(cfg)[:16]}' in n for n in notes), 2)

    def test_the_failed_win_gate_is_reported_not_lifted(self):
        s = self.summary()
        self.assertNotIn('win_rate_max', self.profile['scoring']['hard_lines'])
        self.assertFalse(s['gate']['win_rate']['ok'])
        for name in ('fills', 'lookahead', 'pools'):
            self.assertTrue(s['gate'][name]['ok'], name)


if __name__ == '__main__':
    unittest.main()
