"""What every Wave B v5 twin stores and registers (twin_review.py, studies/alfredo_holguin/twin_v5.py): the profile's
active mechanisms are exactly the configuration, the registered system runs the frozen spec with a causal timing
contract, the 2026 review was logged, and the stored prefix is 0.00e+00.

    class Twin(WaveBTwin, unittest.TestCase):
        trader = 'evan_medeiros'
"""
from __future__ import annotations

import json

import numpy as np

from studies.trader_replication import twin_kit as K
from studies.trader_replication.contract import holdout, profile
from studies.trader_replication.tests.v5_shared import OFF, active_rule_problems, flatten, historical_digest, same

PERIOD = ('2024-01-02', '2026-10-16')


def arrays(p):
    """An A dict over a synthetic panel dict (unit tests only)."""
    from studies.trader_screens import screens as S
    F = S.Feat(p, 'us')
    A = dict(days=p['days'], codes=p['codes'], market='us', F=F, open=F.o, high=F.h, low=F.l, close=F.c,
             turnover=F.turnover, raw=F.raw, volume=F.v, digest='synthetic')
    A['to20'], A['adr'], A['has'] = F.to20, F.adr, np.isfinite(F.c)
    return A


class WaveBTwin:
    trader = ''
    legacy_id = ''

    @classmethod
    def setUpClass(cls):
        cls.spec = K.spec(cls.trader)
        cls.cfg = cls.spec['chosen_config']
        cls.profile = profile.load(cls.trader)

    def summary(self):
        path = K.ROOT / 'studies' / self.trader / 'reports' / 'v5_twin_summary.json'
        return json.loads(path.read_text(encoding='utf-8'))

    def test_profile_active_params_are_the_config_both_ways(self):
        if self.spec.get('p3a') or self.spec.get('historical_review_config_digest'):
            self.assertEqual(active_rule_problems(self.trader, self.cfg, self.profile), [])
            return
        flat, claimed = flatten(self.cfg), set()
        for m in self.profile['mechanisms']:
            for key, want in m.get('params', {}).items():
                if m['status'] == 'active':
                    self.assertIn(key, flat, (m['id'], key))
                    self.assertTrue(same(flat[key], want), (m['id'], key, flat[key], want))
                    self.assertNotIn(key, claimed, f'{key} claimed twice')
                    claimed.add(key)
                elif key in flat and same(flat[key], want) and want not in OFF:
                    self.fail(f'{m["id"]} is {m["status"]} but the config runs {key}={flat[key]!r}')
        for key, value in flat.items():
            if value in OFF or value in ([], {}):
                continue
            self.assertIn(key, claimed, f'config key {key}={value!r} is not claimed by an active mechanism')

    def test_registered_system_runs_the_frozen_spec_with_a_causal_contract(self):
        from studies.trader_replication import systems as SY
        x = SY.get(self.trader)
        self.assertEqual(K.digest(x.config), K.digest(self.cfg))
        self.assertEqual(x.status, 'research')
        self.assertEqual(x.replicability_tier, self.profile['replicability_tier'])
        self.assertIn(x.era, {e['id'] for e in self.profile['eras']})
        self.assertEqual(x.manifest('us', PERIOD, 'frozen').timing.problems(), [])
        self.assertTrue(all(x.strategy.values()))
        if self.legacy_id:
            old = SY.get(self.legacy_id)
            self.assertEqual(old.trader, self.trader)
            self.assertTrue(all(old.strategy.values()))
            self.assertNotIn(self.legacy_id, {s.id for s in SY.board()})
            self.assertNotEqual(K.digest(old.config), K.digest(self.cfg))

    def test_historical_summary_matches_the_reviewed_configuration_with_a_zero_prefix(self):
        s = self.summary()
        self.assertEqual(s['config_digest'], historical_digest(self.spec))
        self.assertEqual(s['timing_problems'], [])
        self.assertEqual([x['cut'] for x in s['prefix']], list(K.CUTS))
        for x in s['prefix']:
            self.assertTrue(x['ok'] and x['closed_equal'], x)
            self.assertEqual(x['max_equity_diff'], 0.0)
            self.assertEqual(x['full_last'], '2026-11-20')

    def test_every_fill_is_inside_the_ceiling(self):
        """twin_review.exposure: each entry and add, no allowance beyond float noise (the option book keeps its own
        per-session record)."""
        path = K.ROOT / 'studies' / self.trader / 'reports' / 'v5_exposure_audit.json'
        if not path.exists():
            return
        audit = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual((audit['config_digest'], audit['tolerance']), (historical_digest(self.spec), 1e-9))
        self.assertEqual(set(audit['eras']), set(self.spec.get('eras', {})))
        for name, cfg in self.spec.get('eras', {}).items():
            self.assertEqual(audit['eras'][name]['config_digest'], K.digest(cfg))
        for rows in (audit, *audit['eras'].values()):
            for mode in ('frozen', 'live'):
                r = rows[mode]
                self.assertEqual(r['fills_above'], [])
                self.assertGreater(r['fills'], 0)
                self.assertLessEqual(r['max_at_fill']['gross'], r['max_gross'] + 1e-9)

    def test_historical_review_matches_the_reviewed_configuration(self):
        key = f'config {historical_digest(self.spec)[:16]}'
        rows = [r for r in holdout.Ledger(self.trader).entries() if key in r['note']]
        self.assertEqual(sorted(r['start'] for r in rows), ['2026-01-02', '2026-10-19'])
        self.assertEqual({r['purpose'] for r in rows}, {'historical_review'})
