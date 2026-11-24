"""Clement Ang's v5 twin (studies/clement_ang/reports/V5_TWIN_CN.md): the shared v5 checks plus his own."""
import json
import unittest

import numpy as np

from studies.trader_replication import twin_kit as K
from studies.trader_replication.tests.v5_shared import (AuditedTwinChecks, ShortOpenFirstChecks, TwinChecks,
                                                        synthetic_panel, with_high_raised)
from studies.trader_screens import screens as S


class Twin(TwinChecks, ShortOpenFirstChecks, AuditedTwinChecks, unittest.TestCase):
    trader = 'clement_ang'
    crowded = dict(max_new=1)       # his 10 a day never bind on 60 random names

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.synthetic = dict(pref_min=-99.0)            # a random panel has few names like his

    def test_era_resolves(self):
        from studies.trader_replication import systems as SY
        self.assertEqual(SY.get('clement_ang@2025-26').id, 'clement_ang')
        self.assertEqual({e['id'] for e in self.profile['eras']}, {'2024', '2025-26'})

    def test_preference_was_fitted_on_us_longs_only(self):
        st = K.study_of(self.trader)
        model = json.loads((st.reports / 'v5_preference.json').read_text(encoding='utf-8'))
        trades = {t.id: t for t in st.trades()}
        for tid in model['fit']['trades']:
            self.assertEqual(trades[tid].side, 'long')
            self.assertFalse(trades[tid].ticker.isdigit(), tid)      # not his Hong Kong names

    def test_the_fine_lists_screens_are_in_every_resting_kinds_pool(self):
        st = K.wrapped(self.trader)
        _, A = synthetic_panel(N=60)
        st.build(A, {**self.cfg, **self.synthetic})
        F = A['F']
        with np.errstate(invalid='ignore'):
            screens = (F.adr >= 4) & (F.c > F.sma(50)) & (F.c > F.sma(200)) & ((F.c - F.sma(50)) < 4 * F.atr14)
        for kind in ('fine_c', 'pb_c'):
            pool = A['kind_pools'][kind]
            self.assertTrue(pool.any())
            self.assertFalse((pool & ~S.lag(screens)).any(), kind)

    def test_open_rules_out_a_chase_and_a_touch_far_over_the_days_low(self):
        """Both halves of "not more than 0.6 ATR above the day's low", read at the open: an open over the pivot by
        more is not chased, and an open that far under it takes no touch that day; at 0.5 ATR either still fills."""
        st = K.wrapped(self.trader)
        cfg = {**self.cfg, **self.synthetic}
        p, A = synthetic_panel(N=60)
        masks = st.setups(A, cfg)
        reserved = st.reserve(A, cfg, masks, st.priority(A, cfg))
        info = A['v5']['fine_c']
        d, j = next((d, j) for d, j in zip(*np.nonzero(info['armed'])) if d >= 262 and j in reserved[d])
        pivot, atr = info['pivot'][d, j], A['F'].atr14[d - 1, j]

        def filled(opened):
            q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
            q['open'][d, j], q['high'][d, j] = opened, max(opened, pivot) * 1.001
            q['close'][d, j] = q['raw_close'][d, j] = opened
            q['low'][d, j] = opened * .999
            return any(e[1] == j and e[5] == 'fine_c' for e in st.build(with_high_raised(q, d, 1.0), cfg)[0][d])

        self.assertTrue(filled(pivot + .5 * atr))
        self.assertFalse(filled(pivot + .7 * atr))
        self.assertTrue(filled(pivot - .5 * atr))
        self.assertFalse(filled(pivot - .7 * atr))

    def test_breakout_and_ep_keep_their_own_stop_caps(self):
        st = K.wrapped(self.trader)
        _, A = synthetic_panel(N=60)
        entries = st.build(A, {**self.cfg, **self.synthetic})[0]
        adr, n = S.lag(A['F'].adr), 0
        if self.spec.get('p3a'):
            self.assertEqual((self.cfg['ep_stop_cap'], self.cfg['ep_adr_mult']), (.06, .8))
        for d, lst in enumerate(entries):
            for e in lst:
                if e[2] > 0:
                    n += 1
                    width = 1 - e[4] / e[3]
                    cap = (self.cfg['ep_stop_cap'] if e[5] == 'ep_c'
                           else min(.04, .6 * adr[d, e[1]] / 100))
                    self.assertLessEqual(width, max(.01, cap) + 1e-9, e)
                    self.assertGreaterEqual(width, .01 - 1e-9, e)
        self.assertGreater(n, 0)

    def test_exits_and_brakes_are_his_words(self):
        ro = self.cfg['rule_opts']
        self.assertEqual((ro['unit_adr'], ro['trims'], ro['breakeven_r'], ro['trail']), ('adr', [2.0], 2.0, 'ema10'))
        self.assertEqual((ro['month_loss_cap'], ro['month_cap_ladder'], ro['dd_risk']), (.05, [.025], .15))
        self.assertEqual((ro['add_signal_max'], ro['add_signal_frac']), (1, .5))
        self.assertEqual(self.cfg['filter'], '')                    # no all-or-nothing index switch

    def test_short_side_is_the_frozen_s5_with_open_first(self):
        st = K.study_of(self.trader)
        c5a = json.loads((st.reports / 's5.json').read_text(encoding='utf-8'))['configs']['C5A']
        self.assertEqual(self.cfg['short'], dict(c5a, open_first=True))

    def test_legacy_r15_is_kept(self):
        from studies.trader_replication import systems as SY
        x = SY.get('clement_ang_r15')
        self.assertEqual((x.config['entry'], x.config['filter']), ('close', 'IDX20'))
        self.assertEqual(x.config['common'], {'ep_slots': 1})
        self.assertNotIn('open_first', x.config['short'])


if __name__ == '__main__':
    unittest.main()
