"""Checks every v5 twin on the shared stock engine passes (studies/trader_replication/twin_kit.py): the profile's
active mechanisms are exactly the configuration (both ways), the registered system runs the frozen spec with a causal
timing contract, the preference asset is small text fitted only on the selection period, and no same-day close, low,
volume or turnover decides an entry (a perturbation on a synthetic panel).  Mixed into each trader's test case:

    class Twin(TwinChecks, unittest.TestCase):
        trader = 'mark_minervini'
"""
from __future__ import annotations

import json

import numpy as np

from studies.trader_replication import twin_kit as K

OFF = ('', None, False)


def flatten(cfg, prefix=''):
    """Dotted keys of a configuration ('rule_opts.max_gross'); lists stay values; the short side is one block."""
    out = {}
    for k, v in cfg.items():
        key = f'{prefix}{k}'
        if isinstance(v, dict) and k != 'short':
            out.update(flatten(v, key + '.'))
        else:
            out[key] = v
    return out


def same(a, b):
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, float) or isinstance(b, float):
        return a is not None and b is not None and abs(float(a) - float(b)) < 1e-12
    return a == b


def synthetic_panel(T=330, N=30, seed=7):
    """A small panel of trending random walks (unit tests only), in the shape panels.arrays returns."""
    from studies.trader_screens import screens as S
    rng = np.random.default_rng(seed)
    drift = rng.uniform(-.001, .004, N)
    r = drift + rng.normal(0, .02, (T, N))
    c = 20 * np.exp(np.cumsum(r, axis=0))
    o = c * np.exp(rng.normal(0, .01, (T, N)))
    gaps = rng.random((T, N)) < .01                    # occasional opening gaps of 12% (EP days)
    gaps[0] = False
    o[1:][gaps[1:]] = (c[:-1] * 1.12)[gaps[1:]]
    h = np.maximum(o, c) * np.exp(np.abs(rng.normal(0, .015, (T, N))))
    l = np.minimum(o, c) * np.exp(-np.abs(rng.normal(0, .015, (T, N))))
    v = rng.uniform(2e6, 6e6, (T, N))
    days = np.array([str(np.datetime64('2023-01-02') + np.timedelta64(i, 'D')) for i in range(T)])
    p = dict(days=days, codes=np.array([f'US.S{i:02d}' for i in range(N)]), open=o, high=h, low=l, close=c,
             volume=v, turnover=v * c, raw_close=c.copy(), digest='synthetic')
    F = S.Feat(p, 'us')
    A = dict(days=days, codes=p['codes'], market='us', F=F, open=F.o, high=F.h, low=F.l, close=F.c,
             turnover=F.turnover, raw=F.raw, volume=F.v)
    A['to20'], A['adr'], A['has'], A['digest'] = F.to20, F.adr, np.isfinite(F.c), 'synthetic'
    return p, A


def with_high_raised(p, d, factor):
    """The same panel with every high of row d multiplied by factor (open, low, close, volume kept): a later intraday
    touch of orders resting at their level, on that day only."""
    from studies.trader_screens import screens as S
    q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
    q['high'][d] = q['high'][d] * factor
    F = S.Feat(q, 'us')
    A = dict(days=q['days'], codes=q['codes'], market='us', F=F, open=F.o, high=F.h, low=F.l, close=F.c,
             turnover=F.turnover, raw=F.raw, volume=F.v)
    A['to20'], A['adr'], A['has'], A['digest'] = F.to20, F.adr, np.isfinite(F.c), 'synthetic'
    return A


def open_fills(st, cfg, A, d):
    """The trades entered on row d at that day's open print (the first execution at the open): the set of
    (code, side, entry price, shares) of a short replay that ends on day d."""
    days = [str(x) for x in A['days']]
    run = K.replay(st, cfg, A, days[d - 3], days[d])
    codes = {str(c): j for j, c in enumerate(A['codes'])}
    out = set()
    for t in run['trades']:
        if t['entry'] != days[d]:
            continue
        ex = t['executions'][0]
        if abs(ex['price'] - A['open'][d, codes[t['code']]]) < 1e-9:
            out.add((t['code'], t['side'], round(ex['price'], 9), round(ex['shares'], 12)))
    return out


def perturbed(p, d, seed=11):
    """The same panel with row d's low, close, volume and turnover changed (open and high kept)."""
    from studies.trader_screens import screens as S
    rng = np.random.default_rng(seed)
    q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
    k = rng.uniform(.9, 1.0, q['close'].shape[1])
    q['low'][d] = np.minimum(q['low'][d] * k, q['open'][d])
    q['close'][d] = q['low'][d] + (q['high'][d] - q['low'][d]) * rng.uniform(0, 1, len(k))
    q['raw_close'][d] = q['close'][d]
    q['volume'][d] *= rng.uniform(.2, 5, len(k))
    q['turnover'][d] = q['volume'][d] * q['close'][d]
    F = S.Feat(q, 'us')
    A = dict(days=q['days'], codes=q['codes'], market='us', F=F, open=F.o, high=F.h, low=F.l, close=F.c,
             turnover=F.turnover, raw=F.raw, volume=F.v)
    A['to20'], A['adr'], A['has'], A['digest'] = F.to20, F.adr, np.isfinite(F.c), 'synthetic'
    return A


class TwinChecks:
    trader = ''
    exempt = ()            # dotted config keys an active mechanism need not claim (none by default)
    synthetic = {}         # config overrides for the synthetic-panel checks only (a 60-name panel is thin)

    @classmethod
    def setUpClass(cls):
        from studies.trader_replication.contract import profile
        cls.spec = K.spec(cls.trader)
        cls.cfg = cls.spec['chosen_config']
        cls.profile = profile.load(cls.trader)

    def test_profile_active_params_are_the_config_both_ways(self):
        flat = flatten(self.cfg)
        claimed = {}
        for m in self.profile['mechanisms']:
            for key, want in m.get('params', {}).items():
                if m['status'] == 'active':
                    self.assertIn(key, flat, (m['id'], key))
                    self.assertTrue(same(flat[key], want), (m['id'], key, flat[key], want))
                    claimed[key] = m['id']
                elif key in flat and same(flat[key], want) and want not in OFF:
                    self.fail(f'{m["id"]} is {m["status"]} but the config runs {key}={flat[key]!r}')
        for key, value in flat.items():
            if value in OFF or value in ([], {}) or key in self.exempt:
                continue
            self.assertIn(key, claimed, f'config key {key}={value!r} is not claimed by an active mechanism')

    def test_registered_system_runs_the_frozen_spec(self):
        from studies.trader_replication import systems as SY
        x = SY.get(self.trader)
        self.assertEqual(K.digest(x.config), K.digest(self.cfg))
        self.assertEqual(x.markets, ('us',))
        self.assertEqual(x.status, 'research')
        self.assertEqual(x.manifest('us', ('2024-01-02', '2026-10-16'), 'frozen').timing.problems(), [])
        legacy = SY.get(self.spec['legacy_id'])
        self.assertEqual(legacy.trader, self.trader)
        self.assertTrue(x.strategy)
        self.assertTrue(legacy.strategy)

    def test_preference_asset_is_small_and_fitted_on_the_selection_period(self):
        st = K.study_of(self.trader)
        path = st.reports / 'v5_preference.json'
        self.assertLess(path.stat().st_size, 20_000)
        model = json.loads(path.read_text(encoding='utf-8'))
        fit = model['fit']
        self.assertLessEqual(fit['end'], '2025-12-31')
        self.assertLessEqual(fit['panel_last_day'], '2025-12-31')
        trades = {t.id: t for t in st.trades()}
        self.assertTrue(fit['trades'])
        for tid in fit['trades']:
            self.assertLessEqual(trades[tid].entry_date, '2025-12-31', tid)
        self.assertEqual(model['columns'], self.spec['fit']['features'])
        self.assertEqual(self.cfg['pref_min'], fit['pref_min'])

    def test_refit_on_the_selection_panel_reproduces_the_asset(self):
        """Needs the frozen release (data/trader-data-v1); the fit reads the panel cut at fit.end only."""
        from studies.trader_replication import panels
        if not (panels.DATASET / 'us').exists():
            self.skipTest('frozen release not unpacked')
        st = K.study_of(self.trader)
        want = json.loads((st.reports / 'v5_preference.json').read_text(encoding='utf-8'))
        got = json.loads(json.dumps(K.fit(self.trader, write=False), sort_keys=True))
        self.assertEqual(got, want)

    def test_no_same_day_close_low_volume_or_turnover_decides_an_entry(self):
        st = K.wrapped(self.trader)
        p, A = synthetic_panel()
        ent = st.build(A, self.cfg)[0]
        rows = [d for d in range(260, len(ent)) if ent[d]]
        self.assertTrue(rows, 'the synthetic panel offers no entry to compare')
        for d in rows[:4]:
            B = perturbed(p, d)
            alt = st.build(B, self.cfg)[0]
            for x in range(d):
                self.assertEqual([tuple(e) for e in ent[x]], [tuple(e) for e in alt[x]], (d, x))
            key = lambda lst: sorted((e[0], e[1], e[2], e[3], e[4], e[5]) + tuple(e[7:]) for e in lst)
            self.assertEqual(key(ent[d]), key(alt[d]), d)       # only day_exit (the stop touched) may move

    def open_fill_shifts(self, days=10, factors=(1.15, 1.5), without_prefix=False):
        """(days with an open fill checked, those whose open fills moved when the day's highs rose): row d's open
        prints and every row before it are held fixed; only the intraday highs of row d change, so an order that
        touches its level later in the day exists in one panel and not in the other.  `synthetic` loosens the
        thresholds a 60-name random panel cannot meet (top-2% strength ...), nothing else."""
        st = K.wrapped(self.trader)
        cfg = {**self.cfg, **self.synthetic}
        p, A = synthetic_panel(N=60)
        ent = st.build(A, cfg)[0]
        rows = [d for d in range(262, len(ent) - 1)
                if any((e[0][1] if isinstance(e[0], tuple) else e[0]) < -5e7 for e in ent[d])]
        moved, checked = [], 0
        from contextlib import ExitStack
        from unittest import mock
        from studies.christian_flanders import replicate as CF
        from studies.trader_replication import shorts
        with ExitStack() as stack:              # the days are chosen with the prefix; only the replays lose it
            if without_prefix:
                stack.enter_context(mock.patch.object(CF, 'OPEN_FIRST', 0.0))
                stack.enter_context(mock.patch.object(shorts, 'OPEN_FIRST', 0.0))
            for d in rows:
                base = open_fills(st, cfg, A, d)
                if not base:                                # the engine took no open order that day (caps, risk)
                    continue
                checked += 1
                for f in factors:
                    if open_fills(st, cfg, with_high_raised(p, d, f), d) != base:
                        moved.append((d, f))
                if checked == days:
                    break
        self.assertGreaterEqual(checked, days, 'the synthetic panel offers too few open fills to compare')
        return checked, moved

    def test_open_fills_ignore_intraday_touches_that_come_later(self):
        """Gate 1: an order filled at the 9:30 open (an opening print already through the pivot, or an EP / short
        sold at the open) is settled before any order that only touches its level later in the day; raising other
        names' (or its own) highs never gives the day's slots, capital or count to a later touch."""
        checked, moved = self.open_fill_shifts()
        self.assertEqual(moved, [], f'open fills moved with later highs on {len(moved)} of {checked} days')

    def test_open_fill_test_has_power_without_the_open_first_prefix(self):
        """The same comparison fails once the open-first prefix is removed: the check can see the leak."""
        checked, moved = self.open_fill_shifts(without_prefix=True)
        self.assertTrue(moved, 'removing the prefix changed no open fill: the test cannot see the leak')

    def test_buffered_ep_is_bought_through_its_level_and_never_at_the_open_batch(self):
        """v5.2: with ep_orh_adr the EP rests as a buy-stop that many ADRs (t-1) above the open: the entry is filled at
        that level only when the day's high trades through it, its stop is known at the fill, and it carries no
        open-first prefix (it fills after the open)."""
        if not self.cfg.get('ep_orh_adr'):
            self.skipTest('no buffered EP in this configuration')
        st = K.wrapped(self.trader)
        cfg = {**self.cfg, **self.synthetic}
        p, A = synthetic_panel(N=60)
        ent = st.build(A, cfg)[0]
        F = A['F']
        adr = np.vstack([np.full((1, F.adr.shape[1]), np.nan), F.adr[:-1]])
        cap = cfg.get('ep_stop_cap', .1)
        mult = cfg.get('ep_adr_mult', 1.0)
        n = 0
        for d, lst in enumerate(ent):
            for e in lst:
                if e[2] < 0 or e[5] != 'ep_c':
                    continue
                n += 1
                j, fill, stop = e[1], e[3], e[4]
                pr = e[0][1] if isinstance(e[0], tuple) else e[0]
                trigger = F.o[d, j] * (1 + cfg['ep_orh_adr'] * adr[d, j] / 100)
                self.assertAlmostEqual(fill, trigger, 9)
                self.assertGreater(fill, F.o[d, j])
                self.assertGreaterEqual(F.h[d, j], trigger)
                wo = cap if mult is None else min(cap, mult * adr[d, j] / 100)
                want = min(max(F.o[d, j] * (1 - wo), fill * (1 - cap)), fill * (1 - cfg.get('stop_min', .01)))
                self.assertAlmostEqual(stop, want, 9)
                self.assertGreaterEqual(stop, fill * (1 - cap) - 1e-9)
                self.assertGreater(pr, -5e7)                              # not an open fill
                self.assertEqual(e[6] is not None, bool(F.l[d, j] <= stop))
        self.assertGreater(n, 0, 'the synthetic panel offers no buffered EP')
        gap = F.o[1:] / F.c[:-1] - 1 >= cfg['ep_c']['gap']
        self.assertGreater(int(gap.sum()), n)                          # gaps that never traded through are not bought

    def test_open_equal_to_the_pivot_fills_whatever_the_high_becomes(self):
        """Gate 1 boundary: with the name's row d at open == high == pivot the buy-stop fills at the open, and the
        order and the engine's fill are the same when the high later becomes pivot * 1.001; with the high short of
        the pivot (the open under it) nothing fills, and a high exactly at it is an intraday fill."""
        st = K.wrapped(self.trader)
        cfg = {**self.cfg, **self.synthetic}
        p, A = synthetic_panel(N=60)
        masks = st.setups(A, cfg)
        reserved = st.reserve(A, cfg, masks, st.priority(A, cfg))
        cells = [(d, j, kind, float(info['pivot'][d, j]))
                 for kind, info in A['v5'].items() if info['pivot'] is not None
                 for d, j in zip(*np.nonzero(info['armed']))
                 if d >= 262 and (reserved is None or j in reserved[d])
                 and 0 < info['pivot'][d, j] < p['close'][d - 1, j] * 1.09]
        day = lambda d: str(p['days'][d])

        def priority(e):
            return e[0][1] if isinstance(e[0], tuple) else e[0]

        for d, j, kind, pivot in cells:
            def at(opened, high, trade=True):
                q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
                q['open'][d, j], q['high'][d, j] = opened, high
                q['close'][d, j] = q['raw_close'][d, j] = opened * .998
                q['low'][d, j] = opened * .995
                B = with_high_raised(q, d, 1.0)
                entries = [e for e in st.build(B, cfg)[0][d] if e[1] == j and e[2] > 0 and e[5] == kind]
                if not trade:
                    return entries, []
                run = K.replay(st, cfg, B, day(d), day(d))
                return entries, [(t['kind'], t['executions'][0]) for t in run['trades']
                                 if t['code'] == str(p['codes'][j]) and t['entry'] == day(d)]

            raised = at(pivot, pivot * 1.001)
            if not raised[1] or raised[1][0][0] != kind:        # refused by the account (caps): look at another day
                continue
            exact = at(pivot, pivot)
            self.assertEqual(exact, raised)
            self.assertEqual(len(exact[0]), 1)
            self.assertEqual(exact[0][0][3], pivot)
            self.assertLess(priority(exact[0][0]), -5e7)
            self.assertEqual(at(pivot * .99, pivot * .999, False)[0], [])
            touched = at(pivot * .99, pivot, False)[0]
            self.assertEqual(len(touched), 1)
            self.assertEqual(touched[0][3], pivot)
            self.assertGreater(priority(touched[0]), -5e7)
            return
        self.fail('the synthetic panel fills no armed order that opens at its pivot')

    def test_buffered_ep_fills_when_the_high_is_exactly_its_trigger(self):
        if not self.cfg.get('ep_orh_adr'):
            self.skipTest('no buffered EP in this configuration')
        st = K.wrapped(self.trader)
        cfg = {**self.cfg, **self.synthetic}
        p, A = synthetic_panel(N=60)
        st.setups(A, cfg)
        d, j = next((d, j) for d, j in zip(*np.nonzero(A['v5']['ep_c']['armed'])) if d >= 30 and A['adr'][d - 1, j] > 0)
        opened = p['open'][d, j]
        trigger = opened * (1 + cfg['ep_orh_adr'] * A['adr'][d - 1, j] / 100)
        for high, n in ((trigger * (1 - 1e-9), 0), (trigger, 1)):
            q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
            q['high'][d, j] = high
            q['close'][d, j] = q['raw_close'][d, j] = opened
            q['low'][d, j] = opened * .999
            got = [e for e in st.build(with_high_raised(q, d, 1.0), cfg)[0][d] if e[1] == j and e[5] == 'ep_c']
            self.assertEqual(len(got), n, high)
            for e in got:
                self.assertEqual(e[3], trigger)
                self.assertGreater(e[3], opened)

    def test_every_entry_is_drawn_from_its_own_kind_pool(self):
        """R03: the placebo's pool of a kind holds every name that kind can arm (pool floors, preference and the
        kind's own strength rule as of the prior close), so no entry of the panel falls outside it."""
        st = K.wrapped(self.trader)
        for cfg in ({**self.cfg}, {**self.cfg, **self.synthetic}):
            p, A = synthetic_panel(N=60)
            ent = st.build(A, cfg)[0]
            kinds = A['kind_pools']
            n = 0
            for d, lst in enumerate(ent):
                for e in lst:
                    if e[2] > 0 and e[5] in kinds:
                        n += 1
                        self.assertTrue(kinds[e[5]][d, e[1]], (d, e[5], e[1]))
            self.assertGreater(n, 0)
            for kind, info in A['v5'].items():
                self.assertFalse((info['armed'] & ~kinds[kind]).any(), kind)

    def test_summary_reports_causal_prefix_and_timing(self):
        st = K.study_of(self.trader)
        s = json.loads((st.reports / 'v5_twin_summary.json').read_text(encoding='utf-8'))
        self.assertEqual(s['config_digest'], K.digest(self.cfg))
        self.assertEqual(s['timing_problems'], [])
        self.assertTrue(all(x['ok'] and x['max_equity_diff'] == 0.0 for x in s['prefix']))
        for mode in ('frozen', 'live'):
            self.assertTrue(s[mode]['v5']['gross_ceiling']['ok'], s[mode]['v5']['gross_ceiling'])
