"""Guard tests for scripts/lint_research_gates.py (G1-G5).

Proves two things:
1. The real repository (`studies/`) currently has zero G1-G5 violations.
2. Every rule G1-G5 catches its exact real past mistake (from V11 double-check,
   Carbon-Proto, Evo-V1, and Trader-Base V2 Codex blind review R1) and passes
   the fixed equivalent.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts import lint_research_gates as G

ROOT = Path(__file__).resolve().parents[2]


class TestResearchGatesLint(unittest.TestCase):
    def test_real_repo_has_zero_violations_outside_debt_and_debt_is_tight(self):
        raw = G.run_lint(ROOT, debt=set())
        debt = G.load_debt(ROOT / "scripts" / "research_gates_debt.json")
        unexpected = [f for f in raw if f.key not in debt]
        self.assertEqual(
            unexpected,
            [],
            msg="Unexpected research-gate lint violations in repo:\n"
            + "\n".join(f.format() for f in unexpected),
        )
        raw_keys = {f.key for f in raw}
        stale = sorted(debt - raw_keys)
        self.assertEqual(stale, [], msg=f"Remove fixed items from research_gates_debt.json: {stale}")

    def test_G1_catches_oof_permutation_excluded_from_all_passed(self):
        # Exact past mistake: verify.py:790,817 computed perm_oos but gated only on full-period perm
        buggy = """
def evaluate_strategy(panel, book, exe):
    perm = run_perm(panel, book, exe, start="2024-01-02", end="2025-12-31")
    perm_oos = run_perm(panel, book, exe, start="2025-01-02", end="2025-12-31")
    all_passed = bool(perm["passed"])
    return dict(perm=perm, perm_oos=perm_oos, all_passed=all_passed)
"""
        fixed = """
def evaluate_strategy(panel, book, exe):
    perm = run_perm(panel, book, exe, start="2024-01-02", end="2025-12-31")
    perm_oos = run_perm(panel, book, exe, start="2025-01-02", end="2025-12-31")
    all_passed = bool(perm["passed"] and perm_oos["passed"])
    return dict(perm=perm, perm_oos=perm_oos, all_passed=all_passed)
"""
        bad = G.lint_python_source("studies/demo/verify.py", buggy)
        self.assertTrue(any(f.rule == "G1" for f in bad), bad)
        self.assertEqual(G.lint_python_source("studies/demo/verify.py", fixed), [])

    def test_G1_catches_plateau_no_cliff_dropped_from_passed(self):
        # Exact past mistake: verify.py:503,550 checked no_cliff per-neighbor only
        buggy = """
def run_parameter_plateau_gate(neighbors):
    ok = 0
    for nb in neighbors:
        no_cliff = nb["ratio"] >= 0.70
        if no_cliff and nb["dd"] < 0.40:
            ok += 1
    pass_rate = ok / len(neighbors)
    return dict(pass_rate=pass_rate, passed=pass_rate >= 0.75)
"""
        fixed = """
def run_parameter_plateau_gate(neighbors):
    ok = 0
    all_no_cliff = True
    for nb in neighbors:
        no_cliff = nb["ratio"] >= 0.70
        all_no_cliff = all_no_cliff and no_cliff
        if no_cliff and nb["dd"] < 0.40:
            ok += 1
    pass_rate = ok / len(neighbors)
    return dict(pass_rate=pass_rate, no_cliff=all_no_cliff, passed=(pass_rate >= 0.75 and all_no_cliff))
"""
        bad = G.lint_python_source("studies/demo/verify.py", buggy)
        self.assertTrue(any(f.rule == "G1" for f in bad), bad)
        self.assertEqual(G.lint_python_source("studies/demo/verify.py", fixed), [])

    def test_G1_json_catches_all_passed_true_with_failed_perm_oos(self):
        payload = {
            "traders": {
                "martin_luk": {
                    "all_passed": True,
                    "perm_oos": {"passed": False, "p_value": 0.1753},
                }
            }
        }
        bad = G.lint_result_json(Path("runs/r1_results.json"), payload)
        self.assertTrue(any(f.rule == "G1" for f in bad), bad)

        payload["traders"]["martin_luk"]["all_passed"] = False
        self.assertEqual(G.lint_result_json(Path("runs/r1_results.json"), payload), [])

    def test_G2_catches_uniform_ohlc_scaling_preserving_c_gt_o(self):
        # Exact past mistake: verify.py:79-85 multiplied open/high/low/close by the same price_mult
        buggy = """
def check_future_bar_invariance(raw_panel, cut_idx, rng):
    price_mult = rng.uniform(0.35, 3.20, size=(10, 5))
    pert = {}
    for k in ("open", "high", "low", "close", "raw_close"):
        arr = raw_panel[k].copy()
        arr[cut_idx:] = arr[cut_idx:] * price_mult
        pert[k] = arr
    return pert
"""
        fixed = """
def check_future_bar_invariance(raw_panel, cut_idx, rng):
    pert = {}
    open_m = rng.uniform(0.5, 2.0, size=(10, 5))
    close_m = rng.uniform(0.5, 2.0, size=(10, 5))
    pert["open"] = raw_panel["open"] * open_m
    pert["close"] = raw_panel["close"] * close_m
    return pert
"""
        bad = G.lint_python_source("studies/demo/verify.py", buggy)
        self.assertTrue(any(f.rule == "G2" for f in bad), bad)
        self.assertEqual(G.lint_python_source("studies/demo/verify.py", fixed), [])

    def test_G3_catches_builtin_hash_and_unfiltered_trades_csv(self):
        # Exact past mistakes: colab_validate.py:279 hash(trader_id) & sandbox_lint.py:93 unfiltered trades.csv
        buggy_hash = """
def make_seed(trader_id):
    return 1000 + (hash(trader_id) % 10000)
"""
        fixed_hash = """
import hashlib
def make_seed(trader_id):
    return 1000 + (int.from_bytes(hashlib.sha256(trader_id.encode()).digest()[:4], "big") % 10000)
"""
        bad_h = G.lint_python_source("studies/demo/colab_validate.py", buggy_hash)
        self.assertTrue(any(f.rule == "G3a" for f in bad_h), bad_h)
        self.assertEqual(G.lint_python_source("studies/demo/colab_validate.py", fixed_hash), [])

        buggy_csv = """
import csv
def known_ledger_tickers(path):
    with open("studies/demo/notes/trades.csv") as f:
        return {r["ticker"] for r in csv.DictReader(f)}
"""
        fixed_csv = """
import csv
def known_ledger_tickers(path, cutoff="2025-12-31"):
    with open("studies/demo/notes/trades.csv") as f:
        return {r["ticker"] for r in csv.DictReader(f) if r["window_hi"] <= cutoff}
"""
        bad_c = G.lint_python_source("studies/demo/sandbox_lint.py", buggy_csv)
        self.assertTrue(any(f.rule == "G3b" for f in bad_c), bad_c)
        self.assertEqual(G.lint_python_source("studies/demo/sandbox_lint.py", fixed_csv), [])

    def test_G4_catches_report_json_contradiction_and_failed_codex_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            runs = d / "runs"
            runs.mkdir()
            (runs / "r1_results.json").write_text(
                json.dumps({"core_proposition_verified": False}), encoding="utf-8"
            )
            (d / "REPORT_CN.md").write_text(
                "# 报告\n反银弹验证成立，马丁和埃文一次过齐全部门禁。\n", encoding="utf-8"
            )
            (runs / "codex_blind_review_r1.md").write_text(
                "**审查结论：不通过。**\n1. [MANDATORY] 样本外置换失败。\n", encoding="utf-8"
            )
            bad = G.lint_artifacts_dir(d)
            g4 = [f for f in bad if f.rule == "G4"]
            self.assertGreaterEqual(len(g4), 2, bad)

            # Fix report wording + add passing R2 review
            (d / "REPORT_CN.md").write_text(
                "# 报告\n核心命题未通过（core_proposition_verified=false），已按 R2 修复重验。\n",
                encoding="utf-8",
            )
            (runs / "codex_blind_review_r2.md").write_text(
                "**审查结论：通过。**\n全部必修项已修复并通过复验。\n", encoding="utf-8"
            )
            self.assertEqual(G.lint_artifacts_dir(d), [])

    def test_G5_catches_ema_proxy_masquerading_as_sma50(self):
        # Exact past mistake: kernel.py:832 s50t = (1.0 / 50.0) * cl + (49.0 / 50.0) * s50p
        buggy = """
def update_trail(cl, s50p):
    s50t = (1.0 / 50.0) * cl + (49.0 / 50.0) * s50p
    return s50t
"""
        fixed = """
def update_trail(cl, s50p, c_lag50):
    s50t = s50p + (cl - c_lag50) / 50.0
    return s50t
"""
        bad = G.lint_python_source("studies/demo/kernel.py", buggy)
        self.assertTrue(any(f.rule == "G5" for f in bad), bad)
        self.assertEqual(G.lint_python_source("studies/demo/kernel.py", fixed), [])


if __name__ == "__main__":
    unittest.main()
