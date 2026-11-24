"""v5 standard components on synthetic data: the unimodal preference fitter, the breathing exposure envelope and the
optional profile fields (replicability tier, eras)."""
import copy
import json
import unittest

import numpy as np

from studies.trader_replication import exposure as EX, preference as PR
from studies.trader_replication.contract import profile


def synthetic(seed=0, n=20000, n_pos=400):
    """Market rows uniform on [0, 1] per feature; his rows sit in a middle sweet spot of feature 0 (0.4-0.6), the
    top of feature 1, and are unrelated to feature 2.  A tail on feature 0 (> 0.95) holds a few of his rows too."""
    rng = np.random.default_rng(seed)
    X = rng.random((n, 4))
    X[:, 3] = rng.lognormal(4, 1, n)                     # liquidity, $M
    pos = np.zeros(n, dtype=bool)
    pos[:n_pos] = True
    X[:n_pos, 0] = rng.uniform(.42, .58, n_pos)
    X[:20, 0] = rng.uniform(.96, 1., 20)                 # a few extreme picks: must not make it monotone
    X[:n_pos, 1] = rng.uniform(.8, 1., n_pos)
    X[:n_pos, 3] = rng.lognormal(5, .5, n_pos)
    return X, pos, ['mid', 'top', 'noise', 'dollar_vol20_M']


class PreferenceTests(unittest.TestCase):
    def test_unimodal_projection(self):
        z = PR.unimodal([0., 2., -1., 1., -2.], [1] * 5)
        self.assertTrue(PR.is_unimodal(z))
        self.assertFalse(PR.is_unimodal([0., 2., -1., 1., -2.]))
        np.testing.assert_allclose(PR.unimodal([1, 2, 3, 2, 1], [1] * 5), [1, 2, 3, 2, 1])

    def test_sweet_spot_beats_tails_and_every_feature_is_unimodal(self):
        X, pos, names = synthetic()
        model = PR.UnimodalPreference().fit(X, pos, names)
        for spec in model['features'].values():
            self.assertTrue(PR.is_unimodal(spec['weights']))
        mid = model['features']['mid']
        self.assertEqual(mid['peak_bin'], 3)                       # the middle fifth, not an end
        w = mid['weights']
        self.assertGreater(w[2], w[0])
        self.assertGreater(w[2], w[4])                             # the extreme tail does not win
        self.assertEqual(model['features']['top']['peak_bin'], 5)
        lo, hi = mid['sweet_spot']
        self.assertTrue(.3 < lo < .5 < hi < .7)
        s = PR.score(X, model)
        rates = PR.pass_rate(s, pos, float(np.quantile(s[~pos], .9)))
        self.assertGreater(rates['positives'], .6)
        self.assertLess(rates['market'], .15)

    def test_raw_ratios_without_projection_can_be_non_unimodal(self):
        X, pos, names = synthetic()
        X[:200, 0] = np.where(np.arange(200) % 2, .05, .95)       # his picks at both ends
        raw = PR.UnimodalPreference(unimodal=False).fit(X, pos, names)['features']['mid']['weights']
        fitted = PR.UnimodalPreference().fit(X, pos, names)['features']['mid']['weights']
        self.assertFalse(PR.is_unimodal(raw))
        self.assertTrue(PR.is_unimodal(fitted))

    def test_liquidity_floor_no_cap_and_json_roundtrip(self):
        X, pos, names = synthetic()
        model = PR.UnimodalPreference(liquidity=('dollar_vol20_M', 65.)).fit(X, pos, names)
        again = json.loads(json.dumps(model))
        s1, s2 = PR.score(X, model), PR.score(X, again)
        np.testing.assert_array_equal(s1, s2)
        below = X[:, 3] < 65
        self.assertTrue(np.isnan(s1[below]).all())
        self.assertTrue(np.isfinite(s1[~below]).all())
        huge = X.copy()
        huge[:, 3] = 1e9                                           # no upper cap
        self.assertTrue(np.isfinite(PR.score(huge, model)).all())
        self.assertLess(model['reference_rows'] + model['positives'], len(X))

    def test_missing_values_add_zero(self):
        X, pos, names = synthetic()
        model = PR.UnimodalPreference().fit(X, pos, names)
        row = X[:1].copy()
        full = PR.score(row, model)[0]
        row[0, 2] = np.nan
        w = model['features']['noise']['weights']
        b = int(np.searchsorted(model['features']['noise']['cuts'], X[0, 2], side='right'))
        self.assertAlmostEqual(PR.score(row, model)[0], full - w[min(b, 4)])

    def test_prior_session_rows_are_causal(self):
        values = np.arange(20.).reshape(5, 4)
        got = PR.prior_session_rows(values, [1, 3, 4], [0, 2, 3])
        np.testing.assert_array_equal(got, [values[0, 0], values[2, 2], values[3, 3]])
        poisoned = values.copy()
        poisoned[[1, 3, 4], [0, 2, 3]] = np.nan                     # the entry-day rows themselves
        np.testing.assert_array_equal(PR.prior_session_rows(poisoned, [1, 3, 4], [0, 2, 3]), got)
        with self.assertRaises(ValueError):
            PR.prior_session_rows(values, [0], [0])

    def test_quote_preference_scores_declared_intervals_without_ledger(self):
        qp = PR.QuotePreference(liquidity=('to20', 20.0))
        model = qp.build([
            dict(name='adr', low=4.0, high=12.0, inside=1.0, outside=-0.5, source='RULES_CN.md ①'),
            dict(name='rs', low=80.0, high=None, inside=0.8, outside=-0.4, source='RULES_CN.md ②'),
        ], trader='demo_b', note='interview bands')
        self.assertEqual(model['version'], PR.QUOTE_VERSION)
        self.assertEqual(model['mode'], 'quote_intervals')
        self.assertFalse(model['declaration']['fitted'])
        # Rows: [adr, rs, to20]
        X = np.array([
            [6.0, 90.0, 50.0],   # inside both, liquid -> +1.8
            [2.0, 90.0, 50.0],   # low adr, high rs -> +0.3
            [18.0, 90.0, 50.0],  # too wild adr, high rs -> +0.3
            [6.0, 50.0, 50.0],   # inside adr, weak rs -> +0.6
            [6.0, 90.0, 10.0],   # illiquid -> NaN
        ])
        s = PR.score(X, model)
        np.testing.assert_allclose(s[:4], [1.8, 0.3, 0.3, 0.6])
        self.assertTrue(np.isnan(s[4]))
        with self.assertRaises(ValueError):
            qp.build([dict(name='adr', low=4.0, high=12.0, source='')])
        with self.assertRaises(ValueError):
            qp.build([dict(name='adr', low=4.0, high=12.0, source=None)])
        with self.assertRaises(ValueError):
            qp.build([dict(name='adr', low=float('nan'), high=12.0, source='RULES')])
        with self.assertRaises(ValueError):
            qp.build([dict(name='adr', low=4.0, high=float('inf'), source='RULES')])
        with self.assertRaises(ValueError):
            qp.build([dict(name='adr', low=12.0, high=4.0, source='RULES')])


class ExposureTests(unittest.TestCase):
    def test_breathing_transitions(self):
        env = EX.ExposureEnvelope(trial_gross=1., warm_gross=1.8, max_gross=2.8)       # MW-b defaults
        path = env.path([
            dict(gate_open=False, confirmed=0, feedback='warmup'),     # deep red: cash
            dict(gate_open=True, confirmed=0, feedback='normal'),      # from cash, nothing confirmed: trial
            dict(gate_open=True, confirmed=1, feedback='normal'),      # a confirmed winner: 1.8x entries, 2.8x adds
            dict(gate_open=True, confirmed=1, feedback='negative'),    # recent losses: entries contract to 1.0x
            dict(gate_open=False, confirmed=1, feedback='normal'),     # the gate shuts: defence
        ])
        self.assertEqual([b.state for b in path], ['defence', 'trial', 'peak', 'contract', 'defence'])
        self.assertEqual([b.entry_gross for b in path], [0., 1., 1.8, 1., 0.])
        self.assertEqual([b.add_gross for b in path], [0., 1., 2.8, 2.8, 0.])
        stepped = EX.ExposureEnvelope(peak_confirmed=2)                                 # 0 -> 1.0 -> 1.8 -> 2.8
        ceil = [stepped.budget(gate_open=g, confirmed=c, feedback='normal').add_gross
                for g, c in ((False, 0), (True, 0), (True, 1), (True, 2))]
        self.assertEqual(ceil, [0., 1., 1.8, 2.8])
        self.assertEqual(stepped.budget(gate_open=True, confirmed=1, feedback='normal').state, 'warm')

    def test_defaults_reproduce_mw_b_entry_ceilings(self):
        from types import SimpleNamespace
        from studies.martin_luk.flow.lab import ar4
        from studies.martin_luk.flow.lab.replay import account_rules
        env = EX.ExposureEnvelope()
        rules = account_rules('L2.8')
        for confirmed in (0, 1, 2):
            for status in ('正常', '未满十笔', '仅胜率弱', '连续亏损'):
                ema9 = np.full((2, 3), 10.)
                close = np.array([12., 12., 9.])                       # >= 1R above fill, above ema9
                positions = {j: SimpleNamespace(side=1, fill=10., stop0=9.) for j in range(confirmed)}
                ex = ar4.Exposure('MW-b', ema9)
                ex.observe_gate(dict(feedback=status), 2.8, 5)
                live, _ = ex.start(1, rules, positions, close)
                got = env.budget(gate_open=True, confirmed=confirmed, feedback=EX.mw_b_feedback(status))
                self.assertEqual(live.entry.max_gross, got.entry_gross, (confirmed, status))
                self.assertEqual(live.proof.max_gross, 2.8)                 # adds to the index cap ...
                self.assertEqual(got.add_gross, 2.8 if confirmed else 1.)  # ... which needs a confirmed position

    def test_presets_and_validation(self):
        for cap in (2.8, 2.2, 2.0, 1.5):
            env = EX.ExposureEnvelope(trial_gross=1., warm_gross=min(1.8, cap), max_gross=cap)
            self.assertEqual(env.budget(gate_open=True, confirmed=3, feedback='normal').add_gross, cap)
        with self.assertRaises(ValueError):
            EX.ExposureEnvelope(trial_gross=2., warm_gross=1.8)
        with self.assertRaises(ValueError):
            EX.ExposureEnvelope().budget(gate_open=True, confirmed=0, feedback='great')
        self.assertEqual(EX.mw_b_feedback('正常'), 'normal')
        self.assertEqual(EX.mw_b_feedback('仅胜率弱'), 'negative')

    def test_confirmed_and_feedback(self):
        positions = [(10., 9., 11.5, 11.), (10., 9., 10.5, 10.), (10., 9., 12., 12.5), (10., 9., np.nan, 9.)]
        self.assertEqual(EX.confirmed_winners(positions, None, None), 1)
        self.assertEqual(EX.feedback_status([1] * 5), 'warmup')
        self.assertEqual(EX.feedback_status([-1] * 10), 'negative')
        self.assertEqual(EX.feedback_status([2, -1] * 5), 'normal')
        self.assertEqual(EX.feedback_status([2, 2, -1] * 4), 'positive')

    def test_summarize_exposure(self):
        g = np.r_[np.zeros(10), np.full(50, .9), np.full(30, 1.5), np.full(10, 2.7)]
        s = EX.summarize_exposure(g, 2.8)
        self.assertEqual(s['n'], 100)
        self.assertAlmostEqual(s['zero_days_frac'], .10)
        self.assertAlmostEqual(s['above_1x_frac'], .40)
        self.assertAlmostEqual(s['above_2x_frac'], .10)
        self.assertEqual((s['min'], s['max']), (0., 2.7))
        self.assertAlmostEqual(s['median'], .9)
        self.assertTrue(s['p25'] <= s['median'] <= s['p75'] <= s['p90'] <= s['max'])
        self.assertEqual(EX.summarize_exposure([np.nan], 2.8)['n'], 0)


class ProfileFieldTests(unittest.TestCase):
    def minimal(self, **extra):
        p = dict(trader='x', version='v', updated='2026-11-21', instrument=dict(own='stock', replicated_as='stock'),
                 sources={}, versions={}, scoring={}, targets={}, mechanisms=[])
        p.update(extra)
        return p

    def era(self, **kw):
        e = dict(id='2025-26', period=['2025-01-02', '2026-11-20'], summary='liquid leaders',
                 evidence=[dict(kind='quote', ref='RULES_CN.md ①')])
        e.update(kw)
        return e

    def test_optional_fields_absent_still_load(self):
        self.assertEqual(profile.problems(self.minimal()), [])

    def test_replicability_tier(self):
        for tier in profile.TIERS:
            self.assertEqual(profile.problems(self.minimal(replicability_tier=tier)), [])
        self.assertTrue(profile.problems(self.minimal(replicability_tier='A+')))

    def test_eras(self):
        self.assertEqual(profile.problems(self.minimal(eras=[self.era(), self.era(id='2024')])), [])
        self.assertTrue(profile.problems(self.minimal(eras=[])))
        self.assertTrue(profile.problems(self.minimal(eras='2024')))
        self.assertTrue(profile.problems(self.minimal(eras=[self.era(summary='')])))
        self.assertTrue(profile.problems(self.minimal(eras=[self.era(), self.era()])))          # repeated id
        self.assertTrue(profile.problems(self.minimal(eras=[self.era(evidence=[dict(kind='rumour', ref='x')])])))

    def test_era_periods_are_ordered_iso_dates(self):
        for bad in (['2025-13-01', '2026-11-20'], ['2025-02-30', '2026-11-20'], ['2025-1-2', '2026-11-20'],
                    ['20250102', '2026-11-20'], ['2025-01-02'], ['2025-01-02', '2026-11-20', '2027-01-01'],
                    ['2026-11-20', '2025-01-02'], '2025-01-02/2026-11-20', [20250102, 20261120],
                    ['2025-01-02', None]):
            got = profile.problems(self.minimal(eras=[self.era(period=bad)]))
            self.assertTrue(any('period' in p for p in got), (bad, got))
        self.assertEqual(profile.problems(self.minimal(eras=[self.era(period=('2025-01-02', '2025-01-02'))])), [])
        self.assertTrue(profile.problems(self.minimal(eras=[self.era(period=[])])))           # missing

    def test_martin_profile_v5(self):
        p = profile.load('martin_luk')
        self.assertEqual(p['replicability_tier'], 'A')
        self.assertGreaterEqual(len(p['eras']), 2)
        broken = copy.deepcopy(p)
        broken['replicability_tier'] = 'Z'
        self.assertTrue(profile.problems(broken))
        broken = copy.deepcopy(p)
        broken['eras'][0]['period'] = ['2024-01-02', '2024-13-31']
        self.assertTrue(profile.problems(broken))


class SystemResolutionTests(unittest.TestCase):
    def test_get_resolves_id_and_id_at_era(self):
        from studies.trader_replication import systems as SY
        x = SY.get('martin_luk')
        self.assertIs(type(SY.get('martin_luk@2025-26')), type(x))
        self.assertEqual(SY.get('martin_luk@2025-26').id, 'martin_luk')
        self.assertEqual(SY.get('martin_luk@2025-26').era, '2025-26')
        with self.assertRaises(KeyError):
            SY.get('martin_luk@2024')                 # no version registered for his 2024 era
        with self.assertRaises(KeyError):
            SY.get('nobody')
        legacy = SY.get('martin_luk_r74@2025-26')     # no era of its own: the trader's profile eras
        self.assertEqual(legacy.id, 'martin_luk_r74')
        with self.assertRaises(KeyError):
            SY.get('martin_luk_r74@1999')

    def test_martin_board_version_is_an_honest_research_version(self):
        from studies.trader_replication import systems as SY
        x = SY.get('martin_luk')
        self.assertEqual((x.status, x.freeze), ('research', '2025-12-31'))
        self.assertEqual(x.label, 'v5 MW-b+SKWC P2 K4 (L2.8)（研究版）')
        text = ''.join(SY.STRATEGY['martin_luk'])
        for words in ('研究版', '美股看 QQQ 与 IWM', 'A 股只做多', '买入当天触及即止损', 'MW-b', '偏好区间分',
                      '−0.8 至 +1.0 ADR', '前日低点下方 0.25 个 ADR'):
            self.assertIn(words, text)
        self.assertNotIn('已冻结', text)

    def test_live_manifest_digest_is_the_live_dataset_digest(self):
        from unittest import mock
        from studies import trader_data as TD
        from studies.trader_replication import systems as SY
        x = SY.get('mark_minervini')
        for snapshot in ('a' * 64, 'b' * 64):
            fake = mock.Mock()
            fake.digest.return_value = snapshot
            with mock.patch.object(TD, 'dataset', return_value=fake) as ds:
                m = x.manifest('us', ('2024-01-02', '2026-11-20'), 'live')
            ds.assert_called_with('us', 'live')
            self.assertEqual(m.data['digest'], snapshot)
        frozen = x.manifest('us', ('2024-01-02', '2026-10-16'), 'frozen')
        self.assertNotEqual(frozen.data['digest'], 'live')

    def test_runner_cli_runs_the_board_systems(self):
        import contextlib
        import io
        from unittest import mock
        from studies.trader_replication import runner as RN

        def fake(system, market, mode=None, days=1, A=None, **kw):
            seen.append((system.id, market, mode))
            return dict(name=system.id, label=system.label, last_day='2026-11-20', account=dict(ret=0.), buys=[],
                        sells=[], holdings=[], check=dict(ok=None))
        for argv, want in ((['runner', 'us', 'frozen', 'martin_luk'], ['martin_luk']),
                           (['runner', 'us', 'live', 'martin_luk@2025-26'], ['martin_luk']),
                           (['runner', 'cn', 'frozen', 'martin_luk'], ['martin_luk']),
                           (['runner', 'hk', 'frozen', 'martin_luk'], [])):
            seen = []
            with mock.patch.object(RN, 'run', side_effect=fake), contextlib.redirect_stdout(io.StringIO()) as out:
                RN.main(argv)
            self.assertEqual([s[0] for s in seen], want)
            self.assertEqual(bool(out.getvalue().strip()), bool(want))
        seen = []
        with mock.patch.object(RN, 'run', side_effect=fake), contextlib.redirect_stdout(io.StringIO()):
            RN.main(['runner', 'us', 'frozen'])
        self.assertIn('martin_luk', [s[0] for s in seen])                        # the board, not only all_()
        self.assertIn('mark_minervini', [s[0] for s in seen])


class RankLogisticPreferenceTests(unittest.TestCase):
    def _synthetic(self, n=1200, seed=11):
        rng = np.random.default_rng(seed)
        adr = rng.uniform(1.0, 15.0, n)
        vol = rng.uniform(20.0, 400.0, n)
        rs = rng.uniform(0.0, 100.0, n)
        stage = rng.integers(0, 3, n).astype(float)
        X = np.column_stack([adr, vol, rs, stage])
        X[0, 0] = np.nan
        X[1, 3] = np.nan
        # Sweet spot: adr near 6-9, high rs, stage==2, vol>=65
        signal = -0.35 * ((adr - 7.5) / 2.0) ** 2 + 0.035 * (rs - 50.0) + 0.8 * (stage == 2)
        prob = 1.0 / (1.0 + np.exp(-signal + 1.8))
        pos = (rng.random(n) < prob) & (vol >= 65.0)
        names = ['adr20_pct', 'dollar_vol20_M', 'ibd_rs_percentile', 'stock_stage']
        return X, pos, names

    def test_fit_score_determinism_liquidity_and_compact_json(self):
        from studies.trader_replication import onboard as OB
        X, pos, names = self._synthetic()
        pref = PR.RankLogisticPreference(
            penalty=0.05, n_knots=33, stage_columns=('stock_stage',),
            stage_interactions=True, nb_features=('adr20_pct',), nb_unimodal=True,
            liquidity=('dollar_vol20_M', 65.0),
        )
        m1 = pref.fit(X, pos, names)
        m2 = pref.fit(X, pos, names)
        self.assertEqual(m1, m2)
        self.assertEqual(m1['mode'], 'rank_logistic')
        self.assertEqual(m1['version'], PR.RANK_LOGISTIC_VERSION)
        # NB override must zero out adr20_pct's linear & quadratic logistic parameters
        self.assertEqual(m1['params'][1], 0.0)
        self.assertEqual(m1['params'][1 + len(m1['numeric_columns'])], 0.0)
        self.assertTrue(PR.is_unimodal(m1['nb_overrides']['adr20_pct']['weights']))
        s = PR.score(X, m1)
        below = X[:, 1] < 65.0
        self.assertTrue(np.isnan(s[below]).all())
        self.assertTrue(np.isfinite(s[~below]).all())
        self.assertGreater(float(np.nanmean(s[pos])), float(np.nanmean(s[~pos & ~below])))
        # Schema validation via onboard._validate_preference_model
        m1['fit'] = dict(start='2024-01-02', end='2025-12-31', panel_last_day='2025-12-31',
                         data='a' * 64, bounded=True, trades=['T1'])
        self.assertEqual(OB._validate_preference_model(m1), [])
        # Tampering params length or non-monotone knots must be rejected
        bad = copy.deepcopy(m1)
        bad['params'].pop()
        self.assertTrue(OB._validate_preference_model(bad))
        bad_k = copy.deepcopy(m1)
        bad_k['rank_features']['adr20_pct']['knots'][0] = bad_k['rank_features']['adr20_pct']['knots'][-1]
        self.assertTrue(OB._validate_preference_model(bad_k))
        # Reversing ranks must be rejected (Codex M3.5 Finding 4)
        bad_r = copy.deepcopy(m1)
        bad_r['rank_features']['adr20_pct']['ranks'] = list(reversed(bad_r['rank_features']['adr20_pct']['ranks']))
        self.assertTrue(any('non-decreasing' in p for p in OB._validate_preference_model(bad_r)))

    def test_nb_override_fit_and_score_use_identical_rounded_cuts(self):
        # Craft reference values so unrounded quantile differs slightly from 6-sig-fig rounded cut;
        # fit positive_counts and score-time _bins MUST agree on every positive sample.
        ref = np.array([1.0000001, 1.0000002, 1.0000003, 1.0000004, 1.0000009,
                        2.0, 3.0, 4.0, 5.0, 6.0], dtype=float)
        pos_val = 1.00000045
        X = np.concatenate([ref, [pos_val]])[:, None]
        pos = np.array([False] * len(ref) + [True])
        m = PR.RankLogisticPreference(nb_features=('x',), nb_unimodal=False, n_knots=5).fit(X, pos, ['x'])
        ov = m['nb_overrides']['x']
        score_bin = int(PR._bins(np.array([pos_val]), ov['cuts'])[0])
        self.assertEqual(ov['positive_counts'][score_bin], 1)
        self.assertEqual(sum(ov['positive_counts']), 1)

    def test_benchmark_tier_does_not_relax_on_missing_or_provisional_sessions(self):
        from studies.trader_replication import regime as RG
        # QQQ & IWM trend down below 50 EMA (tier=2 on day -2), then missing NaN on day -1 -> MUST stay tier=2!
        n = 80
        down = np.linspace(500.0, 400.0, n)
        down[-1] = np.nan
        A = dict(days=[f'2026-01-{i + 1:02d}' for i in range(n)],
                 benchmarks={'US.QQQ': {'close': down.copy()}, 'US.IWM': {'close': down.copy()}})
        tier = RG.benchmark_tier(A)
        self.assertEqual(int(tier[-2]), 2)
        self.assertEqual(int(tier[-1]), 2)
        # All-NaN missing benchmark fails safe to defensive tier=2, never aggressive tier=0
        all_nan = np.full(10, np.nan)
        A_nan = dict(days=[f'2026-01-{i + 1:02d}' for i in range(10)],
                     benchmarks={'US.QQQ': {'close': all_nan}, 'US.IWM': {'close': all_nan}})
        self.assertTrue(np.all(RG.benchmark_tier(A_nan) == 2))


if __name__ == '__main__':
    unittest.main()
