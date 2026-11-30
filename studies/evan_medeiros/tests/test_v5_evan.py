"""Evan Medeiros v5: limits filled at the open are settled before any limit only reached later in the day, each
side's random pool is what that side may trade as of the prior close, and the win-rate line is mean reversion's."""
import unittest
from unittest import mock

import numpy as np

from studies.evan_medeiros import replicate as R
from studies.trader_replication import gate, twin_kit as K
from studies.trader_replication.tests.v5_shared import historical_digest
from studies.trader_replication.tests.wave_b_shared import WaveBTwin, arrays

D = 120


def panel(cfg, side=1):
    """Two names on row D: the calm one opens exactly at its limit, the wilder one (higher HV, so first in the
    ranking) is only reached intraday, if its range gets there."""
    T = D + 2
    swing = np.where(np.arange(T) % 2, 1.0, -1.0)
    c = np.column_stack((50 * (1 + .004 * swing), 50 * (1 + .02 * swing)))
    o, h, l = c.copy(), c * 1.002, c * .998
    level = c[D - 1] * (1 - side * cfg['long' if side > 0 else 'short']['limit'])
    o[D] = level[0], c[D - 1, 1]
    c[D] = o[D]
    h[D] = np.maximum(o[D], c[D])
    l[D] = np.minimum(o[D], c[D])
    v = np.full(c.shape, 5e6)
    days = np.array([str(np.datetime64('2024-01-02') + np.timedelta64(i, 'D')) for i in range(T)])
    return dict(days=days, codes=np.array(['US.CALM', 'US.WILD']), open=o, high=h, low=l, close=c, volume=v,
                turnover=v * c, raw_close=c.copy(), digest='synthetic'), level


def build(cfg, p, side=1):
    A = arrays(p)
    armed = np.zeros(A['close'].shape, bool)
    armed[D - 1] = True
    every = np.ones(A['close'].shape, bool)
    cfg = dict(cfg, sides=['long' if side > 0 else 'short'])
    with mock.patch.object(R.Evan, 'armed', lambda self, A, cfg, s: armed), \
            mock.patch.object(R.Evan, 'admitted', lambda self, A, cfg, s: every):
        entries, rules, mask, pool = R.STUDY.build(A, cfg)
    return A, entries, rules


def bought(cfg, p, side=1):
    from dataclasses import replace
    from studies.trader_replication import system as Y
    A, entries, rules = build(cfg, p, side)
    rules = replace(rules, max_open=1, exit_signal='', short_exit_signal='')
    day = str(p['days'][D])
    tr = Y.simulate(R.STUDY.px(A), {}, rules, entries, day, day, audit=True)[2]
    return [(t['code'], t['fill']) for t in tr]


class OpenFirst(unittest.TestCase):
    def setUp(self):
        self.cfg = K.spec('evan_medeiros')['chosen_config']

    def test_an_open_fill_keeps_its_slot_whatever_is_reached_later(self):
        for side in (1, -1):
            quiet, level = panel(self.cfg, side)
            self.assertEqual(bought(self.cfg, quiet, side), [('US.CALM', level[0])], side)
            later, _ = panel(self.cfg, side)
            key = 'low' if side > 0 else 'high'
            later[key][D, 1] = level[1]                      # touched exactly: an intraday fill
            self.assertEqual(bought(self.cfg, later, side), [('US.CALM', level[0])], side)

    def test_the_test_sees_the_old_leak(self):
        for side in (1, -1):
            later, level = panel(self.cfg, side)
            later['low' if side > 0 else 'high'][D, 1] = level[1]
            self.assertEqual(bought(dict(self.cfg, open_first=False), later, side)[0][0], 'US.WILD', side)

    def test_open_equal_to_the_limit_is_an_open_fill_and_an_exact_touch_fills(self):
        p, level = panel(self.cfg)
        entries = build(self.cfg, p)[1][D]
        self.assertEqual([(e[1], e[3]) for e in entries], [(0, level[0])])
        self.assertLess(entries[0][0], -5e7)
        p['low'][D, 1] = np.nextafter(level[1], np.inf)
        self.assertEqual(len(build(self.cfg, p)[1][D]), 1)
        p['low'][D, 1] = level[1]
        entries = sorted(build(self.cfg, p)[1][D])
        self.assertEqual([(e[1], e[3]) for e in entries], [(0, level[0]), (1, level[1])])
        self.assertGreater(entries[1][0], -5e7)


class BatchCeiling(unittest.TestCase):
    """Fourteen orders of 15% in one day: the first three at the open, the others at a limit away from it."""

    def batch(self, side, **opts):
        from studies.trader_replication import system as Y
        N = 14
        fill = np.linspace(40, 170, N)
        opening = np.where(np.arange(N) < 3, fill, fill * (1 + side * .03))
        p = dict(open=np.vstack([fill, opening]), high=np.vstack([fill, np.maximum(fill, opening)]),
                 low=np.vstack([fill, np.minimum(fill, opening)]), close=np.vstack([fill, opening]),
                 dates=np.array(['2025-03-03', '2025-03-04']), codes=np.array([f'US.N{j}' for j in range(N)]))
        orders = [(float(j), j, side, float(fill[j]), float(fill[j] * (1 - side * .2)), 'mr', None) for j in range(N)]
        rules = Y.Rules(**{**K.spec('evan_medeiros')['chosen_config']['rule_opts'], 'trims': (), 'max_new_all': N, **opts},
                        intraday_kinds=('mr',))
        track = dict(fill_gross=[])
        day = str(p['dates'][1])
        trades = Y.simulate(p, {}, rules, [[], orders], day, day, audit=True, track=track)[2]
        done = sorted((int(t['code'][4:]), t['executions'][0]) for t in trades)
        value = np.cumsum([e['shares'] * e['price'] for _, e in done])
        return value / (1 - .0005 * value), track['fill_gross']     # by hand: all marked at their fill, fees paid

    def test_no_fill_of_a_batch_passes_the_ceiling(self):
        for side in (1, -1):
            by_hand, seen = self.batch(side)
            self.assertLessEqual(by_hand.max(), 1.5 + 1e-9, side)
            self.assertAlmostEqual(by_hand.max(), 1.5, 9, 'the batch does not reach the ceiling')
            np.testing.assert_allclose([x['gross'] for x in seen], by_hand, rtol=1e-12)
            self.assertEqual([x['at'] for x in seen[:4]], ['open'] * 3 + ['intraday'])

    def test_the_test_sees_both_old_sizings(self):
        before = self.batch(-1, strict_batch_gross=False, gross_cost=False)[0].max()     # shorts over the open
        costs_only = self.batch(1, strict_batch_gross=False)[0].max()                   # longs under it
        self.assertGreater(before, 1.5 + 1e-6, 'no costs, open marks')
        self.assertGreater(costs_only, 1.5 + 1e-6, 'costs, open marks')

    def test_registered_daily_cap_limits_either_side(self):
        cap = K.spec('evan_medeiros')['chosen_config']['rule_opts']['max_new_all']
        for side in (1, -1):
            weights, _ = self.batch(side, max_new_all=cap)
            self.assertEqual(len(weights), 4)

    def test_strict_needs_the_cost_and_is_off_by_default(self):
        from studies.trader_replication import system as Y
        self.assertFalse(Y.Rules().strict_batch_gross)
        with self.assertRaises(ValueError):
            self.batch(1, gross_cost=False)


class Twin(WaveBTwin, unittest.TestCase):
    trader, legacy_id = 'evan_medeiros', 'evan_medeiros_err6'

    def test_natural_win_rate_is_not_held_to_the_momentum_ceiling(self):
        self.assertEqual(gate.max_win_for(self.trader), .78)
        s = self.summary()
        self.assertTrue(all(g['ok'] for g in s['gate'].values()), s['gate'])
        target = self.profile['targets']['win_rate']['value']
        self.assertLessEqual(abs(s['frozen']['v5']['metrics']['win'] - target), .15 * target)

    def test_exposure_breathes_and_no_fill_passes_the_ceiling(self):
        """SKILL v5.3: the ceiling holds at every fill.  A close above it (drift of what is held) is stored and
        disclosed, and nothing is sold for it."""
        import json
        audit = json.loads((R.STUDY.reports / 'v5_exposure_audit.json').read_text(encoding='utf-8'))
        self.assertEqual(audit['config_digest'], historical_digest(self.spec))
        report = (R.STUDY.reports / 'V5_TWIN_CN.md').read_text(encoding='utf-8')
        for mode in ('frozen', 'live'):
            r = self.summary()[mode]['v5']
            self.assertLess(r['exposure']['median'], 1.0)
            self.assertGreater(r['exposure']['zero_days_frac'], 0)
            self.assertEqual(audit[mode]['fills_above'], [])
            self.assertLessEqual(audit[mode]['max_at_fill']['gross'], 1.5 + 1e-9)
            self.assertEqual(audit[mode]['closes_above']['n'], r['gross_ceiling']['days_above'])
        self.assertIn('开仓/加码逐笔当下 0 越界，收盘浮亏被动漂移不私加强平', report)
        self.assertNotIn('裁定', report)
        self.assertFalse(self.cfg['rule_opts'].get('gross_close'))

    def test_the_article_rule_is_disclosed_and_not_run(self):
        m = next(x for x in self.profile['mechanisms'] if x['id'] == 'article_vol')
        self.assertEqual((m['status'], m['params']['long.hv']), ('exploration', 40))

    def test_every_entry_comes_from_its_side_pool(self):
        from studies.trader_replication.tests.v5_shared import synthetic_panel
        _, A = synthetic_panel(N=60)
        loose = dict(self.cfg, regime='', long=dict(self.cfg['long'], hv=5, hv_max=200, down=1, rsi=40, trend=False),
                     pool=dict(turnover=1e6, price=1.0))
        entries, rules, mask, pool = R.STUDY.build(A, loose)
        n = 0
        for d, row in enumerate(entries):
            for e in row:
                n += 1
                self.assertTrue(A['kind_pools'][e[5]][d, e[1]] and pool[d, e[1]], (d, e[:6]))
        self.assertGreater(n, 0)


if __name__ == '__main__':
    unittest.main()
