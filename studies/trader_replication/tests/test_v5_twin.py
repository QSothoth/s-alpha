"""Martin Luk's board system on the shared stock base (M2, M3.5 C1): registration, inputs, causality and the account."""
import ast
import json
from pathlib import Path
import unittest
from unittest import mock

import numpy as np

from studies.martin_luk import replicate as M
from studies.trader_replication import invariants as I, runner, study, systems
from studies.trader_replication.contract import profile

ROOT = Path(__file__).resolve().parents[3]
SPEC = json.loads((ROOT / 'studies/martin_luk/reports/v5_chosen.json').read_text(encoding='utf-8'))
CFG = SPEC['chosen_config']


def sample(n=285):
    p = I.board_panel()
    base = I.array_view(p, 'us') if n == 285 else I.array_view(I.prefix(p, p['days'][n - 1]), 'us')
    T = len(base['days'])
    qqq = np.linspace(400.0, 520.0, 285)[:T]
    iwm = np.linspace(220.0, 180.0, 285)[:T]
    base['benchmarks'] = {'US.QQQ': {'close': qqq}, 'US.IWM': {'close': iwm}}
    return base


class RegistrationTests(unittest.TestCase):
    def test_board_runs_the_shared_engine_and_nothing_else(self):
        x = systems.get('martin_luk')
        self.assertIsNone(x.board_run)
        self.assertEqual((x.instrument, x.markets, x.status), ('stock', ('us', 'cn'), 'research'))
        self.assertIs(type(x.study), M.Martin)
        self.assertEqual(x.config, CFG)
        self.assertEqual(x.config_for('cn'), dict(CFG, index_source='panel'))
        self.assertEqual(x.manifest('us', ('2024-01-02', '2025-12-31'), 'frozen').timing.problems(), [])
        self.assertFalse(hasattr(systems, '_martin_v5'))
        self.assertFalse((ROOT / 'studies/martin_luk/twin_v5.py').exists())

    def test_the_study_imports_only_the_shared_layer(self):
        tree = ast.parse((ROOT / 'studies/martin_luk/replicate.py').read_text(encoding='utf-8'))
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertEqual({n for n in names if n.startswith('studies')}, {'studies.trader_replication'})
        source = (ROOT / 'studies/martin_luk/replicate.py').read_text(encoding='utf-8')
        for word in ('.npz', 'option_volume', 'martin-luk-benchmarks', 'supplemental', 'trader_options', 'flow.lab', 'luk'):
            self.assertNotIn(word, source.replace('Martin Luk', '').replace('martin_luk', ''))

    def test_preference_is_small_json_fitted_on_the_selection_period(self):
        path = ROOT / 'studies/martin_luk/reports' / CFG['pref_model']
        self.assertLess(path.stat().st_size, 50_000)
        model = json.loads(path.read_text(encoding='utf-8'))
        self.assertLessEqual(model['fit']['panel_last_day'], '2025-12-31')
        self.assertLessEqual(model['fit']['end'], '2025-12-31')
        self.assertTrue(model['fit'].get('bounded'))
        pins = json.loads((ROOT / 'studies/trader_replication/DATA_PIN.json').read_text(encoding='utf-8'))
        self.assertNotEqual(model['fit']['data'], pins['trader-data-v1']['us'])
        self.assertNotEqual(model.get('mode'), 'rank_logistic')     # M3.5-fix2: C1, the six-feature unimodal model
        self.assertTrue(model['unimodal'])
        self.assertEqual(model['columns'], list(M.FEATURES))
        self.assertEqual(SPEC['fit']['mode'], 'unimodal')
        self.assertEqual(SPEC['fit']['features'], list(M.FEATURES))
        self.assertIs(SPEC['fit']['mainleg_expand'], False)
        self.assertEqual(CFG.get('index_source'), 'benchmark')
        self.assertTrue(model['fit']['benchmarks_digest'])
        from studies.trader_replication import ledger as L
        dated = {t.id for t in L.load(ROOT / 'studies/martin_luk/notes/trades.csv') if t.dated}
        self.assertTrue(model['fit']['trades'])
        self.assertLessEqual(set(model['fit']['trades']), dated)    # dated longs only, no window-only entries

    def test_fit_uses_bounded_pre_adjustment_panel_and_ignores_future_actions(self):
        import gzip, tempfile
        from studies import trader_data as TD
        from studies.trader_replication import ledger as L, panels
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / 'us'
            sub.mkdir(parents=True)
            days = [str(x) for x in np.busday_offset('2023-01-02', np.arange(260))]
            cut = days[249]                     # 126 warm-up sessions, then anchors with 60 sessions after them
            codes = [f'US.S{i:02d}' for i in range(12)]
            (sub / 'universe.json').write_text(json.dumps({'stocks': [{'code': c, 'name': c} for c in codes]}))
            rng = np.random.default_rng(7)
            bar_lines = ['code,date,open,high,low,close,volume,turnover']
            for j, code in enumerate(codes):
                px = 20.0 + j
                for idx, day in enumerate(days):
                    px = px * (1.0 + 0.002 * (j % 3) + float(rng.normal(0, 0.015)))
                    if j < 3 and 141 <= idx <= 180:
                        px *= 1.01                                          # a main leg (+48%) after the anchors
                    o, c = px, px * 1.01
                    h, l = max(o, c) * 1.03, min(o, c) * 0.97
                    vol = 5e6
                    bar_lines.append(f'{code},{day},{o:.4f},{h:.4f},{l:.4f},{c:.4f},{vol:.1f},{c * vol:.1f}')
            (sub / 'bars_raw.csv.gz').write_bytes(gzip.compress(('\n'.join(bar_lines) + '\n').encode()))
            (sub / 'actions.csv.gz').write_bytes(gzip.compress(b'code,ex_date,factor_a,factor_b\n'))
            fake_trades = [
                L.Trade(f'T{k}', f'S{k:02d}', 'long', days[140 + k], days[140 + k], days[140 + k],
                        'exact', 'breakout', '', None, '', None, 'test', '')
                for k in range(3)
            ] + [
                # Undated window-only trade (like SMR 2025-only): MUST NEVER enter fit.trades or mainleg anchors!
                L.Trade('UNDATED_SMR', 'S04', 'long', '', days[140], days[240],
                        'year', 'breakout', '', None, '', None, 'test', '')
            ]
            # Isolated raw+actions benchmark directory so post-cutoff ETF cash dividends are tested too!
            bdir = root / 'bench'
            bdir.mkdir()
            for bsym in TD.BENCHMARK_SYMBOLS:
                blines = ['time_key,open,high,low,close,volume,turnover']
                bpx = 400.0
                for day in days:
                    bpx *= 1.001
                    blines.append(f'{day},{bpx:.4f},{bpx*1.01:.4f},{bpx*0.99:.4f},{bpx:.4f},1000000,4e8')
                (bdir / f'{bsym}.csv').write_text('\n'.join(blines) + '\n', encoding='utf-8')
            (bdir / 'actions.csv').write_text('code,ex_date,factor_a,factor_b\n', encoding='utf-8')
            fit_window = dict(start=days[130], end=cut)
            with mock.patch.object(TD, 'frozen', side_effect=lambda m, version=None, *, end=None: TD.FolderDataset(root, m, end=end)), \
                    mock.patch.multiple(TD.benchmarks, ROOT=root, BENCHMARKS=bdir, LIVE_BENCHMARKS=root / 'bench_live'), \
                    mock.patch.dict(M.FIT, fit_window), \
                    mock.patch.object(L, 'load', return_value=fake_trades):
                before = M.STUDY.fit(write=False)                           # the registered (M3.5 C1) fit
                self.assertTrue(before['unimodal'])
                self.assertNotIn('mainleg', before['fit'])
                self.assertNotIn('UNDATED_SMR', before['fit']['trades'])
                # The shared rank-logistic + main-leg path stays covered (C3 / C4 of the preregistration).
                rl = dict(mode='rank_logistic', features=M.EXTENDED_FEATURES, mainleg_expand=True, penalty=.05,
                          n_knots=41, stage_columns=M.STAGE_FEATURES, stage_interactions=True,
                          nb_features=M.FEATURES, nb_unimodal=True)
                before_rl = M.STUDY.fit(write=False, **rl)
                self.assertEqual(before_rl['mode'], 'rank_logistic')
                leg = before_rl['fit']['mainleg']                           # the main-leg expansion really ran
                self.assertGreater(leg['legs'], 0)
                self.assertGreater(leg['added_stock_days'], 0)
                self.assertNotIn('UNDATED_SMR', before_rl['fit']['trades'])
                self.assertEqual(before['fit']['panel_last_day'], cut)
                self.assertEqual(before['fit']['data'], TD.FolderDataset(root, 'us', end=cut).digest())
                # Append post-cutoff stock splits AND post-cutoff ETF cash dividend/split: bounded fit must stay identical!
                act = f'code,ex_date,factor_a,factor_b\nUS.S00,{days[255]},0.5,0\nUS.S01,{days[256]},0.25,0\n'
                (sub / 'actions.csv.gz').write_bytes(gzip.compress(act.encode()))
                b_act = f'code,ex_date,factor_a,factor_b\nUS.QQQ,{days[255]},0.995,0.0\nUS.IWM,{days[256]},0.5,0.0\n'
                (bdir / 'actions.csv').write_text(b_act, encoding='utf-8')
                after = M.STUDY.fit(write=False)
                after_rl = M.STUDY.fit(write=False, **rl)
            self.assertEqual(after, before)
            self.assertEqual(after_rl, before_rl)

    def test_profile_matches_the_rules_that_run(self):
        from dataclasses import asdict
        x = systems.get('martin_luk')
        rules = x.study.build(sample(), x.config)[1]
        p = profile.load('martin_luk')
        self.assertEqual(list(I.active_problems(p, x.config, asdict(rules), asdict(type(rules)()))), [])
        status = {m['id']: m['status'] for m in p['mechanisms']}
        self.assertEqual(status['entry_day_stop_off'], 'retired')
        self.assertEqual(rules.resting, 'funded_prefix')


class CausalityTests(unittest.TestCase):
    def test_the_book_for_a_session_reads_the_prior_close_alone(self):
        full = sample()
        orders, pool = M.STUDY.book(full, CFG)
        for cut in (262, 284):
            part = sample(cut)
            got, got_pool = M.STUDY.book(part, CFG)
            self.assertEqual(got[:cut + 1], orders[:cut + 1])        # row cut is the next session, from cut - 1
            np.testing.assert_array_equal(got_pool, pool[:cut])

    def test_stages_ranking_and_tier_are_prefix_stable(self):
        full, part = sample(), sample(270)
        for name in ('stages', 'index_tier'):
            a, b = getattr(M.STUDY, name)(full), getattr(M.STUDY, name)(part)
            for x, y in zip(a if name == 'stages' else (a,), b if name == 'stages' else (b,)):
                np.testing.assert_array_equal(x[:270], y)
        np.testing.assert_array_equal(M.STUDY.ranking(full, CFG)[:271], M.STUDY.ranking(part, CFG))
        # Official daily-K benchmarks attached to A['benchmarks'] drive index_tier & extended features causally.
        T = len(full['days'])
        qqq = np.linspace(400.0, 520.0, T)
        iwm = np.linspace(220.0, 180.0, T)
        full_b = dict(full, benchmarks={'US.QQQ': {'close': qqq}, 'US.IWM': {'close': iwm}})
        part_b = dict(part, benchmarks={'US.QQQ': {'close': qqq[:270]}, 'US.IWM': {'close': iwm[:270]}})
        np.testing.assert_array_equal(M.STUDY.index_tier(full_b)[:270], M.STUDY.index_tier(part_b))
        # With IWM trending down below its 50 EMA and QQQ above, tier on the tail is 1 (not 0 or 2).
        self.assertEqual(int(M.STUDY.index_tier(full_b)[-1]), 1)
        f_full = M.STUDY.features(full_b, columns=M.EXTENDED_FEATURES)
        f_part = M.STUDY.features(part_b, columns=M.EXTENDED_FEATURES)
        for k in M.EXTENDED_FEATURES:
            np.testing.assert_allclose(f_full[k][:270], f_part[k], rtol=1e-12, atol=1e-12, equal_nan=True, err_msg=k)

    def test_registered_book_with_benchmarks_reads_the_prior_close_alone(self):
        full = sample()
        T = len(full['days'])
        qqq = 400.0 + 60.0 * np.sin(np.arange(T) / 23.0)
        iwm = 220.0 - 0.15 * np.arange(T) + 8.0 * np.cos(np.arange(T) / 11.0)

        def attach(A, n):
            return dict(A, benchmarks={'US.QQQ': {'close': qqq[:n]}, 'US.IWM': {'close': iwm[:n]}})

        model = json.loads(M.P.resolve_pref_path(ROOT / 'studies/martin_luk/reports', CFG['pref_model'])
                           .read_text(encoding='utf-8'))
        self.assertTrue(model['unimodal'])
        orders, pool = M.STUDY.book(attach(full, T), CFG)
        self.assertTrue(any(orders))
        for cut in (262, 284):
            got, got_pool = M.STUDY.book(attach(sample(cut), cut), CFG)
            self.assertEqual(got[:cut + 1], orders[:cut + 1])
            np.testing.assert_array_equal(got_pool, pool[:cut])
        # The preference score of an armed cell is a function of its prior close only.
        days = np.array([200, 250, 262, 262], np.intp)
        cols = np.array([0, 3, 5, 7], np.intp)
        a = M.STUDY.cell_scores(attach(full, T), CFG, days, cols)
        b = M.STUDY.cell_scores(attach(sample(263), 263), CFG, days, cols)
        np.testing.assert_allclose(a, b, rtol=0, atol=1e-12)
        self.assertTrue(np.isfinite(a).all())

    def test_entry_knobs_default_to_the_registered_book(self):
        A = sample()
        orders, pool = M.STUDY.book(A, CFG)
        explicit = dict(CFG, entry={**M.ENTRY, **CFG.get('entry', {})}, ep={**M.EP, **CFG.get('ep', {})})
        got, got_pool, entries = M.STUDY._book(sample(), explicit)
        self.assertEqual(got, orders)
        np.testing.assert_array_equal(got_pool, pool)
        self.assertFalse(any(entries))

    def test_stop_buffer_only_lowers_the_stop(self):
        base, _ = M.STUDY.book(sample(), dict(CFG, entry=dict(stop_adr=0)))
        wide, _ = M.STUDY.book(sample(), dict(CFG, entry=dict(stop_adr=.25)))
        pairs = [(a, b) for ra, rb in zip(base, wide) for a, b in zip(ra, rb)]
        self.assertTrue(pairs)
        for a, b in pairs:
            self.assertEqual(a[:4], b[:4])                       # same name, trigger and priority
            self.assertLess(b[4], a[4])
            self.assertGreater(b[4], 0)
        with self.assertRaises(ValueError):                       # the session's own low only at the close
            M.STUDY.book(sample(), dict(CFG, entry=dict(stop='l0')))

    def test_s7_uses_yesterday_limit_and_stops_an_open_fill_that_day(self):
        p = 199
        panel = I.board_panel(benchmarks=True)
        for name in ('open', 'high', 'low', 'close', 'raw_close'):
            panel[name][p - 1, 0] *= 1.25
            panel[name][p, 0] *= .85
        for symbol in ('US.QQQ', 'US.IWM'):
            panel['benchmarks'][symbol]['close'][:] = np.linspace(400, 200, len(panel['days']))
        A = I.array_view(panel, 'us')
        A['to20'][:, 1:] = 2e6
        level = A['F'].ema(21)[p, 0]
        masks, _ = M.STUDY.short_setups(A)
        self.assertTrue(masks['Z15']['armed'][p+1, 0])
        self.assertEqual(masks['Z15']['level'][p+1, 0], level)
        A['open'][p+1, 0] = level * 1.001
        A['high'][p+1, 0] = level * 1.1
        cfg = dict(CFG, short=dict(open_first=True))
        entries, rules, _, pool = M.STUDY.build(A, cfg)
        self.assertEqual(rules.max_new_all, 5)
        self.assertEqual(entries[p+1][0][1:4], (0, -1, A['open'][p+1, 0]))
        ends = str(A['days'][p+1])
        px = dict(M.STUDY.px(A), resting_orders=[[] for _ in A['resting_orders']])
        _, _, trades = M.Y.simulate(px, M.STUDY.ema_inputs(A, pool, rules), rules, entries, ends, ends, audit=True)
        self.assertEqual([x['action'] for x in trades[0]['executions']], ['entry', 'stop_day0'])
        for symbol in ('US.QQQ', 'US.IWM'):
            A['benchmarks'][symbol]['close'][:p+1] = np.linspace(200, 400, p+1)
        self.assertFalse(M.STUDY.short_setups(A)[0]['Z15']['armed'][p+1, 0])

    def test_enabled_ep_rejects_invalid_buffers_and_stops(self):
        for key in ('buf', 'stop_adr'):
            for value in (-.15, 0.0, float('nan'), float('inf')):
                with self.subTest(key=key, value=value):
                    cfg = dict(CFG, ep=dict(gap=.02, **{key: value}))
                    with self.assertRaisesRegex(ValueError, rf'ep\.{key} must be finite and strictly positive'):
                        M.STUDY.book(sample(), cfg)

    def test_ep_skips_triggers_rounded_to_the_open_and_nonpositive_stops(self):
        for overrides in (dict(buf=1e-30), dict(stop_adr=100)):
            with self.subTest(overrides=overrides):
                cfg = dict(CFG, ep=dict(gap=.02, **overrides))
                entries = M.STUDY._book(sample(), cfg)[2]
                self.assertFalse(any(e[5] == M.EP_KIND for row in entries for e in row))

    def test_close_entries_and_eps_declare_their_phase_and_fill_inside_the_bar(self):
        A = sample()
        cfg = dict(CFG, entry=dict(mode='close'), ep=dict(gap=.02))
        entries, rules, mask, pool = M.STUDY.build(A, cfg)
        self.assertFalse(any(A['resting_orders']))               # nothing rests: bought at the close or the EP level
        kinds = {e[5] for row in entries for e in row}
        self.assertIn(M.CLOSE_KIND, kinds)
        self.assertEqual(rules.phase_by_kind[M.CLOSE_KIND], 'close')
        self.assertIn(M.EP_KIND, kinds)
        self.assertEqual(rules.phase_by_kind[M.EP_KIND], 'intraday')
        F = A['F']
        for d, row in enumerate(entries):
            for e in row:
                j, fill, stop = e[1], e[3], e[4]
                if e[5] == M.CLOSE_KIND:
                    self.assertEqual(fill, float(np.float32(F.c[d, j])))
                else:
                    self.assertGreater(fill, float(np.float32(F.o[d, j])))
                    self.assertGreater(stop, 0.0)
                self.assertTrue(F.l[d, j] * (1 - 1e-6) <= fill <= F.h[d, j] * (1 + 1e-6))
                self.assertLess(stop, fill)
                self.assertTrue(mask[d, j] or e[5] == M.EP_KIND)

    def test_every_fill_is_inside_its_bar_and_the_entry_day_stop_runs(self):
        A = sample()
        out = I.strategy_replay(M.STUDY, CFG, I.board_panel(), 'us',
                                arrays=lambda p: sample(len(p['days'])))
        self.assertTrue(any(out['events']))
        self.assertEqual(out['rules']['resting'], 'funded_prefix')

    def test_missing_benchmark_pack_raises_instead_of_falling_back_to_panel(self):
        import tempfile
        from studies import trader_data as TD
        from studies.trader_replication import panels
        bare = I.array_view(I.board_panel(), 'us')  # no A['benchmarks']
        with self.assertRaises(FileNotFoundError):
            M.STUDY.index_tier(bare, CFG)
        with self.assertRaises(FileNotFoundError):
            M.STUDY.features(bare, columns=('rs5_vs_qqq_pct',), cfg=CFG)
        # Explicit index_source='panel' still uses the two panel indexes cleanly.
        panel_cfg = dict(CFG, index_source='panel')
        self.assertEqual(len(M.STUDY.index_tier(bare, panel_cfg)), len(bare['days']))
        # Missing official benchmark directory on panels.arrays('us') MUST fail loudly on C1 config (never silent fallback).
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / 'does_not_exist'
            with mock.patch.object(panels, 'load', return_value=I.board_panel()), \
                    mock.patch.object(TD.benchmarks, 'BENCHMARKS', missing_dir):
                A = panels.arrays('us', mode='frozen')
            self.assertNotIn('benchmarks', A)
            self.assertEqual(A.get('benchmarks_missing'), str(missing_dir))
            with self.assertRaises(FileNotFoundError):
                M.STUDY.build(A, CFG)
            # fit(write=False/True) on registered index_source='benchmark' MUST ALSO raise FileNotFoundError!
            with mock.patch.object(panels, 'load', return_value=I.board_panel()), \
                    mock.patch.object(TD.benchmarks, 'BENCHMARKS', missing_dir):
                with self.assertRaises(FileNotFoundError):
                    M.STUDY.fit(write=False)
            # Removing ONLY actions.csv from an otherwise complete benchmark pack MUST also fail closed in fit()!
            no_act = Path(tmp) / 'no_actions_bench'
            no_act.mkdir()
            for sym in TD.BENCHMARK_SYMBOLS:
                (no_act / f'{sym}.csv').write_text('time_key,open,high,low,close\n2024-01-02,100,101,99,100\n',
                                                   encoding='utf-8')
            with mock.patch.object(panels, 'load', return_value=I.board_panel()), \
                    mock.patch.object(TD.benchmarks, 'BENCHMARKS', no_act):
                with self.assertRaises(FileNotFoundError):
                    M.STUDY.fit(write=False)

    def test_no_file_outside_the_panel_is_read(self):
        import subprocess
        tracked = set(subprocess.check_output(('git', 'ls-files', '-z'), cwd=ROOT, text=True).split('\0'))
        boundary = I.RuntimeBoundary(ROOT, tracked)
        with I.audited(boundary):
            M.STUDY.build(sample(), CFG)
        self.assertEqual(boundary.violations, set())


class RunnerTests(unittest.TestCase):
    def test_runner_states_the_engines_book_and_the_provisional_panel_lists_none(self):
        from studies.trader_replication import panels
        from types import SimpleNamespace
        x = SimpleNamespace(id='martin_luk', name='Martin Luk', version='t', status='research', label='t',
                            study=M.STUDY, config=CFG, strategy={}, freeze='2025-12-31', registered='',
                            comparison=None)
        with mock.patch.object(runner, 'reference', return_value=None):
            out = runner.run(x, 'us', 'frozen', 3, sample())
            self.assertEqual(out['pending_scope']['source'], 'engine')
            self.assertIn('next_budget', out)
            for held in out['holdings']:
                self.assertIsNotNone(held['stop_in_force'])
            with mock.patch.object(panels.load, 'provisional', True, create=True):
                early = runner.run(x, 'us', 'frozen', 3, sample())
        self.assertEqual(early['pending_orders'], [])


if __name__ == '__main__':
    unittest.main()
