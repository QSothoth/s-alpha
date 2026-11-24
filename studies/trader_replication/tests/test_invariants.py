"""Positive witnesses and mutations for the offline stock gate."""
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from studies.trader_replication import funnel, invariants as I, preference, system
from studies.trader_replication.contract import Timing, hard_lines


class ExecutionInvariants(unittest.TestCase):
    def test_numeric_replay_equality_detects_shape_value_and_signed_zero_changes(self):
        a = np.array([[0., np.nan, 2.]])
        self.assertTrue(I.same_arrays({'values': a}, {'values': a.copy()}))
        self.assertFalse(I.same_arrays(a, a.ravel()))
        self.assertFalse(I.same_arrays(a, np.array([[0., 1., 2.]])))
        self.assertFalse(I.same_arrays(a, np.array([[-0., np.nan, 2.]])))

    def test_open_first_and_later_touch_mutation(self):
        I.verify_open_first()
        with self.assertRaisesRegex(I.Violation, "later touch displaced"):
            I.verify_open_first(lambda px, side: I.competition_orders(px, side, open_first=False))

    def test_entry_day_stop_and_silent_stop_off(self):
        self.assertEqual(Timing("prior_close", "prior_close", "open").problems(), [])

        def adapter(applies):
            def execute(px, ema, rules, book, *dates, **options):
                def order(d, entry):
                    _, j, side, _, stop, kind, _ = entry
                    exit_price = stop if applies and kind in ("rest", "open") and px["low"][d, j] <= stop else None
                    return (*entry[:6], exit_price)
                # since M1c the engine stops the entry day by itself: a silent stop-off has to disable that too
                return system.simulate(px, ema, rules, [[order(d, e) for e in row] for d, row in enumerate(book)],
                                       *dates, entry_day_stop=applies, **options)
            return execute

        I.verify_entry_stop()               # the bare engine, given only the order
        I.verify_entry_stop(adapter(True))
        with self.assertRaisesRegex(I.Violation, "entry-day stop 98 missing"):
            I.verify_entry_stop(adapter(False))

    def test_independent_capital_catches_larger_fill_with_unchanged_cap(self):
        I.verify_exposure()

        def overfill(px, ema, rules, entries, *dates, **options):
            result = system.simulate(px, ema, replace(rules, max_gross=2.), entries, *dates, **options)
            for report in options["track"]["fill_gross"]:
                report["ceiling"] = rules.max_gross
            return result

        with self.assertRaisesRegex(I.Violation, "post-fee gross"):
            I.verify_exposure(overfill)

    def test_strict_quote_bounds(self):
        px = I.micro_panel()
        result = I.replay(px, {}, I.micro_rules(), [[(0, 0, 1, 100., 98., "open", None)], [], [], []])
        I.executions_in_range(px, result[2])
        result[2][0]["executions"][0]["price"] = float(np.nextafter(104., 105.))
        with self.assertRaisesRegex(I.Violation, r"range \[99"):
            I.executions_in_range(px, result[2])

    def test_full_replay_prefix_catches_future_reads(self):
        class Study:
            def __init__(self, reads_future):
                self.reads_future = reads_future

            def build(self, a, cfg, trace):
                p = np.ones(a["close"].shape, bool)
                a["kind_pools"] = None
                orders = [[] for day in a["days"]]
                size = float(a["close"][-1, 0]) / 50 if self.reads_future else 1.
                orders[2].append((0, 0, 1, float(a["open"][2, 0]), 15., "open", None, None, None, size))
                return orders, I.micro_rules(), p, p

            def px(self, a):
                return dict(a, dates=a["days"])

            def ema_inputs(self, a, pool, rules):
                return {}

        panel = I.board_panel()
        cut = [panel["days"][254]]
        I.compare_prefix(lambda p, d: I.strategy_replay(Study(False), {}, p, "us", d), panel, cut)
        with self.assertRaisesRegex(I.Violation, "prefix entries differs"):
            I.compare_prefix(lambda p, d: I.strategy_replay(Study(True), {}, p, "us", d), panel, cut)

    def test_expanding_a_fill_free_sample_keeps_its_causal_checks(self):
        from studies import trader_data

        wide = I.board_panel()
        original = {k: v[:, :1] if getattr(v, 'ndim', 0) == 2 else v for k, v in wide.items()}
        original['codes'] = wide['codes'][:1]
        threshold = (original['close'][255, 0] + original['close'][-1, 0]) / 2

        class Study:
            def arrays(self, market, mode):
                return trader_data.dataset(market, mode).panel()

            def build(self, a, cfg, trace):
                pool = np.ones_like(a['close'], dtype=bool)
                orders = [[] for _ in a['days']]
                if len(a['codes']) == 1:
                    pool[:] = a['close'][-1, 0] > threshold
                else:
                    price = float(a['open'][2, 0])
                    orders[2].append((0, 0, 1, price, price - 3, 'open', None))
                return orders, I.micro_rules(), np.zeros_like(pool), pool

            def px(self, a):
                return dict(a, dates=a['days'])

            def ema_inputs(self, a, pool, rules):
                return {}

        registered = SimpleNamespace(id='fixture', trader='', board_run=None, instrument='stock',
                                     profile={'mechanisms': [], 'scoring': {}}, load=lambda: (Study(), {}))
        coverage = {}
        with patch.object(I, 'compare_prefix', wraps=I.compare_prefix) as prefix_check, \
                patch.object(I, 'same_day', wraps=I.same_day) as day_check:
            issues = list(I.check_registered(registered, 'us', {}, 'code', 'data', {'us': original}, set(), {},
                                             expand_sample=lambda market: iter((wide,)), fixture_coverage=coverage))
        causal = [issue for issue in issues if issue.category == 'causal_red']
        self.assertEqual([issue.check for issue in causal], ['prefix'])
        self.assertIn('prefix pools differs', causal[0].detail)
        for check in (prefix_check, day_check):
            self.assertEqual(check.call_count, 2)
            self.assertIs(check.call_args_list[0].args[1], original)
            self.assertIs(check.call_args_list[1].args[1], wide)
        self.assertTrue(coverage['fixture/us']['expanded'])
        self.assertGreater(coverage['fixture/us']['executions'], 0)

    def test_bounded_data_prefix_passes_and_default_assembly_exposes_the_split(self):
        I.bounded_data_prefix()
        with self.assertRaisesRegex(I.Violation, "future split already changes open"):
            I.adjusted_prefix()

    def test_benchmark_causality_detects_future_tier_and_relative_strength(self):
        from studies.trader_replication import systems

        study, cfg = systems.get("martin_luk").load()
        I.verify_benchmark_causality(study, cfg)
        for method, label in (("index_tier", "benchmark_index_tier"), ("features", "rs5_vs_qqq_pct")):
            original = getattr(study, method)

            def reads_tomorrow(*args, **kwargs):
                out = original(*args, **kwargs)
                if isinstance(out, dict):
                    return {key: np.roll(value, -1, axis=0) for key, value in out.items()}
                return np.roll(out, -1)

            with self.subTest(method=method), patch.object(study, method, side_effect=reads_tomorrow):
                with self.assertRaisesRegex(I.Violation, label):
                    I.verify_benchmark_causality(study, cfg)

    def test_frozen_benchmark_samples_cache_only_identical_inputs(self):
        from studies import trader_data

        days = ("2025-12-30", "2025-12-31")

        def read(dates, symbols, mode, *, end):
            return {symbols[0]: {"close": np.array([100., 101.])}}, end

        with patch.object(trader_data, "load_benchmarks", side_effect=read) as source:
            load = I.benchmark_sample_loader()
            bars, _ = load(days, ("US.QQQ",), end=days[0])
            bars["US.QQQ"]["close"][0] = 200.
            same, _ = load(days, ("US.QQQ",), end=days[0])
            _, digest = load(days, ("US.QQQ",), end=days[1])
            self.assertEqual(same["US.QQQ"]["close"][0], 100.)
            self.assertEqual(digest, days[1])
            self.assertEqual(source.call_count, 2)


class ArchitectureInvariants(unittest.TestCase):
    def test_ast_catches_private_relative_absolute_and_option_field(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for path, source in {
                "studies/trader_replication/__init__.py": "from studies.beta import replicate\n",
                "studies/trader_replication/system.py": "from studies.alpha import replicate\n",
                "studies/alpha/replicate.py": "from ..beta.replicate import x\n",
                "studies/beta/replicate.py": "x = 'option_volume'\n",
                "studies/trader_data/panel.py": "from studies.trend_breakout import panel\n",
                "studies/trend_breakout/panel.py": "",
            }.items():
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(source)
            issues = list(I.static_issues(root, {"alpha", "beta"}))
        self.assertEqual({(i.subject, i.check) for i in issues}, {
            ("studies.trader_replication", "import"),
            ("studies.trader_replication.system", "import"), ("studies.alpha.replicate", "import"),
            ("studies.beta.replicate", "derivative_field"),
        })

    def test_static_scan_covers_compare_shared_sources(self):
        from studies.trader_replication import compare

        covered = {I.module_path(I.ROOT, module) for module in I.SHARED | I.BOARD | I.DATA | I.PANEL_IMPORTS}
        fingerprinted = {path for pattern in compare.SHARED_SOURCES for path in I.ROOT.glob(pattern)}
        legacy = {I.module_path(I.ROOT, name) for name in (I.LEGACY_ADAPTER, I.PREFIX + "standard_indicators")}
        self.assertEqual(fingerprinted - covered, legacy)
        for name in (I.LEGACY_ADAPTER, I.PREFIX + "standard_indicators", I.PREFIX + "funnel"):
            self.assertFalse(I.local_import_allowed(I.PREFIX + "stage", name, {"martin_luk"}))

    def test_tracked_source_fingerprinting_can_read_source_without_opening_assets(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "benchmarks_live.py"
            path.write_text("# source fingerprint only")
            boundary = I.RuntimeBoundary(Path(directory), {path.name})
            with I.audited(boundary):
                self.assertEqual(path.read_text(), "# source fingerprint only")
            self.assertFalse(boundary.violations)

    def test_runtime_allows_only_reading_official_benchmark_csvs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "worktree"
            storage = root.parent / "shared-data"
            root.mkdir()
            storage.mkdir()
            (root / "data").symlink_to(storage, target_is_directory=True)
            frozen, live, private = (root / "data" / name for name in (
                "trader-benchmarks-v1", "trader-benchmarks-live", "martin-luk-benchmarks-v1"))
            for folder in (frozen, live, private):
                folder.mkdir()
                for name in ("US.QQQ.csv", "actions.csv", "option_volume.csv", "cache.npz", "cache.npy"):
                    (folder / name).write_text("fixture")
            (frozen / "escape.csv").symlink_to(private / "US.QQQ.csv")
            (private / "alias.csv").symlink_to(frozen / "US.QQQ.csv")
            boundary = I.RuntimeBoundary(root, set())
            with I.audited(boundary):
                for path in (frozen / "US.QQQ.csv", frozen / "actions.csv", storage / frozen.name / "US.QQQ.csv"):
                    self.assertEqual(path.read_text(), "fixture")
                for path in (live / "US.QQQ.csv", private / "US.QQQ.csv", private / "alias.csv", frozen / "escape.csv",
                             frozen / "option_volume.csv", frozen / "cache.npz", frozen / "cache.npy"):
                    with self.subTest(path=path), self.assertRaises(I.Violation):
                        path.read_text()
                with self.assertRaises(I.Violation):
                    (frozen / "US.QQQ.csv").write_text("changed")
                with self.assertRaises(I.Violation):
                    (frozen / "US.QQQ.csv").unlink()
            with I.audited(I.RuntimeBoundary(root, set(), live_benchmarks=True)):
                self.assertEqual((live / "actions.csv").read_text(), "fixture")

    def test_runtime_denial_survives_local_error_handler(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "option_volume.csv"
            path.write_text("private")
            boundary = I.RuntimeBoundary(Path(directory), {path.name})
            with I.audited(boundary):
                try:
                    path.read_text()
                except I.Violation:
                    pass
            self.assertEqual(boundary.violations, {str(path)})


class ContractInvariants(unittest.TestCase):
    def test_central_behavior_limits(self):
        self.assertEqual(hard_lines.win_rate_limit("alfredo_holguin"), .35)
        self.assertEqual(hard_lines.win_rate_limit("qullamaggie"), .35)
        self.assertEqual(hard_lines.win_rate_limit("mark_minervini"), .55)
        self.assertEqual(hard_lines.win_rate_limit("evan_medeiros"), .78)
        self.assertEqual(hard_lines.limits_problems(.50, 16, 0), ["max_position", "max_open", "daily_entry_cap"])
        good = hard_lines.account_problems("evan_medeiros", 104, .75, {"2024": 52, "2025": 52}, 0.,
                                            years=("2024", "2025"))
        self.assertEqual(good, [])
        self.assertEqual(len(hard_lines.digest()), 64)

    def test_placebo_rank_has_no_effect_on_receipt_acceptance(self):
        identity = {"config": "example"}
        account = {"closed": 104, "win_rate": .35, "opened_by_year": {"2024": 52, "2025": 52},
                   "return": 0., "max_position": .30, "max_open": 15, "daily_cap": 3}
        receipt = {"identity": identity, "account": account}
        for ranked in (receipt, dict(receipt, placebo_rank=0.), dict(receipt, placebo_rank=1.)):
            self.assertEqual(list(I.evidence_problems("qullamaggie", ranked, identity, has_ledger=False)), [])
        account["win_rate"] = .36
        self.assertEqual(list(I.evidence_problems("qullamaggie", receipt, identity, has_ledger=False)), ["win_rate"])

    def test_active_values_are_compared_to_effective_rules(self):
        p = {"mechanisms": [{"id": "cap", "status": "active", "params": {"rule_opts.max_position": .30}}]}
        cfg = {"rule_opts": {"max_position": .30}}
        self.assertEqual(list(I.active_problems(p, cfg, {"max_position": .30}, {})), [])
        self.assertIn("effective 0.5", next(I.active_problems(p, cfg, {"max_position": .50}, {})))

    def test_market_profile_matches_the_effective_config_only_in_its_market(self):
        prof = {"mechanisms": [{
            "id": "ranking", "status": "active",
            "params": {"priority": "pref", "pref_model": "v5_preference.json", "pref_min": 0.},
            "market_params": {"hk": {"priority": "rs"}},
        }]}
        local = {"priority": "rs", "pref_model": None, "pref_min": None}
        self.assertEqual(list(I.active_problems(prof, local, {}, {}, market="hk")), [])
        self.assertTrue(list(I.active_problems(prof, local, {}, {}, market="us")))
        leaked = dict(local, pref_min=.1)
        self.assertTrue(any("pref_min" in p for p in I.active_problems(prof, leaked, {}, {}, market="hk")))

    def test_registered_gate_uses_the_running_rule_schema_defaults(self):
        registered = SimpleNamespace(id="fixture", trader="", board_run=None, instrument="stock",
                                     profile={"mechanisms": [], "scoring": {}}, load=lambda: (None, {}))
        samples = {"us": {"days": [None] * 273}}

        def active_issues(rules):
            replay = dict(rules=asdict(rules), capital_rules=rules,
                          events=[[('US.A', 1, 'close', 100.)]], peak=0, weight=0)
            with patch.object(I, "strategy_replay", return_value=replay), patch.object(I, "compare_prefix"), \
                    patch.object(I, "same_day"):
                issues = list(I.check_registered(registered, "us", {}, "code", "data", samples, set(), {}))
            self.assertIn("real_evidence", {issue.check for issue in issues})
            return [issue.detail for issue in issues if issue.check == "active_config"]

        for rules in (system.WorkflowRules(), system.AccountRules()):
            with self.subTest(schema=type(rules).__name__):
                self.assertEqual(active_issues(rules), [])
                self.assertEqual(active_issues(replace(rules, joint_confirm_days=2)),
                                 ["Rules.joint_confirm_days: effective override has no active mechanism"])

    def test_bounded_fit_catches_truncation_after_adjustment(self):
        from studies.trader_replication import panels, systems

        fit = systems.get("martin_luk").study.fit
        I.verify_bounded_fit(fit)
        load = panels.load

        def slice_after_adjustment(market, upto=None, mode=None, *, bounded=False):
            return load(market, upto, mode)

        with patch.object(panels, "load", side_effect=slice_after_adjustment):
            with self.assertRaisesRegex(I.Violation, "future corporate action changed the fitted model"):
                I.verify_bounded_fit(fit)

    def test_fit_dates_and_hindsight(self):
        I.verify_fit_boundary()
        model = {"fit": {"start": "2024-01-02", "end": "2025-12-31", "panel_last_day": "2025-12-31",
                         "data": "sha", "trades": ["training-only"]}}
        self.assertEqual(list(I.fit_problems(model, {"tickets": False, "dates": False})), [])
        model["fit"]["panel_last_day"] = "2026-01-02"
        issues = list(I.fit_problems(model, {"tickets": True, "dates": False}))
        self.assertEqual(len(issues), 2)

    def test_quote_preference_uses_the_onboard_contract(self):
        model = preference.QuotePreference(liquidity=("turnover", 1e6)).build([
            {"name": "adr", "low": 4., "high": 12., "source": "RULES_CN.md §1"},
        ])
        hints = {"tickets": False, "dates": False}
        self.assertEqual(list(I.fit_problems(model, hints)), [])
        self.assertEqual(list(I.fit_problems(model, dict(hints, dates=True))), ["hindsight ticket/date hints"])
        for keys, value, expected in (
            (("declaration", "fitted"), 0, "declaration.fitted"),
            (("unimodal",), 1, "unimodal === true"),
            (("features", "adr", "source"), " ", "source string"),
            (("features", "adr", "cuts"), [12., 4.], "cuts are not sorted"),
            (("features", "adr", "cuts"), [4., float("nan")], "strict finite JSON"),
            (("features", "adr", "weights"), [1., 0., 1.], "weights are not unimodal"),
            (("liquidity",), ["missing", 1.], "invalid liquidity"),
        ):
            with self.subTest(keys=keys, value=value):
                bad = deepcopy(model)
                node = bad
                for key in keys[:-1]:
                    node = node[key]
                node[keys[-1]] = value
                self.assertTrue(any(expected in problem for problem in I.fit_problems(bad, hints)))
        with patch.object(preference, "score", side_effect=ValueError("invalid model")):
            self.assertIn("preference.score() failed on model", next(I.fit_problems(model, hints)))

    def test_empirical_model_validates_coefficients_knots_cuts_and_size(self):
        x = np.arange(30., dtype=float)[:, None]
        pos = x[:, 0] % 3 == 0
        meta = dict(start="2024-01-02", end="2025-12-31", panel_last_day="2025-12-31",
                    data="a" * 64, trades=["known"], bounded=True)
        rank = preference.RankLogisticPreference(n_knots=5, nb_features=("close",)).fit(x, pos, ["close"])
        rank["fit"] = meta
        nb = preference.UnimodalPreference().fit(x, pos, ["close"])
        nb.update(mode="unimodal_nb", fit=meta)
        hints = {"tickets": False, "dates": False}
        for model in (rank, nb):
            self.assertEqual(list(I.fit_problems(model, hints)), [])
            self.assertTrue(any("size" in p for p in I.fit_problems(dict(model, note="x" * 50_000), hints)))
            self.assertTrue(any("size" in p for p in I.fit_problems(model, hints, size_bytes=50_000)))

        for keys, value, expected in (
            (("params", 0), float("inf"), "strict finite JSON"),
            (("params", 0), "bad", "finite numbers"),
            (("rank_features", "close", "knots", 0), 100., "strictly increasing"),
            (("rank_features", "close", "ranks", 0), 1., "non-decreasing"),
            (("nb_overrides", "close", "cuts", 0), 100., "cuts are not sorted"),
            (("fit", "bounded"), False, "bounded === true"),
        ):
            with self.subTest(keys=keys):
                bad = deepcopy(rank)
                node = bad
                for key in keys[:-1]:
                    node = node[key]
                node[keys[-1]] = value
                self.assertTrue(any(expected in p for p in I.fit_problems(bad, hints)))

    def test_registered_preference_model_must_stay_inside_reports(self):
        model = preference.QuotePreference().build([
            {"name": "adr", "low": 4., "high": 12., "source": "RULES_CN.md §1"},
        ])
        rules = I.micro_rules()
        replay = dict(rules=asdict(rules), capital_rules=rules,
                      events=[[('US.A', 1, 'close', 100.)]], peak=0, weight=0)
        samples = {"us": {"days": [None] * 273}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            reports = root / "trader" / "reports"
            reports.mkdir(parents=True)
            outside = root / "outside.json"
            outside.write_text(json.dumps(model))
            (reports / "model.json").write_text(json.dumps(model))
            (reports / "null.json").write_text("null")
            (reports / "symlink.json").symlink_to(outside)
            for filename, expected in (("model.json", []), ("null.json", [("causal_red", "fit")]),
                                       ("symlink.json", [("arch_red", "pref_model_path")]),
                                       ("../../outside.json", [("arch_red", "pref_model_path")])):
                with self.subTest(filename=filename), patch.object(I, "strategy_replay", return_value=replay), \
                        patch.object(I, "compare_prefix"), patch.object(I, "same_day"):
                    registered = SimpleNamespace(id="fixture", trader="", board_run=None, instrument="stock",
                                                 profile={"mechanisms": [], "scoring": {}},
                                                 load=lambda: (SimpleNamespace(reports=reports), {"pref_model": filename}))
                    issues = list(I.check_registered(registered, "us", {}, "code", "data", samples, set(), {}))
                    self.assertEqual([(i.category, i.check) for i in issues if i.check in ("fit", "pref_model_path")],
                                     expected)

    def test_twin_fit_ignores_corporate_actions_after_cutoff(self):
        from studies.trader_replication import twin_kit

        I.verify_twin_bounded_fit()
        load_panel = twin_kit.panel

        def adjust_before_cutting(*args, **kwargs):
            with patch.object(twin_kit, "_BOUNDED_FIT", False):
                return load_panel(*args, **kwargs)

        with patch.object(twin_kit, "panel", side_effect=adjust_before_cutting):
            with self.assertRaisesRegex(I.Violation, "future corporate action changed the fitted model"):
                I.verify_twin_bounded_fit()

    def test_funnel_conservation_from_real_measure(self):
        px = I.micro_panel()
        rules = I.micro_rules()
        curve, dates, trades, _, _ = I.replay(px, {}, rules, [[], [], [], []])
        panel = {"days": dates, "codes": px["codes"], "close": px["close"], "open": px["open"]}
        record = {"curve": {"days": dates, "equity": curve}, "trades": trades}
        report = funnel.measure(panel, record, rules, {}, [
            {"key": "leg1", "code": "US.A", "first": 1, "peak": 3, "top": 130., "gain": .30},
        ])
        self.assertEqual(list(I.funnel_problems(report, ["leg1"])), [])
        report["total"]["layers"]["L6"] += 1
        self.assertIn("funnel first-failure layers do not conserve the denominator",
                      I.funnel_problems(report, ["leg1"]))


class ReviewP3B2AInvariants(unittest.TestCase):
    """P3B-2a R1: a ledger's HK / A-share rows count for those markets; nested running rules are compared leaf by
    leaf."""
    HEADER = 'id,ticker,side,entry_date,window_lo,window_hi,precision,setup,trigger,stop_pct,outcome,r_multiple,source,note\n'

    def test_empty_cn_roster_renders_official_and_provisional(self):
        import subprocess
        from studies.trader_screens import board

        tracked = set(subprocess.check_output(['git', 'ls-files', '-z'], cwd=I.ROOT, text=True).split('\0'))
        with patch.object(board, 'render', wraps=board.render) as render:
            issues = list(I.runtime_checks(tracked, names=set(), markets=('cn',)))
        self.assertEqual(issues, [])
        results = [c.args[0][0] for c in render.call_args_list]
        self.assertEqual([(r['market'], bool(r.get('provisional')), r['traders']) for r in results],
                         [('cn', False, []), ('cn', True, [])])

    def test_dated_ledger_by_the_rows_own_market(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'trades.csv'
            path.write_text(self.HEADER + 'A46,09992,long,2025-03-14,2025-03-14,2025-03-17,chart,vcp,,,win,,src,HK\n'
                            'A01,AAPL,long,,2025-02-03,2025-02-07,window,breakout,,,win,,src,\n'
                            'A02,600000,long,2023-05-04,2023-05-04,2023-05-04,exact,breakout,,,win,,src,\n', encoding='utf-8')
            self.assertTrue(I.dated_ledger_in(path, 'hk'))
            self.assertFalse(I.dated_ledger_in(path, 'us'))      # its only US row is a window, not dated
            self.assertFalse(I.dated_ledger_in(path, 'cn'))      # dated, but before the selection period
            with path.open('a', encoding='utf-8') as fh:
                fh.write('A03,600000,long,2024-05-06,2024-05-06,2024-05-06,exact,breakout,,,win,,src,\n')
            self.assertTrue(I.dated_ledger_in(path, 'cn'))
            path.write_text('ticker,market,precision,entry_date\n09992,us,exact,2025-01-02\n', encoding='utf-8')
            self.assertTrue(I.dated_ledger_in(path, 'hk'))
            self.assertFalse(I.dated_ledger_in(path, 'us'))
            self.assertFalse(I.dated_ledger_in(None, 'hk'))
        clement = I.ROOT / 'studies/clement_ang/notes/trades.csv'
        self.assertTrue(I.dated_ledger_in(clement, 'hk'))        # his 2025 POP MART (09992) trades

    def test_nested_running_rules_are_compared_leaf_by_leaf(self):
        profile = dict(mechanisms=[dict(id='release', layer='sizing', status='active',
                                        params={'rule_opts.release.haircut': .5, 'rule_opts.exposure.trial_gross': 1.4})])
        config = {'rule_opts': {'release': {'haircut': .5}, 'exposure': {'trial_gross': 1.4}}}
        good = dict(release={'haircut': .5}, exposure={'trial_gross': 1.4})
        self.assertEqual(list(I.active_problems(profile, config, good, {'release': {}, 'exposure': {}})), [])
        bad = dict(release={'haircut': 0.0}, exposure={'trial_gross': 1.0})
        problems = list(I.active_problems(profile, config, bad, {'release': {}, 'exposure': {}}))
        self.assertTrue(any('rule_opts.release.haircut' in p and '0.0' in p for p in problems), problems)
        self.assertTrue(any('rule_opts.exposure.trial_gross' in p for p in problems), problems)
        missing = list(I.active_problems(profile, config, dict(release={}, exposure={}), {'release': {}, 'exposure': {}}))
        self.assertTrue(any('effective None' in p for p in missing), missing)
        self.assertEqual(len(list(I.active_problems(profile, config, {}, {}))), 2)
