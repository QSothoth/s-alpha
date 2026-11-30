"""Marios Stamatoudis' v5 twin (studies/marios_stamatoudis/reports/V5_TWIN_CN.md): the shared v5 checks plus his own."""
import unittest
from dataclasses import replace

import numpy as np

from studies.trader_replication import system as Y, twin_kit as K
from studies.trader_replication.tests.v5_shared import (AuditedTwinChecks, ShortOpenFirstChecks, TwinChecks,
                                                        perturbed, synthetic_panel)
from studies.trader_screens import screens as S


class Twin(TwinChecks, ShortOpenFirstChecks, AuditedTwinChecks, unittest.TestCase):
    trader = 'marios_stamatoudis'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # a 60-name random panel has no top-2% leaders and few ADR >= 5% names: loosen those for the synthetic checks
        cls.synthetic = dict(pref_min=-99.0, strength_by_kind={'flag_c': ['st50']},
                             pool=dict(cls.cfg['pool'], adr=2.0))

    def test_era_resolves(self):
        from studies.trader_replication import systems as SY
        self.assertEqual(SY.get('marios_stamatoudis@2023-26').id, 'marios_stamatoudis')
        self.assertEqual({e['id'] for e in self.profile['eras']}, {'2023-26'})

    def test_floors_are_his_scan(self):
        pool, ep = self.cfg['pool'], self.cfg['ep_pool']
        self.assertEqual((pool['turnover'], pool['price'], pool['adr']), (2e6, 1.0, 5.0))
        self.assertEqual((ep['turnover'], ep['price']), (2e6, 1.0))
        self.assertNotIn('heavy', self.cfg['ep_c'])                 # no end-of-day volume
        self.assertNotIn('rvol', self.cfg['ep_c'])

    def test_the_leader_rule_is_in_the_breakouts_pool(self):
        st = K.wrapped(self.trader)
        _, A = synthetic_panel(N=60)
        st.build(A, {**self.cfg, **self.synthetic})
        weak = ~(S.lag(S.strength(A['F'])) >= .5)
        self.assertTrue(A['kind_pools']['flag_c'].any())
        self.assertFalse((A['kind_pools']['flag_c'] & weak).any())

    def test_ep_escapes_the_range_of_the_prior_63_closes(self):
        st = K.wrapped(self.trader)
        _, A = synthetic_panel(N=60)
        st.build(A, {**self.cfg, **self.synthetic})
        F, gaps = A['F'], A['v5']['ep_c']['armed']
        self.assertTrue(gaps.any())
        for d, j in zip(*np.nonzero(gaps)):
            self.assertGreater(F.o[d, j], F.c[d - 63:d, j].max())
            self.assertGreaterEqual(F.o[d, j] / F.c[d - 1, j] - 1, .05)

    def test_ep_stop_is_within_1_2_adr_of_the_fill(self):
        st = K.wrapped(self.trader)
        _, A = synthetic_panel(N=60)
        entries = st.build(A, {**self.cfg, **self.synthetic})[0]
        adr, n = S.lag(A['F'].adr), 0
        for d, lst in enumerate(entries):
            for e in lst:
                if e[5] == 'ep_c':
                    n += 1
                    self.assertLessEqual(1 - e[4] / e[3], max(.01, 1.2 * adr[d, e[1]] / 100) + 1e-9)
        self.assertGreater(n, 0)

    def test_volume_rank_reads_no_later_bar(self):
        st = K.study_of(self.trader)
        p, A = synthetic_panel(N=12)
        d = 280
        x = st.feature(A, 'vol40_rank252')
        y = st.feature(perturbed(p, d), 'vol40_rank252')
        np.testing.assert_array_equal(x[:d], y[:d])
        got = x[np.isfinite(x)]
        self.assertTrue(len(got) and got.min() >= 0 and got.max() <= 1)

    def rules(self):
        st = K.study_of(self.trader)
        _, A = synthetic_panel(T=40, N=3)
        return replace(st.build(A, {k: v for k, v in self.cfg.items() if k != 'short'})[1], buy_cost=0., sell_cost=0.)

    def session(self, side, close, placebo=None):
        """One trade filled at 100 during day 1 (stop 10 away, never reached), day 1 closing at `close`."""
        bars = np.array([[100, 101, 99, 100], [100, 106, 94, close], [close, close + 1, close - 1, close]], float)
        px = dict(codes=np.array(['US.M']), dates=np.array(['2024-01-02', '2024-01-03', '2024-01-04']),
                  kind_pools={'flag_c': np.ones((3, 1), bool)},
                  **{k: bars[:, i:i + 1] for i, k in enumerate(('open', 'high', 'low', 'close'))})
        line = np.full((3, 1), 100. - 20 * side)
        ema = dict(sma10=line, ema20=line, adr=np.full((3, 1), 10.))
        rules = replace(self.rules(), intraday_kinds=('flag_c',))
        entries = [[], [(0., 0, side, 100., 100. - 10 * side, 'flag_c', None)], []]
        _, _, tr = Y.simulate(px, ema, rules, entries, px['dates'][0], px['dates'][-1], audit=True, placebo=placebo,
                              pool=np.ones((3, 1), bool))
        return tr[0]

    def test_no_losing_position_is_held_overnight(self):
        """@00:22:20, 02:45:20: a trade under water at its own entry session's close leaves at that close, long or
        short; one in profit stays.  The random-entry placebo follows the same rule."""
        for side, losing, winning in ((1, 97., 103.), (-1, 103., 97.)):
            lost = self.session(side, losing)
            self.assertEqual((lost['why'], lost['exit'], lost['days']), ('no_follow', '2024-01-03', 0), side)
            self.assertEqual(lost['executions'][-1]['price'], losing)
            kept = self.session(side, winning)
            self.assertNotEqual(kept['why'], 'no_follow', side)
            self.assertEqual(kept['exit'], '2024-01-04', side)
        random = self.session(1, 97., placebo=np.random.default_rng(1))
        self.assertEqual((random['why'], random['days']), ('no_follow', 0))

    def test_partials_are_in_adrs_and_the_add_is_a_free_roll(self):
        ro = self.cfg['rule_opts']
        self.assertEqual((ro['unit_adr'], ro['trims'], ro['trim_frac'], ro['breakeven_r']),
                         ('adr', [2.75, 8.0], .25, 2.75))
        self.assertEqual((ro['add_r'], ro['add_stop'], ro['max_position'], ro['max_gross']), (2.0, 'cost', .25, 1.15))
        self.assertEqual(ro['nft_days'], -1)

    def test_parabolic_short_sells_the_open_before_the_bounce(self):
        """On one name both causal paths are armed: only the open sale is kept, with its stop over the top."""
        from studies.trader_replication import shorts as SH
        o = np.array([[100., 100.], [100., 100.]])
        A = dict(open=o, high=o * 1.06, low=o * .9, close=o * .95, adr=np.full((2, 2), 10.),
                 to20=np.full((2, 2), 1e9))
        on = np.array([[False, False], [True, True]])
        top = np.full((2, 2), 108.)
        top[1, 1] = 125.                                    # name 1: the open is too far under the top (> 1.5 ADR)
        masks = dict(ptop=dict(armed=on, at_open=True, stop_line=top),
                     pvwap=dict(armed=on, level=np.full((2, 2), 105.), stop_line=np.full((2, 2), 112.)))
        out = SH.short_entries(A, masks, self.cfg['short'])[1]
        self.assertEqual([(e[1], e[5], e[3]) for e in out], [(0, 's_ptop', 100.), (1, 's_pvwap', 105.)])
        self.assertTrue(SH.open_short(out[0]))
        self.assertFalse(SH.open_short(out[1]))

    def test_legacy_r1_is_kept(self):
        from studies.trader_replication import systems as SY
        x = SY.get('marios_stamatoudis_r1')
        self.assertEqual(x.config['entry'], 'close')
        self.assertEqual(x.config['common'], {'ep_slots': 2})
        self.assertEqual(x.config['short']['setups'], ['para'])
        self.assertNotIn('nft_days', x.config['rule_opts'])


if __name__ == '__main__':
    unittest.main()
