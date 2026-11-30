"""Oliver Kell's v5 twin (studies/oliver_kell/reports/V5_TWIN_CN.md): the shared v5 checks plus his own."""
import json
import unittest

import numpy as np

from studies.trader_replication import system as Y, twin_kit as K
from studies.trader_replication.tests.v5_shared import (AuditedTwinChecks, ShortOpenFirstChecks, TwinChecks,
                                                        synthetic_panel, with_high_raised)
from studies.trader_screens import screens as S


class Twin(TwinChecks, ShortOpenFirstChecks, AuditedTwinChecks, unittest.TestCase):
    trader = 'oliver_kell'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.synthetic = dict(pref_min=-99.0)            # a random panel has few names like his

    def test_era_resolves(self):
        from studies.trader_replication import systems as SY
        self.assertEqual(SY.get('oliver_kell@2023-26').id, 'oliver_kell')
        self.assertEqual({e['id'] for e in self.profile['eras']}, {'2020', '2023-26'})

    def test_every_setup_is_a_causal_buy_stop_on_one_floor(self):
        self.assertTrue(set(self.cfg['setups']) <= set(K.study_of(self.trader).causal_kinds))
        self.assertEqual(self.cfg['entry'], 'causal_stop')
        self.assertNotIn('entry_by_kind', self.cfg)
        self.assertEqual(self.cfg['pool']['turnover'], 20e6)
        self.assertNotIn('ep_c', self.cfg['setups'])

    def test_no_order_rests_on_a_name_over_15pct_above_its_10_ema(self):
        st = K.wrapped(self.trader)
        p, _ = synthetic_panel(N=60)
        for k in ('open', 'high', 'low', 'close', 'raw_close'):
            p[k][280:, :30] *= 1.6                  # half the names jump far above their 10 EMA
        A = with_high_raised(p, 0, 1.0)
        st.build(A, {**self.cfg, **self.synthetic})
        F = A['F']
        with np.errstate(invalid='ignore'):
            far = S.lag(F.c > 1.15 * F.ema(10))
        self.assertTrue(far.any())
        for kind, info in A['v5'].items():
            self.assertFalse((info['armed'] & far).any(), kind)
            self.assertFalse((A['kind_pools'][kind] & far).any(), kind)

    def test_wedge_pop_rests_at_the_prior_closes_higher_ema(self):
        st = K.study_of(self.trader)
        _, A = synthetic_panel(N=60)
        ready, pivot = st.causal_pattern(A, self.cfg, 'pop_c')
        F = A['F']
        top = np.fmax(F.ema(10), F.ema(20))
        self.assertTrue(ready.any())
        np.testing.assert_array_equal(pivot, S.lag(top))
        self.assertTrue((F.c[ready] <= top[ready]).all())       # still under the line when the order is placed

    def test_split_exit_and_the_single_capped_add(self):
        """Closes 100 -> 103 (the add, capped at 30% and once) -> a third at the extension -> half at the first
        close under the 10 EMA -> the rest on a close under the 20 EMA."""
        c = np.array([100, 100, 103, 140, 141, 120, 121, 110.])
        one = lambda v: np.asarray(v)[:, None]
        px = dict(open=one(c), high=one(c + .2), low=one(c - .2), close=one(c), codes=np.array(['US.K']),
                  dates=np.array([f'2024-01-{i + 2:02d}' for i in range(len(c))]), kind_pools={})
        ema = dict(ema20=one([99, 99, 99, 99, 99, 115, 115, 115.]), ext10_30=one([0, 0, 0, 1, 1, 0, 0, 0]) > 0,
                   below_ema10=one([0, 0, 0, 0, 0, 1, 1, 1]) > 0, idxhalf20=np.ones(len(c)))
        from dataclasses import replace
        st = K.study_of(self.trader)
        _, A = synthetic_panel(T=40, N=3)
        rules = replace(st.build(A, {k: v for k, v in self.cfg.items() if k != 'short'})[1], buy_cost=0., sell_cost=0.)
        entries = [[] for _ in c]
        entries[1] = [(0., 0, 1, 100., 98., 'pb_c', None)]
        _, _, tr = Y.simulate(px, ema, rules, entries, px['dates'][0], px['dates'][-1], audit=True)
        ex = tr[0]['executions']
        self.assertEqual([e['action'] for e in ex], ['entry', 'add', 'signal_trim', 'signal_trim2', 'trail'])
        size = ex[0]['shares']
        self.assertAlmostEqual(size * 100, .15)                         # the core position
        self.assertAlmostEqual(ex[2]['shares'], size / 3)
        self.assertAlmostEqual(ex[3]['shares'], size / 2)
        self.assertLessEqual((size + ex[1]['shares']) * 103, .30 * 1.006)     # at most 30% of equity after the add

    def test_short_side_is_the_frozen_s5_with_open_first(self):
        st = K.study_of(self.trader)
        k5b = json.loads((st.reports / 's5.json').read_text(encoding='utf-8'))['configs']['K5B']
        self.assertEqual(self.cfg['short'], dict(k5b, open_first=True))

    def test_legacy_r6_is_kept(self):
        from studies.trader_replication import systems as SY
        x = SY.get('oliver_kell_r6')
        self.assertEqual((x.config['entry'], x.config['filter']), ('close', 'IDX20'))
        self.assertEqual(x.config['pool']['turnover'], 100e6)
        self.assertNotIn('open_first', x.config['short'])


if __name__ == '__main__':
    unittest.main()
