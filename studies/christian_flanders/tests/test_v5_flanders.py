"""Christian Flanders' v5 twin (studies/christian_flanders/reports/V5_TWIN_CN.md): the shared v5 checks plus his own."""
import json
import unittest

from studies.trader_replication import twin_kit as K
from studies.trader_replication.tests.v5_shared import TwinChecks


class Twin(TwinChecks, unittest.TestCase):
    trader = 'christian_flanders'

    def test_era_resolves_and_eras_are_registered(self):
        from studies.trader_replication import systems as SY
        self.assertEqual(SY.get('christian_flanders@2025-26').id, 'christian_flanders')
        self.assertEqual({e['id'] for e in self.profile['eras']}, {'2024', '2025-26'})

    def test_ep_is_read_at_the_open_and_bought_through_a_buffer_without_the_days_volume(self):
        self.assertEqual(self.cfg['entry_by_kind'], {'ep_c': 'open_causal'})
        self.assertNotIn('rvol', self.cfg['ep_c'])
        self.assertEqual(self.cfg['ep_orh_adr'], .2)
        timing = __import__('studies.trader_replication.systems', fromlist=['x']).get(
            'christian_flanders').manifest('us', ('2024-01-02', '2026-10-16'), 'frozen').timing
        self.assertEqual({p.fill for p in timing.paths}, {'intraday'})      # the buffered EP fills after the open
        self.assertIn('open', {p.signal_inputs for p in timing.paths})      # its signal is the open's gap

    def test_short_side_is_the_frozen_s4(self):
        st = K.study_of('christian_flanders')
        f4a = json.loads((st.reports / 's4.json').read_text(encoding='utf-8'))['configs']['F4A']
        self.assertEqual(self.cfg['short'], f4a)
        self.assertNotIn('open_first', f4a)                 # S4 is limit shorts only: nothing sold at the open
        self.assertEqual(f4a['setups'], ['r200'])          # a limit at the prior close's 200-day line

    def test_every_entry_is_inside_its_kind_pool_and_the_pool(self):
        """R03: each entry's name is in the pool its kind was armed from (the placebo draws from that pool)."""
        from studies.trader_replication.tests.v5_shared import synthetic_panel
        st = K.wrapped('christian_flanders')
        _, A = synthetic_panel()
        entries, rules, mask, pool = st.build(A, self.cfg)
        kinds = A['kind_pools']
        n = 0
        for d, lst in enumerate(entries):
            for e in lst:
                if e[2] > 0:
                    self.assertTrue(kinds[e[5]][d, e[1]], (d, e))
                    self.assertTrue(pool[d, e[1]])
                    n += 1
        self.assertGreater(n, 0)

    def test_legacy_r15_is_kept(self):
        from studies.trader_replication import systems as SY
        x = SY.get('christian_flanders_r15')
        self.assertEqual(x.config['common'], {'rank': 'ep_own'})
        self.assertEqual(x.config['entry'], 'close')


if __name__ == '__main__':
    unittest.main()
