"""Sean Ryan v5 audit: causal pivot stop entries, decided on selection only, kept off every registry."""
import json
import unittest


from studies.sean_ryan import replicate as R
from studies.trader_replication import systems as SY, twin_kit as K
from studies.trader_replication.contract import Timing, holdout, profile
from studies.trader_replication.tests.v5_shared import perturbed, synthetic_panel

LOOSE = dict(pool=dict(turnover=1e6, price=1.0), strength_by_kind={},
             wave=dict(look=40, gain=.1, surge=1.0, hold=.1, base=10, tight=2.0, rest=3))


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = K.spec('sean_ryan')
        cls.cfg = cls.spec['chosen_config']

    def test_off_every_registry_after_failing_on_selection(self):
        self.assertFalse(self.spec['registered'])
        self.assertFalse(self.spec['rounds'][0]['decision']['board'])
        self.assertNotIn('sean_ryan', {x.trader or x.id for x in SY.board(versions=True)})
        p = profile.load('sean_ryan')
        self.assertEqual(p['replicability_tier'], 'B-rule')
        self.assertEqual(profile.active(p), [])

    def test_the_choice_follows_the_preregistered_rule(self):
        sel = json.loads((R.STUDY.reports / 'v5_selection.json').read_text(encoding='utf-8'))
        best = max(self.spec['variants'], key=lambda k: sel[k]['metrics']['total'])
        self.assertEqual(self.spec['rounds'][0]['decision']['chosen'], best)
        self.assertEqual(self.cfg, self.spec['variants'][best])
        self.assertLessEqual(sel['end'], '2025-12-31')

    def test_no_close_low_or_volume_of_the_day_picks_or_prices_an_entry(self):
        cfg = {**self.cfg, **LOOSE}
        p, A = synthetic_panel(N=60)
        ent = R.STUDY.build(A, cfg)[0]
        rows = [d for d in range(120, len(ent)) if ent[d]]
        self.assertTrue(rows)
        key = lambda row: sorted((e[0], e[1], e[2], e[3], e[4], e[5]) for e in row)
        for d in rows[:5]:
            self.assertEqual(key(ent[d]), key(R.STUDY.build(perturbed(p, d), cfg)[0][d]), d)

    def test_open_fills_come_first_and_every_entry_is_in_its_pool(self):
        cfg = {**self.cfg, **LOOSE}
        _, A = synthetic_panel(N=60)
        entries, rules, mask, pool = R.STUDY.build(A, cfg)
        seen = set()
        for d, row in enumerate(entries):
            for e in row:
                info = A['v5'][e[5]]
                opened = A['open'][d, e[1]] >= info['pivot'][d, e[1]]
                self.assertEqual(e[0] < -5e7, bool(opened), (d, e[:6]))
                self.assertTrue(A['kind_pools'][e[5]][d, e[1]] and pool[d, e[1]])
                seen.add(bool(opened))
        self.assertEqual(seen, {True, False})
        self.assertEqual(rules.nft_days, -1)

    def test_summary_timing_prefix_and_logged_review(self):
        s = json.loads((R.STUDY.reports / 'v5_twin_summary.json').read_text(encoding='utf-8'))
        self.assertEqual(s['config_digest'], K.digest(self.cfg))
        self.assertEqual(Timing(**self.spec['timing']).problems(), [])
        self.assertEqual(s['timing_problems'], [])
        self.assertTrue(all(x['ok'] and x['max_equity_diff'] == 0.0 for x in s['prefix']))
        key = f'config {K.digest(self.cfg)[:16]}'
        rows = [r for r in holdout.Ledger('sean_ryan').entries() if key in r['note']]
        self.assertEqual({r['purpose'] for r in rows}, {'historical_review'})
        self.assertEqual(len(rows), 2)


if __name__ == '__main__':
    unittest.main()
