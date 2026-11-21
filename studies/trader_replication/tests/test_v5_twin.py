"""The Martin Luk v5 twin (studies/martin_luk/twin_v5.py): the recipe is the sealed one, the frozen asset is
self-contained, the runtime opens nothing under the research job folders, and the input cache keys and the
provisional reuse are causal."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest import mock

import numpy as np

from studies.martin_luk import twin_v5 as V

JOBS = '/root/replication-jobs'


def have_assets():
    try:
        a = json.loads(V.ASSET.read_text(encoding='utf-8'))
        return (V.ROOT / a['refs']['path']).exists()
    except (OSError, KeyError, ValueError):
        return False


class AssetTests(unittest.TestCase):
    def test_asset_is_small_text_and_names_no_job_folder_at_runtime(self):
        text = V.ASSET.read_text(encoding='utf-8')
        self.assertLess(len(text.encode()), 50_000)
        a = json.loads(text)
        self.assertEqual(a['model']['training_years'], ['2024', '2025'])
        self.assertEqual(len(a['model']['columns']), 37)
        self.assertEqual(len(a['model']['peaks']), 6)
        self.assertFalse(a['refs']['path'].startswith('/'))           # repo-relative, under data/
        self.assertTrue(a['refs']['path'].startswith('data/'))
        acc = a['account']
        self.assertEqual((acc['leverage'], acc['exposure'], acc['proof_targets'], acc['keep_planned_stop'],
                          acc['weak_close'], acc['ep'], acc['liquidity_floor']),
                         ('L2.8', 'MW-b', [0.3], True, 'off', False, 65_000_000.0))
        src = Path(V.__file__).read_text(encoding='utf-8')
        self.assertNotIn(JOBS, src)

    @unittest.skipUnless(have_assets(), 'v5 frozen asset sidecar not present')
    def test_runtime_reads_open_nothing_under_the_job_folders(self):
        opened = []

        def hook(event, args):
            if event == 'open' and args and isinstance(args[0], (str, bytes, os.PathLike)):
                opened.append(os.fsdecode(args[0]))
        sys.addaudithook(hook)
        asset, refs = V.load_asset()
        days = ['2025-12-30', '2025-12-31']
        V.benchmark_bars(days, asset)
        V.recipe(asset)
        V.recipe(asset, 'L1+SKWC')
        V.code_digest()
        mine = [p for p in opened if p.startswith(JOBS)]
        self.assertEqual(mine, [])
        self.assertEqual(len(refs), len(asset['model']['technical']))


class RecipeTests(unittest.TestCase):
    @unittest.skipUnless(have_assets(), 'v5 frozen asset sidecar not present')
    def test_recipe_is_the_sealed_mw_b_skwc_candidate(self):
        from studies.martin_luk.flow.lab import ar4, hl1
        from studies.martin_luk.flow.lab.engine import EntryQueueHook, GateHook, ManagerHook, UniverseHook
        asset, _ = V.load_asset()
        rec = V.recipe(asset)
        # run_live_2026_1120.py: c_off_30 = replace(ManagerHook(weak_close='off'), proof_targets=(0.30,)),
        # StopManager(**asdict(c_off_30), keep_planned_stop=True), BudgetQueue(**asdict(EntryQueueHook()))
        ref_manager = hl1.StopManager(**asdict(replace(ManagerHook(weak_close='off'), proof_targets=(.30,))),
                                      keep_planned_stop=True)
        mine = {k: v for k, v in asdict(rec.manager).items() if k != 'seen'}
        self.assertEqual(mine, asdict(ref_manager))
        self.assertIsInstance(rec.manager, hl1.StopManager)
        self.assertIsInstance(rec.queue, ar4.BudgetQueue)
        self.assertEqual(asdict(rec.queue), asdict(EntryQueueHook()))
        self.assertEqual(rec.universe, UniverseHook(liquidity_floor=65_000_000.0))
        self.assertEqual(rec.gate, GateHook())
        control = V.recipe(asset, 'L1+SKWC')
        self.assertEqual(control.manager.proof_targets, (.25,))
        self.assertNotIsInstance(control.queue, ar4.BudgetQueue)
        with self.assertRaises(ValueError):
            V.recipe(asset, 'MW-a')

    def test_recording_manager_decides_like_the_stop_manager(self):
        from studies.martin_luk.flow.lab import hl1
        from studies.martin_luk.flow.lab.engine import ManagerHook
        base = replace(ManagerHook(weak_close='off'), proof_targets=(.30,))
        plain = hl1.StopManager(**asdict(base), keep_planned_stop=True)
        rec = V._manager_class()(**asdict(base), keep_planned_stop=True)
        n = 30
        rng = np.random.default_rng(3)
        close = 10 * np.cumprod(1 + rng.normal(.003, .03, n))[:, None]
        panel = dict(close=close, e9=close * .98, e21=close * .95, low=close * .97, high=close * 1.02,
                     volume=np.full((n, 1), 1e6))
        feats = SimpleNamespace(cloc=np.full((n, 1), .5), v20=np.full((n, 1), 1e6), high20=close * 1.1,
                                adr=np.full((n, 1), .04))

        def pos():
            return SimpleNamespace(j=0, d0=2, fill=float(close[2, 0]), stop0=float(close[2, 0]) * .97,
                                   daily_exit_ema21=False, ema_stop_confirmed=False, sig2_trimmed=False,
                                   sig_trimmed=False)
        a, b = pos(), pos()
        for d in range(3, n):
            self.assertEqual(plain.decision(a, d, panel, feats, False, True),
                             rec.decision(b, d, panel, feats, False, True))
            self.assertEqual(vars(a), vars(b))
            self.assertEqual(plain.overnight_stop(a, panel['low'][2, 0]), rec.overnight_stop(b, panel['low'][2, 0]))
        self.assertIs(rec.seen[(0, 2)]['q'], b)
        self.assertEqual(rec.seen[(0, 2)]['day'], n - 1)


def toy_panel(n=6, m=3, seed=0):
    rng = np.random.default_rng(seed)
    c = (10 + rng.random((n, m))).astype(np.float32)
    days = np.array([f'2026-01-{d:02d}' for d in range(5, 5 + n)])
    p = dict(days=days, codes=np.array([f'US.T{j}' for j in range(m)]), open=c, high=c * 1.01, low=c * .99,
             close=c, volume=c * 1e5, turnover=c * 1e6, raw_close=c)
    return p


class CacheTests(unittest.TestCase):
    def test_digests_are_prefix_keys(self):
        p = toy_panel()
        short = {k: (v[:-1] if isinstance(v, np.ndarray) and k != 'codes' else v) for k, v in p.items()}
        self.assertEqual(V.panel_digest(p, len(p['days']) - 1), V.panel_digest(short))
        q = {k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in p.items()}
        q['close'][0, 0] += 1e-3                                   # an earlier price moved: a different key
        self.assertNotEqual(V.panel_digest(q), V.panel_digest(p))

    def test_provisional_panel_reuses_the_finished_cache_without_new_rows(self):
        p = toy_panel()
        n, m = len(p['days']), len(p['codes'])
        bars = {s: {k: np.r_[np.arange(n - 1, dtype=float) + 1, np.nan] for k in ('close', 'high', 'low')}
                for s in V.ETFS}                                          # no ETF bar yet on the newest session
        finished = {k: (v[:-1] if isinstance(v, np.ndarray) and k != 'codes' else v) for k, v in p.items()}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(V, 'CACHE', Path(tmp)):
            stock = np.arange((n - 1) * m, dtype=np.float32).reshape(n - 1, m)
            scores = np.arange(n * m, dtype=np.float32).reshape(n, m)       # n-1 sessions + the next row
            path = V._cache_path(V.panel_digest(finished), V.bench_digest(bars, n - 1))
            np.savez(path, stock_score=stock, theme_score=stock, scores=scores)
            with mock.patch.object(V, 'build_regime', side_effect=AssertionError('no rebuild')), \
                    mock.patch.object(V, 'build_scores', side_effect=AssertionError('no rebuild')):
                got = V.inputs(p, bars, None, None, log=lambda *a: None)
                again = V.inputs(finished, bars, None, None, log=lambda *a: None)
        with tempfile.TemporaryDirectory() as empty, mock.patch.object(V, 'CACHE', Path(empty)), \
                mock.patch.object(V, 'build_regime', side_effect=AssertionError('no rebuild')):
            with self.assertRaises(RuntimeError):                          # no cache to reuse: stop, never build
                V.inputs(p, bars, None, None, log=lambda *a: None)
        self.assertEqual(got.source, 'cache+provisional')
        self.assertEqual(again.source, 'cache')
        np.testing.assert_array_equal(got.scores[:n], scores)          # today's row = the cached next row
        self.assertTrue(np.isnan(got.scores[n]).all())
        self.assertTrue(np.isnan(got.stock_score[n - 1]).all())         # today's regime row is never read
        np.testing.assert_array_equal(got.stock_score[:n - 1], stock)


class ProfileParityTests(unittest.TestCase):
    """TRADER_PROFILE.json marks active exactly what the twin runs, with the frozen values in `params`."""

    def actual(self):
        from studies.martin_luk.flow.lab import engine
        from studies.martin_luk.flow.lab.replay import account_rules
        asset = json.loads(V.ASSET.read_text(encoding='utf-8'))
        rec, acc = V.recipe(asset), asset['account']
        rules = account_rules(acc['leverage'], risk=rec.queue.risk)
        session = engine.GateSession(rec.gate, [], {}, None)
        values = dict(asdict(rec.queue), **{k: v for k, v in asdict(rec.manager).items() if k != 'seen'},
                      **asdict(rec.universe), queue=rec.queue.mode, max_position=rules.max_position, max_open=rules.max_open, max_new_all=rules.max_new_all,
                      feedback_window=session.recent.maxlen, exposure=acc['exposure'], leverage=acc['leverage'],
                      adr_low=acc['limits']['adr_low'], adr_high=acc['limits']['adr_high'],
                      strength=acc['limits']['strength'])
        values['proof_targets'] = list(values['proof_targets'])
        return values

    def test_active_params_are_the_twins_values(self):
        from studies.trader_replication.contract import profile
        p = profile.load('martin_luk')
        values = self.actual()
        checked = set()
        for m in p['mechanisms']:
            for key, want in m.get('params', {}).items():
                self.assertIn(key, values, m['id'])
                self.assertEqual(values[key], want, (m['id'], key))
                checked.add(key)
        for key in ('stale_days', 'ema_switch_r', 'confirm_r', 'feedback_window', 'liquidity_floor',
                    'entry_day_stop', 'keep_planned_stop', 'ep', 'queue', 'exposure', 'proof_targets'):
            self.assertIn(key, checked)
        self.assertEqual(values['weak_close'], 'off')
        status = {m['id']: m['status'] for m in p['mechanisms']}
        for mid in ('stale_exit', 'ema21_switch', 'winner_confirmation', 'feedback_window', 'v5_pool_floor',
                    'entry_day_stop_off', 'funded_prefix_resting_order', 'keep_planned_stop', 'mw_b_dynamic_leverage'):
            self.assertEqual(status[mid], 'active', mid)
        for mid in ('close_fill_proxy', 'same_bar_stop', 'ep_channel', 'short_first_rally', 'weak_close_sale',
                    'day1_stop_snap', 'climax_sell', 'trial_size'):
            self.assertNotEqual(status[mid], 'active', mid)
        ep = next(m for m in p['mechanisms'] if m['id'] == 'ep_channel')
        self.assertEqual(ep['params'], {'ep': False})

    def test_quote_anchors(self):
        from studies.trader_replication.contract import profile
        p = {m['id']: m for m in profile.load('martin_luk')['mechanisms']}
        self.assertIn('VKNE@0:41:12', p['gross_cap']['evidence'][0]['ref'])
        refs = ' '.join(e['ref'] for e in p['max_positions']['evidence'])
        self.assertIn('VKNE@0:43:45', refs)
        self.assertIn('0:44:15', refs)
        self.assertNotIn('0:43:45', p['gross_cap']['evidence'][0]['ref'])


class HygieneTests(unittest.TestCase):
    def test_mask_matches_the_replays_and_ms1_measure_is_tracked(self):
        from studies.martin_luk.flow.rounds.MS1.measure import mask_for
        for seed in (0, 1, 7):
            a, b = V.mask_for((30, 400), seed), mask_for((30, 400), seed)
            self.assertTrue((a is None and b is None) or np.array_equal(a, b))
        self.assertAlmostEqual(float(V.mask_for((200, 500), 3).mean()), .02, delta=.002)
        self.assertTrue((V.ROOT / 'studies/martin_luk/flow/rounds/MS1/measure.py').exists())

    def test_missing_refs_point_to_data_md(self):
        a = json.loads(V.ASSET.read_text(encoding='utf-8'))
        a['refs']['path'] = 'data/martin-luk-v5-model/absent-refs.npz'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'asset.json'
            path.write_text(json.dumps(a), encoding='utf-8')
            with mock.patch.object(V, 'ASSET', path), self.assertRaises(FileNotFoundError) as caught:
                V.load_asset()
        self.assertIn('docs/DATA.md', str(caught.exception))
        doc = (V.ROOT / 'docs/DATA.md').read_text(encoding='utf-8')
        self.assertIn(V.DATA_DOC.split('(')[1].rstrip(')'), doc)
        self.assertIn(a['refs']['sha256'], doc)

    def test_cache_key_carries_the_model_identity(self):
        key = V.model_digest()
        self.assertTrue(V._cache_path('p', 'b').name.endswith(f'_{key}.npz'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'asset.json'
            path.write_text(V.ASSET.read_text(encoding='utf-8') + ' ', encoding='utf-8')
            with mock.patch.object(V, 'ASSET', path):
                self.assertNotEqual(V.model_digest(), key)              # the asset file is part of the key
            a = json.loads(V.ASSET.read_text(encoding='utf-8'))
            a['refs']['sha256'] = '0' * 64
            path.write_text(json.dumps(a), encoding='utf-8')
            with mock.patch.object(V, 'ASSET', path):
                self.assertNotEqual(V.model_digest(), key)              # so are the refs
        with mock.patch.object(V, 'SCORE_VERSION', 'v5-score-other'):
            self.assertNotEqual(V.model_digest(), key)
        with mock.patch.object(V, 'simulate', lambda *a, **k: None):     # account code: not a scoring input
            self.assertEqual(V.model_digest(), key)

    def test_reservation_recorder_restores_the_queue(self):
        from studies.martin_luk import v5_verify as VV
        from studies.martin_luk.flow.lab import ar4
        before = ar4.BudgetQueue.reserve
        log = {}
        with mock.patch.object(ar4.EntryQueueHook, 'reserve', lambda self, d, *a, **k: {3: 1.0, 5: 2.0}):
            with VV.record_reservations(log):
                got = ar4.BudgetQueue.reserve(ar4.BudgetQueue(), 7, None, None, None, None, {}, 1., 0.,
                                              SimpleNamespace(entry=SimpleNamespace(max_new_all=5, max_open=9),
                                                              count_reservations=False), None)
        self.assertEqual(got, {3: 1.0, 5: 2.0})
        self.assertEqual(log, {7: {3, 5}})
        self.assertIs(ar4.BudgetQueue.reserve, before)


class CheckTests(unittest.TestCase):
    def test_check_uses_the_record_of_the_same_mode_and_code(self):
        curve = np.array([2., 3.])
        days = ['2024-12-31', '2025-12-31']
        rec = dict(code_digest='C', modes=dict(frozen=dict(until='2025-12-31', by_year={'2024': 1.0, '2025': .5}),
                                               live=dict(until='2025-12-31', by_year={'2024': 1.0, '2025': .4})))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'v5_compare.json'
            path.write_text(json.dumps(rec), encoding='utf-8')
            with mock.patch.object(V, 'COMPARE', path), mock.patch.object(V, 'code_digest', return_value='C'):
                self.assertEqual(V.check(curve, days, 'frozen')['status'], 'passed')
                bad = V.check(curve, days, 'live')
                self.assertEqual(bad['status'], 'failed')
                self.assertAlmostEqual(bad['max_diff'], .1)
            with mock.patch.object(V, 'COMPARE', path), mock.patch.object(V, 'code_digest', return_value='other'):
                self.assertEqual(V.check(curve, days, 'frozen')['status'], 'missing')


if __name__ == '__main__':
    unittest.main()
