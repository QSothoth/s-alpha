"""Batch onboarding pipeline CLI for new pure-stock public traders on the unified base (skills/trader-replication v5.4).

One standard entry point covering the full lifecycle of a new trader:

    PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"
    $PY -m studies.trader_replication.onboard init <id> --name "Trader Name" --tier A|B-rule|C [--era 2024-26]
    $PY -m studies.trader_replication.onboard grade [<id> ... | --all] [--json]
    $PY -m studies.trader_replication.onboard fit <id> [--ablate] [--dry-run]
    $PY -m studies.trader_replication.onboard run <id> --stage select|final-frozen|final-live|prefix|audit|exposure
    $PY -m studies.trader_replication.onboard gate [<id> ... | --all] [--strict-behavior] [--json]
    $PY -m studies.trader_replication.onboard admit [<id> ... | --all] [--json]
    $PY -m studies.trader_replication.onboard batch <manifest.json> [--steps grade,admit] [--json]

All runs stay offline (no network fetches, no custody access) and single-process friendly for the 4 GB VPS.
"""
from __future__ import annotations

import argparse
import ast
from datetime import date
import json
import math
import os
from pathlib import Path
import re
import sys

import numpy as np

from . import ledger as L, preference as P, replicability as REP, systems as SY
from .contract import hard_lines, profile

ROOT = Path(__file__).resolve().parents[2]
VALID_ID = re.compile(r'^[a-z][a-z0-9_]{1,40}$')
MAX_PREF_BYTES = 50_000
MIN_FIT_POSITIVES_WARN = 15
ALLOWED_STOCK_TIERS = ('A', 'B-rule', 'C')


def _validate_id(trader_id: str) -> str:
    if not VALID_ID.fullmatch(trader_id):
        raise ValueError(f'invalid trader id {trader_id!r}: use lowercase letters, digits, underscores')
    return trader_id


def _today() -> str:
    return date.today().isoformat()


def _profile_template(trader_id: str, name: str, tier: str, era_id: str, era_period: list[str],
                      max_gross: float, max_open: int, max_position: float, style: str,
                      has_ledger: bool) -> dict:
    win_cap = hard_lines.win_rate_limit(trader_id)
    return {
        'trader': trader_id,
        'version': 'P0-v5-draft',
        'updated': _today(),
        'replicability_tier': tier,
        'note': f'{name}（{style}）统一纯正股底座初始建档；填写一手出处并通过 gate / admit 后再上看板。',
        'instrument': {
            'own': 'stock',
            'replicated_as': 'stock',
        },
        'eras': [
            {
                'id': era_id,
                'period': era_period,
                'summary': f'{name} 公开资料与复盘覆盖的主要代际（待按一手材料补充）。',
                'evidence': [
                    {'kind': 'quote', 'ref': f'studies/{trader_id}/notes/RULES_CN.md ①'},
                ],
            },
        ],
        'sources': {
            'quotes': f'studies/{trader_id}/notes/RULES_CN.md',
            'ledger': (
                {'path': f'studies/{trader_id}/notes/trades.csv', 'rows': 0, 'note': '待填入一手可核验台账'}
                if has_ledger else None
            ),
            'data': {'tag': 'trader-data-v1', 'pin': 'studies/trader_replication/DATA_PIN.json'},
        },
        'versions': {
            'board': f'{trader_id} v5（待验收，尚未登记）',
            'research_baseline': None,
            'fast_control': None,
        },
        'scoring': {
            'standard': 'v5.4 五维 Master 差距对照卡（skills/trader-replication/references/PLAYBOOK_CN.md）',
            'hard_lines': {
                'win_rate_max': win_cap,
                'entries_per_year_min': hard_lines.MIN_TRADES_PER_YEAR,
                'max_open': max_open,
                'max_position': max_position,
                'max_gross': max_gross,
            },
            'note': '胜率与集中度硬线对齐 contract/hard_lines.py；同池随机排位仅作诊断。',
        },
        'targets': {
            'win_rate': {'value': None, 'unknown': True, 'note': '待按公开出处填入'},
            'payoff': {'value': None, 'unknown': True, 'note': '待按公开出处填入'},
            'trades_per_year': {'value': None, 'unknown': True, 'note': '待按公开出处填入'},
            'max_gross': {
                'value': max_gross,
                'evidence': [{'kind': 'quote', 'ref': f'studies/{trader_id}/notes/RULES_CN.md ⑥'}],
            },
        },
        'mechanisms': [
            {
                'id': 'pool_liquidity',
                'layer': 'pool',
                'rule': '前一日 20 日均成交额 ≥ 2000 万美元、ADR ≥ 3%',
                'status': 'active',
                'evidence': [{'kind': 'quote', 'ref': f'studies/{trader_id}/notes/RULES_CN.md ①'}],
                'params': {'pool.turnover': 20_000_000.0, 'pool.adr': 3.0},
            },
            {
                'id': 'position_and_limits',
                'layer': 'sizing',
                'rule': f'单只 ≤ {max_position:.0%}、同时持仓 ≤ {max_open}、动态总敞口 ≤ {max_gross:.2f}x、每天开仓有上限',
                'status': 'active',
                'evidence': [{'kind': 'quote', 'ref': f'studies/{trader_id}/notes/RULES_CN.md ⑥'}],
                'params': {
                    'rule_opts.risk': 0.005,
                    'rule_opts.max_position': max_position,
                    'rule_opts.max_open': max_open,
                    'rule_opts.max_gross': max_gross,
                    'rule_opts.max_new_all': min(max_open, 4),
                    'rule_opts.max_new_long': min(max_open, 4),
                },
            },
        ],
        'unknowns': ['待列出公开资料未披露的环节'],
    }


def _chosen_template(trader_id: str, tier: str, era_id: str, max_gross: float,
                     max_open: int, max_position: float) -> dict:
    doc = {
        'trader': trader_id,
        'version': f'v5 draft (L{max_gross:g})',
        'era': era_id,
        'prereg': f'studies/{trader_id}/notes/PREREG_V5_CN.md',
        'selection': ['2024-01-02', '2025-12-31'],
        'diagnostic_start': '2024-01-02',
        'rounds': [],
        'chosen_config': {
            'pool': {'turnover': 20_000_000.0, 'adr': 3.0},
            'rule_opts': {
                'risk': 0.005,
                'max_position': max_position,
                'max_open': max_open,
                'max_gross': max_gross,
                'max_new_all': min(max_open, 4),
                'max_new_long': min(max_open, 4),
            },
        },
    }
    if tier == 'A':
        doc['fit'] = {
            'features': ['to20', 'adr', 'rs', 'dist_hi252', 'range10_adr', 'ret21'],
            'liquidity': ['to20', 20_000_000.0],
            'start': '2024-01-02',
            'end': '2025-12-31',
        }
    return doc


def _rules_template(trader_id: str, name: str, tier: str, style: str) -> str:
    return (
        f'# {name}（`{trader_id}`）公开规则卡片\n\n'
        f'> 分级：`Tier {tier}`｜流派：{style}｜工具：纯正股（日 K 统一底座）\n\n'
        '## ① 观察池与流动性\n- 待补充一手原话与出处。\n\n'
        '## ② 选股偏好与排序\n- 待补充（Tier A 用 `preference.UnimodalPreference` 拟合；Tier B-rule 可用 `preference.QuotePreference` 声明）。\n\n'
        '## ③ 形态与买点\n- 待补充日 K 因果触发方式（`RESTING` / `OPEN` / `EP_ORH` / `PRECLOSE`）。\n\n'
        '## ④ 止损规则\n- 待补充（引擎强制执行买入当天止损，禁止关闭）。\n\n'
        '## ⑤ 离场与分批\n- 待补充。\n\n'
        '## ⑥ 仓位、加码与呼吸式敞口\n- 待补充（开仓当下 0 越界；见 `exposure.py`）。\n\n'
        '## ⑦ 市况与反馈\n- 待补充（只用 `trader_data` 日 K 面板内置指数与自身账户反馈）。\n\n'
        '## ⑧ 空头（如有）\n- 待补充或注明“只做多”。\n'
    )


def _prereg_template(trader_id: str, name: str, tier: str) -> str:
    return (
        f'# {name}（`{trader_id}`）v5 统一纯正股底座预登记\n\n'
        f'- **日期**：{_today()}\n'
        f'- **准入分级**：`Tier {tier}`\n'
        '- **选择期**：`2024-01-02` 至 `2025-12-31`（前复权前硬截断 `FolderDataset(..., end="2025-12-31")`，零 2026 数据或公司行动）\n'
        '- **留出期**：`2026-01-02` 之后只在配置冻结后跑一次，并登记 `notes/HOLDOUT_LEDGER.jsonl`\n\n'
        '## 一、核心假设与消融计划\n'
        '- 每轮 ≤ 5 个候选，参数取整数或有原话出处的常见值，不做网格搜索。\n'
        '- 若启用偏好/ML 模型：必须做**同引擎单变量消融（偏好 ON vs OFF）**，且模型为 `< 50 KB` 仓库跟踪 JSON。\n\n'
        '## 二、选择与停止规则\n'
        '- 硬门禁：`python -m studies.trader_replication.onboard gate ' + trader_id + '` 架构红 0、因果红 0。\n'
        '- 行为红线对齐 `studies/trader_replication/contract/hard_lines.py`；同池随机排位仅作诊断，不作硬否决。\n'
    )


def _replicate_template(trader_id: str, name: str, tier: str) -> str:
    """A declarative study (scripts/lint_trader_base.py L1): the shared SetupStudy driven by reports/v5_chosen.json.
    TEMPLATE_STUB keeps admit() closed until the configuration is written and fitted."""
    cls_name = ''.join(part.capitalize() for part in trader_id.split('_'))
    ledger_line = "    ledger = root / 'notes' / 'trades.csv'\n" if tier == 'A' else "    ledger = None\n"
    return (
        f'"""{name} v5 digital twin on the unified pure-stock base: declarative only.\n\n'
        'Every decision is the shared SetupStudy driven by reports/v5_chosen.json (scripts/lint_trader_base.py L1).\n'
        'If the base cannot express him, ask the user first, then extend studies/trader_replication with a parameter\n'
        'or switch; never private strategy code here.\n'
        '"""\n'
        'from __future__ import annotations\n\n'
        'import sys\n'
        'from pathlib import Path\n\n'
        'from studies.trader_replication import study\n\n'
        'ROOT = Path(__file__).resolve().parents[2]\n'
        'TEMPLATE_STUB = True        # remove once reports/v5_chosen.json is configured and fitted\n\n\n'
        f'class {cls_name}(study.SetupStudy):\n'
        f'    id, name = {trader_id!r}, {name!r}\n'
        f'    root = ROOT / \'studies\' / {trader_id!r}\n'
        f'{ledger_line}'
        "    home = ('us',)\n\n\n"
        f'STUDY = {cls_name}()\n\n'
        "if __name__ == '__main__':\n"
        '    study.main(STUDY, sys.argv)\n'
    )


def _test_template(trader_id: str, tier: str) -> str:
    base = 'TwinChecks' if tier == 'A' else 'WaveBTwin'
    mod = 'v5_shared' if tier == 'A' else 'wave_b_shared'
    return (
        f'"""Standard v5 twin contract tests for {trader_id}."""\n'
        'import unittest\n\n'
        f'from studies.trader_replication.tests.{mod} import {base}\n\n\n'
        f'class Twin({base}, unittest.TestCase):\n'
        f'    trader = {trader_id!r}\n\n\n'
        'if __name__ == \'__main__\':\n'
        '    unittest.main()\n'
    )


def init_trader(trader_id: str, *, name: str, tier: str, era_id: str = '2024-26',
                era_start: str = '2024-01-01', era_end: str = '2026-12-31',
                max_gross: float = 1.5, max_open: int = 12, max_position: float = 0.25,
                style: str = '动量波段', root: Path = ROOT, force: bool = False) -> dict:
    """Scaffold a new pure-stock trader directory with schema-valid templates."""
    _validate_id(trader_id)
    if tier not in ALLOWED_STOCK_TIERS:
        raise ValueError(f'tier must be one of {ALLOWED_STOCK_TIERS}, got {tier!r}')
    if not 0 < max_position <= hard_lines.MAX_POSITION:
        raise ValueError(f'max_position {max_position} exceeds hard limit {hard_lines.MAX_POSITION}')
    if not 1 <= max_open <= hard_lines.MAX_OPEN:
        raise ValueError(f'max_open {max_open} exceeds hard limit {hard_lines.MAX_OPEN}')
    if max_gross <= 0:
        raise ValueError(f'max_gross must be positive, got {max_gross}')

    root_real = Path(root).resolve()
    rel_files = {
        ('notes', 'TRADER_PROFILE.json'): json.dumps(
            _profile_template(trader_id, name, tier, era_id, [era_start, era_end],
                              max_gross, max_open, max_position, style, has_ledger=(tier == 'A')),
            indent=1, ensure_ascii=False,
        ) + '\n',
        ('notes', 'RULES_CN.md'): _rules_template(trader_id, name, tier, style),
        ('notes', 'PREREG_V5_CN.md'): _prereg_template(trader_id, name, tier),
        ('reports', 'v5_chosen.json'): json.dumps(
            _chosen_template(trader_id, tier, era_id, max_gross, max_open, max_position),
            indent=1, ensure_ascii=False,
        ) + '\n',
        ('replicate.py',): _replicate_template(trader_id, name, tier),
        ('tests', f'test_v5_{trader_id}.py'): _test_template(trader_id, tier),
    }
    files = {P.safe_subpath(root, 'studies', trader_id, *rel): content for rel, content in rel_files.items()}
    base = P.safe_subpath(root, 'studies', trader_id)
    existing = [str(p.relative_to(root_real)) for p in files if p.exists()]
    if existing and not force:
        raise FileExistsError(f'refusing to overwrite existing files (use --force): {existing}')
    created = []
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        created.append(path.relative_to(root_real).as_posix())
    # Verify the generated profile loads cleanly through contract.profile right away.
    profile.load(trader_id, base / 'notes' / 'TRADER_PROFILE.json')
    return dict(trader=trader_id, tier=tier, created=created, board_eligible=(tier != 'C'))


def _all_profile_traders(root: Path = ROOT) -> list[str]:
    return sorted(p.parent.parent.name for p in REP.profile_paths(root))


def grade_trader(trader_id: str, *, root: Path = ROOT) -> dict:
    """Step-0 replicability grade, schema validation, and ledger/instrument diagnostics."""
    studies_dir = root / 'studies'
    base = studies_dir / trader_id
    notes_dir = base / 'notes'
    reports_dir = base / 'reports'
    prof_path = notes_dir / 'TRADER_PROFILE.json'
    problems, warnings = [], []
    p = None
    top_symlinked = studies_dir.is_symlink() or base.is_symlink()
    if top_symlinked:
        problems.append(f'studies or trader directory must not be a symlink: {base}')
    elif notes_dir.is_symlink() or prof_path.is_symlink():
        problems.append(f'notes directory or TRADER_PROFILE.json must not be a symlink: {prof_path}')
    elif not prof_path.exists():
        problems.append('missing notes/TRADER_PROFILE.json')
    else:
        try:
            p = profile.load(trader_id, prof_path)
        except Exception as exc:
            problems.append(f'profile invalid: {exc}')

    tier = (p or {}).get('replicability_tier', '')
    inst = (p or {}).get('instrument', {})
    own, rep_as = inst.get('own', ''), inst.get('replicated_as', '')
    if p is not None:
        if tier not in profile.TIERS:
            problems.append(f'invalid or missing replicability_tier: {tier!r}')
        if not p.get('eras'):
            problems.append('missing dated eras')
        if own != 'stock' or rep_as != 'stock':
            warnings.append(f'non-stock instrument ({own!r} -> {rep_as!r}): ineligible for pure-stock board')
        else:
            win_max = p.get('scoring', {}).get('hard_lines', {}).get('win_rate_max')
            central_win = hard_lines.win_rate_limit(trader_id)
            if win_max is not None and abs(float(win_max) - central_win) > 1e-12:
                problems.append(f'win_rate_max {win_max} != central stock limit {central_win}')
        for m in profile.active(p):
            for bad in REP.hardcoded(m.get('params', {})):
                problems.append(f'active mechanism {m["id"]}: {bad}')

    ledger_path = notes_dir / 'trades.csv'
    chosen_path = reports_dir / 'v5_chosen.json'
    fit_start, fit_end = '2023-01-01', '2025-12-31'
    if not top_symlinked:
        if reports_dir.is_symlink() or chosen_path.is_symlink():
            problems.append(f'reports directory or v5_chosen.json must not be a symlink: {chosen_path}')
        elif chosen_path.is_file():
            fit_cfg = json.loads(chosen_path.read_text(encoding='utf-8')).get('fit', {})
            fit_start = fit_cfg.get('start', fit_start)
            fit_end = fit_cfg.get('end', fit_end)
    ledger_info = dict(exists=False if top_symlinked else ledger_path.exists(), total=0, dated_longs_fit=0,
                       fit_window=[fit_start, fit_end])
    if not top_symlinked:
        if notes_dir.is_symlink() or ledger_path.is_symlink():
            problems.append(f'notes directory or trades.csv must not be a symlink: {ledger_path}')
        elif ledger_path.exists():
            try:
                trades = L.load(ledger_path)
                dated_fit = [t for t in trades if t.side == 'long' and t.dated
                             and fit_start <= t.entry_date <= fit_end]
                ledger_info.update(total=len(trades), dated_longs_fit=len(dated_fit))
                if tier == 'A' and len(dated_fit) < MIN_FIT_POSITIVES_WARN:
                    warnings.append(
                        f'only {len(dated_fit)} dated longs in {fit_start}..{fit_end} (< {MIN_FIT_POSITIVES_WARN}): '
                        'high variance for empirical preference fit; require single-variable ablation'
                    )
            except Exception as exc:
                problems.append(f'trades.csv invalid: {exc}')

    board_eligible = (
        not problems
        and tier in ('A', 'B-rule')
        and own == 'stock'
        and rep_as == 'stock'
    )
    return dict(
        trader=trader_id,
        tier=tier or 'ungraded',
        instrument=dict(own=own, replicated_as=rep_as),
        ledger=ledger_info,
        board_eligible=board_eligible,
        ok=not problems,
        problems=problems,
        warnings=warnings,
    )


def _validate_preference_model(model: dict, size_bytes: int | None = None) -> list[str]:
    """Strictly validate a preference JSON model (empirical bounded fit or declarative QuotePreference)."""
    problems = []
    if not isinstance(model, dict):
        return ['preference JSON must be an object']
    try:
        encoded = json.dumps(model, indent=1, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n'
    except (TypeError, ValueError) as exc:
        return [f'preference JSON is not strict finite JSON: {exc}']
    actual_size = len(encoded.encode('utf-8')) if size_bytes is None else size_bytes
    if actual_size >= MAX_PREF_BYTES:
        problems.append(f'preference JSON size {actual_size} bytes >= {MAX_PREF_BYTES} limit')

    cols = model.get('columns')
    mode = model.get('mode')
    if mode == 'rank_logistic':
        num_cols = model.get('numeric_columns')
        stage_cols = model.get('stage_columns', [])
        rank_feats = model.get('rank_features')
        params = model.get('params')
        nb_over = model.get('nb_overrides', {})
        if not isinstance(cols, list) or not cols:
            problems.append('rank_logistic preference requires non-empty columns')
        elif not isinstance(num_cols, list) or not num_cols or any(c not in cols for c in num_cols):
            problems.append('rank_logistic preference requires non-empty numeric_columns subset of columns')
        elif not isinstance(stage_cols, list) or any(c not in cols for c in stage_cols) or (set(num_cols) & set(stage_cols)):
            problems.append('rank_logistic stage_columns must be a list subset of columns disjoint from numeric_columns')
        else:
            if not isinstance(rank_feats, dict) or set(rank_feats) != set(num_cols):
                problems.append('rank_logistic rank_features must match numeric_columns')
            else:
                for fname, rspec in rank_feats.items():
                    knots = rspec.get('knots') if isinstance(rspec, dict) else None
                    ranks = rspec.get('ranks') if isinstance(rspec, dict) else None
                    if not isinstance(knots, list) or not isinstance(ranks, list) or not knots or len(knots) != len(ranks):
                        problems.append(f'rank_logistic feature {fname!r}: invalid knots/ranks')
                        continue
                    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in knots + ranks):
                        problems.append(f'rank_logistic feature {fname!r}: non-finite knot or rank')
                        continue
                    if any(knots[i] >= knots[i + 1] for i in range(len(knots) - 1)):
                        problems.append(f'rank_logistic feature {fname!r}: knots must be strictly increasing')
                    if any(r < -1.0 - 1e-6 or r > 1.0 + 1e-6 for r in ranks):
                        problems.append(f'rank_logistic feature {fname!r}: ranks must lie in [-1, 1]')
                    if any(ranks[i] > ranks[i + 1] + 1e-12 for i in range(len(ranks) - 1)):
                        problems.append(f'rank_logistic feature {fname!r}: ranks must be non-decreasing')
            p_len = len(num_cols)
            s_len = len(stage_cols)
            s_inter = bool(model.get('stage_interactions', False))
            expected_params = 1 + 3 * p_len + (4 * s_len * (1 + 2 * p_len) if s_inter else 4 * s_len)
            if (not isinstance(params, list) or len(params) != expected_params
                    or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in params)):
                problems.append(f'rank_logistic params must have {expected_params} finite numbers')
            if not isinstance(nb_over, dict):
                problems.append('rank_logistic nb_overrides must be an object')
            else:
                for fname, fspec in nb_over.items():
                    if fname not in num_cols:
                        problems.append(f'rank_logistic nb_override {fname!r} not in numeric_columns')
                        continue
                    cuts = fspec.get('cuts') if isinstance(fspec, dict) else None
                    weights = fspec.get('weights') if isinstance(fspec, dict) else None
                    if not isinstance(cuts, list) or not isinstance(weights, list) or len(weights) != len(cuts) + 1:
                        problems.append(f'rank_logistic nb_override {fname!r}: invalid cuts/weights length')
                        continue
                    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in cuts + weights):
                        problems.append(f'rank_logistic nb_override {fname!r}: non-finite cut or weight')
                        continue
                    if any(cuts[i] > cuts[i + 1] for i in range(len(cuts) - 1)):
                        problems.append(f'rank_logistic nb_override {fname!r}: cuts are not sorted')
                    if model.get('nb_unimodal') is True and not P.is_unimodal(weights):
                        problems.append(f'rank_logistic nb_override {fname!r}: weights are not unimodal')
    else:
        feats = model.get('features')
        if not isinstance(cols, list) or not cols or not isinstance(feats, dict) or not feats:
            problems.append('preference JSON requires non-empty columns and features')
        else:
            for fname, fspec in feats.items():
                if fname not in cols:
                    problems.append(f'feature {fname!r} missing from columns')
                cuts = fspec.get('cuts') if isinstance(fspec, dict) else None
                weights = fspec.get('weights') if isinstance(fspec, dict) else None
                if not isinstance(cuts, list) or not isinstance(weights, list) or len(weights) != len(cuts) + 1:
                    problems.append(f'feature {fname!r}: invalid cuts/weights length')
                    continue
                if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in cuts + weights):
                    problems.append(f'feature {fname!r}: non-finite cut or weight')
                    continue
                if any(cuts[i] > cuts[i + 1] for i in range(len(cuts) - 1)):
                    problems.append(f'feature {fname!r}: cuts are not sorted')
                if model.get('unimodal') is True and not P.is_unimodal(weights):
                    problems.append(f'feature {fname!r}: weights are not unimodal')

    if mode == 'quote_intervals':
        if model.get('unimodal') is not True:
            problems.append('quote_intervals preference requires unimodal === true')
        decl = model.get('declaration')
        if not isinstance(decl, dict) or decl.get('fitted') is not False:
            problems.append('quote_intervals preference requires declaration.fitted === false')
        if isinstance(feats, dict):
            for fname, fspec in feats.items():
                src = fspec.get('source') if isinstance(fspec, dict) else None
                if not isinstance(src, str) or not src.strip():
                    problems.append(f'quote_intervals feature {fname!r}: missing primary source string')
                weights = fspec.get('weights') if isinstance(fspec, dict) else None
                if isinstance(weights, list) and all(
                    isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in weights
                ) and not P.is_unimodal(weights):
                    problems.append(f'quote_intervals feature {fname!r}: weights are not unimodal')
    else:
        fit = model.get('fit')
        if not isinstance(fit, dict):
            problems.append('empirical preference requires fit metadata object')
        else:
            if fit.get('bounded') is not True:
                problems.append(f'empirical preference requires fit.bounded === true, got {fit.get("bounded")!r}')
            try:
                start = date.fromisoformat(fit['start'])
                end = date.fromisoformat(fit['end'])
                last = date.fromisoformat(fit['panel_last_day'])
                if not (start <= last <= end <= date(2025, 12, 31)):
                    problems.append('fit dates must satisfy start <= panel_last_day <= end <= 2025-12-31')
            except (KeyError, TypeError, ValueError):
                problems.append('fit metadata requires valid ISO start, end, and panel_last_day')
            if not isinstance(fit.get('data'), str) or len(fit['data']) < 16:
                problems.append('fit metadata requires bounded dataset digest in fit.data')
            if not isinstance(fit.get('trades'), list) or not fit['trades']:
                problems.append('fit metadata requires non-empty fit.trades list')

    liq = model.get('liquidity')
    if liq is not None:
        if not (isinstance(liq, list) and len(liq) == 2 and isinstance(liq[0], str)
                and isinstance(cols, list) and liq[0] in cols
                and isinstance(liq[1], (int, float)) and not isinstance(liq[1], bool) and math.isfinite(liq[1])):
            problems.append(f'invalid liquidity specification: {liq!r}')

    if not problems and isinstance(cols, list):
        try:
            P.score(np.zeros((1, len(cols)), dtype=float), model)
        except Exception as exc:
            problems.append(f'preference.score() failed on model: {type(exc).__name__}: {exc}')
    return problems


def _check_replicate_source(rep_path: Path, trader_id: str, root: Path) -> list[str]:
    """Static AST checks on replicate.py and every local helper module it imports inside studies/<trader_id>:
    implemented (no NotImplementedError), no ticker or in-function date literals, no private assets/derivative fields,
    and clean shared-layer imports."""
    problems = []
    try:
        mod_paths = P.trader_module_closure(root, trader_id, ('replicate',))
    except (OSError, ValueError) as exc:
        return [f'replicate.py module closure invalid: {exc}']
    if rep_path not in mod_paths:
        mod_paths = [rep_path] + mod_paths

    from . import invariants as INV
    has_mod = lambda name: INV.module_path(root, name).is_file() or INV.module_path(ROOT, name).is_file()
    for mpath in mod_paths:
        rel_label = mpath.relative_to(root / 'studies' / trader_id).as_posix()
        try:
            src = mpath.read_text(encoding='utf-8')
            tree = ast.parse(src, filename=str(mpath))
        except (OSError, SyntaxError) as exc:
            problems.append(f'{rel_label} failed to parse: {exc}')
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in ('NotImplementedError', 'TEMPLATE_STUB'):
                problems.append(f'{rel_label}:{node.lineno}: still the onboarding template ({node.id})')
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Constant) and isinstance(inner.value, str) and REP.DATE.fullmatch(inner.value):
                        problems.append(f'{rel_label}:{inner.lineno}: hardcoded date literal {inner.value!r} inside function')
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if REP.TICKER.fullmatch(node.value):
                    problems.append(f'{rel_label}:{node.lineno}: hardcoded ticker literal {node.value!r}')
                elif node.value.lower().endswith(('.npz', '.npy')):
                    problems.append(f'{rel_label}:{node.lineno}: private binary asset {node.value!r}')
                elif node.value.lower() in ('iv', 'option_volume', 'call_volume', 'put_volume', 'option_open_interest'):
                    problems.append(f'{rel_label}:{node.lineno}: derivative field {node.value!r}')
            elif isinstance(node, ast.Attribute):
                if node.attr.lower() in ('iv', 'option_volume', 'call_volume', 'put_volume', 'option_open_interest'):
                    problems.append(f'{rel_label}:{node.lineno}: derivative attribute {node.attr!r}')
            elif isinstance(node, ast.Call):
                fn = node.func
                cname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else '')
                if cname in ('import_module', '__import__'):
                    problems.append(f'{rel_label}:{node.lineno}: forbidden dynamic import call {cname}()')

        mod_dotted = 'studies.' + trader_id + '.' + rel_label[:-3].replace('/', '.')
        if mod_dotted.endswith('.__init__'):
            mod_dotted = mod_dotted[:-len('.__init__')]
        package = mod_dotted if mpath.name == '__init__.py' else mod_dotted.rpartition('.')[0]
        for line, target in INV.imports(tree, package, has_mod):
            if target == 'studies':
                continue
            if not INV.local_import_allowed(mod_dotted, target, {trader_id}):
                problems.append(f'{rel_label}:{line}: forbidden import {target or "unresolved dynamic import"}')
    return sorted(set(problems))


def _check_fit_vs_selection(spec: dict, model: dict | None = None, *, default_selection=None) -> list[str]:
    """Ensure empirical fit bounds never extend past the selection/ablation replay end date."""
    sel = spec.get('selection')
    if not (isinstance(sel, list) and len(sel) == 2 and all(isinstance(x, str) and REP.DATE.fullmatch(x) for x in sel)):
        if default_selection is None:
            return []
        sel = list(default_selection)
    sel_end = sel[1]
    problems = []
    spec_fit = spec.get('fit')
    if isinstance(spec_fit, dict):
        f_end = spec_fit.get('end')
        if isinstance(f_end, str) and f_end > sel_end:
            problems.append(f'spec.fit.end ({f_end}) extends past selection end ({sel_end})')
    if isinstance(model, dict) and model.get('mode') != 'quote_intervals':
        mfit = model.get('fit')
        if isinstance(mfit, dict):
            for key in ('end', 'panel_last_day'):
                val = mfit.get(key)
                if isinstance(val, str) and val > sel_end:
                    problems.append(f'model fit.{key} ({val}) extends past selection end ({sel_end})')
    return problems


def fit_trader(trader_id: str, *, ablate: bool = False, dry_run: bool = False, root: Path = ROOT) -> dict:
    """Bounded pre-adjustment preference fit (+ optional same-engine ON vs OFF selection ablation).

    Validates the generated model and its target path strictly BEFORE writing anything to disk.
    """
    for var in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ[var] = '1'
    spec_path = P.safe_subpath(root, 'studies', trader_id, 'reports', 'v5_chosen.json')
    reports_dir = spec_path.parent
    if not spec_path.exists():
        raise FileNotFoundError(f'missing {spec_path}')
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    cfg = spec.get('chosen_config', {})
    pref_name = cfg.get('pref_model')

    # Tier B-rule declarative QuotePreference mode: validate existing JSON, no empirical fitting required.
    if isinstance(pref_name, str) and 'fit' not in spec:
        ppath = P.resolve_pref_path(reports_dir, pref_name)
        if not ppath.is_file():
            raise FileNotFoundError(f'missing declarative preference JSON {ppath}')
        model = json.loads(ppath.read_text(encoding='utf-8'))
        if model.get('mode') != 'quote_intervals':
            raise ValueError(f'{trader_id}: pref_model {pref_name!r} has no spec.fit and is not quote_intervals mode')
        bad = _validate_preference_model(model, ppath.stat().st_size)
        if bad:
            raise ValueError(f'{trader_id}: invalid quote_intervals model: {"; ".join(bad)}')
        out = dict(trader=trader_id, mode='quote_intervals', size_bytes=ppath.stat().st_size,
                   columns=model['columns'], dry_run=dry_run, warnings=[])
        if ablate:
            out['ablation'] = _ablate_preference(trader_id, spec, model=model, root=root)
        return out

    if not pref_name and 'fit' not in spec:
        if ablate:
            raise ValueError(f'{trader_id}: no pref_model or fit spec configured to ablate')
        return dict(trader=trader_id, mode='no_empirical_fit',
                    note='Tier B-rule / no empirical preference fit configured (use QuotePreference if needed)')

    if pref_name is not None and not isinstance(pref_name, str):
        raise ValueError(f'{trader_id}: chosen_config.pref_model must be a relative JSON path string, got {pref_name!r}')
    if ablate:
        window_bad = _check_fit_vs_selection(spec, default_selection=('2024-01-02', '2025-12-31'))
        if window_bad:
            raise ValueError(f'{trader_id}: ablation window leak: {"; ".join(window_bad)}')

    # Guard replicate.py (no symlinks, no shadowing replicate/ package) and notes/trades.csv BEFORE importing/fitting.
    P.safe_study_module(root, trader_id, 'replicate')
    P.safe_subpath(root, 'studies', trader_id, 'notes', 'trades.csv')
    with SY.source_only_trader(trader_id, root=root):
        st = SY.load_study(trader_id) if root == ROOT else SY.load_study(trader_id, root=root)
        if getattr(st, 'ledger', None) is not None:
            P.ensure_no_symlink_under(root, st.ledger)
        target = P.resolve_pref_path(st.reports, pref_name if isinstance(pref_name, str) and pref_name else 'v5_preference.json')
        if hasattr(st, 'fit') and callable(st.fit):
            model = st.fit(write=False)
        else:
            from . import twin_kit as K
            model = K.fit(trader_id, write=False)

    bad = _validate_preference_model(model)
    if bad:
        raise ValueError(f'{trader_id}: fitted preference failed validation (nothing written): {"; ".join(bad)}')
    if ablate:
        window_bad = _check_fit_vs_selection(spec, model, default_selection=('2024-01-02', '2025-12-31'))
        if window_bad:
            raise ValueError(f'{trader_id}: ablation window leak (nothing written): {"; ".join(window_bad)}')
    encoded = json.dumps(model, indent=1, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n'
    size_bytes = len(encoded.encode('utf-8'))
    ablation = _ablate_preference(trader_id, spec, model=model, root=root) if ablate else None
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(encoded, encoding='utf-8')

    warnings = []
    if model.get('positives', 0) < MIN_FIT_POSITIVES_WARN:
        warnings.append(f'small positive sample (n={model.get("positives", 0)} < {MIN_FIT_POSITIVES_WARN})')

    out = dict(
        trader=trader_id,
        dry_run=dry_run,
        size_bytes=size_bytes,
        positives=model.get('positives'),
        reference_rows=model.get('reference_rows'),
        fit=model.get('fit'),
        warnings=warnings,
    )
    if ablation is not None:
        out['ablation'] = ablation
    return out


def _ablate_preference(trader_id: str, spec: dict, *, model: dict | None = None, root: Path = ROOT) -> dict:
    """Single-variable selection-period ablation: Preference ON vs OFF on the exact same bounded panel and engine.

    Enforces three causal/activity guarantees:
    1. `fit.end <= selection.end` and `fit.panel_last_day <= selection.end` (no post-selection labels leak into ON).
    2. `model` (inline dict or strictly in-directory JSON) passes full schema validation before replay.
    3. `preference.score()` is genuinely invoked during ON (`score_calls['pref_on'] > 0`) and never invoked during
       OFF (`score_calls['pref_off'] == 0`), proving preference actually participates in decisions.
    """
    from unittest import mock
    from . import twin_kit as K, twin_review as R
    sel_start, sel_end = spec.get('selection', ['2024-01-02', '2025-12-31'])
    base_cfg = spec.get('chosen_config', {})
    pref_ref = base_cfg.get('pref_model')
    if not pref_ref:
        raise ValueError(f'{trader_id}: chosen_config.pref_model is not enabled; wire pref_model before running --ablate')
    if model is None:
        if isinstance(pref_ref, dict):
            active_model = pref_ref
        else:
            ppath = P.resolve_pref_path(root / 'studies' / trader_id / 'reports', pref_ref)
            active_model = json.loads(ppath.read_text(encoding='utf-8'))
    else:
        if isinstance(pref_ref, str):
            P.resolve_pref_path(root / 'studies' / trader_id / 'reports', pref_ref)
        active_model = model
    bad_model = _validate_preference_model(active_model)
    if bad_model:
        raise ValueError(f'{trader_id}: invalid preference model for ablation: {"; ".join(bad_model)}')
    bad_window = _check_fit_vs_selection(spec, active_model, default_selection=(sel_start, sel_end))
    if bad_window:
        raise ValueError(f'{trader_id}: ablation window leak: {"; ".join(bad_window)}')

    cfg_on = dict(base_cfg, pref_model=active_model)
    cfg_off = dict(base_cfg)
    cfg_off.pop('pref_model', None)
    cfg_off.pop('pref_min', None)
    if cfg_off.get('priority') == 'pref':
        cfg_off['priority'] = cfg_off.get('tiebreak', 'rs') or 'rs'
    if cfg_off == cfg_on and trader_id != 'martin_luk':
        raise ValueError(f'{trader_id}: ablation ON and OFF configs are identical')

    from studies import trader_data as TD
    from studies.trader_screens import screens as S
    p = TD.frozen('us', end=sel_end).panel()
    F = S.Feat(p, 'us')
    F.p = {}
    A = dict(days=p['days'], codes=p['codes'], market='us', F=F,
             open=F.o, high=F.h, low=F.l, close=F.c, turnover=F.turnover, raw=F.raw, volume=F.v,
             to20=F.to20, adr=F.adr, has=np.isfinite(F.c), digest=p['digest'])

    with SY.source_only_trader(trader_id, root=root):
        st = R.study(trader_id, spec)

        orig_score = P.score
        score_calls = {'pref_on': 0, 'pref_off': 0}
        rows = {}
        for label, cfg in (('pref_on', cfg_on), ('pref_off', cfg_off)):
            A['F']._c.clear()

            def _counted_score(*args, _lbl=label, **kwargs):
                score_calls[_lbl] += 1
                return orig_score(*args, **kwargs)

            with mock.patch.object(P, 'score', side_effect=_counted_score):
                if trader_id == 'martin_luk' and label == 'pref_off':
                    # Martin ranks by RS alone when preference model is turned off.
                    rs_only = lambda self, arr, c: np.vstack([np.zeros((1, arr['F'].c.shape[1])),
                                                              np.nan_to_num(self.rs(arr))])
                    with mock.patch.object(type(st), 'ranking', rs_only):
                        run = K.replay(st, cfg_on, A, sel_start, sel_end)
                else:
                    run = K.replay(st, cfg, A, sel_start, sel_end)
            if label == 'pref_on' and score_calls['pref_on'] <= 0:
                raise ValueError(f'{trader_id}: preference.score() was called 0 times during pref_on ablation; '
                                 f'pref_model is not wired into priority="pref" or pref_min')
            if label == 'pref_off' and score_calls['pref_off'] != 0:
                raise ValueError(f'{trader_id}: preference.score() was still called {score_calls["pref_off"]} times '
                                 f'during pref_off ablation; OFF path did not disable preference')
            m = K.metrics(A, run, sel_start, sel_end)
            rows[label] = dict(total=m['total'], by_year=m['by_year'], maxdd=m['maxdd'],
                               trades=m['trades'], win=m['win'], payoff=m['payoff'])
    delta_total = rows['pref_on']['total'] - rows['pref_off']['total']
    delta_dd = rows['pref_on']['maxdd'] - rows['pref_off']['maxdd']
    return dict(period=[sel_start, sel_end], data=A['digest'], score_calls=score_calls, **rows,
                delta=dict(total=delta_total, maxdd=delta_dd))


def run_stage(trader_id: str, stage: str) -> dict:
    """Unified single-process replay dispatcher for twin_kit (Tier A) and twin_review (Tier B-rule)."""
    for var in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ[var] = '1'
    P.safe_study_module(ROOT, trader_id, 'replicate')
    spec_path = P.safe_subpath(ROOT, 'studies', trader_id, 'reports', 'v5_chosen.json')
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    has_fit = 'fit' in spec and trader_id != 'martin_luk'
    with SY.source_only_trader(trader_id, root=ROOT):
        if has_fit:
            from . import twin_kit as K, twin_review as R
            if stage == 'select':
                return K.select(trader_id)
            if stage in ('final-frozen', 'final-live', 'prefix'):
                return K.final(trader_id, stages=(stage.removeprefix('final-'),))
            if stage == 'audit':
                return K.audit(trader_id)
            if stage == 'exposure':
                return R.exposure_audit(trader_id)
            raise ValueError(f'unsupported twin_kit stage {stage!r}')
        from . import twin_review as R
        if stage == 'select':
            return R.select(trader_id)
        if stage in ('final-frozen', 'final-live', 'prefix'):
            return R.final(trader_id, stage.removeprefix('final-'))
        if stage == 'audit':
            return R.audit(trader_id)
        if stage == 'exposure':
            return R.exposure_audit(trader_id)
        raise ValueError(f'unsupported twin_review stage {stage!r}')


def admit_trader(trader_id: str, *, root: Path = ROOT, run_invariants: bool = False) -> dict:
    """Executable board-admission checklist for a pure-stock candidate trader."""
    g = grade_trader(trader_id, root=root)
    checks = dict(
        profile_valid=g['ok'],
        tier_allowed=g['tier'] in ('A', 'B-rule'),
        pure_stock=g['instrument'] == {'own': 'stock', 'replicated_as': 'stock'},
    )
    problems = list(g['problems'])
    if not checks['tier_allowed']:
        problems.append(f'tier {g["tier"]!r} is not eligible for pure-stock board (only A / B-rule; Tier C is banned)')
    if not checks['pure_stock']:
        problems.append(f'instrument must be stock/stock, got {g["instrument"]}')

    studies_dir = root / 'studies'
    base = studies_dir / trader_id
    notes_dir = base / 'notes'
    reports_dir = base / 'reports'
    dir_symlinked = (
        studies_dir.is_symlink() or base.is_symlink()
        or notes_dir.is_symlink() or reports_dir.is_symlink()
    )
    if dir_symlinked:
        checks['reports_not_symlink'] = False
        problems.append(f'studies, trader, notes, or reports directory must not be a symlink: {reports_dir}')
    chosen_path = reports_dir / 'v5_chosen.json'
    report_path = reports_dir / 'V5_TWIN_CN.md'
    rep_path = base / 'replicate.py'
    rep_shadow = base / 'replicate'
    shadowed = not dir_symlinked and (rep_shadow.is_symlink() or rep_shadow.exists())
    if shadowed:
        problems.append(f'replicate.py is shadowed by package directory {rep_shadow}')
    if dir_symlinked:
        checks['has_replicate'] = False
        checks['has_chosen_spec'] = False
        checks['has_report'] = False
        checks['replicate_clean'] = False
        checks['pref_model_ok'] = False
        chosen_readable = False
    else:
        checks['has_replicate'] = rep_path.is_file() and not rep_path.is_symlink() and not shadowed
        checks['has_chosen_spec'] = chosen_path.is_file() and not chosen_path.is_symlink()
        checks['has_report'] = (
            report_path.is_file() and not report_path.is_symlink()
            and bool(report_path.read_text(encoding='utf-8').strip())
        )
        for key, label in (('has_replicate', 'replicate.py'), ('has_chosen_spec', 'reports/v5_chosen.json'),
                           ('has_report', 'non-empty reports/V5_TWIN_CN.md')):
            if not checks[key]:
                problems.append(f'missing {label}')

        if checks['has_replicate']:
            from scripts import lint_trader_base as lint

            src_bad = _check_replicate_source(rep_path, trader_id, root)
            src_bad += [v.text() for v in lint.check(root, ('L1', 'L2')) if v.path.startswith(f'studies/{trader_id}/')]
            checks['replicate_clean'] = not src_bad
            problems.extend(src_bad)
        else:
            checks['replicate_clean'] = False
        chosen_readable = checks['has_chosen_spec']

    cfg = {}
    pref_path_unsafe = False
    if chosen_readable:
        spec = json.loads(chosen_path.read_text(encoding='utf-8'))
        cfg = spec.get('chosen_config', {})
        hc = REP.hardcoded(cfg)
        for section in ('eras', 'variants'):
            if isinstance(spec.get(section), dict):
                hc += REP.hardcoded(spec[section], section)
        checks['no_hardcoded_picks'] = not hc
        for item in hc:
            problems.append(f'hardcoded pick/date in v5_chosen.json: {item}')
        fit_win_bad = _check_fit_vs_selection(spec)
        for item in fit_win_bad:
            problems.append(f'v5_chosen.json window leak: {item}')
        pref_refs = []
        raw_pref = cfg.get('pref_model')
        if raw_pref is not None:
            pref_refs.append(('chosen_config', raw_pref))
        for section in ('eras', 'variants'):
            if isinstance(spec.get(section), dict):
                for key, subcfg in spec[section].items():
                    if isinstance(subcfg, dict) and subcfg.get('pref_model') is not None:
                        pref_refs.append((f'{section}.{key}', subcfg['pref_model']))
        if pref_refs:
            all_pref_ok = True
            for where, pref_file in pref_refs:
                if not isinstance(pref_file, str) or not pref_file.strip():
                    all_pref_ok = False
                    problems.append(f'{where}: pref_model must be a relative JSON filename string, got {pref_file!r}')
                    continue
                try:
                    ppath = P.resolve_pref_path(base / 'reports', pref_file)
                except ValueError as exc:
                    all_pref_ok = False
                    pref_path_unsafe = True
                    problems.append(f'{where}: {exc}')
                    continue
                if not ppath.is_file():
                    all_pref_ok = False
                    problems.append(f'{where}: missing preference JSON reports/{pref_file}')
                    continue
                try:
                    model = json.loads(ppath.read_text(encoding='utf-8'))
                    pbad = _validate_preference_model(model, ppath.stat().st_size)
                    pbad.extend(_check_fit_vs_selection(spec, model))
                except (OSError, ValueError) as exc:
                    pbad = [f'unreadable preference JSON: {exc}']
                if pbad:
                    all_pref_ok = False
                    for item in pbad:
                        problems.append(f'{where} preference JSON reports/{pref_file}: {item}')
            checks['pref_model_ok'] = all_pref_ok
        else:
            checks['pref_model_ok'] = True

    registered = {x.id: x for x in SY.board(versions=True)}
    any_symlink = (
        dir_symlinked or shadowed or pref_path_unsafe or rep_path.is_symlink() or chosen_path.is_symlink()
        or report_path.is_symlink() or (notes_dir / 'TRADER_PROFILE.json').is_symlink()
        or (notes_dir / 'trades.csv').is_symlink()
    )
    if trader_id in registered:
        checks['registered_on_board'] = trader_id in {s.id for s in SY.board()}
        if any_symlink:
            checks['timing_clean'] = False
            if run_invariants:
                checks['invariants_ok'] = False
        else:
            x = registered[trader_id]
            t_bad = REP.timing_problems(x, 'frozen')
            checks['timing_clean'] = not t_bad
            for item in t_bad:
                problems.append(f'timing: {item}')
            if run_invariants:
                from . import invariants as INV
                import io
                from contextlib import redirect_stdout
                buf = io.StringIO()
                with redirect_stdout(buf):
                    INV.main(['--traders', trader_id, '--json'])
                inv = json.loads(buf.getvalue())
                all_arch = [i for i in inv['issues'] if i['category'] == 'arch_red']
                all_causal = [i for i in inv['issues'] if i['category'] == 'causal_red']
                checks['invariants_arch_zero'] = not all_arch
                checks['invariants_causal_zero'] = not all_causal
                checks['invariants_ok'] = bool(inv['ok'])
                for item in all_arch + all_causal:
                    problems.append(f'invariants {item["category"]} ({item["subject"]} {item["check"]}): {item["detail"]}')
                if not inv['ok'] and not (all_arch or all_causal):
                    problems.append('invariants returned ok=False')
    else:
        checks['registered_on_board'] = False
        if run_invariants:
            checks['invariants_checked'] = False
            problems.append('unregistered in systems.py: cannot run runtime/causality invariants until registered')

    admissible = not problems
    return dict(
        trader=trader_id,
        tier=g['tier'],
        admissible=admissible,
        checks=checks,
        problems=problems,
        warnings=g['warnings'],
        registration_hint=(
            f"System('{trader_id}', 'v5 ...', 'research', _twin('{trader_id}'), registered='{_today()}', "
            f"markets=('us',), timing=RESTING, era='...', replicability_tier='{g['tier']}')"
            if admissible and not checks['registered_on_board'] else None
        ),
    )


def gate_traders(traders: list[str] | None = None, *, strict_behavior: bool = False) -> dict:
    """Run both replicability (inventory + docs + Tier C) and invariants (architecture + causality) in one command."""
    from . import invariants as INV
    import io
    from contextlib import redirect_stdout

    rep = REP.collect('frozen')
    argv = ['--json']
    if strict_behavior:
        argv.append('--strict-behavior')
    if traders:
        argv += ['--traders', *traders]
    buf = io.StringIO()
    with redirect_stdout(buf):
        inv_rc = INV.main(argv)
    inv = json.loads(buf.getvalue())
    cards = {r['id']: dict(tier=r['tier'], board=r['board'], master=r['master'],
                           scorecard=r['scorecard'], gap=r['gap'])
             for r in rep['traders'] if not traders or r['id'] in traders}
    return dict(
        ok=bool(rep['ok'] and inv_rc == 0),
        replicability=dict(ok=rep['ok'], problems=rep['problems'], tiers=rep['tiers']),
        invariants=dict(ok=inv['ok'], categories=inv['categories'], elapsed_s=inv['elapsed_s'],
                        rss_mib=inv['rss_mib'], systems=inv['systems'], issues=inv['issues']),
        master_gap_cards=cards,
    )


def run_batch(manifest_path: Path, *, steps: tuple[str, ...] = ('grade', 'admit'),
              root: Path = ROOT) -> dict:
    """Process a batch of traders listed in a JSON manifest (list of trader IDs or {'traders': [...]})."""
    raw = json.loads(manifest_path.read_text(encoding='utf-8'))
    items = raw['traders'] if isinstance(raw, dict) else raw
    results = []
    for entry in items:
        if isinstance(entry, str):
            tid, init_kw = entry, None
        else:
            tid, init_kw = entry['id'], {k: v for k, v in entry.items() if k != 'id'}
        row = dict(trader=tid, steps={})
        if 'init' in steps and init_kw:
            row['steps']['init'] = init_trader(tid, root=root, **init_kw)
        if 'grade' in steps:
            row['steps']['grade'] = grade_trader(tid, root=root)
        if 'admit' in steps:
            row['steps']['admit'] = admit_trader(tid, root=root)
        results.append(row)
    all_ok = all(
        row['steps'].get('grade', {}).get('ok', True)
        and row['steps'].get('admit', {}).get('admissible', True)
        for row in results
    )
    return dict(ok=all_ok, count=len(results), steps=list(steps), results=results)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_init = sub.add_parser('init', help='scaffold a new pure-stock trader study')
    p_init.add_argument('trader')
    p_init.add_argument('--name', required=True)
    p_init.add_argument('--tier', choices=ALLOWED_STOCK_TIERS, default='A')
    p_init.add_argument('--era', default='2024-26')
    p_init.add_argument('--era-start', default='2024-01-01')
    p_init.add_argument('--era-end', default='2026-12-31')
    p_init.add_argument('--max-gross', type=float, default=1.5)
    p_init.add_argument('--max-open', type=int, default=12)
    p_init.add_argument('--max-position', type=float, default=0.25)
    p_init.add_argument('--style', default='动量波段')
    p_init.add_argument('--root', type=Path, default=ROOT)
    p_init.add_argument('--force', action='store_true')

    p_grade = sub.add_parser('grade', help='Step-0 replicability grading and schema check')
    p_grade.add_argument('traders', nargs='*')
    p_grade.add_argument('--all', action='store_true')
    p_grade.add_argument('--json', action='store_true')

    p_fit = sub.add_parser('fit', help='bounded pre-adjustment preference fit (+ optional ON/OFF ablation)')
    p_fit.add_argument('trader')
    p_fit.add_argument('--ablate', action='store_true')
    p_fit.add_argument('--dry-run', action='store_true')

    p_run = sub.add_parser('run', help='unified single-process replay stage')
    p_run.add_argument('trader')
    p_run.add_argument('--stage', required=True,
                       choices=('select', 'final-frozen', 'final-live', 'prefix', 'audit', 'exposure'))

    p_gate = sub.add_parser('gate', help='run replicability + invariants + Master Gap Card')
    p_gate.add_argument('traders', nargs='*')
    p_gate.add_argument('--all', action='store_true')
    p_gate.add_argument('--strict-behavior', action='store_true')
    p_gate.add_argument('--json', action='store_true')

    p_admit = sub.add_parser('admit', help='board admission checklist for pure-stock traders')
    p_admit.add_argument('traders', nargs='*')
    p_admit.add_argument('--all', action='store_true')
    p_admit.add_argument('--with-invariants', action='store_true')
    p_admit.add_argument('--json', action='store_true')

    p_batch = sub.add_parser('batch', help='batch grade/admit/init from a JSON manifest')
    p_batch.add_argument('manifest', type=Path)
    p_batch.add_argument('--steps', default='grade,admit')
    p_batch.add_argument('--json', action='store_true')

    args = parser.parse_args(argv)
    if args.cmd == 'init':
        res = init_trader(
            args.trader, name=args.name, tier=args.tier, era_id=args.era,
            era_start=args.era_start, era_end=args.era_end, max_gross=args.max_gross,
            max_open=args.max_open, max_position=args.max_position, style=args.style,
            root=args.root, force=args.force,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == 'grade':
        ids = _all_profile_traders() if (args.all or not args.traders) else args.traders
        rows = [grade_trader(t) for t in ids]
        ok = all(r['ok'] for r in rows)
        if args.json:
            print(json.dumps(dict(ok=ok, rows=rows), indent=2, ensure_ascii=False))
        else:
            for r in rows:
                flag = 'ELIGIBLE' if r['board_eligible'] else ('OK/OFF-BOARD' if r['ok'] else 'FAIL')
                print(f"{r['trader']:22s} tier={r['tier']:7s} stock={r['instrument']['own']}/{r['instrument']['replicated_as']:11s} "
                      f"dated_fit={r['ledger']['dated_longs_fit']:3d} [{flag}]")
                for p in r['problems']:
                    print(f'  ERROR: {p}')
                for w in r['warnings']:
                    print(f'  WARN : {w}')
        return 0 if ok else 1

    if args.cmd == 'fit':
        res = fit_trader(args.trader, ablate=args.ablate, dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False, default=float))
        return 0

    if args.cmd == 'run':
        res = run_stage(args.trader, args.stage)
        print(json.dumps(dict(trader=args.trader, stage=args.stage, ok=True, keys=sorted(res) if isinstance(res, dict) else []),
                         indent=2, ensure_ascii=False))
        return 0

    if args.cmd == 'gate':
        ids = None if (args.all or not args.traders) else args.traders
        res = gate_traders(ids, strict_behavior=args.strict_behavior)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"replicability: {'PASS' if res['replicability']['ok'] else 'FAIL'} "
                  f"| invariants: {'PASS' if res['invariants']['ok'] else 'FAIL'} {res['invariants']['categories']} "
                  f"({res['invariants']['elapsed_s']}s, {res['invariants']['rss_mib']} MiB)")
            for tid, card in sorted(res['master_gap_cards'].items()):
                sc = card['scorecard']
                print(f"  {tid:20s} tier={card['tier']:6s} board={card['board']:13s} tickets={sc.get('tickets')} "
                      f"win={sc.get('win')} gross={sc.get('median_gross')} gap={card['gap']}")
        return 0 if res['ok'] else 1

    if args.cmd == 'admit':
        ids = ([x.id for x in SY.board('us')] if (args.all or not args.traders) else args.traders)
        rows = [admit_trader(t, run_invariants=args.with_invariants) for t in ids]
        ok = all(r['admissible'] for r in rows)
        if args.json:
            print(json.dumps(dict(ok=ok, rows=rows), indent=2, ensure_ascii=False))
        else:
            for r in rows:
                print(f"{r['trader']:22s} tier={r['tier']:7s} admissible={r['admissible']} checks={r['checks']}")
                for p in r['problems']:
                    print(f'  BLOCK: {p}')
                if r['registration_hint']:
                    print(f'  REGISTER: {r["registration_hint"]}')
        return 0 if ok else 1

    if args.cmd == 'batch':
        steps = tuple(s.strip() for s in args.steps.split(',') if s.strip())
        res = run_batch(args.manifest, steps=steps)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(f"batch {'PASS' if res['ok'] else 'FAIL'} ({res['count']} traders, steps={res['steps']})")
            for row in res['results']:
                print(' ', row['trader'], {k: v.get('ok', v.get('admissible', True)) for k, v in row['steps'].items()})
        return 0 if res['ok'] else 1

    return 2


if __name__ == '__main__':
    raise SystemExit(main())
