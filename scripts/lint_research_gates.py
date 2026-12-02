#!/usr/bin/env python3
"""Mechanical research-gate & anti-leakage lint (G1-G5).

Encodes recurring failure classes proven by independent Codex blind reviews and
postmortems (V11 double-check, Carbon-Proto, Evo-V1, Trader-Base V2 R1) so new
research code and validation artifacts cannot repeat them:

    G1  OOF & cliff gate inclusion:
        - AST: functions computing `perm_oos` / `oos_perm` alongside `all_passed`
          / `passed_all` must include the OOS permutation inside the overall pass
          expression; plateau functions computing `no_cliff` must include it in
          the aggregate `passed` verdict.
        - JSON: validation result JSONs must not mark `all_passed: true` when
          `perm_oos.passed` is false, `perm_oos.p_value >= 0.05`, or
          `plateau.no_cliff` is false.
    G2  Independent OHLC perturbation:
        - AST: `future_bar` / `perturb` / `invariance` checks must not scale
          both `"open"` and `"close"` with the same multiplier variable (which
          leaves same-day `C > O` lookahead undetected at 0.0 diff).
    G3  Deterministic seeds & cutoff-scoped ledger reads:
        - G3a: ban built-in `hash(...)` in `studies/` (process-randomized); use
          `hashlib.sha256` or `zlib.crc32`.
        - G3b: non-test functions reading `trades*.csv` via `csv.reader` /
          `csv.DictReader` (outside `ledger.py`) must enforce a date cutoff /
          sealed-holdout guard in the same function before exposing tickers.
    G4  Report-vs-JSON truth & Codex blind-review gate (`--artifacts`):
        - Markdown reports must not make unqualified victory claims when paired
          JSONs have `core_proposition_verified: false` or `all_passed: false`.
        - Run directories containing `codex_blind_review_*.md` whose latest
          round verdict is `不通过` / `FAIL` or contains unresolved `[MANDATORY]`
          items fail the artifact gate.
    G5  True rolling SMA update:
        - AST: block exponential proxy `(1/N)*x + ((N-1)/N)*prev` assigned to
          `sma*` / `s50*` variables masquerading as rolling SMA.

Usage:
    python3 scripts/lint_research_gates.py [--staged] [--root DIR] [--artifacts DIR] [--json]
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEBT_FILE = ROOT / "scripts" / "research_gates_debt.json"
SCAN_ROOTS = ("studies",)
IGNORED_PARTS = {".git", "__pycache__", ".venv", "archive"}

CUTOFF_GUARD_TOKENS = (
    "cutoff",
    "selection_end",
    "2025-12-31",
    "assert_sealed_holdout",
    "trader_sealed_holdout",
    "window_hi",
    "end_date",
    "panel_end",
)

VICTORY_PATTERNS = (
    re.compile(r"反银弹验证成立"),
    re.compile(r"核心命题成立"),
    re.compile(r"全部门禁通过"),
    re.compile(r"全过所有门禁"),
    re.compile(r"一次过齐全部门禁"),
)
NEGATION_TOKENS = ("未", "不", "假", "失败", "FAIL", "false", "False", "驳回", "撤回")
FAST_PREFILTER = re.compile(
    r"perm_oos|oos_perm|no_cliff|future_bar|perturb|invariance|\bhash\(|trades[^\s'\"]*\.csv|\b(?:sma|s)\d+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    message: str
    fix: str
    symbol: str = ""

    @property
    def key(self) -> str:
        return f"{self.rule}:{self.path}:{self.symbol}" if self.symbol else f"{self.rule}:{self.path}:{self.line}"

    def format(self) -> str:
        return f"[{self.rule}] {self.path}:{self.line}: {self.message} -> {self.fix}"


def _names_in(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            names.add(sub.attr)
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            names.add(sub.value)
    return names


def _is_test_path(rel: str) -> bool:
    parts = Path(rel).parts
    name = Path(rel).name
    return "tests" in parts or name.startswith("test_")


def _iter_python_files(root: Path, staged: bool) -> list[tuple[str, str]]:
    if staged:
        out = subprocess.check_output(
            ["git", "-C", str(root), "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            text=True,
        )
        rels = [ln.strip() for ln in out.splitlines() if ln.strip().endswith(".py")]
        items: list[tuple[str, str]] = []
        for rel in rels:
            if rel.partition("/")[0] not in SCAN_ROOTS:
                continue
            blob = subprocess.check_output(
                ["git", "-C", str(root), "show", f":{rel}"],
                text=True,
                errors="replace",
            )
            items.append((rel, blob))
        return items

    items = []
    for top in SCAN_ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel_parts = path.relative_to(root).parts
            if any(part in IGNORED_PARTS for part in rel_parts):
                continue
            rel = path.relative_to(root).as_posix()
            items.append((rel, path.read_text(encoding="utf-8", errors="replace")))
    return items


def _check_G1_ast(rel: str, tree: ast.AST) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fn_names = _names_in(node)

        # G1a: function computes perm_oos/oos_perm and assigns all_passed/passed_all
        oof_keys = fn_names & {"perm_oos", "oos_perm"}
        if oof_keys:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assign):
                    targets = {t.id for t in sub.targets if isinstance(t, ast.Name)}
                    if targets & {"all_passed", "passed_all"}:
                        rhs_names = _names_in(sub.value)
                        if not (rhs_names & oof_keys):
                            findings.append(Finding(
                                rule="G1",
                                path=rel,
                                line=sub.lineno,
                                message=(
                                    f"function {node.name}() computes {sorted(oof_keys)} "
                                    f"but excludes it from {sorted(targets & {'all_passed', 'passed_all'})}"
                                ),
                                fix=(
                                    "把纯样本外置换 perm_oos['passed'] 纳入 all_passed，"
                                    "不要仅用含训练期的全段置换代替样本外验收"
                                ),
                                symbol=node.name,
                            ))
                elif isinstance(sub, ast.Dict):
                    for k, v in zip(sub.keys, sub.values):
                        if isinstance(k, ast.Constant) and k.value in ("all_passed", "passed_all") and v is not None:
                            if not isinstance(v, ast.Name) and not (_names_in(v) & oof_keys):
                                findings.append(Finding(
                                    rule="G1",
                                    path=rel,
                                    line=k.lineno,
                                    message=(
                                        f"function {node.name}() computes {sorted(oof_keys)} "
                                        f"but dict key {k.value!r} excludes it"
                                    ),
                                    fix="在 all_passed / passed_all 表达式中强制包含 perm_oos['passed']",
                                    symbol=node.name,
                                ))

        # G1b: plateau function defines no_cliff inside loop but drops it from aggregate passed
        if "no_cliff" in fn_names and ("plateau" in node.name.lower() or "pass_rate" in fn_names):
            ret_dicts = [
                sub.value
                for sub in ast.walk(node)
                if isinstance(sub, ast.Return) and sub.value is not None
            ]
            for rv in ret_dicts:
                if isinstance(rv, ast.Call) and isinstance(rv.func, ast.Name) and rv.func.id == "dict":
                    for kw in rv.keywords:
                        if kw.arg == "passed" and not (_names_in(kw.value) & {"no_cliff", "all_no_cliff", "cliff_ok"}):
                            findings.append(Finding(
                                rule="G1",
                                path=rel,
                                line=kw.lineno,
                                message=f"function {node.name}() defines no_cliff but return dict(passed=...) ignores it",
                                fix="在整体 passed 判据中同时要求 no_cliff / all_no_cliff（不能只看 pass_rate >= 0.75）",
                                symbol=node.name,
                            ))
                elif isinstance(rv, ast.Dict):
                    for k, v in zip(rv.keys, rv.values):
                        if (
                            isinstance(k, ast.Constant)
                            and k.value == "passed"
                            and v is not None
                            and not (_names_in(v) & {"no_cliff", "all_no_cliff", "cliff_ok"})
                        ):
                            findings.append(Finding(
                                rule="G1",
                                path=rel,
                                line=k.lineno,
                                message=f"function {node.name}() defines no_cliff but returned 'passed' ignores it",
                                fix="在整体 passed 判据中同时要求 no_cliff / all_no_cliff（不能只看 pass_rate >= 0.75）",
                                symbol=node.name,
                            ))
    return findings


def _check_G2_ast(rel: str, tree: ast.AST) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        lname = node.name.lower()
        if not any(tok in lname for tok in ("future_bar", "perturb", "invariance")):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.For):
                continue
            if not isinstance(sub.iter, (ast.Tuple, ast.List)):
                continue
            elems = {
                e.value.lower()
                for e in sub.iter.elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
            if {"open", "close"} <= elems:
                # Check whether loop body multiplies by an outer (non-loop-local RNG) variable
                has_mul = any(
                    isinstance(n, (ast.Mult,))
                    for n in ast.walk(sub)
                )
                has_rng_inside = any(
                    isinstance(n, ast.Attribute) and n.attr in ("uniform", "normal", "random", "choice", "integers")
                    for n in ast.walk(sub)
                )
                if has_mul and not has_rng_inside:
                    findings.append(Finding(
                        rule="G2",
                        path=rel,
                        line=sub.lineno,
                        message=(
                            f"function {node.name}() scales both 'open' and 'close' in one loop "
                            "with the same multiplier (preserves C > O intraday lookahead)"
                        ),
                        fix=(
                            "必须用独立随机倍数/涨跌方向分别扰动 open 与 close（确保 C > O 翻转），"
                            "并配套 C > O 负控制单测验证必红"
                        ),
                        symbol=node.name,
                    ))
    return findings


def _check_G3_ast(rel: str, tree: ast.AST) -> list[Finding]:
    findings: list[Finding] = []
    if _is_test_path(rel):
        return findings

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # G3a: built-in hash(...) outside __hash__
            if node.name != "__hash__":
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Name)
                        and sub.func.id == "hash"
                    ):
                        findings.append(Finding(
                            rule="G3a",
                            path=rel,
                            line=sub.lineno,
                            message=f"non-deterministic built-in hash() call inside {node.name}()",
                            fix="进程间 hash() 随机化不可复现；改用 hashlib.sha256(...).digest() 或 zlib.crc32(...) 派生种子",
                            symbol=node.name,
                        ))

            # G3b: direct csv reading of trades*.csv without cutoff / holdout guard
            if Path(rel).name != "ledger.py":
                fn_src_names = {n.lower() for n in _names_in(node)}
                reads_trades = any("trades" in s and ".csv" in s for s in fn_src_names)
                uses_csv_reader = bool(fn_src_names & {"dictreader", "reader"})
                if reads_trades and uses_csv_reader:
                    has_cutoff = any(tok in s for s in fn_src_names for tok in CUTOFF_GUARD_TOKENS)
                    if not has_cutoff:
                        findings.append(Finding(
                            rule="G3b",
                            path=rel,
                            line=node.lineno,
                            message=f"function {node.name}() parses trades*.csv directly without a cutoff/holdout guard",
                            fix="改经受控台账加载层传入 cutoff <= 2025-12-31（如 ledger.load(..., end=cutoff)），严禁扫描 2026 封印台账",
                            symbol=node.name,
                        ))
    return findings


def _is_inv_n(node: ast.AST) -> float | None:
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.left, ast.Constant)
        and isinstance(node.right, ast.Constant)
        and isinstance(node.left.value, (int, float))
        and isinstance(node.right.value, (int, float))
        and node.right.value >= 10
    ):
        return float(node.left.value) / float(node.right.value)
    return None


def _check_G5_ast(rel: str, tree: ast.AST) -> list[Finding]:
    findings: list[Finding] = []
    sma_re = re.compile(r"^(?:sma|s)\d+.*$", re.IGNORECASE)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        tgt = node.targets[0]
        if not isinstance(tgt, ast.Name) or not sma_re.match(tgt.id):
            continue
        # Catch `(1.0 / N) * cl + ((N - 1.0) / N) * prev` assigned to sma/s50 variable
        for sub in ast.walk(node.value):
            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Add):
                if (
                    isinstance(sub.left, ast.BinOp)
                    and isinstance(sub.left.op, ast.Mult)
                    and isinstance(sub.right, ast.BinOp)
                    and isinstance(sub.right.op, ast.Mult)
                ):
                    w1 = _is_inv_n(sub.left.left) or _is_inv_n(sub.left.right)
                    w2 = _is_inv_n(sub.right.left) or _is_inv_n(sub.right.right)
                    if w1 is not None and w2 is not None and abs((w1 + w2) - 1.0) < 1e-9 and min(w1, w2) <= 0.11:
                        findings.append(Finding(
                            rule="G5",
                            path=rel,
                            line=node.lineno,
                            message=f"SMA variable {tgt.id!r} uses exponential proxy ({w1:.4f}*x + {w2:.4f}*prev) instead of true rolling SMA",
                            fix="SMA 必须按真滚动窗口更新 sma_prev + (close - close_lag_N) / N 或直接用滚动均值，不要写成近似 EMA",
                        ))
                        break
    return findings


def lint_python_source(rel: str, source: str) -> list[Finding]:
    if not FAST_PREFILTER.search(source):
        return []
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError:
        return []
    out: list[Finding] = []
    out.extend(_check_G1_ast(rel, tree))
    out.extend(_check_G2_ast(rel, tree))
    out.extend(_check_G3_ast(rel, tree))
    out.extend(_check_G5_ast(rel, tree))
    return out


def lint_result_json(path: Path, data: object) -> list[Finding]:
    findings: list[Finding] = []
    rel = str(path)

    def _walk(obj: object, ctx_key: str = "") -> None:
        if isinstance(obj, dict):
            pass_key = next(
                (k for k in ("all_passed", "passed_all", "all_gates_passed") if obj.get(k) is True),
                None,
            )
            if pass_key is not None:
                # Check any OOS permutation sub-dict (`perm_oos`, `oos_perm`, `permutation_*_oos*`)
                nested = obj.get("gates") if isinstance(obj.get("gates"), dict) else {}
                search_space = {**nested, **obj}
                for k, val in search_space.items():
                    lk = str(k).lower()
                    if isinstance(val, dict) and "perm" in lk and "oos" in lk:
                        p_ok = val.get("passed")
                        p_val = val.get("p_value")
                        if p_ok is False or (isinstance(p_val, (int, float)) and p_val >= 0.05):
                            findings.append(Finding(
                                rule="G1",
                                path=rel,
                                line=1,
                                message=(
                                    f"{ctx_key or 'record'} marks {pass_key}=True while "
                                    f"{k} failed (passed={p_ok}, p_value={p_val})"
                                ),
                                fix="纯样本外置换未过 p < 0.05 时，总门禁字段必须为 False",
                            ))
                    if isinstance(val, dict) and "plateau" in lk and val.get("no_cliff") is False:
                        findings.append(Finding(
                            rule="G1",
                            path=rel,
                            line=1,
                            message=f"{ctx_key or 'record'} marks {pass_key}=True while {k}.no_cliff is False",
                            fix="高原检查出现断崖时，overall passed 与总门禁必须为 False",
                        ))
            for k, v in obj.items():
                if isinstance(v, (dict, list)):
                    _walk(v, f"{ctx_key}.{k}" if ctx_key else str(k))
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{ctx_key}[{idx}]")

    _walk(data)
    return findings


def _has_false_key(obj: object, target_key: str) -> bool:
    if isinstance(obj, dict):
        if obj.get(target_key) is False:
            return True
        return any(_has_false_key(v, target_key) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_false_key(v, target_key) for v in obj)
    return False


def _latest_codex_review(artifacts_dir: Path) -> Path | None:
    candidates = sorted(
        list(artifacts_dir.glob("codex_blind_review*.md"))
        + list((artifacts_dir / "runs").glob("codex_blind_review*.md") if (artifacts_dir / "runs").is_dir() else [])
    )
    return candidates[-1] if candidates else None


def lint_artifacts_dir(artifacts_dir: Path) -> list[Finding]:
    findings: list[Finding] = []
    if not artifacts_dir.is_dir():
        return findings

    json_files = sorted(artifacts_dir.rglob("*results*.json"))
    any_core_false = False
    for jf in json_files:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        findings.extend(lint_result_json(jf, data))
        if _has_false_key(data, "core_proposition_verified"):
            any_core_false = True

    # G4a: Check markdown reports against JSON core_proposition_verified=False
    if any_core_false:
        for md in sorted(artifacts_dir.glob("*.md")):
            if md.name.upper().startswith("CHARTER"):
                continue
            lines = md.read_text(encoding="utf-8", errors="replace").splitlines()
            for lineno, line in enumerate(lines, 1):
                for pat in VICTORY_PATTERNS:
                    m = pat.search(line)
                    if m:
                        window = line[max(0, m.start() - 16) : m.end() + 16]
                        if not any(tok in window for tok in NEGATION_TOKENS):
                            findings.append(Finding(
                                rule="G4",
                                path=str(md),
                                line=lineno,
                                message=f"report claims {pat.pattern!r} while result JSON has core_proposition_verified=False",
                                fix="报告结论必须由结果 JSON 自动对齐；JSON 未通过时禁止写“验证成立 / 全部门禁通过”",
                            ))

    # G4b: Check latest Codex blind review verdict
    latest_review = _latest_codex_review(artifacts_dir)
    if latest_review is not None:
        text = latest_review.read_text(encoding="utf-8", errors="replace")
        head = "\n".join(text.splitlines()[:5])
        failed = ("不通过" in head) or ("FAIL" in head.upper()) or ("[MANDATORY]" in text)
        if failed:
            mandatory_cnt = text.count("[MANDATORY]")
            findings.append(Finding(
                rule="G4",
                path=str(latest_review),
                line=1,
                message=f"latest Codex blind review has unresolved blockers (mandatory_count={mandatory_cnt})",
                fix="必须逐项修复全部 [MANDATORY] 硬伤并通过下一轮独立 Codex Astra 盲审后方可宣称完成",
            ))
    return findings


def load_debt(path: Path = DEBT_FILE) -> set[str]:
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    return set(data.get("keys", []))


def run_lint(
    root: Path = ROOT,
    *,
    staged: bool = False,
    artifacts: Path | None = None,
    debt: set[str] | None = None,
) -> list[Finding]:
    known = load_debt(root / "scripts" / "research_gates_debt.json") if debt is None else set(debt)
    findings: list[Finding] = []
    for rel, src in _iter_python_files(root, staged=staged):
        for f in lint_python_source(rel, src):
            if f.key not in known:
                findings.append(f)
    if artifacts is not None:
        findings.extend(lint_artifacts_dir(artifacts))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mechanical research-gate & anti-leakage lint (G1-G5).")
    parser.add_argument("--staged", action="store_true", help="Scan staged Python changes only.")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository or worktree root to scan.")
    parser.add_argument("--artifacts", type=Path, default=None, help="Artifacts directory to audit (JSONs, reports, Codex reviews).")
    parser.add_argument("--no-debt", action="store_true", help="Ignore historical debt baseline and report every finding.")
    parser.add_argument("--json", action="store_true", help="Output findings as JSON.")
    args = parser.parse_args(argv)

    debt = set() if args.no_debt else None
    findings = run_lint(args.root, staged=args.staged, artifacts=args.artifacts, debt=debt)
    if args.json:
        print(json.dumps([asdict(f) for f in findings], ensure_ascii=False, indent=2))
    else:
        for f in findings:
            print(f.format())
        if not findings:
            print("lint_research_gates: OK (0 findings outside debt)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
