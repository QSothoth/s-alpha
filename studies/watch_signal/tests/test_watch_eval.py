#!/usr/bin/env python3
"""Unit, regression & calibration tests for Watch Signal Evaluation Standard v1 (`watch-eval-v1`).

Covers all frozen constants, behavioral doc-code contracts, W-G0 zero-drift martingale
calibration, planted alpha detection, and explicit regression tests for every Codex
Round 1 & Round 2 P0/P1/P2 finding.
"""
from __future__ import annotations

import ast
import csv
from datetime import date, timedelta
import gzip
import io
import json
import math
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'watch'))
sys.path.insert(0, str(ROOT / 'studies' / 'watch_signal' / 'code'))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402
import watch_eval as wev  # noqa: E402


def _trading_days(start: str, n: int) -> list[str]:
    d = date.fromisoformat(start)
    out: list[str] = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_entry_event(
    *,
    code: str,
    sig_day: str,
    sig_time_key: str,
    entry_day: str | None = None,
    entry_time_key: str | None = None,
    entry_px: float | None = 100.0,
    archetype: str = 'BASE_BREAKOUT',
    has_entry: bool = True,
    daily_bias: str = 'BULL',
    index_regime: str = 'BULL',
    ret_close: float | None = 0.0,
    ret_1d: float | None = 0.0,
    ret_3d: float | None = 0.0,
    ret_5d: float | None = 0.0,
    target_day_1d: str | None = None,
    target_day_3d: str | None = None,
    target_day_5d: str | None = None,
    idx_ret_close: float | None = None,
    idx_ret_1d: float | None = None,
    idx_ret_3d: float | None = None,
    idx_ret_5d: float | None = None,
    intraday_tb_r: float | None = None,
    intraday_tb_r_lo: float | None = None,
    intraday_tb_r_hi: float | None = None,
    intraday_tb_win: int | None = None,
    intraday_tb_censored: bool = False,
    intraday_tb_ambig: bool = False,
    swing_tb_r: float | None = None,
    swing_tb_r_lo: float | None = None,
    swing_tb_r_hi: float | None = None,
    swing_tb_win: int | None = None,
    swing_tb_censored: bool = False,
    swing_tb_ambig: bool = False,
    intraday_trade_r: float | None = None,
    intraday_trade_ret: float | None = None,
    intraday_trade_censored: bool = False,
    swing_trade_r: float | None = None,
    swing_trade_ret: float | None = None,
    swing_trade_censored: bool = False,
) -> wev.EntryEvent:
    return wev.EntryEvent(
        code=code,
        sig_day=sig_day,
        sig_time_key=sig_time_key,
        entry_day=entry_day,
        entry_time_key=entry_time_key,
        entry_px=entry_px if has_entry else None,
        archetype=archetype,
        has_entry=has_entry,
        daily_bias=daily_bias,
        index_regime=index_regime,
        ret_close=ret_close,
        ret_1d=ret_1d,
        ret_3d=ret_3d,
        ret_5d=ret_5d,
        target_day_1d=target_day_1d,
        target_day_3d=target_day_3d,
        target_day_5d=target_day_5d,
        idx_ret_close=idx_ret_close,
        idx_ret_1d=idx_ret_1d,
        idx_ret_3d=idx_ret_3d,
        idx_ret_5d=idx_ret_5d,
        mfe_close=0.01 if has_entry else None,
        mae_close=0.0 if has_entry else None,
        intraday_tb_r=intraday_tb_r,
        intraday_tb_r_lo=intraday_tb_r if intraday_tb_r_lo is None else intraday_tb_r_lo,
        intraday_tb_r_hi=intraday_tb_r if intraday_tb_r_hi is None else intraday_tb_r_hi,
        intraday_tb_win=intraday_tb_win,
        intraday_tb_censored=intraday_tb_censored,
        intraday_tb_ambig=intraday_tb_ambig,
        swing_tb_r=swing_tb_r,
        swing_tb_r_lo=swing_tb_r if swing_tb_r_lo is None else swing_tb_r_lo,
        swing_tb_r_hi=swing_tb_r if swing_tb_r_hi is None else swing_tb_r_hi,
        swing_tb_win=swing_tb_win,
        swing_tb_censored=swing_tb_censored,
        swing_tb_ambig=swing_tb_ambig,
        intraday_trade_r=intraday_trade_r,
        intraday_trade_ret=intraday_trade_ret,
        intraday_trade_censored=intraday_trade_censored,
        swing_trade_r=swing_trade_r,
        swing_trade_ret=swing_trade_ret,
        swing_trade_censored=swing_trade_censored,
        swing_hold_days=3 if swing_trade_r is not None else None,
        swing_exit_reason='max_hold_close' if swing_trade_r is not None else None,
    )


def _gen_martingale_bars(
    seed: int,
    days: list[str],
    *,
    step_min: int = 5,
    sigma_bar: float = 0.0024,
    regime_drift_per_day: float = 0.0,
    regime_block_days: int = 16,
) -> tuple[list[Bar], list[Bar]]:
    """Generate exact martingale (drift=0) or symmetric +/- regime trend synthetic US bars.

    Synthetic data is strictly confined to unit testing / W-G0 evaluator calibration.
    """
    rng = random.Random(seed)
    p = 100.0
    bars_per_day = 390 // step_min
    raw: list[Bar] = []
    daily: list[Bar] = []
    regime = 1
    for d_i, day in enumerate(days):
        if regime_drift_per_day != 0.0 and (d_i % regime_block_days == 0):
            regime = 1 if rng.random() < 0.5 else -1
        drift_bar = ((regime_drift_per_day * regime) / bars_per_day) if regime_drift_per_day != 0.0 else 0.0
        mu = drift_bar - 0.5 * sigma_bar * sigma_bar
        d_o = p
        d_h = p
        d_l = p
        d_v = 0.0
        for m in range(570 + step_min, 961, step_min):
            o = p
            r = rng.gauss(mu, sigma_bar)
            c = o * math.exp(r)
            w_up = abs(rng.gauss(0.0, sigma_bar * 0.35))
            w_dn = abs(rng.gauss(0.0, sigma_bar * 0.35))
            hi = max(o, c) * math.exp(w_up)
            lo = min(o, c) * math.exp(-w_dn)
            v = rng.lognormvariate(8.0, 0.55)
            raw.append(Bar(f'{day} {m // 60:02d}:{m % 60:02d}:00', o, hi, lo, c, v))
            if hi > d_h:
                d_h = hi
            if lo < d_l:
                d_l = lo
            d_v += v
            p = c
        daily.append(Bar(day, d_o, d_h, d_l, p, d_v))
    return raw, daily


class TestDocCodeConsistencyAndBehavioralContracts(unittest.TestCase):
    """Verify WATCH_EVAL_STANDARD_CN.md matches BOTH constants AND live runtime behavior."""

    def test_standard_doc_matches_frozen_constants_and_governance_links(self):
        doc_path = ROOT / 'docs' / 'WATCH_EVAL_STANDARD_CN.md'
        self.assertTrue(doc_path.is_file(), doc_path)
        text = doc_path.read_text(encoding='utf-8')

        needles = (
            wev.STANDARD_VERSION,
            f'DEFAULT_SEED = {wev.DEFAULT_SEED}',
            f'ENTRY_LATENCY_1M_BARS = {wev.ENTRY_LATENCY_1M_BARS}',
            f'COARSE_OPEN_SLIPPAGE_BP = {wev.COARSE_OPEN_SLIPPAGE_BP}',
            f'{wev.MARKET_COST_BP["US"]} bp',
            f'{wev.MARKET_COST_BP["HK"]} bp',
            f'{wev.MARKET_COST_BP["CN"]} bp',
            f'INTRADAY_BARRIER_ATR_MULT = {wev.INTRADAY_BARRIER_ATR_MULT}',
            f'INTRADAY_MIN_BARRIER_PCT = {wev.INTRADAY_MIN_BARRIER_PCT}',
            f'INTRADAY_MIN_BARS_LEFT = {wev.INTRADAY_MIN_BARS_LEFT}',
            f'SWING_MAX_HOLD_DAYS = {wev.SWING_MAX_HOLD_DAYS}',
            f'SWING_STOP_ATR_MULT = {wev.SWING_STOP_ATR_MULT}',
            f'SWING_MIN_RISK_PCT = {wev.SWING_MIN_RISK_PCT}',
            f'SWING_MAX_RISK_PCT = {wev.SWING_MAX_RISK_PCT}',
            f'SWING_TB_ATR_MULT = {wev.SWING_TB_ATR_MULT}',
            f'TAIL_DROP_ATR_MULT = {wev.TAIL_DROP_ATR_MULT}',
            f'TAIL_DROP_FIXED_PCT = {wev.TAIL_DROP_FIXED_PCT}',
            f'BOOTSTRAP_BLOCK_DAYS = {wev.BOOTSTRAP_BLOCK_DAYS}',
            f'BOOTSTRAP_DRAWS = {wev.BOOTSTRAP_DRAWS}',
            f'GATE_NULL_MAX_ABS_T = {wev.GATE_NULL_MAX_ABS_T}',
            f'ZERO_EPS_RET = {wev.ZERO_EPS_RET:g}'.replace('e-0', 'e-'),
            f'ZERO_EPS_BP = {wev.ZERO_EPS_BP:g}'.replace('e-0', 'e-'),
            f'ZERO_EPS_R = {wev.ZERO_EPS_R:g}'.replace('e-0', 'e-'),
            f'GATE_MAX_NOISE_RATIO = {wev.GATE_MAX_NOISE_RATIO}',
            f'GATE_MIN_EXCESS_NW_T = {wev.GATE_MIN_EXCESS_NW_T}',
            f'GATE_MIN_EXPECTANCY_R = {wev.GATE_MIN_EXPECTANCY_R}',
            f'GATE_MIN_PROFIT_FACTOR = {wev.GATE_MIN_PROFIT_FACTOR}',
            f'GATE_MAX_CENSORED_RATE = {wev.GATE_MAX_CENSORED_RATE}',
            f'GATE_PORTFOLIO_MIN_DIFF_T = {wev.GATE_PORTFOLIO_MIN_DIFF_T}',
            f'GATE_EXTENDED_WARN_MAX_EXCESS_BP = {wev.GATE_EXTENDED_WARN_MAX_EXCESS_BP}',
            f'GATE_EXTENDED_WARN_MAX_NW_T = {wev.GATE_EXTENDED_WARN_MAX_NW_T}',
            f'GATE_BREAKDOWN_MIN_TAIL_LIFT = {wev.GATE_BREAKDOWN_MIN_TAIL_LIFT}',
            f'GATE_BREAKDOWN_MIN_NW_T = {wev.GATE_BREAKDOWN_MIN_NW_T}',
            f'MIN_WARN_SIGNALS = {wev.MIN_WARN_SIGNALS}',
            f'MIN_WARN_DAYS = {wev.MIN_WARN_DAYS}',
            f'MIN_VALID_SIGNALS = {wev.MIN_VALID_SIGNALS}',
            f'MIN_OOS_TRADING_DAYS = {wev.MIN_OOS_TRADING_DAYS}',
            f'MIN_CROSS_SECTION_SYMBOLS = {wev.MIN_CROSS_SECTION_SYMBOLS}',
            '0.6%', '1.0%', 'expectancy_r_lower_bound', 'expectancy_r_upper_bound',
            'fixed_equal_slot_1_over_N', 'legacy_1m_tpb2', 'legacy_1m_tpb_lt2', 'PULLBACK_TURN_EPISODE_FIRST',
            'synchronized_symbol_count', 'horizon_sync_symbols', 'r_warn(d) - r_pool(d)', 'ALERT_COOLDOWN_BARS = 4',
            'SKIPPED', 'legacy_executable_fills', '+0.25%', '-0.25%',
            'W-G0', 'W-G1', 'W-G2', 'W-G3', 'W-G4', 'W-G5', 'W-G6', 'W-G7', 'W-G8',
            'INVALID', 'ACCEPT', 'PROVISIONAL', 'RADAR_ONLY', 'REJECT',
        )
        for needle in needles:
            self.assertIn(needle, text, f'Missing spec contract in WATCH_EVAL_STANDARD_CN.md: {needle}')

        for h in ('ret_close', 'ret_1d', 'ret_3d', 'ret_5d'):
            self.assertIn(h, wev.NW_LAGS_BY_HORIZON)

        for rel in ('watch/AGENTS.md', 'studies/AGENTS.md', 'watch/README.md', 'skills/market-watch/SKILL.md'):
            self.assertIn('WATCH_EVAL_STANDARD_CN.md', (ROOT / rel).read_text(encoding='utf-8'), rel)

    def test_behavioral_cost_latency_and_exit_ordering_contracts(self):
        # 1) Behavioral check: MARKET_COST_BP & COARSE_OPEN_SLIPPAGE_BP govern meta output
        d0 = '2026-01-05'
        cal = wev.SessionCalendar('US', [d0], is_authoritative=True)
        bars_1m = [
            Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0 + (m - 571) * 0.1, 1000.0)
            for m in range(571, 576)
        ]
        t2i = {b.time_key: i for i, b in enumerate(bars_1m)}
        # ENTRY_LATENCY_1M_BARS = 1 -> signal at 09:31 enters at 09:32 close!
        res_1m = wev._resolve_honest_entry(bars_1m[0], bars_1m, t2i, cal, path_tf=1, input_tf='1m')
        self.assertIsNotNone(res_1m)
        self.assertEqual(res_1m[0], wev.ENTRY_LATENCY_1M_BARS)
        self.assertAlmostEqual(res_1m[3], bars_1m[wev.ENTRY_LATENCY_1M_BARS].close, places=9)
        self.assertFalse(res_1m[4])  # entered at close

        # 2) Behavioral check: coarse vs 1m exit priority when BOTH stop_hit & breakdown_exit occur on bar j
        bars_exit = [
            Bar(f'{d0} 09:45:00', 100.0, 101.0, 99.0, 100.0, 1000.0),
            Bar(f'{d0} 10:00:00', 99.0, 99.5, 94.0, 98.0, 1000.0),  # open=99 > stop=95, low=94 <= stop=95!
        ]
        # Coarse mode (entered_at_open=True): breakdown exit executes at OPEN (99.0) BEFORE intrabar stop (95.0)!
        r_coarse = wev._simulate_complete_trade(
            bars_exit, 0, d0, 100.0, True, 95.0, 0.0, cal, {d0}, 0,
            path_tf=15, breakdown_exit_tks={f'{d0} 10:00:00'},
        )
        self.assertEqual(r_coarse['exit_reason'], 'breakdown_exit')
        self.assertAlmostEqual(r_coarse['net_ret'], -0.01, places=9)

        # 1m mode (entered_at_open=False): intrabar stop (95.0) executes BEFORE 1m close breakdown exit!
        bars_1m_exit = [
            Bar(f'{d0} 09:31:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            Bar(f'{d0} 09:32:00', 99.0, 99.5, 94.0, 98.0, 1000.0),
        ]
        r_1m_ex = wev._simulate_complete_trade(
            bars_1m_exit, 0, d0, 100.0, False, 95.0, 0.0, cal, {d0}, 0,
            path_tf=1, breakdown_exit_tks={f'{d0} 09:32:00'},
        )
        self.assertEqual(r_1m_ex['exit_reason'], 'stop_hit')
        self.assertAlmostEqual(r_1m_ex['net_ret'], -0.05, places=9)

        # 3) Behavioral check: default market costs reported accurately per market
        for mkt, expected_cost in wev.MARKET_COST_BP.items():
            rep = wev.run_evaluation_from_streams(
                symbol_items=[], profile=radar.get_profile(mkt), input_tf='5m',
                run_causality_audit=False,
            )
            self.assertAlmostEqual(rep['meta']['cost_bp'], expected_cost, places=9)
            self.assertAlmostEqual(rep['meta']['coarse_slippage_bp'], wev.COARSE_OPEN_SLIPPAGE_BP, places=9)


class TestWG0MartingaleCalibrationAndAlphaDetection(unittest.TestCase):
    """W-G0: Strict |NW-t| <= 2.0 unbiasedness on martingales AND positive detection of real alpha."""

    def test_zero_drift_martingale_unbiased_across_all_metrics(self):
        days = _trading_days('2025-01-02', 68)
        prof = radar.get_profile('US')
        items = []
        for s in range(40):
            raw_5m, daily = _gen_martingale_bars(9100 + s, days, step_min=5, sigma_bar=0.0024)
            items.append({'code': f'US.MG{s:02d}', 'raw_bars': raw_5m, 'daily_bars': daily})

        rep = wev.run_evaluation_from_streams(
            symbol_items=items, profile=prof, input_tf='5m',
            start_date=days[24], end_date=days[-7], cost_bp_override=0.0,
            market_calendar=days, run_causality_audit=True,
        )
        self.assertEqual(rep['gates']['W-G1_causality']['status'], 'PASS')
        self.assertEqual(rep['meta']['synchronized_symbol_count'], 40)
        comb = rep['entry_by_archetype']['ALL_BULL_COMBINED']
        self.assertGreater(comb['n_emitted'], 200)

        for h in ('ret_close', 'ret_1d', 'ret_3d'):
            exc = comb['horizons'][h]['primary_excess']
            self.assertEqual(comb['horizons'][h]['primary_benchmark'], 'cross_section_pool')
            self.assertIsNotNone(exc['nw_t'])
            self.assertLessEqual(abs(exc['nw_t']), wev.GATE_NULL_MAX_ABS_T, f'Bias on {h}: {exc}')
            self.assertFalse(exc['boot_degenerate'])
            self.assertLessEqual(exc['boot_ci_low_bp'], 0.0, f'CI excludes 0 on {h}: {exc}')
            self.assertGreaterEqual(exc['boot_ci_high_bp'], 0.0, f'CI excludes 0 on {h}: {exc}')

        for tb_key in ('intraday_triple_barrier', 'swing_triple_barrier'):
            tb = comb[tb_key]
            self.assertIsNotNone(tb['expectancy_r'])
            self.assertIsNotNone(tb['nw_t'])
            self.assertLessEqual(abs(tb['nw_t']), wev.GATE_NULL_MAX_ABS_T, f'TB bias on {tb_key}: {tb}')
            self.assertLessEqual(tb['expectancy_r_lower_bound'], tb['expectancy_r'])
            self.assertGreaterEqual(tb['expectancy_r_upper_bound'], tb['expectancy_r'])
            self.assertGreater(tb['upper_first_rate'], 0.40)
            self.assertLess(tb['upper_first_rate'], 0.60)

        sw = comb['swing_trade']
        self.assertIsNotNone(sw['expectancy_r'])
        self.assertIsNotNone(sw['nw_t'])
        self.assertLessEqual(abs(sw['nw_t']), wev.GATE_NULL_MAX_ABS_T, f'Swing bias: {sw}')
        self.assertLess(abs(rep['unconditional_universe']['ret_close']), 10.0)

        brk_lift = rep['warnings']['breakdown_risk']['tail_atr_3d']['lift']
        self.assertIsNotNone(brk_lift)
        self.assertGreater(brk_lift, 0.75)
        self.assertLess(brk_lift, 1.35)

    def test_planted_true_trend_alpha_is_positively_detected(self):
        days = _trading_days('2025-01-02', 68)
        prof = radar.get_profile('US')
        items = []
        for s in range(40):
            raw_5m, daily = _gen_martingale_bars(
                8200 + s, days, step_min=5, sigma_bar=0.0024,
                regime_drift_per_day=0.0060, regime_block_days=16,
            )
            items.append({'code': f'US.AL{s:02d}', 'raw_bars': raw_5m, 'daily_bars': daily})

        rep = wev.run_evaluation_from_streams(
            symbol_items=items, profile=prof, input_tf='5m',
            start_date=days[24], end_date=days[-7], cost_bp_override=5.0,
            market_calendar=days, run_causality_audit=False,
        )
        comb = rep['entry_by_archetype']['ALL_BULL_COMBINED']
        h3_exc = comb['horizons']['ret_3d']['primary_excess']
        self.assertIsNotNone(h3_exc['mean_bp'])
        self.assertGreater(h3_exc['mean_bp'], 15.0, h3_exc)
        self.assertGreater(h3_exc['nw_t'], 1.5, h3_exc)
        sw = comb['swing_trade']
        self.assertGreater(sw['expectancy_r'], 0.0, sw)
        self.assertGreater(sw['profit_factor'], 1.05, sw)

    def test_1m_portfolio_comparison_vs_legacy_is_unbiased_on_martingale(self):
        days = _trading_days('2025-01-02', 52)
        prof = radar.get_profile('US')
        smc = wev._load_smc_watch()
        items = []
        for s in range(6):
            raw_1m, daily = _gen_martingale_bars(7700 + s, days, step_min=1, sigma_bar=0.0011)
            items.append({'code': f'US.L{s}', 'raw_bars': raw_1m, 'daily_bars': daily})

        rep = wev.run_evaluation_from_streams(
            symbol_items=items, profile=prof, input_tf='1m',
            start_date=days[24], end_date=days[-7], cost_bp_override=0.0,
            market_calendar=days, smc_mod=smc, run_causality_audit=True,
        )
        self.assertEqual(rep['gates']['W-G1_causality']['status'], 'PASS')
        self.assertIsNotNone(rep['meta']['legacy_sha256'])
        self.assertIsNotNone(rep['portfolio']['legacy_1m_tpb2'])
        self.assertLess(rep['noise_ratio_vs_legacy_1m'], 0.25)
        vs_leg = rep['portfolio']['mtf_vs_legacy_1m']
        self.assertIsNotNone(vs_leg['daily_diff_nw_t'])
        self.assertLessEqual(abs(vs_leg['daily_diff_nw_t']), wev.GATE_NULL_MAX_ABS_T, vs_leg)


class TestCodexRound1AndRound2Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 closure across Codex R1 & R2."""

    def test_p0_1_wg1_rejects_flat_zero_emissions_retains_mismatch_and_checks_price(self):
        days = _trading_days('2025-01-02', 30)
        prof = radar.get_profile('US')

        # 1) Flat fixture with 0 emissions across ALL groups MUST return EMPTY -> W-G1 FAIL & INVALID!
        flat_5m = [
            Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.0, 100.0, 100.0, 1000.0)
            for d in days for m in range(575, 961, 5)
        ]
        flat_daily = [Bar(d, 100.0, 100.0, 100.0, 100.0, 78000.0) for d in days]
        st, _nchk, nev = wev.audit_evaluator_prefix_invariance(
            code='US.FLAT', profile=prof, input_tf='5m', daily_bars=flat_daily,
            raw_bars=flat_5m, start_date=days[22], end_date=days[-2],
            session_cal=wev.SessionCalendar('US', days, is_authoritative=True),
        )
        self.assertEqual(st, 'EMPTY')
        self.assertEqual(nev, 0)
        rep_flat = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'US.FLAT', 'raw_bars': flat_5m, 'daily_bars': flat_daily}],
            profile=prof, input_tf='5m', start_date=days[22], end_date=days[-2],
            market_calendar=days, run_causality_audit=True,
        )
        self.assertEqual(rep_flat['gates']['W-G1_causality']['status'], 'FAIL')
        self.assertEqual(rep_flat['verdict'], 'INVALID')

        # 2) Injected mismatch on symbol 1 MUST lock causality_state='FAIL' (NEVER overwritten by clean symbol 2!)
        raw_clean, d_clean = _gen_martingale_bars(101, days, step_min=5, sigma_bar=0.0025)
        call_n = {'i': 0}
        real_audit = wev.audit_evaluator_prefix_invariance

        def _fake_audit(**kwargs):
            call_n['i'] += 1
            if call_n['i'] == 1:
                return ('FAIL', 0, 0)
            return real_audit(**kwargs)

        with patch.object(wev, 'audit_evaluator_prefix_invariance', side_effect=_fake_audit):
            rep_fail = wev.run_evaluation_from_streams(
                symbol_items=[
                    {'code': 'US.BAD', 'raw_bars': raw_clean, 'daily_bars': d_clean},
                    {'code': 'US.GOOD', 'raw_bars': raw_clean, 'daily_bars': d_clean},
                ],
                profile=prof, input_tf='5m', start_date=days[22], end_date=days[-2],
                market_calendar=days, run_causality_audit=True,
            )
        self.assertEqual(call_n['i'], 1)  # stopped auditing after locked FAIL!
        self.assertEqual(rep_fail['gates']['W-G1_causality']['status'], 'FAIL')
        self.assertEqual(rep_fail['verdict'], 'INVALID')

        # 3) Future daily row still preserves historical signals identically
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        r_none = wev.evaluate_symbol(
            code='US.FUT', profile=prof, input_tf='5m', daily_bars=[],
            raw_bars=raw_clean, start_date=days[22], end_date=days[-2],
            cost_bp_override=0.0, session_cal=cal,
        )
        r_fut = wev.evaluate_symbol(
            code='US.FUT', profile=prof, input_tf='5m',
            daily_bars=[Bar('2026-12-31', 100.0, 105.0, 95.0, 102.0, 1e6)],
            raw_bars=raw_clean, start_date=days[22], end_date=days[-2],
            cost_bp_override=0.0, session_cal=cal,
        )
        self.assertEqual([e.sig_time_key for e in r_none['mtf_bull']], [e.sig_time_key for e in r_fut['mtf_bull']])

        # 4) Entry price mutation between full and prefix run MUST be caught as FAIL!
        real_eval = wev.evaluate_symbol
        eval_calls = {'n': 0}

        def _mutated_price_eval(**kwargs):
            res = real_eval(**kwargs)
            eval_calls['n'] += 1
            if eval_calls['n'] == 2:  # first prefix call
                for lst_key in ('mtf_bull', 'd1_only', 'd1_mid', 'pullback_wait'):
                    if res[lst_key]:
                        ev0 = res[lst_key][0]
                        if ev0.entry_px is not None:
                            ev0.entry_px = ev0.entry_px * 1.05
                            break
            return res

        with patch.object(wev, 'evaluate_symbol', side_effect=_mutated_price_eval):
            st_px, _, _ = wev.audit_evaluator_prefix_invariance(
                code='US.PX', profile=prof, input_tf='5m', daily_bars=d_clean,
                raw_bars=raw_clean, start_date=days[22], end_date=days[-2], session_cal=cal,
            )
        self.assertEqual(st_px, 'FAIL')

    def test_p0_2_wg8_requires_30_valid_outcomes_and_5_actually_synchronized_symbols(self):
        days = _trading_days('2026-01-05', 30)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)

        # Case A: 26 unfilled + 4 valid outcomes -> W-G8 INSUFFICIENT
        accum_a = wev.UniverseAccumulators()
        for s in range(5):
            for d in days:
                accum_a.add_point(f'US.P{s}', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
        evts_a = [
            _make_entry_event(
                code=f'US.P{k % 5}', sig_day=days[k], sig_time_key=f'{days[k]} 16:00:00',
                has_entry=False, ret_close=None, ret_1d=None, ret_3d=None, ret_5d=None,
            )
            for k in range(26)
        ] + [
            _make_entry_event(
                code=f'US.P{k % 5}', sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_3d=0.05, target_day_3d=d, swing_trade_r=2.0, swing_trade_ret=0.05,
            )
            for k, d in enumerate((days[2], days[5], days[20], days[24]))
        ]
        rep_a = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=5.0,
            coarse_slip_bp=2.0, cost_dec=0.0007, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=[f'US.P{s}' for s in range(5)], total_stock_days=150,
            all_eval_days=set(days), session_cal=cal, accum=accum_a,
            mtf_bull=evts_a, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep_a['gates']['W-G8_sufficiency']['status'], 'INSUFFICIENT')
        self.assertNotEqual(rep_a['verdict'], 'ACCEPT')

        # Case B (R2 P0.2 exact repro): 30 valid outcomes across 2 synchronized symbols
        # PLUS 3 symbols whose slots NEVER overlap with any other symbol (0 synchronized matches)!
        accum_b = wev.UniverseAccumulators()
        for d in days:
            # Only US.S0 and US.S1 overlap at 10:00:00 (count == 2)
            accum_b.add_point('US.S0', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
            accum_b.add_point('US.S1', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
            # US.ISO1/2/3 live at disjoint timestamps (count == 1 each -> zero synchronized comparisons!)
            accum_b.add_point('US.ISO1', 'ret_3d', f'{d} 11:05:00', d, d, 0.0)
            accum_b.add_point('US.ISO2', 'ret_3d', f'{d} 12:05:00', d, d, 0.0)
            accum_b.add_point('US.ISO3', 'ret_3d', f'{d} 13:05:00', d, d, 0.0)

        evts_b = [
            _make_entry_event(
                code=('US.S0' if i % 2 == 0 else 'US.S1'),
                sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=0.03 + 0.002 * (i % 3), ret_5d=None,
                target_day_3d=d, swing_trade_r=1.5 + 0.1 * (i % 3), swing_trade_ret=0.03,
            )
            for i, d in enumerate(days)
        ]
        rep_b = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=5.0,
            coarse_slip_bp=2.0, cost_dec=0.0007, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.S0', 'US.S1', 'US.ISO1', 'US.ISO2', 'US.ISO3'], total_stock_days=150,
            all_eval_days=set(days), session_cal=cal, accum=accum_b,
            mtf_bull=evts_b, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep_b['meta']['eligible_symbol_count'], 5)
        self.assertEqual(rep_b['meta']['synchronized_symbol_count'], 2)
        self.assertEqual(rep_b['gates']['W-G8_sufficiency']['status'], 'INSUFFICIENT')
        self.assertEqual(rep_b['verdict'], 'PROVISIONAL')

    def test_p1_2_shared_daily_outage_not_authoritative_and_explicit_calendar_preserved(self):
        # 1) Two stock daily feeds both omitting Tuesday (no index, no explicit calendar)
        # MUST keep calendar_is_authoritative=False and reject Mon -> Wed!
        mon, wed = '2026-01-05', '2026-01-07'
        prof = radar.get_profile('US')
        items = [
            {
                'code': f'US.GAP{k}',
                'raw_bars': [
                    Bar(f'{mon} 16:00:00', 100.0, 101.0, 99.0, 100.0, 1000.0),
                    Bar(f'{wed} 09:35:00', 101.0, 102.0, 100.0, 101.5, 1000.0),
                ],
                'daily_bars': [
                    Bar(mon, 100.0, 101.0, 99.0, 100.0, 1e6),
                    Bar(wed, 101.0, 102.0, 100.0, 101.5, 1e6),
                ],
            }
            for k in range(2)
        ]
        rep = wev.run_evaluation_from_streams(
            symbol_items=items, profile=prof, input_tf='5m', run_causality_audit=False,
        )
        self.assertFalse(rep['meta']['calendar_is_authoritative'])
        non_auth = wev.SessionCalendar('US', [mon, wed], is_authoritative=False)
        self.assertIsNone(non_auth.target_day(mon, 1))
        self.assertFalse(non_auth.is_immediate_next_day(mon, wed))

        # 2) Explicit regular US day in calendar MUST NOT be reclassified as half-day when index stops at 13:00!
        reg_day = '2026-01-06'
        trunc_idx_5m = [
            Bar(f'{reg_day} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.5, 1e5)
            for m in range(575, 781, 5)  # stops at 13:00 outage!
        ]
        ib = wev.IndexBenchmark(
            trunc_idx_5m, [], prof, path_tf=5, index_source_tf=5,
            explicit_half_days=set(), allow_infer_half_days=False,
        )
        self.assertNotIn(reg_day, ib.inferred_half_days)
        self.assertIsNone(ib.forward_returns(f'{reg_day} 10:00:00', reg_day, True, wev.SessionCalendar('US', [reg_day], is_authoritative=True))[0])

        # Also in run_evaluation_from_streams with default-constructed index_bench + explicit market_calendar
        ib_inferred = wev.IndexBenchmark(trunc_idx_5m, [], prof, path_tf=5, index_source_tf=5)
        self.assertIn(reg_day, ib_inferred.inferred_half_days)
        rep_exp = wev.run_evaluation_from_streams(
            symbol_items=[], profile=prof, input_tf='5m',
            index_bench=ib_inferred, market_calendar=[reg_day], half_days=set(),
            run_causality_audit=False,
        )
        self.assertEqual(rep_exp['meta']['half_days_count'], 0)

    def test_p1_3_hk_1m_index_resampled_to_5m_and_15m_aligns_closing_cutoff(self):
        d0 = '2026-01-05'
        prof_hk = radar.get_profile('HK')
        # Complete HK 1m index: 09:31..12:00 and 13:01..15:59 (excluding 09:30 & 16:00 auctions)
        hk_1m_idx = (
            [Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0) for m in range(571, 721)]
            + [
                Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 110.5, 99.5, 110.0 if m >= 945 else 100.0, 1000.0)
                for m in range(781, 960)
            ]
        )
        cal = wev.SessionCalendar('HK', [d0], is_authoritative=True)

        # HK 5m path ends at 15:55 (NOT 15:59!) -> resampled index MUST return exact +10% ret_close!
        ib5 = wev.IndexBenchmark(hk_1m_idx, [], prof_hk, path_tf=5, index_source_tf=1)
        rc5, _, _, _ = ib5.forward_returns(f'{d0} 10:00:00', d0, True, cal)
        self.assertIsNotNone(rc5)
        self.assertAlmostEqual(rc5, 0.10, places=6)

        # HK 15m path ends at 15:45 (NOT 15:59!) -> resampled index MUST return exact +10% ret_close!
        ib15 = wev.IndexBenchmark(hk_1m_idx, [], prof_hk, path_tf=15, index_source_tf=1)
        rc15, _, _, _ = ib15.forward_returns(f'{d0} 10:00:00', d0, True, cal)
        self.assertIsNotNone(rc15)
        self.assertAlmostEqual(rc15, 0.10, places=6)

    def test_p1_4_hk_alias_zero_padding_canonicalization_rejects_duplicate_peer(self):
        self.assertEqual(wev._canonical_for_market('7', 'HK'), 'HK.00007')
        self.assertEqual(wev._canonical_for_market('HK.7', 'HK'), 'HK.00007')
        self.assertEqual(wev._canonical_for_market('00007', 'HK'), 'HK.00007')
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            header = 'time_key,open,high,low,close,volume\n2026-01-05 09:35:00,10,11,9,10.5,100\n'
            (p / '7.csv').write_text(header, encoding='utf-8')
            (p / 'HK.7.csv').write_text(header, encoding='utf-8')
            with self.assertRaises(ValueError):
                list(wev._iter_dir_symbols(p, 'HK', 'HK.800000', None))

    def test_p1_6_internal_gap_occupancy_fixed_slot_weights_and_tail_runout(self):
        days = _trading_days('2026-01-05', 10)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)

        # 1) Internal gap on d0 censors trade 1 -> MUST block second entry on d2 through max_end_day (d5)!
        bars_gap = [
            Bar(f'{days[0]} 09:45:00', 100.0, 101.0, 99.0, 100.5, 1000.0),
            # internal gap: missing 10:00..16:00 on days[0]!
            Bar(f'{days[2]} 09:45:00', 102.0, 103.0, 101.0, 102.5, 1000.0),
            Bar(f'{days[2]} 10:00:00', 102.5, 103.0, 102.0, 102.5, 1000.0),
            Bar(f'{days[6]} 09:45:00', 105.0, 106.0, 104.0, 105.5, 1000.0),
            Bar(f'{days[6]} 10:00:00', 105.5, 106.0, 105.0, 105.5, 1000.0),
        ]
        specs = [
            (0, bars_gap[0], days[0], 100.0, True, 90.0),  # censored on gap, max_end_day = days[5]
            (1, bars_gap[1], days[2], 102.0, True, 92.0),  # MUST be blocked (days[2] <= days[5])!
            (3, bars_gap[3], days[6], 105.0, True, 95.0),  # allowed after max_end_day (days[6] > days[5])
        ]
        ptrades = wev._build_non_overlapping_portfolio(
            'US.GAP', specs, bars_gap, 0.0, cal, set(days), 5, path_tf=15, breakdown_exit_tks=None,
        )
        self.assertEqual([t.entry_day for t in ptrades], [days[0], days[6]])
        self.assertTrue(ptrades[0].censored)

        # 2) Decision-time fixed equal slot `1 / N`: morning trade weight is invariant to afternoon entries!
        tr_morning = wev.PortfolioTrade('US.A', days[0], days[0], 0.10, 1.0, False, 'breakdown_exit', ((days[0], 0.10),))
        tr_afternoon = wev.PortfolioTrade('US.B', days[0], days[0], 0.00, 0.0, False, 'session_close', ((days[0], 0.00),))
        _, ser_a_only = wev._summarize_portfolio([tr_morning], days[:2], cal.day_to_idx, universe_size=4)
        _, ser_a_plus_b = wev._summarize_portfolio([tr_morning, tr_afternoon], days[:2], cal.day_to_idx, universe_size=4)
        self.assertAlmostEqual(ser_a_only[days[0]], 0.025, places=12)
        self.assertAlmostEqual(ser_a_plus_b[days[0]], 0.025, places=12)  # NOT shifted from 10% to 5%!

        # 3) Tail-day signal filled next morning (day 2) and closed +5d later (day 7) at +20%
        # MUST be captured inside fixed_port_days (i1 + SWING_MAX_HOLD_DAYS + 2)!
        eval_days = set(days[:2])  # eval window ends at days[1]; close signal fills on days[2], exits on days[7]
        tail_tr = wev.PortfolioTrade(
            'US.TAIL', days[2], days[7], 0.20, 2.0, False, 'max_hold_close',
            ((days[7], 0.20),),
        )
        rep_tail = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=5.0,
            coarse_slip_bp=2.0, cost_dec=0.0007, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[1], is_oos=False,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.TAIL'], total_stock_days=2,
            all_eval_days=eval_days, session_cal=cal, accum=wev.UniverseAccumulators(),
            mtf_bull=[], mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[tail_tr], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertIn(days[7], rep_tail['portfolio']['mtf']['daily_series'])
        self.assertAlmostEqual(rep_tail['portfolio']['mtf']['total_return_pct'], 20.0, places=2)

    def test_p1_8_missing_1m_legacy_baseline_is_insufficient_never_na(self):
        days = _trading_days('2026-01-05', 30)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        accum = wev.UniverseAccumulators()
        for s in range(5):
            for d in days:
                accum.add_point(f'US.S{s}', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
        evts = [
            _make_entry_event(
                code=f'US.S{i % 5}', sig_day=d, sig_time_key=f'{d} 09:59:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=0.04 + 0.001 * (i % 4), ret_5d=None,
                target_day_3d=d, swing_trade_r=1.5 + 0.1 * (i % 4), swing_trade_ret=0.04,
            )
            for i, d in enumerate(days)
        ]
        rep = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='1m', base_cost_bp=5.0,
            coarse_slip_bp=0.0, cost_dec=0.0005, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=[f'US.S{s}' for s in range(5)], total_stock_days=150,
            all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=evts, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=True, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep['gates']['W-G2_noise_reduction']['status'], 'INSUFFICIENT')
        self.assertEqual(rep['gates']['W-G5_portfolio_vs_legacy']['status'], 'INSUFFICIENT')
        self.assertEqual(rep['verdict'], 'PROVISIONAL')

    def test_p1_10_dual_touch_bounds_bracket_true_martingale_zero(self):
        d0 = '2026-01-05'
        cal = wev.SessionCalendar('US', [d0], is_authoritative=True)
        # Dual-touch bar with exact open == entry_px: r_mid=0, r_lo=-1, r_hi=+1
        bars_tie = [
            Bar(f'{d0} 09:45:00', 1.0, 1.02, 0.98, 1.0, 1000.0),
            Bar(f'{d0} 10:00:00', 1.0, 1.15, 0.85, 1.0, 1000.0),
        ]
        r_mid, r_lo, r_hi, sign, cens, ambig = wev._simulate_symmetric_triple_barrier(
            bars_tie, 0, d0, 1.0, False, 0.1, 0.0, cal, {d0}, 0, path_tf=15
        )
        self.assertFalse(cens)
        self.assertTrue(ambig)
        self.assertEqual(sign, 0)
        self.assertAlmostEqual(r_mid, 0.0, places=12)
        self.assertAlmostEqual(r_lo, -1.0, places=12)
        self.assertAlmostEqual(r_hi, 1.0, places=12)

        # Codex R2 martingale distribution: 3 upper (+1), 1 dual-touch (lo=-1, hi=+1, mid=0), 2 lower (-1)
        # True lower-then-upper expectancy = 0.0R -> bounds [-0.1667, +0.3333] MUST bracket 0.0R!
        evts = [
            _make_entry_event(code='US.DT', sig_day=d0, sig_time_key=f'{d0} 09:45:00', entry_day=d0, entry_time_key=f'{d0} 10:00:00', swing_tb_r=1.0, swing_tb_r_lo=1.0, swing_tb_r_hi=1.0, swing_tb_win=1)
            for _ in range(3)
        ] + [
            _make_entry_event(code='US.DT', sig_day=d0, sig_time_key=f'{d0} 09:45:00', entry_day=d0, entry_time_key=f'{d0} 10:00:00', swing_tb_r=0.0, swing_tb_r_lo=-1.0, swing_tb_r_hi=1.0, swing_tb_win=0, swing_tb_ambig=True)
        ] + [
            _make_entry_event(code='US.DT', sig_day=d0, sig_time_key=f'{d0} 09:45:00', entry_day=d0, entry_time_key=f'{d0} 10:00:00', swing_tb_r=-1.0, swing_tb_r_lo=-1.0, swing_tb_r_hi=-1.0, swing_tb_win=-1)
            for _ in range(2)
        ]
        blk = wev._summarize_r_block(
            evts, 'swing_tb_r', None, 'swing_tb_win', 'swing_tb_ambig',
            ('swing_tb_r_lo', 'swing_tb_r_hi'), 5, cal.day_to_idx, [d0], seed=wev.DEFAULT_SEED, tag='dt',
        )
        self.assertEqual(blk['ambiguous_dual_touch_count'], 1)
        self.assertLessEqual(blk['expectancy_r_lower_bound'], 0.0)
        self.assertGreaterEqual(blk['expectancy_r_upper_bound'], 0.0)

    def test_p1_11_pullback_warmup_and_one_to_one_episode_accounting(self):
        days = _trading_days('2025-01-02', 45)
        prof = radar.get_profile('US')
        raw_5m, daily = _gen_martingale_bars(303, days, step_min=5, sigma_bar=0.0025)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        full = wev.evaluate_symbol(
            code='US.PB', profile=prof, input_tf='5m', daily_bars=daily,
            raw_bars=raw_5m, start_date=days[20], end_date=days[-5], session_cal=cal,
        )
        # 1) Nested D1 ablation strictly BULL
        for ev in full['d1_only'] + full['d1_mid'] + full['full_bull_d1']:
            self.assertEqual(ev.daily_bias, 'BULL')
        # 2) Episode parity invariant: 0 <= len(ep_first_turn) <= len(pullback_wait)
        self.assertLessEqual(len(full['pullback_turn_episode_first']), len(full['pullback_wait']))
        # 3) Moving start_date forward NEVER manufactures a new PULLBACK_WAIT that didn't exist in full!
        full_wait_tks = {e.sig_time_key for e in full['pullback_wait']}
        for shift_day in days[22:36]:
            shifted = wev.evaluate_symbol(
                code='US.PB', profile=prof, input_tf='5m', daily_bars=daily,
                raw_bars=raw_5m, start_date=shift_day, end_date=days[-5], session_cal=cal,
            )
            shifted_wait_tks = {e.sig_time_key for e in shifted['pullback_wait']}
            self.assertTrue(
                shifted_wait_tks.issubset(full_wait_tks),
                f'Shifting start_date={shift_day} manufactured fake PULLBACK_WAIT: {shifted_wait_tks - full_wait_tks}',
            )
            self.assertLessEqual(len(shifted['pullback_turn_episode_first']), len(shifted['pullback_wait']))

    def test_new_p1a_p1b_p1c_constant_loss_wg3_twosample_wg7b_and_scheduled_intraday_eligibility(self):
        # 1) New P1-A: Constant -1000bp ret_5d (zero variance) MUST fail W-G3 even when ret_3d passes!
        days = _trading_days('2026-01-05', 30)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        accum = wev.UniverseAccumulators()
        for s in range(5):
            for d in days:
                accum.add_point(f'US.S{s}', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
                accum.add_point(f'US.S{s}', 'ret_5d', f'{d} 10:00:00', d, d, 0.0)
        evts_crash5 = [
            _make_entry_event(
                code=f'US.S{i % 5}', sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=0.04 + 0.002 * (i % 3), ret_5d=-0.10,  # constant -1000bp!
                target_day_3d=d, target_day_5d=d, swing_trade_r=1.5 + 0.1 * (i % 3), swing_trade_ret=0.04,
            )
            for i, d in enumerate(days)
        ]
        rep_c5 = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=0.0,
            coarse_slip_bp=0.0, cost_dec=0.0, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=[f'US.S{s}' for s in range(5)], total_stock_days=150,
            all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=evts_crash5, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep_c5['gates']['W-G3_unbiased_excess']['by_archetype']['BASE_BREAKOUT'], 'FAIL')
        self.assertNotEqual(rep_c5['verdict'], 'ACCEPT')

        # 2) New P1-B: Codex exact 5-day tail fixture -> lift=1.304, two-sample NW-t ≈ 0.651 < 1.0 -> W-G7b FAIL!
        d5 = days[:5]
        accum_tail = wev.UniverseAccumulators()
        pool_hits_spec = [96, 96, 18, 10, 10]
        warn_hits_spec = [2, 2, 1, 2, 2]
        warns_tail: list[wev.WarnEvent] = []
        for d, ph, wh in zip(d5, pool_hits_spec, warn_hits_spec):
            for k in range(100):
                accum_tail.add_tail_obs(d, fixed_hit=(k < ph), atr_hit=(k < ph))
            for k in range(3):
                hit = (k < wh)
                warns_tail.append(wev.WarnEvent(
                    code=f'US.W{k}', sig_day=d, sig_time_key=f'{d} 10:00:00',
                    entry_day=d, entry_time_key=f'{d} 10:05:00', entry_px=100.0,
                    state='BREAKDOWN_RISK', has_entry=True, daily_bias='BEAR', index_regime='BEAR',
                    ret_close=0.0, ret_1d=0.0, ret_3d=(-0.05 if hit else 0.0), ret_5d=0.0,
                    target_day_1d=d, target_day_3d=d, target_day_5d=d,
                    idx_ret_close=0.0, idx_ret_1d=0.0, idx_ret_3d=0.0, idx_ret_5d=0.0,
                    mfe_3d=0.0, mae_3d=0.05, tail_fixed_3d=hit, tail_atr_3d=hit,
                ))
        rep_tail = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=5.0,
            coarse_slip_bp=2.0, cost_dec=0.0007, seed=wev.DEFAULT_SEED,
            start_date=d5[0], end_date=d5[-1], is_oos=False,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.W0', 'US.W1', 'US.W2'], total_stock_days=15,
            all_eval_days=set(d5), session_cal=cal, accum=accum_tail,
            mtf_bull=[], mtf_warn=warns_tail, d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        t_atr = rep_tail['warnings']['breakdown_risk']['tail_atr_3d']
        self.assertAlmostEqual(t_atr['lift'], 1.304, places=3)
        self.assertAlmostEqual(t_atr['excess_rate_nw_t'], 0.651, places=2)
        self.assertEqual(rep_tail['gates']['W-G7_warning_roles']['breakdown_risk'], 'FAIL')

        # 3) New P1-C: 09:50 fill with outage stopping feed at 10:10 MUST still count as intraday-eligible & censored!
        days_o = _trading_days('2025-01-02', 26)
        prof = radar.get_profile('US')
        raw_full, d_full = _gen_martingale_bars(555, days_o, step_min=5, sigma_bar=0.0025)
        outage_day = days_o[-1]
        # Force D1 BULL on outage_day by ensuring rising prior daily closes, and truncate outage_day after 10:10!
        rising_daily = [Bar(d, 100.0 + i, 102.0 + i, 99.0 + i, 101.0 + i, 1e6) for i, d in enumerate(days_o[:-1])]
        raw_outage = [b for b in raw_full if b.day < outage_day] + [
            Bar(f'{outage_day} {m // 60:02d}:{m % 60:02d}:00', 130.0, 130.1, 129.9, 130.0, 1000.0)
            for m in range(575, 611, 5)  # 09:35..10:10 only!
        ]
        res_out = wev.evaluate_symbol(
            code='US.OUT', profile=prof, input_tf='5m', daily_bars=rising_daily,
            raw_bars=raw_outage, start_date=outage_day, end_date=outage_day,
            session_cal=wev.SessionCalendar('US', days_o, is_authoritative=True),
        )
        # D1_ONLY fires on outage_day 09:45 -> enters 09:50 -> feed dies at 10:10 -> MUST be intraday_trade_censored=True!
        self.assertEqual(len(res_out['d1_only']), 1)
        self.assertTrue(res_out['d1_only'][0].has_entry)
        self.assertTrue(res_out['d1_only'][0].intraday_trade_censored)

    def test_p2_1_to_p2_5_bootstrap_rounding_hk_auction_cn_unsorted_and_exact_daily_series(self):
        days = _trading_days('2026-01-05', 14)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)

        # P2.1a: 1 active day in 12-day calendar -> bootstrap degenerate=True
        b1 = wev.block_bootstrap_ci({days[0]: [0.01]}, days[:12], block_days=5, n_draws=100)
        self.assertTrue(b1['degenerate'])
        self.assertIsNone(b1['ci_low'])

        # P2.1b: Unrounded W-G2 comparison: 12501 / 50000 = 0.25002 -> MUST FAIL (not round to 0.2500 PASS!)
        g_unrnd, v_unrnd, _ = wev._evaluate_gates(
            by_archetype={
                a: wev._summarize_entry_group([], 10, 0.0, None, cal.day_to_idx, days, seed=1, tag=a)
                for a in (*wev.PRIMARY_BULL_ARCHETYPES, 'ALL_BULL_COMBINED')
            },
            events_by_arch={a: [] for a in (*wev.PRIMARY_BULL_ARCHETYPES, 'ALL_BULL_COMBINED')},
            cost_dec=0.0, universe_accum=None, covered_days=days,
            warnings_summary=wev._summarize_warnings([], 10, None, set(), set(), cal.day_to_idx, days, seed=1),
            portfolio_summary={
                'legacy_1m': {'active_days': 10, 'n_trades': 10, 'censored_trades': 0},
                'mtf_vs_legacy_1m': {'port_days': 10, 'daily_diff_bp': 0.0, '_raw_daily_diff_bp': 0.0, '_raw_daily_diff_nw_t': None},
            },
            raw_noise_ratio=12501 / 50000,
            is_1m_track=True, has_legacy_baseline=True, legacy_exec_total=10,
            synchronized_symbol_count=5, eval_days_count=20,
            causality_status='PASS', causality_detail='ok', is_oos=True,
        )
        self.assertEqual(g_unrnd['W-G2_noise_reduction']['status'], 'FAIL')
        self.assertEqual(v_unrnd, 'REJECT')

        # P2.4: Exact unrounded float daily_series preserves -0.00004bp constant difference!
        tiny_ret = -4e-9  # -0.00004 bp
        mtf_tr = [wev.PortfolioTrade('US.T', d, d, tiny_ret, -0.001, False, 'session_close', ((d, tiny_ret),)) for d in days[:5]]
        leg_tr = [wev.PortfolioTrade('US.T', d, d, 0.0, 0.0, False, 'session_close', ((d, 0.0),)) for d in days[:5]]
        rep_tiny = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='1m', base_cost_bp=5.0,
            coarse_slip_bp=0.0, cost_dec=0.0005, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[4], is_oos=False,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.T'], total_stock_days=5,
            all_eval_days=set(days[:5]), session_cal=cal, accum=wev.UniverseAccumulators(),
            mtf_bull=[], mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=mtf_tr, d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=leg_tr, legacy_tpb2_trades=leg_tr,
            legacy_buy_total=100, legacy_buy_tpb2_total=100,
            is_1m_track=True, has_legacy_baseline=True, legacy_sha256='abc',
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep_tiny['gates']['W-G5_portfolio_vs_legacy']['status'], 'FAIL')
        # Recompute independently from exported JSON daily_series -> MUST still see exact negative difference!
        mtf_ser = rep_tiny['portfolio']['mtf']['daily_series']
        leg_ser = rep_tiny['portfolio']['legacy_1m']['daily_series']
        recomp_diffs = [mtf_ser[d] - leg_ser[d] for d in days[:5]]
        self.assertTrue(all(x < 0.0 for x in recomp_diffs))
        self.assertAlmostEqual(recomp_diffs[0], tiny_ret, places=15)

        # P2.2: HK 09:30 opening auction bar MUST NOT shift legacy 1m smc_watch marks!
        d_hk = '2026-01-05'
        prof_hk = radar.get_profile('HK')
        smc = wev._load_smc_watch()
        rng = random.Random(42)
        p = 50.0
        hk_cont = []
        for m in list(range(571, 640)):
            o = p
            c = o * math.exp(rng.gauss(0.0, 0.002))
            hk_cont.append(Bar(f'{d_hk} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
            p = c
        hk_with_auction = [Bar(f'{d_hk} 09:30:00', 50.0, 50.0, 50.0, 50.0, 10000.0)] + hk_cont
        cal_hk = wev.SessionCalendar('HK', [d_hk], is_authoritative=True)
        r_no_auc = wev.evaluate_symbol(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=hk_cont, smc_mod=smc, session_cal=cal_hk)
        r_with_auc = wev.evaluate_symbol(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=hk_with_auction, smc_mod=smc, session_cal=cal_hk)
        self.assertEqual(r_no_auc['legacy_sig_audit'], r_with_auc['legacy_sig_audit'])

        # P2.3a: Unsorted CN streams [A, B] vs [B, A] MUST return BOTH A and B (never drop A!)
        with tempfile.TemporaryDirectory() as tmp:
            cn15 = Path(tmp) / 'cn15.csv'
            cn60 = Path(tmp) / 'cn60.csv'
            cn15.write_text(
                'code,time_key,open,high,low,close,volume\n'
                f'SH.600001,{days[0]} 09:45:00,10,11,9,10.5,100\n'
                f'SH.600519,{days[0]} 09:45:00,100,101,99,100.5,100\n',
                encoding='utf-8',
            )
            cn60.write_text(
                'code,time_key,open,high,low,close,volume\n'
                f'SH.600519,{days[0]} 10:30:00,100,101,99,100.5,100\n'
                f'SH.600001,{days[0]} 10:30:00,10,11,9,10.5,100\n',
                encoding='utf-8',
            )
            got = [c for c, _, _ in wev._iter_multi_symbol_cn_files(cn15, cn60, 'SH.000300', None)]
            self.assertEqual(got, ['SH.600001', 'SH.600519'])

            # P2.3b: Daily file loader respects [start-90d, end+30d] window bounds
            df = Path(tmp) / 'daily.csv'
            df.write_text(
                'code,time_key,open,high,low,close,volume\n'
                'US.A,2020-01-02,10,11,9,10.5,100\n'
                'US.A,2026-01-05,10,11,9,10.5,100\n'
                'US.A,2029-01-02,10,11,9,10.5,100\n',
                encoding='utf-8',
            )
            dmap = wev._load_daily_from_file(df, 'US', start_date='2026-01-01', end_date='2026-01-31')
            self.assertEqual([b.day for b in dmap['US.A']], ['2026-01-05'])

        # Input validation & median sanity
        self.assertIsNone(wev._parse_csv_row({'time_key': '2026-02-30', 'open': '10', 'high': '11', 'low': '9', 'close': '10.5', 'volume': '100'}))
        with patch.object(sys, 'stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                wev.main(['--market', 'us', '--cost-bp', '-5', '--out', '/tmp/x.json'])
        self.assertEqual(cm.exception.code, 2)
        self.assertAlmostEqual(wev._quantile([1.0, 2.0, 10.0, 20.0], 0.5), 6.0, places=9)


class TestCodexRound1PreservedRegressions(unittest.TestCase):
    """Preserved R1 regression suite ensuring zero regression on previously resolved findings."""

    def test_r1_p1_1_aligned_signal_weighted_hac_and_canonical_lags(self):
        days = _trading_days('2026-01-05', 10)
        cal = {d: i for i, d in enumerate(days)}
        by_day = {days[0]: [0.0] * 100, days[1]: [0.027]}
        mu, _se, t_val = wev.newey_west_clustered(by_day, cal, max_lag=0)
        self.assertAlmostEqual(mu * 1e4, 270.0 / 101.0, places=4)
        self.assertIsNotNone(t_val)
        self.assertLess(abs(t_val), 1.5)

        two_day = {days[0]: [0.01], days[3]: [0.02]}
        _, se0, _ = wev.newey_west_clustered(two_day, cal, max_lag=0)
        _, se5, _ = wev.newey_west_clustered(two_day, cal, max_lag=5)
        self.assertNotAlmostEqual(se0, se5, places=8)

    def test_r1_p1_2_p1_3_p1_4_half_day_us_index_open_and_pool_peer(self):
        d0, d1, d2 = '2026-07-02', '2026-07-03', '2026-07-06'
        cal = wev.SessionCalendar('US', [d0, d1, d2], half_days={d1}, is_authoritative=True)
        bars_5m = (
            [Bar(f'{d1} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.2, 1000.0) for m in range(575, 781, 5)]
            + [Bar(f'{d2} {m // 60:02d}:{m % 60:02d}:00', 101.0, 101.5, 100.5, 101.2, 1000.0) for m in range(575, 961, 5)]
        )
        t2i = {b.time_key: i for i, b in enumerate(bars_5m)}
        res = wev._resolve_honest_entry(bars_5m[t2i[f'{d1} 13:00:00']], bars_5m, t2i, cal, path_tf=5, input_tf='5m')
        self.assertIsNotNone(res)
        self.assertEqual(res[1].time_key, f'{d2} 09:35:00')
        res_tr = wev._simulate_complete_trade(bars_5m, 1, d1, 100.0, True, 98.0, 0.0, cal, {d1, d2}, 0, path_tf=5)
        self.assertFalse(res_tr['censored'])
        self.assertEqual(res_tr['exit_reason'], 'session_close')

        # US 1m index resampled to 5m open + prefix-invariant regime
        days = _trading_days('2026-01-05', 25)
        prof = radar.get_profile('US')
        d_bars = [Bar(d, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 1e6) for i, d in enumerate(days[:24])]
        today = days[24]
        idx_1m_morning = (
            [Bar(f'{today} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0) for m in range(571, 619)]
            + [
                Bar(f'{today} 10:19:00', 110.0, 120.5, 109.5, 120.0, 1000.0),
                Bar(f'{today} 10:20:00', 120.0, 120.5, 119.5, 120.0, 1000.0),
            ]
        )
        idx_1m_full = idx_1m_morning + [
            Bar(f'{today} {m // 60:02d}:{m % 60:02d}:00', 120.0, 120.5, 119.5, 120.0, 1000.0)
            for m in range(621, 961)
        ]
        cal25 = wev.SessionCalendar('US', days, is_authoritative=True)
        ib_pref = wev.IndexBenchmark(idx_1m_morning, d_bars, prof, path_tf=5, index_source_tf=1)
        ib_full = wev.IndexBenchmark(idx_1m_full, d_bars, prof, path_tf=5, index_source_tf=1)
        self.assertEqual(ib_pref.causal_regime_at(today, f'{today} 10:00:00'), 'BULL')
        self.assertEqual(ib_full.causal_regime_at(today, f'{today} 10:00:00'), 'BULL')
        rc, _, _, _ = ib_full.forward_returns(f'{today} 10:20:00', today, True, cal25)
        self.assertAlmostEqual(rc, 0.20, places=6)

        # Peer B missing 09:40 still in 09:46 pool + duplicate .csv/.csv.gz rejected
        pday = days[0]
        bars_a = [
            Bar(f'{pday} {m // 60:02d}:{m % 60:02d}:00', 100.0, 102.5 if m == 960 else 100.5, 99.5, 102.0 if m == 960 else 100.0, 1000.0)
            for m in range(571, 961)
        ]
        bars_b = [
            Bar(f'{pday} {m // 60:02d}:{m % 60:02d}:00', 100.0, 120.5 if m == 960 else 100.5, 99.5, 120.0 if m == 960 else 100.0, 1000.0)
            for m in range(571, 961) if m != 580
        ]
        accum = wev.UniverseAccumulators()
        wev.evaluate_symbol(code='US.A', profile=prof, input_tf='1m', daily_bars=[], raw_bars=bars_a, session_cal=cal25, universe_accum=accum)
        wev.evaluate_symbol(code='US.B', profile=prof, input_tf='1m', daily_bars=[], raw_bars=bars_b, session_cal=cal25, universe_accum=accum)
        self.assertAlmostEqual(accum.leave_one_out_pool_mean('ret_close', f'{pday} 09:46:00', pday, 0.02), 0.20, places=6)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / 'AAPL.csv').write_text('time_key,open,high,low,close,volume\n', encoding='utf-8')
            with gzip.open(p / 'AAPL.csv.gz', 'wt', encoding='utf-8') as fh:
                fh.write('time_key,open,high,low,close,volume\n')
            with self.assertRaises(ValueError):
                list(wev._iter_dir_symbols(p, 'US', 'US.SPY', None))

    def test_r1_p1_5_p1_6_p1_7_p1_9_bootstrap_mtm_compounding_wg6_and_sparse_warnings(self):
        days = _trading_days('2026-01-05', 30)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)

        # R1 P1.5: bootstrap late fill raises if missing, covers if included
        by_day = {days[i]: [0.01] for i in range(9)}
        by_day[days[10]] = [-0.20]
        with self.assertRaises(ValueError):
            wev.block_bootstrap_ci(by_day, days[:10], block_days=5, n_draws=100)
        boot = wev.block_bootstrap_ci(by_day, days[:11], block_days=5, n_draws=200)
        self.assertFalse(boot['degenerate'])
        self.assertLess(boot['ci_low'], 0.0)

        # R1 P1.6: exact MTM cost parity & same-day sequential compounding
        d0, d1 = days[0], days[1]
        bars_mtm = (
            [Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 120.0, 99.0, 120.0, 1000.0) for m in range(585, 961, 15)]
            + [Bar(f'{d1} 09:45:00', 120.0, 121.0, 119.0, 120.0, 1000.0)]
        )
        res = wev._simulate_complete_trade(
            bars_mtm, 0, d0, 100.0, True, 90.0, 0.01, cal, {d0, d1}, 5,
            path_tf=15, breakdown_exit_tks={f'{d1} 09:45:00'}, record_daily_mtm=True,
        )
        eq = 1.0
        for _dd, r in res['daily_mtm']:
            eq *= (1.0 + r)
        self.assertAlmostEqual(eq - 1.0, res['net_ret'], places=9)
        t1 = wev.PortfolioTrade('US.SEQ', d0, d0, 0.10, 1.0, False, 'breakdown_exit', ((d0, 0.10),))
        t2 = wev.PortfolioTrade('US.SEQ', d0, d0, 0.10, 1.0, False, 'session_close', ((d0, 0.10),))
        psumm, pser = wev._summarize_portfolio([t1, t2], [d0, d1], cal.day_to_idx, universe_size=1)
        self.assertAlmostEqual(pser[d0], 0.21, places=9)
        self.assertAlmostEqual(psumm['total_return_pct'], 21.0, places=2)

        # R1 P1.7: W-G6 removes best excess contributor separately from best trade-R contributor
        accum = wev.UniverseAccumulators()
        for s in ('US.HERO', 'US.DUD1', 'US.DUD2', 'US.DUD3', 'US.DUD4'):
            for d in days:
                accum.add_point(s, 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
        evts = [
            _make_entry_event(
                code=('US.HERO' if i % 5 == 0 else f'US.DUD{(i % 4) + 1}'),
                sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_3d=(0.15 if i % 5 == 0 else -0.02), target_day_3d=d,
                swing_trade_r=(-0.5 if i % 5 == 0 else 1.0), swing_trade_ret=0.01,
            )
            for i, d in enumerate(days)
        ]
        rob = wev._metric_robustness(
            evts, horizon='ret_3d', trade_branch='swing_trade',
            cost_dec=0.0, universe_accum=accum, covered_days=days,
        )
        self.assertEqual(rob['leave_best_symbol_out_excess']['removed_symbol'], 'US.HERO')
        self.assertLess(rob['leave_best_symbol_out_excess']['remaining_excess_bp'], 0.0)

        # R1 P1.9: 10 emitted EXTENDED_WARN with only 1 usable outcome MUST be INSUFFICIENT
        warns_sparse = [
            wev.WarnEvent(
                code='US.HERO', sig_day=days[i], sig_time_key=f'{days[i]} 15:00:00',
                entry_day=(days[i] if i == 0 else None), entry_time_key=(f'{days[i]} 15:15:00' if i == 0 else None),
                entry_px=(100.0 if i == 0 else None),
                state='EXTENDED_WARN', has_entry=(i == 0), daily_bias='EXTENDED', index_regime='BULL',
                ret_close=(-0.05 if i == 0 else None), ret_1d=None, ret_3d=None, ret_5d=None,
                target_day_1d=None, target_day_3d=None, target_day_5d=None,
                idx_ret_close=(0.0 if i == 0 else None), idx_ret_1d=None, idx_ret_3d=None, idx_ret_5d=None,
                mfe_3d=None, mae_3d=None, tail_fixed_3d=None, tail_atr_3d=None,
            )
            for i in range(10)
        ]
        rep_w = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=5.0,
            coarse_slip_bp=2.0, cost_dec=0.0007, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.HERO'], total_stock_days=30,
            all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=[], mtf_warn=warns_sparse, d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep_w['gates']['W-G7_warning_roles']['extended_warn'], 'INSUFFICIENT')
        self.assertNotEqual(rep_w['verdict'], 'RADAR_ONLY')


class TestCodexRound3Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 finding from Codex Round 3."""

    def test_r3_p0_1_wg1_skipped_cannot_certify_and_all_symbols_audited_order_invariantly(self):
        days = _trading_days('2025-01-02', 30)
        prof = radar.get_profile('US')
        raw_a, d_a = _gen_martingale_bars(101, days, step_min=5, sigma_bar=0.0025)
        raw_b, d_b = _gen_martingale_bars(102, days, step_min=5, sigma_bar=0.0025)

        # 1) run_causality_audit=False MUST set W-G1='SKIPPED' & verdict='INVALID' (NEVER ACCEPT/RADAR_ONLY!)
        rep_skip = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'US.A', 'raw_bars': raw_a, 'daily_bars': d_a}],
            profile=prof, input_tf='5m', start_date=days[22], end_date=days[-2],
            market_calendar=days, is_oos=True, run_causality_audit=False,
        )
        self.assertEqual(rep_skip['gates']['W-G1_causality']['status'], 'SKIPPED')
        self.assertEqual(rep_skip['verdict'], 'INVALID')

        # 2) Order invariance: a mismatch in US.BAD MUST fail W-G1 whether US.BAD is 1st OR 2nd!
        real_audit = wev.audit_evaluator_prefix_invariance

        def _audit_fail_on_bad(**kwargs):
            if kwargs['code'] == 'US.BAD':
                return ('FAIL', 0, 0)
            return real_audit(**kwargs)

        items_good_first = [
            {'code': 'US.GOOD', 'raw_bars': raw_a, 'daily_bars': d_a},
            {'code': 'US.BAD', 'raw_bars': raw_b, 'daily_bars': d_b},
        ]
        items_bad_first = list(reversed(items_good_first))
        with patch.object(wev, 'audit_evaluator_prefix_invariance', side_effect=_audit_fail_on_bad):
            r1 = wev.run_evaluation_from_streams(
                symbol_items=items_good_first, profile=prof, input_tf='5m',
                start_date=days[22], end_date=days[-2], market_calendar=days, run_causality_audit=True,
            )
            r2 = wev.run_evaluation_from_streams(
                symbol_items=items_bad_first, profile=prof, input_tf='5m',
                start_date=days[22], end_date=days[-2], market_calendar=days, run_causality_audit=True,
            )
        self.assertEqual(r1['gates']['W-G1_causality']['status'], 'FAIL')
        self.assertEqual(r1['verdict'], 'INVALID')
        self.assertEqual(r2['gates']['W-G1_causality']['status'], 'FAIL')
        self.assertEqual(r2['verdict'], 'INVALID')

    def test_r3_p0_2_wg8_ignores_unused_afternoon_overlap_outside_scored_comparisons(self):
        days = _trading_days('2026-01-05', 31)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        accum = wev.UniverseAccumulators()
        for d in days:
            # Only US.S0 and US.S1 overlap on the scored 10:00:00 morning slots!
            accum.add_point('US.S0', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
            accum.add_point('US.S1', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
            # Three other symbols overlap ONLY at an UNUSED 14:00:00 afternoon slot (count==3)!
            accum.add_point('US.U1', 'ret_3d', f'{d} 14:00:00', d, d, 0.0)
            accum.add_point('US.U2', 'ret_3d', f'{d} 14:00:00', d, d, 0.0)
            accum.add_point('US.U3', 'ret_3d', f'{d} 14:00:00', d, d, 0.0)

        evts = [
            _make_entry_event(
                code=('US.S0' if i % 2 == 0 else 'US.S1'),
                sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=0.04 + 0.002 * (i % 3), ret_5d=None,
                target_day_3d=d, swing_trade_r=1.5 + 0.1 * (i % 3), swing_trade_ret=0.04,
            )
            for i, d in enumerate(days)
        ]
        rep = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=5.0,
            coarse_slip_bp=2.0, cost_dec=0.0007, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.S0', 'US.S1', 'US.U1', 'US.U2', 'US.U3'], total_stock_days=155,
            all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=evts, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep['meta']['synchronized_symbol_count'], 2)
        self.assertEqual(rep['gates']['W-G8_sufficiency']['qualifying_details']['BASE_BREAKOUT']['horizon_sync_symbols'], 2)
        self.assertEqual(rep['gates']['W-G8_sufficiency']['status'], 'INSUFFICIENT')
        self.assertEqual(rep['verdict'], 'PROVISIONAL')

    def test_r3_p1_1_explicit_schedule_blocks_index_outage_derived_d1_and_incompatible_index_auth(self):
        prof = radar.get_profile('US')
        reg_day = '2026-01-06'
        cal_reg = wev.SessionCalendar('US', [reg_day], half_days=set(), is_authoritative=True, explicit_schedule=True)

        # 1) Pre-built IndexBenchmark with 13:00 outage (default allow_infer_half_days=True)
        # MUST return None (NOT +500bp!) when evaluated under explicit regular calendar!
        idx_outage_5m = [
            Bar(f'{reg_day} {m // 60:02d}:{m % 60:02d}:00', 500.0, 500.5, 474.5 if m == 780 else 499.5, 475.0 if m == 780 else 500.0, 1e5)
            for m in range(575, 781, 5)
        ]
        ib_inferred = wev.IndexBenchmark(idx_outage_5m, [], prof, path_tf=5, index_source_tf=5)
        self.assertIn(reg_day, ib_inferred.inferred_half_days)
        rc, _, _, _ = ib_inferred.forward_returns(f'{reg_day} 10:00:00', reg_day, True, cal_reg)
        self.assertIsNone(rc)

        # 2) Stock daily merge MUST NOT promote a 13:00 outage on an explicit regular day into D1!
        merged = wev._merge_prefix_invariant_daily([], idx_outage_5m, prof, 5, session_cal=cal_reg)
        self.assertEqual(merged, [])

        # 3) Resolution-incompatible index (15m index on 5m stock track -> 0 aligned dates)
        # MUST NOT make a shared stock Tuesday outage authoritative!
        mon, wed = '2026-01-05', '2026-01-07'
        idx_15m = [Bar(f'{mon} 09:45:00', 500.0, 501.0, 499.0, 500.0, 1e5)]
        ib_incompat = wev.IndexBenchmark(idx_15m, [], prof, path_tf=5, index_source_tf=15)
        self.assertEqual(ib_incompat.days, [])
        items = [
            {
                'code': f'US.G{k}',
                'raw_bars': [
                    Bar(f'{mon} 16:00:00', 100.0, 101.0, 99.0, 100.0, 1000.0),
                    Bar(f'{wed} 09:35:00', 101.0, 102.0, 100.0, 101.5, 1000.0),
                ],
                'daily_bars': [
                    Bar(mon, 100.0, 101.0, 99.0, 100.0, 1e6),
                    Bar(wed, 101.0, 102.0, 100.0, 101.5, 1e6),
                ],
            }
            for k in range(2)
        ]
        rep = wev.run_evaluation_from_streams(
            symbol_items=items, profile=prof, input_tf='5m',
            index_bench=ib_incompat, run_causality_audit=False,
        )
        self.assertFalse(rep['meta']['calendar_is_authoritative'])

    def test_r3_p1_2_bars_only_cli_preserves_tail_portfolio_runout(self):
        # Tail-day D1_ONLY/MTF close signal fills next morning and holds +5d through post-end_date bars!
        days = _trading_days('2025-01-02', 36)
        raw_5m, _daily = _gen_martingale_bars(505, days, step_min=5, sigma_bar=0.0025)
        with tempfile.TemporaryDirectory() as tmp:
            bf = Path(tmp) / 'bars_5m.csv'
            with bf.open('w', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in raw_5m:
                    w.writerow(['US.RUN', b.time_key, b.open, b.high, b.low, b.close, b.volume])
            out_dir = Path(tmp) / 'out'
            end_d = days[26]
            with patch.object(sys, 'stdout', io.StringIO()):
                rc = wev.main([
                    '--market', 'us', '--input-tf', '5m', '--bars-file', str(bf),
                    '--start-date', days[24], '--end-date', end_d, '--out', str(out_dir),
                ])
            self.assertEqual(rc, 0)
            rep = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
            # Fallback bars-only calendar MUST preserve post-end_date runout sessions (end_d + 5 + 1 = days[32])!
            self.assertIn(days[32], rep['portfolio']['d1_only']['daily_series'])
            self.assertIn(days[32], rep['portfolio']['mtf']['daily_series'])

    def test_r3_p1_3_wg5_insufficient_when_legacy_has_zero_executable_fills(self):
        days = _trading_days('2026-01-05', 30)
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        accum = wev.UniverseAccumulators()
        for s in range(5):
            for d in days:
                accum.add_point(f'US.S{s}', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
        evts = [
            _make_entry_event(
                code=f'US.S{i % 5}', sig_day=d, sig_time_key=f'{d} 09:59:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=0.04 + 0.001 * (i % 4), ret_5d=None,
                target_day_3d=d, swing_trade_r=1.5 + 0.1 * (i % 4), swing_trade_ret=0.04,
            )
            for i, d in enumerate(days)
        ]
        mtf_tr = [wev.PortfolioTrade('US.S0', d, d, 0.01, 1.0, False, 'session_close', ((d, 0.01),)) for d in days]
        rep = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='1m', base_cost_bp=5.0,
            coarse_slip_bp=0.0, cost_dec=0.0005, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=[f'US.S{s}' for s in range(5)], total_stock_days=150,
            all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=evts, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=mtf_tr, d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_tpb_lt2_trades=[],
            legacy_buy_total=465, legacy_buy_tpb2_total=465, legacy_buy_tpb_lt2_total=0,
            legacy_exec_total=0,
            is_1m_track=True, has_legacy_baseline=True, legacy_sha256='abc',
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep['gates']['W-G2_noise_reduction']['status'], 'PASS')
        self.assertEqual(rep['gates']['W-G5_portfolio_vs_legacy']['status'], 'INSUFFICIENT')
        self.assertEqual(rep['verdict'], 'PROVISIONAL')

    def test_r3_p2_tb_censoring_exact_bounds_dir_daily_bounds_and_tpb_lt2_bucket(self):
        # 1) P2-1a: Triple-barrier censoring preserved alongside complete-trade censoring!
        days_o = _trading_days('2025-01-02', 26)
        prof = radar.get_profile('US')
        raw_full, _ = _gen_martingale_bars(555, days_o, step_min=5, sigma_bar=0.0025)
        outage_day = days_o[-1]
        rising_daily = [Bar(d, 100.0 + i, 102.0 + i, 99.0 + i, 101.0 + i, 1e6) for i, d in enumerate(days_o[:-1])]
        raw_outage = [b for b in raw_full if b.day < outage_day] + [
            Bar(f'{outage_day} {m // 60:02d}:{m % 60:02d}:00', 130.0, 130.1, 129.9, 130.0, 1000.0)
            for m in range(575, 611, 5)
        ]
        res_out = wev.evaluate_symbol(
            code='US.OUT', profile=prof, input_tf='5m', daily_bars=rising_daily,
            raw_bars=raw_outage, start_date=outage_day, end_date=outage_day,
            session_cal=wev.SessionCalendar('US', days_o, is_authoritative=True),
        )
        self.assertTrue(res_out['d1_only'][0].intraday_tb_censored)
        cal_o = wev.SessionCalendar('US', days_o, is_authoritative=True)
        tb_summ = wev._summarize_entry_group(
            res_out['d1_only'], 1, 0.0, None, cal_o.day_to_idx, [outage_day], seed=1, tag='o'
        )['intraday_triple_barrier']
        self.assertEqual(tb_summ['censored_count'], 1)

        # 2) P2-1b: Exact unrounded TB lower/upper bounds NEVER rounded inward (-1.0012345 != -1.0012)!
        ev_bound = _make_entry_event(
            code='US.B', sig_day=outage_day, sig_time_key=f'{outage_day} 09:45:00',
            entry_day=outage_day, entry_time_key=f'{outage_day} 10:00:00',
            swing_tb_r=-0.0012345, swing_tb_r_lo=-1.0012345, swing_tb_r_hi=0.9987655,
            swing_tb_win=0, swing_tb_ambig=True,
        )
        stb = wev._summarize_r_block(
            [ev_bound], 'swing_tb_r', 'swing_tb_censored', 'swing_tb_win', 'swing_tb_ambig',
            ('swing_tb_r_lo', 'swing_tb_r_hi'), 5, cal_o.day_to_idx, [outage_day], seed=1, tag='b',
        )
        self.assertLessEqual(stb['expectancy_r_lower_bound'], -1.0012345)
        self.assertGreaterEqual(stb['expectancy_r_upper_bound'], 0.9987655)

        # 3) P2-2: Directory daily loaders (regular & CN dir) enforce [start-90d, end+30d] bounds!
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            daily_csv = (
                'time_key,open,high,low,close,volume\n'
                '2020-01-02,10,11,9,10.5,100\n'
                '2026-01-05,10,11,9,10.5,100\n'
                '2029-01-02,10,11,9,10.5,100\n'
            )
            (p / 'US.AAA.csv').write_text(daily_csv, encoding='utf-8')
            got_dir = wev._find_daily_for_code('US.AAA', None, p, start_date='2026-01-01', end_date='2026-01-31')
            self.assertEqual([b.day for b in got_dir], ['2026-01-05'])

            (p / 'SH.600519_m15.csv').write_text('time_key,open,high,low,close,volume\n2026-01-05 09:45:00,10,11,9,10.5,100\n', encoding='utf-8')
            (p / 'SH.600519_m60.csv').write_text('time_key,open,high,low,close,volume\n2026-01-05 10:30:00,10,11,9,10.5,100\n', encoding='utf-8')
            (p / 'SH.600519_day.csv').write_text(daily_csv, encoding='utf-8')
            cn_items = list(wev._iter_cn_dir_symbols(p, p, 'SH.000300', None, start_date='2026-01-01', end_date='2026-01-31'))
            self.assertEqual([b.day for b in cn_items[0][3]], ['2026-01-05'])

        # 4) P2.5: Standalone legacy_1m_tpb_lt2 bucket exposed in report portfolio on 1m track!
        rep_1m = wev._finalize_report(
            profile=radar.get_profile('HK'), input_tf='1m', base_cost_bp=10.0,
            coarse_slip_bp=0.0, cost_dec=0.001, seed=wev.DEFAULT_SEED,
            start_date=outage_day, end_date=outage_day, is_oos=False,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['HK.00700'], total_stock_days=1,
            all_eval_days={outage_day}, session_cal=cal_o, accum=wev.UniverseAccumulators(),
            mtf_bull=[], mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[],
            legacy_tpb_lt2_trades=[wev.PortfolioTrade('HK.00700', outage_day, outage_day, -0.02, -1.0, False, 'stop_hit', ((outage_day, -0.02),))],
            legacy_buy_total=1, legacy_buy_tpb2_total=0, legacy_buy_tpb_lt2_total=1, legacy_exec_total=1,
            is_1m_track=True, has_legacy_baseline=True, legacy_sha256='abc',
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertIsNotNone(rep_1m['portfolio']['legacy_1m_tpb_lt2'])
        self.assertEqual(rep_1m['portfolio']['legacy_1m_tpb_lt2']['n_trades'], 1)
        self.assertAlmostEqual(rep_1m['portfolio']['legacy_1m_tpb_lt2']['total_return_pct'], -2.0, places=2)


class TestCodexRound4Regressions(unittest.TestCase):
    """Explicit regression suite verifying every New & Partial finding from Codex Round 4."""

    def test_r4_p0_1_saturday_bars_outside_explicit_calendar_never_inflate_eval_days(self):
        # 19 scheduled weekdays + passive symbol with Saturday bars -> eval_days_count MUST stay 19 (NOT 20!)
        days19 = _trading_days('2026-01-05', 19)
        sat = '2026-01-10'  # Saturday!
        prof = radar.get_profile('US')
        raw_sat = [
            Bar(f'{sat} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
            for m in range(575, 961, 5)
        ]
        raw_wk = [
            Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
            for d in days19 for m in range(575, 601, 5)
        ]
        rep = wev.run_evaluation_from_streams(
            symbol_items=[
                {'code': 'US.WK', 'raw_bars': raw_wk, 'daily_bars': []},
                {'code': 'US.SAT', 'raw_bars': raw_sat, 'daily_bars': []},
            ],
            profile=prof, input_tf='5m', start_date=days19[0], end_date=days19[-1],
            market_calendar=days19, is_oos=True, run_causality_audit=False,
        )
        self.assertEqual(rep['meta']['eval_days_count'], 19)
        self.assertEqual(rep['gates']['W-G8_sufficiency']['status'], 'INSUFFICIENT')

    def test_r4_p0_1_single_in_window_low_bar_symbol_is_audited_for_wg1(self):
        # Symbol with ONLY 1 in-window low bar (09:45) + executable fill (09:50) MUST still be audited!
        days = _trading_days('2025-01-02', 26)
        prof = radar.get_profile('US')
        rising_daily = [Bar(d, 100.0 + i, 102.0 + i, 99.0 + i, 101.0 + i, 1e6) for i, d in enumerate(days[:-1])]
        last_d = days[-1]
        raw_1bar = [
            Bar(f'{last_d} 09:35:00', 130.0, 130.5, 129.5, 130.0, 1000.0),
            Bar(f'{last_d} 09:40:00', 130.0, 130.5, 129.5, 130.0, 1000.0),
            Bar(f'{last_d} 09:45:00', 130.0, 130.5, 129.5, 130.0, 1000.0),  # 1st (and only!) 15m low bar
            Bar(f'{last_d} 09:50:00', 130.2, 130.6, 129.8, 130.4, 1000.0),  # next 5m fill bar!
        ]
        cal = wev.SessionCalendar('US', days, is_authoritative=True)
        st, nchk, nev = wev.audit_evaluator_prefix_invariance(
            code='US.ONE', profile=prof, input_tf='5m', daily_bars=rising_daily,
            raw_bars=raw_1bar, start_date=last_d, end_date=last_d, session_cal=cal,
        )
        self.assertEqual(st, 'PASS')
        self.assertGreaterEqual(nchk, 2)  # both 09:45 signal AND 09:50 fill checked!
        self.assertGreater(nev, 0)

        # Mutate entry_px on the fill checkpoint -> MUST be caught as FAIL!
        real_eval = wev.evaluate_symbol
        calls = {'n': 0}

        def _mut_fill(**kwargs):
            r = real_eval(**kwargs)
            calls['n'] += 1
            if calls['n'] >= 2 and r['d1_only']:
                if r['d1_only'][0].entry_px is not None:
                    r['d1_only'][0].entry_px += 5.0
            return r

        with patch.object(wev, 'evaluate_symbol', side_effect=_mut_fill):
            st_bad, _, _ = wev.audit_evaluator_prefix_invariance(
                code='US.ONE', profile=prof, input_tf='5m', daily_bars=rising_daily,
                raw_bars=raw_1bar, start_date=last_d, end_date=last_d, session_cal=cal,
            )
        self.assertEqual(st_bad, 'FAIL')

    def test_r4_p1_sparse_daily_cli_runout_and_missing_weekday_unblocks_portfolio(self):
        # 1) Sparse daily file ending at entry date MUST NOT erase post-end_date CLI runout!
        days = _trading_days('2025-01-02', 36)
        raw_5m, daily_full = _gen_martingale_bars(505, days, step_min=5, sigma_bar=0.0025)
        with tempfile.TemporaryDirectory() as tmp:
            bf = Path(tmp) / 'bars_5m.csv'
            df = Path(tmp) / 'daily.csv'
            with bf.open('w', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in raw_5m:
                    w.writerow(['US.SPR', b.time_key, b.open, b.high, b.low, b.close, b.volume])
            # Daily file stops at days[27] (entry date), while bars_5m continues through days[35]!
            with df.open('w', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in daily_full[:28]:
                    w.writerow(['US.SPR', b.time_key, b.open, b.high, b.low, b.close, b.volume])
            out_dir = Path(tmp) / 'out'
            with patch.object(sys, 'stdout', io.StringIO()):
                rc = wev.main([
                    '--market', 'us', '--input-tf', '5m', '--bars-file', str(bf),
                    '--daily-file', str(df), '--start-date', days[24], '--end-date', days[26],
                    '--out', str(out_dir),
                ])
            self.assertEqual(rc, 0)
            rep = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
            self.assertIn(days[32], rep['portfolio']['d1_only']['daily_series'])

        # 2) Missing Tuesday on non-authoritative calendar censors trade 1, MUST NOT lock slot to 9999-12-31!
        # Signal 2 occurs 8 sessions later and MUST execute cleanly and capture +20%!
        d_gap = _trading_days('2026-01-05', 16)
        cal_days_no_tue = [d for d in d_gap if d != d_gap[1]]  # omit Tuesday d_gap[1]!
        non_auth_cal = wev.SessionCalendar('US', cal_days_no_tue, is_authoritative=False)
        bars_seq = [
            Bar(f'{d_gap[0]} 09:45:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            # Tuesday d_gap[1] missing -> trade 1 censored with target_day(d_gap[0], 5) == None!
            Bar(f'{d_gap[2]} 09:45:00', 101.0, 101.5, 100.5, 101.0, 1000.0),
        ]
        # Full contiguous sessions for trade 2 starting on d_gap[8] -> closing +20% on d_gap[13]
        t2_start_idx = len(bars_seq)
        for d in d_gap[8:14]:
            px = 120.0 if d == d_gap[13] else 100.0
            for m in range(585, 961, 15):
                bars_seq.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 100.0, max(100.0, px), 99.0, px, 1000.0))
        specs = [
            (0, bars_seq[0], d_gap[0], 100.0, True, 90.0),
            (t2_start_idx, bars_seq[t2_start_idx], d_gap[8], 100.0, True, 90.0),
        ]
        ptrades = wev._build_non_overlapping_portfolio(
            'US.UNLK', specs, bars_seq, 0.0, non_auth_cal, set(d_gap[8:14]), 5, path_tf=15, breakdown_exit_tks=None,
        )
        self.assertEqual([t.entry_day for t in ptrades], [d_gap[0], d_gap[8]])
        self.assertFalse(ptrades[1].censored)
        self.assertAlmostEqual(ptrades[1].net_ret, 0.20, places=6)

    def test_r4_p1_cn_prealigned_derived_daily_hk_lunch_and_prebuilt_15m_index_authority(self):
        # 1) Prealigned CN 15m+60m with NO official daily bars MUST derive daily history & match official D1!
        days_cn = _trading_days('2025-01-02', 32)
        prof_cn = radar.get_profile('CN')
        m15_bars: list[Bar] = []
        m60_bars: list[Bar] = []
        off_daily_cn: list[Bar] = []
        for idx, d in enumerate(days_cn):
            base = 10.0 + idx * 0.1
            for m in list(range(585, 691, 15)) + list(range(795, 901, 15)):
                m15_bars.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', base, base + 0.5, base - 0.5, base + 0.05, 1000.0))
            for m in (630, 690, 840, 900):
                m60_bars.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', base, base + 0.5, base - 0.5, base + 0.05, 4000.0))
            off_daily_cn.append(Bar(d, base, base + 0.5, base - 0.5, base + 0.05, 16000.0))
        cal_cn = wev.SessionCalendar('CN', days_cn, is_authoritative=True)
        res_cn_derived = wev.evaluate_symbol(
            code='SH.600519', profile=prof_cn, input_tf='15m', daily_bars=[],
            low_bars=m15_bars, mid_bars=m60_bars,
            start_date=days_cn[24], end_date=days_cn[-1], session_cal=cal_cn,
        )
        res_cn_official = wev.evaluate_symbol(
            code='SH.600519', profile=prof_cn, input_tf='15m', daily_bars=off_daily_cn,
            low_bars=m15_bars, mid_bars=m60_bars,
            start_date=days_cn[24], end_date=days_cn[-1], session_cal=cal_cn,
        )
        self.assertGreater(len(res_cn_derived['d1_only']), 0)
        self.assertEqual(
            [e.sig_time_key for e in res_cn_derived['d1_only']],
            [e.sig_time_key for e in res_cn_official['d1_only']],
        )

        # 2) HK lunch padding (12:01..13:00 flat zero-volume rows) MUST NOT alter legacy 1m smc_watch marks!
        d_hk = '2026-01-05'
        prof_hk = radar.get_profile('HK')
        smc = wev._load_smc_watch()
        rng = random.Random(17)
        p = 50.0
        hk_cont: list[Bar] = []
        for m in list(range(571, 721)) + list(range(781, 860)):
            o = p
            c = o * math.exp(rng.gauss(0.0, 0.0022))
            hk_cont.append(Bar(f'{d_hk} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
            p = c
        hk_lunch = [Bar(f'{d_hk} {m // 60:02d}:{m % 60:02d}:00', 50.0, 50.0, 50.0, 50.0, 0.0) for m in range(721, 781)]
        hk_padded = sorted(hk_cont + hk_lunch, key=lambda b: b.time_key)
        cal_hk = wev.SessionCalendar('HK', [d_hk], is_authoritative=True)
        r_clean = wev.evaluate_symbol(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=hk_cont, smc_mod=smc, session_cal=cal_hk)
        r_pad = wev.evaluate_symbol(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=hk_padded, smc_mod=smc, session_cal=cal_hk)
        self.assertEqual(r_clean['legacy_sig_audit'], r_pad['legacy_sig_audit'])

        # 3) Prebuilt 15m IndexBenchmark passed to 5m stream replay MUST NOT grant calendar authority!
        mon, wed = '2026-01-05', '2026-01-07'
        prof_us = radar.get_profile('US')
        ib_15m = wev.IndexBenchmark(
            [Bar(f'{mon} 09:45:00', 500.0, 501.0, 499.0, 500.0, 1e5), Bar(f'{wed} 09:45:00', 500.0, 501.0, 499.0, 500.0, 1e5)],
            [], prof_us, path_tf=15, index_source_tf=15,
        )
        self.assertEqual(ib_15m.days, [mon, wed])
        rep_5m = wev.run_evaluation_from_streams(
            symbol_items=[{
                'code': 'US.X',
                'raw_bars': [Bar(f'{mon} 16:00:00', 100.0, 101.0, 99.0, 100.0, 1000.0), Bar(f'{wed} 09:35:00', 101.0, 102.0, 100.0, 101.5, 1000.0)],
                'daily_bars': [Bar(mon, 100.0, 101.0, 99.0, 100.0, 1e6), Bar(wed, 101.0, 102.0, 100.0, 101.5, 1e6)],
            }],
            profile=prof_us, input_tf='5m', index_bench=ib_15m, run_causality_audit=False,
        )
        self.assertFalse(rep_5m['meta']['calendar_is_authoritative'])

    def test_r4_p2_index_outage_ref_close_decimal_bounds_dir_date_bounds_and_provisional_verdict(self):
        # 1) Index regime fallback after 13:00 outage at 95 (official prev close 100) labels flat 100 next morning RANGE (NOT BULL!)
        d0, d1 = '2026-01-05', '2026-01-06'
        prof_us = radar.get_profile('US')
        idx_bars = [
            Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 94.5, 95.0 if m == 780 else 100.0, 1e5)
            for m in range(575, 781, 5)
        ] + [Bar(f'{d1} 09:35:00', 100.0, 100.2, 99.8, 100.0, 1e5)]
        ib_with_off = wev.IndexBenchmark(
            idx_bars, [Bar(d0, 100.0, 101.0, 94.5, 100.0, 1e6)], prof_us, path_tf=5,
            index_source_tf=5, explicit_half_days=set(), allow_infer_half_days=False,
        )
        self.assertEqual(ib_with_off.causal_regime_at(d1, f'{d1} 09:35:00'), 'RANGE')
        ib_no_off = wev.IndexBenchmark(
            idx_bars, [], prof_us, path_tf=5,
            index_source_tf=5, explicit_half_days=set(), allow_infer_half_days=False,
        )
        self.assertEqual(ib_no_off.causal_regime_at(d1, f'{d1} 09:35:00'), 'RANGE')

        # 2) Exact Decimal outward rounding NEVER moves -1.0100000000000033 inward to -1.0100!
        lo_val = -1.0100000000000033
        hi_val = 1.0100000000000033
        self.assertLessEqual(wev._floor_4dp(lo_val), lo_val)
        self.assertEqual(wev._floor_4dp(lo_val), -1.0101)
        self.assertGreaterEqual(wev._ceil_4dp(hi_val), hi_val)
        self.assertEqual(wev._ceil_4dp(hi_val), 1.0101)

        # 3) _collect_dir_daily_dates respects [start-90d, end+30d] (excludes stray 2029 row!)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / 'US.AAA.csv').write_text(
                'time_key,open,high,low,close,volume\n'
                '2020-01-02,10,11,9,10.5,100\n'
                '2026-01-05,10,11,9,10.5,100\n'
                '2029-01-02,10,11,9,10.5,100\n',
                encoding='utf-8',
            )
            ds = wev._collect_dir_daily_dates(p, start_date='2026-01-01', end_date='2026-01-31')
            self.assertEqual(ds, {'2026-01-05'})

        # 4) Verdict Rule 6: W-G3=PASS, W-G4=NA, W-G6=INSUFFICIENT (ZERO failures!) -> PROVISIONAL (NOT REJECT!)
        days5 = _trading_days('2026-01-05', 5)
        cal5 = wev.SessionCalendar('US', days5, is_authoritative=True)
        accum5 = wev.UniverseAccumulators()
        for d in days5:
            accum5.add_point('US.A', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
            accum5.add_point('US.B', 'ret_3d', f'{d} 10:00:00', d, d, 0.0)
        evts_nf = [
            _make_entry_event(
                code='US.A', sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=0.05 + 0.001 * i, ret_5d=None,
                target_day_3d=d, swing_trade_r=None, intraday_trade_r=None,
            )
            for i, d in enumerate(days5)
        ]
        rep_nf = wev._finalize_report(
            profile=prof_us, input_tf='5m', base_cost_bp=0.0,
            coarse_slip_bp=0.0, cost_dec=0.0, seed=wev.DEFAULT_SEED,
            start_date=days5[0], end_date=days5[-1], is_oos=False,
            causality_status='PASS', causality_detail='ok',
            symbols_done=['US.A', 'US.B'], total_stock_days=10,
            all_eval_days=set(days5), session_cal=cal5, accum=accum5,
            mtf_bull=evts_nf, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep_nf['gates']['W-G3_unbiased_excess']['by_archetype']['BASE_BREAKOUT'], 'PASS')
        self.assertEqual(rep_nf['gates']['W-G4_complete_trade']['by_archetype']['BASE_BREAKOUT'], 'NA')
        self.assertEqual(rep_nf['gates']['W-G6_robustness']['by_archetype']['BASE_BREAKOUT'], 'INSUFFICIENT')
        self.assertEqual(rep_nf['verdict'], 'PROVISIONAL')


class TestCodexRound5Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 finding from Codex Round 5."""

    def test_r5_p0_1_hk_1m_gapped_morning_legacy_marks_are_prefix_invariant(self):
        # Gapped HK morning: 1m bars exist 09:31..11:00 with 1 missing bar per 15m bucket (NO complete 15m bar yet!),
        # then first complete 15m bar completes at 11:15. Legacy 1m marks at 10:36/10:52 MUST already emit at 11:00!
        d_hk = '2026-01-05'
        prof_hk = radar.get_profile('HK')
        smc = wev._load_smc_watch()
        rng = random.Random(99)
        p = 50.0
        bars_1m: list[Bar] = []
        # Drop 1 minute inside each 15m bucket during 09:31..11:00 (09:44, 09:59, 10:14, 10:29, 10:44, 10:59)
        skip_mins = {584, 599, 614, 629, 644, 659}
        for m in range(571, 676):  # 09:31..11:15 (11:01..11:15 complete -> first 15m bar at 11:15!)
            o = p
            c = o * math.exp(rng.gauss(0.0002, 0.0028))
            if m not in skip_mins:
                bars_1m.append(Bar(f'{d_hk} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
            p = c
        cal = wev.SessionCalendar('HK', [d_hk], is_authoritative=True)
        full_r = wev.evaluate_symbol(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=bars_1m, smc_mod=smc, session_cal=cal)
        pref_r = wev.evaluate_symbol(
            code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[],
            raw_bars=[b for b in bars_1m if b.time_key <= f'{d_hk} 11:00:00'],
            smc_mod=smc, session_cal=cal,
        )
        # Before 11:00, legacy marks MUST match full replay's pre-11:00 marks identically!
        full_pre = [(s, e if (e and e <= f'{d_hk} 11:00:00') else None, px if (e and e <= f'{d_hk} 11:00:00') else None) for s, e, px in full_r['legacy_sig_audit'] if s <= f'{d_hk} 11:00:00']
        self.assertGreater(len(full_pre), 0)
        self.assertEqual(pref_r['legacy_sig_audit'], full_pre)
        # And W-G1 prefix audit PASSES cleanly (and covers pre-11:15 1m cuts)!
        st, nchk, nev = wev.audit_evaluator_prefix_invariance(
            code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[],
            raw_bars=bars_1m, session_cal=cal, smc_mod=smc,
        )
        self.assertEqual(st, 'PASS')
        self.assertGreaterEqual(nchk, 2)
        self.assertGreater(nev, 0)

    def test_r5_p0_2_half_day_afternoon_bars_dropped_and_saturday_bars_do_not_block_monday_fill(self):
        # 1) US half-day scheduled to close at 13:00 with ONLY afternoon bars (13:05..16:00)
        # MUST NOT add a 20th eval day!
        days20 = _trading_days('2026-01-05', 20)
        hd = days20[-1]
        prof = radar.get_profile('US')
        raw_19 = [
            Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
            for d in days20[:-1] for m in range(575, 601, 5)
        ]
        raw_pm_only = [
            Bar(f'{hd} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
            for m in range(785, 961, 5)  # 13:05..16:00 after half-day close!
        ]
        rep = wev.run_evaluation_from_streams(
            symbol_items=[
                {'code': 'US.A', 'raw_bars': raw_19, 'daily_bars': []},
                {'code': 'US.PM', 'raw_bars': raw_pm_only, 'daily_bars': []},
            ],
            profile=prof, input_tf='5m', start_date=days20[0], end_date=hd,
            market_calendar=days20, half_days={hd}, is_oos=True, run_causality_audit=False,
        )
        self.assertEqual(rep['meta']['eval_days_count'], 19)

        # 2) Stray Saturday bar on a traded symbol MUST NOT break Friday-close -> Monday-open fill!
        fri, sat, mon = '2026-01-09', '2026-01-10', '2026-01-12'
        cal = wev.SessionCalendar('US', [fri, mon], is_authoritative=True, explicit_schedule=True)
        raw_with_sat = [
            Bar(f'{fri} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
            for m in range(575, 961, 5)
        ] + [
            Bar(f'{sat} 10:00:00', 100.0, 100.5, 99.5, 100.0, 1000.0)  # stray Saturday bar!
        ] + [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 105.0, 105.5, 104.5, 105.0, 1000.0)
            for m in range(575, 961, 5)
        ]
        cleaned = wev._filter_continuous_path_bars(raw_with_sat, prof, 5, session_cal=cal)
        t2i = {b.time_key: i for i, b in enumerate(cleaned)}
        res_entry = wev._resolve_honest_entry(cleaned[t2i[f'{fri} 16:00:00']], cleaned, t2i, cal, path_tf=5, input_tf='5m')
        self.assertIsNotNone(res_entry)
        self.assertEqual(res_entry[1].time_key, f'{mon} 09:35:00')

    def test_r5_p1_fixed_wg5_window_empty_explicit_calendar_offsession_row_and_nan_peer(self):
        days = _trading_days('2026-01-05', 20)
        prof = radar.get_profile('US')

        # 1) P1-1: W-G5 fixed_port_days MUST NOT move when a passive non-signal bar extends last observed day!
        cal = wev.SessionCalendar('US', days, is_authoritative=True, explicit_schedule=True)
        mtf_tr = [wev.PortfolioTrade('US.A', days[0], days[0], -0.01, -1.0, False, 'stop_hit', ((days[0], -0.01),))]
        leg_tr = [wev.PortfolioTrade('US.A', days[0], days[0], 0.01, 1.0, False, 'session_close', ((days[0], 0.01),))]
        r_short_obs = wev._finalize_report(
            profile=prof, input_tf='1m', base_cost_bp=5.0, coarse_slip_bp=0.0, cost_dec=0.0005,
            seed=wev.DEFAULT_SEED, start_date=days[0], end_date=days[8], is_oos=False,
            causality_status='PASS', causality_detail='ok', symbols_done=['US.A'],
            total_stock_days=3, all_eval_days=set(days[:3]), session_cal=cal, accum=wev.UniverseAccumulators(),
            mtf_bull=[], mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[], pb_wait=[], pb_ep_turn=[],
            mtf_trades=mtf_tr, d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=leg_tr, legacy_tpb2_trades=leg_tr, legacy_buy_total=10, legacy_buy_tpb2_total=10,
            legacy_exec_total=1, is_1m_track=True, has_legacy_baseline=True, legacy_sha256='abc',
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        r_longer_obs = wev._finalize_report(
            profile=prof, input_tf='1m', base_cost_bp=5.0, coarse_slip_bp=0.0, cost_dec=0.0005,
            seed=wev.DEFAULT_SEED, start_date=days[0], end_date=days[8], is_oos=False,
            causality_status='PASS', causality_detail='ok', symbols_done=['US.A'],
            total_stock_days=8, all_eval_days=set(days[:8]), session_cal=cal, accum=wev.UniverseAccumulators(),
            mtf_bull=[], mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[], pb_wait=[], pb_ep_turn=[],
            mtf_trades=mtf_tr, d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=leg_tr, legacy_tpb2_trades=leg_tr, legacy_buy_total=10, legacy_buy_tpb2_total=10,
            legacy_exec_total=1, is_1m_track=True, has_legacy_baseline=True, legacy_sha256='abc',
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(
            r_short_obs['portfolio']['mtf_vs_legacy_1m']['port_days'],
            r_longer_obs['portfolio']['mtf_vs_legacy_1m']['port_days'],
        )
        self.assertEqual(
            r_short_obs['portfolio']['mtf_vs_legacy_1m']['daily_diff_nw_t'],
            r_longer_obs['portfolio']['mtf_vs_legacy_1m']['daily_diff_nw_t'],
        )

        # 2) P1-2: Explicit --calendar-file with 0 valid dates ({"days": ["2026-02-30"]}) MUST NOT fall back to inferred dates!
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            bad_cal = p / 'cal.json'
            bad_cal.write_text(json.dumps({'days': ['2026-02-30'], 'half_days': []}), encoding='utf-8')
            bf = p / 'bars_5m.csv'
            raw_5m, _ = _gen_martingale_bars(11, days[:6], step_min=5, sigma_bar=0.002)
            with bf.open('w', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in raw_5m:
                    w.writerow(['US.AAA', b.time_key, b.open, b.high, b.low, b.close, b.volume])
            out_dir = p / 'out'
            with patch.object(sys, 'stdout', io.StringIO()):
                rc = wev.main([
                    '--market', 'us', '--input-tf', '5m', '--bars-file', str(bf),
                    '--calendar-file', str(bad_cal), '--out', str(out_dir),
                ])
            self.assertEqual(rc, 0)
            rep_bad = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
            self.assertEqual(rep_bad['meta']['eval_days_count'], 0)
            self.assertEqual(rep_bad['verdict'], 'INVALID')

        # 3) P1-3: Off-session 08:00 placeholder on holiday Tuesday (skipped by index) MUST NOT create a trading day!
        mon, tue, wed = '2026-01-05', '2026-01-06', '2026-01-07'
        idx_mw = [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)
        ] + [
            Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)
        ]
        ib_mw = wev.IndexBenchmark(idx_mw, [], prof, path_tf=5, index_source_tf=5)
        stk_off = [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0) for m in range(575, 961, 5)
        ] + [
            Bar(f'{tue} 08:00:00', 100.0, 100.0, 100.0, 100.0, 0.0)  # off-session pre-market row on holiday!
        ] + [
            Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 102.0, 102.5, 101.5, 102.0, 1000.0) for m in range(575, 961, 5)
        ]
        # Verify streams date scan ignores 08:00 Tuesday so Mon->Wed stays immediate next session!
        rep_off = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'US.OFF', 'raw_bars': stk_off, 'daily_bars': []}],
            profile=prof, input_tf='5m', index_bench=ib_mw, run_causality_audit=False,
        )
        self.assertNotIn(tue, rep_off['portfolio']['mtf']['daily_series'])

        # 4) P1-4: NaN close on passive peer in streams mode MUST be discarded (NEVER poison other symbol's excess!)
        d0 = days[0]
        good_bars = [Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 102.0 if m == 960 else 100.0, 1000.0) for m in range(575, 961, 5)]
        nan_peer = [Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, float('nan') if m == 960 else 100.0, 1000.0) for m in range(575, 961, 5)]
        rep_nan = wev.run_evaluation_from_streams(
            symbol_items=[
                {'code': 'US.GOOD', 'raw_bars': good_bars, 'daily_bars': []},
                {'code': 'US.NAN', 'raw_bars': nan_peer, 'daily_bars': []},
            ],
            profile=prof, input_tf='5m', market_calendar=[d0], run_causality_audit=False,
        )
        # Strict JSON serialization with allow_nan=False MUST succeed!
        encoded = json.dumps(rep_nan, allow_nan=False)
        self.assertTrue(len(encoded) > 0)

    def test_r5_p2_index_regime_fallback_uses_daily_only_prior_close(self):
        d0, d1 = '2026-01-05', '2026-01-06'
        prof = radar.get_profile('US')
        # Official daily close = 95 on d0 (NO intraday bars on d0), next morning d1 open=100, close=100 -> +5.26% = BULL!
        ib = wev.IndexBenchmark(
            intraday_bars=[Bar(f'{d1} 09:35:00', 100.0, 100.2, 99.8, 100.0, 1e5)],
            daily_bars=[Bar(d0, 94.0, 96.0, 93.0, 95.0, 1e6)],
            profile=prof, path_tf=5, index_source_tf=5,
        )
        self.assertEqual(ib.causal_regime_at(d1, f'{d1} 09:35:00'), 'BULL')


class TestCodexRound6Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 finding from Codex Round 6."""

    def test_r6_p0_1_identical_67_symbol_pool_zero_excess_never_false_accepts(self):
        # Exact Codex R6 repro: 67 symbols all sharing entry=100, close=103 (exact excess == 0.0!)
        days = _trading_days('2026-01-05', 40)
        cal = wev.SessionCalendar('US', days, is_authoritative=True, explicit_schedule=True)
        accum = wev.UniverseAccumulators()
        r_same = 103.0 / 100.0 - 1.0
        for d in days:
            for s in range(67):
                accum.add_point(f'US.S{s:02d}', 'ret_3d', f'{d} 10:00:00', d, d, r_same)
        evts = [
            _make_entry_event(
                code=f'US.S{i % 67:02d}', sig_day=d, sig_time_key=f'{d} 09:45:00',
                entry_day=d, entry_time_key=f'{d} 10:00:00',
                ret_close=None, ret_1d=None, ret_3d=r_same, ret_5d=None,
                target_day_3d=d, swing_trade_r=1.5, swing_trade_ret=r_same,
            )
            for i, d in enumerate(days)
        ]
        rep = wev._finalize_report(
            profile=radar.get_profile('US'), input_tf='5m', base_cost_bp=0.0,
            coarse_slip_bp=0.0, cost_dec=0.0, seed=wev.DEFAULT_SEED,
            start_date=days[0], end_date=days[-1], is_oos=True,
            causality_status='PASS', causality_detail='ok',
            symbols_done=[f'US.S{s:02d}' for s in range(67)], total_stock_days=40 * 67,
            all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=evts, mtf_warn=[], d1_only=[], d1_mid=[], full_bull_d1=[],
            pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep['gates']['W-G3_unbiased_excess']['by_archetype']['BASE_BREAKOUT'], 'FAIL')
        self.assertEqual(rep['gates']['W-G6_robustness']['by_archetype']['BASE_BREAKOUT'], 'FAIL')
        self.assertNotEqual(rep['verdict'], 'ACCEPT')

    def test_r6_p0_2_premarket_index_rows_do_not_corrupt_inferred_resolution(self):
        # Appending future 08:00 & 08:02 premarket rows to a 5m index MUST NOT flip inferred step 5m -> 2m!
        mon, wed = '2026-01-05', '2026-01-07'
        prof = radar.get_profile('US')
        idx_5m = [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)
        ] + [
            Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)
        ]
        idx_with_pre = idx_5m + [
            Bar(f'{wed} 08:00:00', 500.0, 500.5, 499.5, 500.0, 100.0),
            Bar(f'{wed} 08:02:00', 500.0, 500.5, 499.5, 500.0, 100.0),
        ]
        ib = wev.IndexBenchmark(idx_with_pre, [], prof, path_tf=5)
        self.assertEqual(ib.source_tf, 5)
        self.assertEqual(ib.days, [mon, wed])

    def test_r6_p1_index_respects_explicit_half_day_and_excluded_calendar_dates(self):
        # 1) US half-day (13:00 close) with stray 13:05 index bar MUST drop 13:05 and keep valid ret_close & BULL regime!
        d_hd, d_excl, d_next = '2026-07-03', '2026-07-04', '2026-07-06'
        prof = radar.get_profile('US')
        hd_bars = [
            Bar(f'{d_hd} {m // 60:02d}:{m % 60:02d}:00', 100.0, 105.5 if m == 780 else 100.5, 99.5, 105.0 if m == 780 else 100.0, 1e5)
            for m in range(575, 781, 5)
        ] + [
            Bar(f'{d_hd} 13:05:00', 105.0, 105.5, 104.5, 105.0, 100.0),  # stray post-close bar!
            Bar(f'{d_excl} 10:00:00', 200.0, 201.0, 199.0, 200.0, 1e5),  # excluded off-calendar session!
            Bar(f'{d_next} 09:35:00', 110.0, 110.5, 109.5, 110.0, 1e5),
        ]
        cal = wev.SessionCalendar('US', [d_hd, d_next], half_days={d_hd}, is_authoritative=True, explicit_schedule=True)
        ib = wev.IndexBenchmark(
            hd_bars, [], prof, path_tf=5, index_source_tf=5,
            explicit_days={d_hd, d_next}, explicit_half_days={d_hd}, allow_infer_half_days=False,
        )
        rc, _, _, _ = ib.forward_returns(f'{d_hd} 10:00:00', d_hd, True, cal)
        self.assertIsNotNone(rc)
        self.assertAlmostEqual(rc, 0.05, places=6)
        # Next morning 110 vs valid half-day close 105 (+4.76%) -> BULL (not warped by excluded 200 session or dropped!)
        self.assertEqual(ib.causal_regime_at(d_next, f'{d_next} 09:35:00'), 'BULL')

    def test_r6_p2_and_later_1m_only_legacy_day_audit_coverage(self):
        # 1) P2: Streams rejects daily row '2026-01-05 25:99:00' and normalizes ISO T-separated intraday timestamp!
        self.assertIsNone(wev._normalize_valid_bar(Bar('2026-01-05 25:99:00', 10.0, 11.0, 9.0, 10.5, 100.0), daily=True))
        nb_t = wev._normalize_valid_bar(Bar('2026-01-05T09:35:00', 10.0, 11.0, 9.0, 10.5, 100.0), daily=False)
        self.assertIsNotNone(nb_t)
        self.assertEqual(nb_t.time_key, '2026-01-05 09:35:00')

        # 2) Later 1m-only gapped session (Day 2 after normal Day 1 15m bars) MUST still be audited by W-G1!
        d1, d2 = '2026-01-05', '2026-01-06'
        prof_hk = radar.get_profile('HK')
        smc = wev._load_smc_watch()
        rng = random.Random(73)
        p = 50.0
        bars_d1 = []
        for m in range(571, 616):  # complete 15m bars on Day 1 (09:45, 10:00, 10:15)
            o = p
            c = o * math.exp(rng.gauss(0.0, 0.002))
            bars_d1.append(Bar(f'{d1} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
            p = c
        skip_mins = {584, 599, 614, 629, 644, 659}
        bars_d2 = []
        for m in range(571, 661):  # gapped 1m-only Day 2 (ZERO complete 15m bars on Day 2!)
            o = p
            c = o * math.exp(rng.gauss(0.0002, 0.0028))
            if m not in skip_mins:
                bars_d2.append(Bar(f'{d2} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
            p = c
        cal = wev.SessionCalendar('HK', [d1, d2], is_authoritative=True)
        real_eval = wev.evaluate_symbol
        all_bars = bars_d1 + bars_d2
        full_r = real_eval(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=all_bars, smc_mod=smc, session_cal=cal)
        self.assertTrue(any(s.startswith(d2) for s, _, _ in full_r['legacy_sig_audit']))

        # Inject mismatch ONLY on Day 2 legacy marks -> MUST be caught as FAIL by audit_evaluator_prefix_invariance!
        def _mut_d2(**kwargs):
            r = real_eval(**kwargs)
            r['legacy_sig_audit'] = [
                (s, e, (px + 1.0 if (px is not None and s.startswith(d2)) else px))
                for s, e, px in r['legacy_sig_audit']
            ]
            return r

        with patch.object(wev, 'evaluate_symbol', side_effect=_mut_d2):
            st_bad, _, _ = wev.audit_evaluator_prefix_invariance(
                code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[],
                raw_bars=all_bars, session_cal=cal, smc_mod=smc, full_res=full_r,
            )
        self.assertEqual(st_bad, 'FAIL')


class TestCodexRound7Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 finding from Codex Round 7."""

    def test_r7_p0_and_p1_per_day_index_step_and_pre_inference_schedule_filtering(self):
        # 1) Future 09:35 & 09:37 index rows on a later day MUST NOT alter earlier days' 5m alignment!
        d0, d1, d2 = '2026-01-05', '2026-01-07', '2026-01-08'
        prof = radar.get_profile('US')
        idx_good = (
            [Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)]
            + [Bar(f'{d1} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)]
        )
        idx_with_future_2m = idx_good + [
            Bar(f'{d2} 09:31:00', 500.0, 501.0, 499.0, 500.0, 1e5),
            Bar(f'{d2} 09:33:00', 500.0, 501.0, 499.0, 500.0, 1e5),
        ]
        ib = wev.IndexBenchmark(idx_with_future_2m, [], prof, path_tf=5)
        self.assertIn(d0, ib.days)
        self.assertIn(d1, ib.days)
        self.assertNotIn(d2, ib.days)  # off-5m-grid 2m day rejected locally without poisoning d0/d1!

        # 2) Stray 13:02 after 13:00 half-day close AND 09:31/09:33 on excluded date MUST NOT change 5m step!
        d_hd, d_excl = '2026-07-03', '2026-07-04'
        hd_bars = (
            [Bar(f'{d_hd} {m // 60:02d}:{m % 60:02d}:00', 100.0, 105.5 if m == 780 else 100.5, 99.5, 105.0 if m == 780 else 100.0, 1e5) for m in range(575, 781, 5)]
            + [Bar(f'{d_hd} 13:02:00', 105.0, 105.5, 104.5, 105.0, 100.0)]
            + [
                Bar(f'{d_excl} 09:31:00', 100.0, 100.5, 99.5, 100.0, 100.0),
                Bar(f'{d_excl} 09:33:00', 100.0, 100.5, 99.5, 100.0, 100.0),
            ]
        )
        cal_hd = wev.SessionCalendar('US', [d_hd], half_days={d_hd}, is_authoritative=True, explicit_schedule=True)
        ib_hd = wev.IndexBenchmark(
            hd_bars, [], prof, path_tf=5,
            explicit_days={d_hd}, explicit_half_days={d_hd}, allow_infer_half_days=False,
        )
        rc, _, _, _ = ib_hd.forward_returns(f'{d_hd} 10:00:00', d_hd, True, cal_hd)
        self.assertIsNotNone(rc)
        self.assertAlmostEqual(rc, 0.05, places=6)

    def test_r7_p2_iso_t_timestamps_pass_wg1_prefix_audit_in_streams(self):
        days = _trading_days('2025-01-02', 28)
        prof = radar.get_profile('US')
        raw_5m, d_bars = _gen_martingale_bars(123, days, step_min=5, sigma_bar=0.0025)
        raw_t = [Bar(b.time_key.replace(' ', 'T'), b.open, b.high, b.low, b.close, b.volume) for b in raw_5m]
        rep_t = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'US.ISOT', 'raw_bars': raw_t, 'daily_bars': d_bars}],
            profile=prof, input_tf='5m', start_date=days[22], end_date=days[-2],
            market_calendar=days, run_causality_audit=True,
        )
        self.assertEqual(rep_t['gates']['W-G1_causality']['status'], 'PASS')

    def test_r7_p1_all_1m_only_legacy_sessions_audited_and_preserved_in_inferred_portfolio(self):
        # Five-session HK 1m fixture with ZERO complete 15m bars across all 5 sessions!
        days5 = _trading_days('2026-01-05', 5)
        prof_hk = radar.get_profile('HK')
        smc = wev._load_smc_watch()
        rng = random.Random(31)
        p = 50.0
        skip_mins = {584, 599, 614, 629, 644, 659}
        all_bars: list[Bar] = []
        for d in days5:
            for m in range(571, 661):  # 09:31..11:00, missing 1 bar in every 15m bucket -> 0 complete 15m bars!
                o = p
                c = o * math.exp(rng.gauss(0.0001, 0.003))
                if m not in skip_mins:
                    all_bars.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
                p = c
        # 1) Inferred calendar with requested date range MUST preserve legacy portfolio (NOT 0 port_days!)
        rep_inf = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'HK.00700', 'raw_bars': all_bars, 'daily_bars': []}],
            profile=prof_hk, input_tf='1m', start_date=days5[0], end_date=days5[-1],
            smc_mod=smc, run_causality_audit=True,
        )
        self.assertEqual(rep_inf['gates']['W-G1_causality']['status'], 'PASS')
        self.assertGreater(rep_inf['portfolio']['legacy_1m']['port_days'], 0)
        self.assertGreater(rep_inf['portfolio']['legacy_1m']['active_days'], 0)

        # 2) Inject discrepancy on middle session (days5[2]) -> MUST be caught by W-G1!
        cal5 = wev.SessionCalendar('HK', days5, is_authoritative=False)
        real_eval = wev.evaluate_symbol
        full_r = real_eval(code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[], raw_bars=all_bars, smc_mod=smc, session_cal=cal5)
        target_days = sorted({s[:10] for s, _e, px in full_r['legacy_sig_audit'] if px is not None})
        self.assertGreaterEqual(len(target_days), 2)
        bad_day = target_days[len(target_days) // 2]

        def _mut_mid(**kwargs):
            r = real_eval(**kwargs)
            r['legacy_sig_audit'] = [
                (s, e, (px + 2.0 if (px is not None and s.startswith(bad_day)) else px))
                for s, e, px in r['legacy_sig_audit']
            ]
            return r

        with patch.object(wev, 'evaluate_symbol', side_effect=_mut_mid):
            st_bad, _, _ = wev.audit_evaluator_prefix_invariance(
                code='HK.00700', profile=prof_hk, input_tf='1m', daily_bars=[],
                raw_bars=all_bars, session_cal=cal5, smc_mod=smc, full_res=full_r,
            )
        self.assertEqual(st_bad, 'FAIL')

    def test_r7_p1_saturday_csv_daily_excluded_and_daily_only_index_authority_in_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            # 1) Saturday stock daily row in CSV MUST NOT enter inferred CLI dates!
            df = p / 'daily.csv'
            df.write_text(
                'code,time_key,open,high,low,close,volume\n'
                'US.AAA,2026-01-09,100,101,99,100,1000\n'
                'US.AAA,2026-01-10,100,101,99,100,1000\n'  # Saturday!
                'US.AAA,2026-01-12,102,103,101,102,1000\n',
                encoding='utf-8',
            )
            dates_seen: set[str] = set()
            wev._load_daily_from_file(df, 'US', dates_out=dates_seen)
            self.assertNotIn('2026-01-10', dates_seen)
            self.assertEqual(dates_seen, {'2026-01-09', '2026-01-12'})

            # 2) Daily-only official index (empty intraday index CSV) MUST still confer calendar authority in CLI!
            idx_csv = p / 'empty_idx.csv'
            idx_csv.write_text('time_key,open,high,low,close,volume\n', encoding='utf-8')
            idx_daily = [
                Bar('2026-01-05', 500.0, 501.0, 499.0, 500.0, 1e6),
                Bar('2026-01-07', 502.0, 503.0, 501.0, 502.0, 1e6),
            ]
            ib_daily_only = wev._load_index_benchmark(idx_csv, idx_daily, radar.get_profile('US'), path_tf=5)
            self.assertIsNotNone(ib_daily_only)
            self.assertEqual(ib_daily_only.days, ['2026-01-05', '2026-01-07'])


class TestCodexRound8Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 finding from Codex Round 8."""

    def test_r8_p0_same_session_future_index_rows_gap_5m_and_unfilled_next_bar_audit(self):
        prof = radar.get_profile('US')
        d_prev, d_fill = '2026-01-05', '2026-01-07'  # Tuesday missing (holiday) -> needs index authority!

        # 1) Same-session future 09:42 & 09:44 index rows MUST NOT erase 09:35 alignment or authority!
        idx_clean = (
            [Bar(f'{d_prev} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)]
            + [Bar(f'{d_fill} 09:35:00', 500.0, 501.0, 499.0, 500.0, 1e5)]
        )
        idx_future_noise = idx_clean + [
            Bar(f'{d_fill} 09:42:00', 500.0, 501.0, 499.0, 500.0, 1e5),
            Bar(f'{d_fill} 09:44:00', 500.0, 501.0, 499.0, 500.0, 1e5),
        ]
        ib_clean = wev.IndexBenchmark(idx_clean, [], prof, path_tf=5)
        ib_noise = wev.IndexBenchmark(idx_future_noise, [], prof, path_tf=5)
        self.assertEqual(ib_clean.days, [d_prev, d_fill])
        self.assertEqual(ib_noise.days, [d_prev, d_fill])
        self.assertIn(f'{d_fill} 09:35:00', ib_noise._bar_by_tk)
        self.assertEqual(ib_noise.truncate_to(f'{d_fill} 09:35:00').days, [d_prev, d_fill])

        # 2) Valid 5m index feed with a gap (09:35 -> 09:45, missing 09:40) MUST keep 5m authority!
        idx_gap = [
            Bar(f'{d_fill} 09:35:00', 500.0, 501.0, 499.0, 500.0, 1e5),
            Bar(f'{d_fill} 09:45:00', 501.0, 502.0, 500.0, 501.0, 1e5),
        ]
        ib_gap = wev.IndexBenchmark(idx_gap, [], prof, path_tf=5)
        self.assertEqual(ib_gap.days, [d_fill])
        self.assertEqual(ib_gap.source_tf, 5)
        self.assertIn(f'{d_fill} 09:35:00', ib_gap._bar_by_tk)
        self.assertIn(f'{d_fill} 09:45:00', ib_gap._bar_by_tk)

        # 3) W-G1 audit MUST check next-bar fill slot of unfilled signals so erased fills cannot escape!
        days22 = _trading_days('2025-12-01', 22)
        d_bars = [Bar(d, 100.0 + i * 0.5, 101.0 + i * 0.5, 99.0 + i * 0.5, 100.5 + i * 0.5, 1e5) for i, d in enumerate(days22)]
        raw_5m = [
            Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 100.5 + i * 0.5, 101.0 + i * 0.5, 100.0 + i * 0.5, 100.5 + i * 0.5, 1000.0)
            for i, d in enumerate(days22)
            for m in range(575, 961, 5)
        ]
        cal22 = wev.SessionCalendar('US', days22, is_authoritative=True, explicit_schedule=True)
        real_eval = wev.evaluate_symbol
        full_r = real_eval(code='US.ERASE', profile=prof, input_tf='5m', daily_bars=d_bars, raw_bars=raw_5m, session_cal=cal22)
        # Find any filled signal and simulate a bug that erases ONLY its fill in full replay (not at cut_ts = entry_tk)!
        target_ev = next((e for e in full_r['d1_only'] if e.entry_time_key is not None), None)
        self.assertIsNotNone(target_ev)
        import dataclasses
        tampered_full = dict(full_r)
        tampered_full['d1_only'] = [
            dataclasses.replace(e, has_entry=False, entry_time_key=None, entry_day=None, entry_px=None)
            if e.sig_time_key == target_ev.sig_time_key
            else e
            for e in full_r['d1_only']
        ]
        st_aud, _, _ = wev.audit_evaluator_prefix_invariance(
            code='US.ERASE', profile=prof, input_tf='5m', daily_bars=d_bars, raw_bars=raw_5m,
            session_cal=cal22, full_res=tampered_full,
        )
        self.assertEqual(st_aud, 'FAIL')

    def test_r8_p1_offsession_daily_rows_excluded_for_index_and_stock(self):
        prof = radar.get_profile('US')
        fri, sat, mon = '2026-01-09', '2026-01-10', '2026-01-12'

        # 1) Saturday official index daily row MUST be dropped so it cannot block Monday fill!
        ib_sat = wev.IndexBenchmark(
            [], [
                Bar(fri, 500.0, 501.0, 499.0, 500.0, 1e6),
                Bar(sat, 500.0, 501.0, 499.0, 500.0, 1e6),
                Bar(mon, 502.0, 503.0, 501.0, 502.0, 1e6),
            ],
            prof, path_tf=5,
        )
        self.assertEqual(ib_sat.days, [fri, mon])
        self.assertNotIn(sat, ib_sat.days)

        # 2) Saturday stock daily row MUST be dropped under explicit weekday calendar (19 weekdays != 20 bars)!
        wdays19 = _trading_days('2025-12-01', 19)
        target_day = '2025-12-26'  # weekday after wdays19
        cal_wd = wev.SessionCalendar('US', wdays19 + [target_day], is_authoritative=True, explicit_schedule=True)
        rising_daily = [
            Bar(d, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 1e5)
            for i, d in enumerate(wdays19)
        ] + [
            Bar('2025-12-20', 120.0, 121.0, 119.0, 120.5, 1e5),  # Saturday!
        ]
        target_5m = [
            Bar(f'{target_day} {m // 60:02d}:{m % 60:02d}:00', 125.0, 125.5, 124.5, 125.0, 1000.0)
            for m in range(575, 961, 5)
        ]
        res = wev.evaluate_symbol(
            code='US.SAT', profile=prof, input_tf='5m', daily_bars=rising_daily,
            raw_bars=target_5m, start_date=target_day, end_date=target_day, session_cal=cal_wd,
        )
        self.assertEqual(res['d1_only'], [])  # Only 19 valid prior weekday daily bars -> NO D1_ONLY signal!

    def test_r8_p1_default_window_fixed_portfolio_independent_of_trades_on_1m_only_sessions(self):
        days5 = _trading_days('2026-01-05', 5)
        prof_hk = radar.get_profile('HK')
        smc = wev._load_smc_watch()
        rng = random.Random(31)
        p = 50.0
        skip_mins = {584, 599, 614, 629, 644, 659}
        all_bars: list[Bar] = []
        for d in days5:
            for m in range(571, 661):
                o = p
                c = o * math.exp(rng.gauss(0.0001, 0.003))
                if m not in skip_mins:
                    all_bars.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', o, max(o, c) * 1.001, min(o, c) * 0.999, c, 5000.0))
                p = c

        rep_default = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'HK.00700', 'raw_bars': all_bars, 'daily_bars': []}],
            profile=prof_hk, input_tf='1m', smc_mod=smc, run_causality_audit=True,
        )
        rep_bounded = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'HK.00700', 'raw_bars': all_bars, 'daily_bars': []}],
            profile=prof_hk, input_tf='1m', start_date=days5[0], end_date=days5[-1],
            smc_mod=smc, run_causality_audit=True,
        )
        self.assertEqual(rep_default['portfolio']['legacy_1m']['port_days'], len(days5))
        self.assertEqual(
            rep_default['portfolio']['mtf_vs_legacy_1m']['port_days'],
            rep_bounded['portfolio']['mtf_vs_legacy_1m']['port_days'],
        )
        self.assertEqual(
            rep_default['portfolio']['mtf_vs_legacy_1m']['daily_diff_nw_t'],
            rep_bounded['portfolio']['mtf_vs_legacy_1m']['daily_diff_nw_t'],
        )
        self.assertEqual(
            rep_default['gates']['W-G5_portfolio_vs_legacy']['status'],
            rep_bounded['gates']['W-G5_portfolio_vs_legacy']['status'],
        )
        self.assertEqual(rep_default['verdict'], rep_bounded['verdict'])

    def test_r8_p1_daily_only_index_authority_agrees_between_replay_and_wg1_audit(self):
        prof = radar.get_profile('US')
        # 21 warmup days + Mon + Wed (Tuesday missing = market holiday!), daily-only official index!
        warm = _trading_days('2025-12-01', 21)
        mon, wed = '2026-01-05', '2026-01-07'
        idx_days = warm + [mon, wed]
        idx_daily = [Bar(d, 500.0 + i, 501.0 + i, 499.0 + i, 500.5 + i, 1e6) for i, d in enumerate(idx_days)]
        ib_daily = wev.IndexBenchmark([], idx_daily, prof, path_tf=5)
        self.assertEqual(ib_daily.days, idx_days)
        # Verify truncate_to at Wed 09:35 still strictly excludes Wed closing price!
        self.assertNotIn(wed, ib_daily.truncate_to(f'{wed} 09:35:00')._official_daily_close_map)

        stk_daily = [Bar(d, 100.0 + i, 101.0 + i, 99.0 + i, 100.5 + i, 1e5) for i, d in enumerate(warm)]
        stk_5m = (
            [Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 125.0, 125.5, 124.5, 125.0, 1000.0) for m in range(575, 961, 5)]
            + [Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 130.0, 130.5, 129.5, 130.0, 1000.0) for m in range(575, 961, 5)]
        )
        rep = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'US.HOL', 'raw_bars': stk_5m, 'daily_bars': stk_daily}],
            profile=prof, input_tf='5m', start_date=mon, end_date=wed,
            index_bench=ib_daily, run_causality_audit=True,
        )
        self.assertEqual(rep['gates']['W-G1_causality']['status'], 'PASS')
        self.assertNotEqual(rep['verdict'], 'INVALID')

    def test_r8_p2_wg7_enforces_zero_eps_bp_tolerance_for_extended_warn(self):
        days = _trading_days('2026-01-05', 20)
        prof = radar.get_profile('US')
        cal = wev.SessionCalendar('US', days, is_authoritative=True, explicit_schedule=True)
        accum = wev.UniverseAccumulators()
        warns: list[wev.WarnEvent] = []
        # 15 EXTENDED_WARN events with mean excess = -5e-9 bp (strictly inside ZERO_EPS_BP = 1e-8!)
        # and tiny non-zero spread so nw_t <= -1.0 if tolerance were ignored!
        for i in range(15):
            d = days[i % 10]
            tk = f'{d} 10:00:00'
            r_peer = 0.01
            # excess_ret = -5e-13 (-5e-9 bp) +/- 1e-14
            delta = -5.0e-13 + (1e-14 if (i % 2 == 0) else -1e-14)
            r_sig = r_peer + delta
            accum.add_point('US.W', 'ret_close', tk, d, d, r_sig)
            accum.add_point('US.P', 'ret_close', tk, d, d, r_peer)
            warns.append(wev.WarnEvent(
                code='US.W', state='EXTENDED_WARN', sig_time_key=tk, sig_day=d,
                daily_bias='EXTENDED', index_regime='BULL', has_entry=True,
                entry_time_key=tk, entry_day=d, entry_px=100.0,
                ret_close=r_sig, ret_1d=None, ret_3d=None, ret_5d=None,
                target_day_1d=None, target_day_3d=None, target_day_5d=None,
                idx_ret_close=None, idx_ret_1d=None, idx_ret_3d=None, idx_ret_5d=None,
                mfe_3d=0.01, mae_3d=-0.005, tail_fixed_3d=None, tail_atr_3d=None,
            ))
        rep = wev._finalize_report(
            profile=prof, input_tf='5m', base_cost_bp=0.0, coarse_slip_bp=0.0, cost_dec=0.0,
            seed=wev.DEFAULT_SEED, start_date=days[0], end_date=days[-1], is_oos=False,
            causality_status='PASS', causality_detail='ok', symbols_done=['US.W', 'US.P'],
            total_stock_days=20, all_eval_days=set(days), session_cal=cal, accum=accum,
            mtf_bull=[], mtf_warn=warns, d1_only=[], d1_mid=[], full_bull_d1=[], pb_wait=[], pb_ep_turn=[],
            mtf_trades=[], d1_only_trades=[], d1_mid_trades=[], full_d1_trades=[],
            legacy_trades=[], legacy_tpb2_trades=[], legacy_buy_total=0, legacy_buy_tpb2_total=0,
            is_1m_track=False, has_legacy_baseline=False, legacy_sha256=None,
            breakdown_hit_days_fixed=set(), breakdown_hit_days_atr=set(),
        )
        self.assertEqual(rep['gates']['W-G7_warning_roles']['extended_warn'], 'FAIL')
        self.assertNotEqual(rep['verdict'], 'RADAR_ONLY')


class TestCodexRound9Regressions(unittest.TestCase):
    """Explicit regression suite verifying every P0, P1, and P2 finding from Codex Round 9."""

    def test_r9_p0_future_index_bar_cannot_authorize_earlier_fill_and_exhaustive_audit(self):
        prof = radar.get_profile('US')
        warm = _trading_days('2025-12-01', 21)
        mon, wed = '2026-01-05', '2026-01-07'  # Tuesday missing (holiday)

        # 1) Wednesday's first intraday index bar is at 09:40 -> MUST NOT authorize a Wednesday 09:35 fill!
        idx_late_wed = (
            [Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(575, 961, 5)]
            + [Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 500.0, 501.0, 499.0, 500.0, 1e5) for m in range(580, 961, 5)]
        )
        ib_late = wev.IndexBenchmark(idx_late_wed, [], prof, path_tf=5)
        self.assertEqual(ib_late.authoritative_since_map[wed], f'{wed} 09:40:00')
        cal_late = wev.SessionCalendar(
            'US', [mon, wed], is_authoritative=True, explicit_schedule=False,
            authoritative_days=set(ib_late.days), authoritative_since=ib_late.authoritative_since_map,
        )
        stk_bars = (
            [Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0) for m in range(575, 961, 5)]
            + [Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 110.0, 110.5, 109.5, 110.0, 1000.0) for m in range(575, 961, 5)]
        )
        t2i = {b.time_key: i for i, b in enumerate(stk_bars)}
        sig_mon_close = Bar(f'{mon} 16:00:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
        # Future 09:40 index bar CANNOT authorize 09:35 fill!
        self.assertIsNone(wev._resolve_honest_entry(sig_mon_close, stk_bars, t2i, cal_late, path_tf=5, input_tf='5m'))

        # Causal control: index starting at 09:35 DOES authorize 09:35 fill!
        idx_on_time = [Bar(f'{wed} 09:35:00', 500.0, 501.0, 499.0, 500.0, 1e5)] + idx_late_wed
        ib_ok = wev.IndexBenchmark(idx_on_time, [], prof, path_tf=5)
        cal_ok = wev.SessionCalendar(
            'US', [mon, wed], is_authoritative=True, explicit_schedule=False,
            authoritative_days=set(ib_ok.days), authoritative_since=ib_ok.authoritative_since_map,
        )
        fill_ok = wev._resolve_honest_entry(sig_mon_close, stk_bars, t2i, cal_ok, path_tf=5, input_tf='5m')
        self.assertIsNotNone(fill_ok)
        self.assertEqual(fill_ok[1].time_key, f'{wed} 09:35:00')

        # 2) Exhaustive unfilled-next-bar audit (NO <= 8 cap!): 10 candidate slots, tamper the 9th -> W-G1 MUST FAIL!
        import dataclasses
        days34 = _trading_days('2025-11-03', 34)
        d_bars = [Bar(d, 100.0 + i * 0.5, 101.0 + i * 0.5, 99.0 + i * 0.5, 100.5 + i * 0.5, 1e5) for i, d in enumerate(days34)]
        raw_5m = [
            Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 100.5 + i * 0.5, 101.0 + i * 0.5, 100.0 + i * 0.5, 100.5 + i * 0.5, 1000.0)
            for i, d in enumerate(days34)
            for m in range(575, 961, 5)
        ]
        cal34 = wev.SessionCalendar('US', days34, is_authoritative=True, explicit_schedule=True)
        full_r = wev.evaluate_symbol(code='US.EXH', profile=prof, input_tf='5m', daily_bars=d_bars, raw_bars=raw_5m, session_cal=cal34)
        filled_d1 = [e for e in full_r['d1_only'] if e.entry_time_key is not None]
        self.assertGreaterEqual(len(filled_d1), 10)
        # Erase 10 fills in full_r while keeping only the 9th mismatching (simulate 9 other genuine unfilled + 1 tampered!)
        erased_sigs = {e.sig_time_key for e in filled_d1[:10]}
        tampered = dict(full_r)
        tampered['d1_only'] = [
            dataclasses.replace(e, has_entry=False, entry_time_key=None, entry_day=None, entry_px=None)
            if e.sig_time_key in erased_sigs
            else e
            for e in full_r['d1_only']
        ]
        # Force prefix replay to match the first 8 erased fills and ONLY disagree on the 9th!
        real_eval = wev.evaluate_symbol
        ninth_sig = filled_d1[8].sig_time_key
        other_8 = erased_sigs - {ninth_sig}

        def _eval_mask8(**kwargs):
            r = real_eval(**kwargs)
            r['d1_only'] = [
                dataclasses.replace(e, has_entry=False, entry_time_key=None, entry_day=None, entry_px=None)
                if e.sig_time_key in other_8
                else e
                for e in r['d1_only']
            ]
            return r

        with patch.object(wev, 'evaluate_symbol', side_effect=_eval_mask8):
            st_aud, _, _ = wev.audit_evaluator_prefix_invariance(
                code='US.EXH', profile=prof, input_tf='5m', daily_bars=d_bars, raw_bars=raw_5m,
                session_cal=cal34, full_res=tampered,
            )
        self.assertEqual(st_aud, 'FAIL')

    def test_r9_p1_partial_opening_bucket_refines_1m_index_causally(self):
        prof = radar.get_profile('US')
        d0 = '2026-01-05'
        # 1m index feed missing 09:31..09:34 (starts with lone 09:35, then ALL 77 complete 1m buckets 09:36..16:00!)
        idx_1m_partial_open = [
            Bar(f'{d0} {m // 60:02d}:{m % 60:02d}:00', 500.0 + (m - 575) * 0.01, 500.5 + (m - 575) * 0.01, 499.5 + (m - 575) * 0.01, 500.0 + (m - 575) * 0.01, 1e4)
            for m in range(575, 961)
        ]
        ib_inf = wev.IndexBenchmark(idx_1m_partial_open, [], prof, path_tf=5)
        ib_decl = wev.IndexBenchmark(idx_1m_partial_open, [], prof, path_tf=5, index_source_tf=1)
        # All 77 complete 1m buckets (09:40..16:00) MUST be recovered (plus causal 09:35 = 78 total)!
        self.assertEqual(len(ib_inf._by_day[d0]), 78)
        self.assertEqual(len(ib_decl._by_day[d0]), 77)
        self.assertEqual(ib_inf.source_tf, 1)
        # Every complete bucket 09:40..16:00 matches declared 1m source bar-for-bar!
        for b_decl in ib_decl._by_day[d0]:
            b_inf = ib_inf._bar_by_tk[b_decl.time_key]
            self.assertAlmostEqual(b_inf.open, b_decl.open, places=9)
            self.assertAlmostEqual(b_inf.close, b_decl.close, places=9)
        # Strict prefix invariance at 09:35, 09:40, and 10:00!
        for cut in (f'{d0} 09:35:00', f'{d0} 09:40:00', f'{d0} 10:00:00'):
            ib_cut = ib_inf.truncate_to(cut)
            expected_tks = [b.time_key for b in ib_inf._by_day[d0] if b.time_key <= cut]
            self.assertEqual([b.time_key for b in ib_cut._by_day.get(d0, [])], expected_tks)

    def test_r9_p1_index_1300_outage_never_erases_regular_stock_afternoon(self):
        prof = radar.get_profile('US')
        days22 = _trading_days('2025-12-01', 22)
        outage_day = days22[-1]
        d_bars = [Bar(d, 100.0 + i * 0.5, 101.0 + i * 0.5, 99.0 + i * 0.5, 100.5 + i * 0.5, 1e5) for i, d in enumerate(days22)]
        # Stock trades full regular session 09:35..16:00 on outage_day (rallying +2.5% in afternoon!)
        stk_5m: list[Bar] = []
        idx_5m: list[Bar] = []
        for i, d in enumerate(days22):
            base = 100.5 + i * 0.5
            for m in range(575, 961, 5):
                px = base * (1.025 if (d == outage_day and m >= 840) else 1.0)
                stk_5m.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', px, px * 1.002, px * 0.998, px, 1000.0))
                # Index suffers outage at 13:00 on outage_day (no bars after 780!)
                if d != outage_day or m <= 780:
                    idx_5m.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', 500.0, 500.5, 499.5, 500.0, 1e5))

        ib_outage = wev.IndexBenchmark(idx_5m, [], prof, path_tf=5)
        self.assertIn(outage_day, ib_outage.inferred_half_days)

        # Streams API: stock's afternoon trading overrides index 13:00 outage -> NOT half-day, +2.5% return preserved, W-G1 PASS!
        rep_str = wev.run_evaluation_from_streams(
            symbol_items=[{'code': 'US.AFT', 'raw_bars': stk_5m, 'daily_bars': d_bars}],
            profile=prof, input_tf='5m', start_date=outage_day, end_date=outage_day,
            cost_bp_override=0.0, index_bench=ib_outage, run_causality_audit=True,
        )
        self.assertEqual(rep_str['meta']['half_days_count'], 0)
        self.assertEqual(rep_str['gates']['W-G1_causality']['status'], 'PASS')
        self.assertGreater(rep_str['ablation']['D1_ONLY']['horizons']['ret_close']['raw_net']['mean_bp'], 200.0)

        # CLI parity: same index outage CSV + full-day stock CSV -> 0 half-days, +2.5% return preserved, W-G1 PASS!
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            bf, df, ixf, out_dir = p / 'bars.csv', p / 'daily.csv', p / 'idx.csv', p / 'out'
            for path_csv, rows, has_code in (
                (bf, [('US.AFT', b) for b in stk_5m], True),
                (df, [('US.AFT', b) for b in d_bars], True),
                (ixf, [('', b) for b in idx_5m], False),
            ):
                with path_csv.open('w', encoding='utf-8', newline='') as fh:
                    w = csv.writer(fh)
                    w.writerow((['code'] if has_code else []) + ['time_key', 'open', 'high', 'low', 'close', 'volume'])
                    for c, b in rows:
                        w.writerow(([c] if has_code else []) + [b.time_key, b.open, b.high, b.low, b.close, b.volume])
            with patch.object(sys, 'stdout', io.StringIO()):
                rc = wev.main([
                    '--market', 'us', '--input-tf', '5m',
                    '--bars-file', str(bf), '--daily-file', str(df), '--index-file', str(ixf),
                    '--start-date', outage_day, '--end-date', outage_day,
                    '--cost-bp', '0', '--out', str(out_dir),
                ])
            self.assertEqual(rc, 0)
            rep_cli = json.loads((out_dir / 'report.json').read_text(encoding='utf-8'))
            self.assertEqual(rep_cli['meta']['half_days_count'], 0)
            self.assertEqual(rep_cli['gates']['W-G1_causality']['status'], 'PASS')
            self.assertAlmostEqual(
                rep_cli['ablation']['D1_ONLY']['horizons']['ret_close']['raw_net']['mean_bp'],
                rep_str['ablation']['D1_ONLY']['horizons']['ret_close']['raw_net']['mean_bp'],
                places=2,
            )

    def test_r9_p2_intraday_index_regime_fallback_matches_standard(self):
        prof = radar.get_profile('US')
        d0, d1 = '2026-01-05', '2026-01-06'  # < 20 prior daily bars -> intraday fallback active!
        daily = [Bar(d0, 100.0, 101.0, 99.0, 100.0, 1e6)]
        ib_bull = wev.IndexBenchmark([Bar(f'{d1} 10:00:00', 100.0, 100.6, 100.0, 100.5, 1e5)], daily, prof, path_tf=5)
        ib_bear = wev.IndexBenchmark([Bar(f'{d1} 10:00:00', 100.0, 100.0, 99.4, 99.5, 1e5)], daily, prof, path_tf=5)
        self.assertEqual(ib_bull.causal_regime_at(d1, f'{d1} 10:00:00'), 'BULL')
        self.assertEqual(ib_bear.causal_regime_at(d1, f'{d1} 10:00:00'), 'BEAR')


class TestCLIDeterminismAndASTSafety(unittest.TestCase):
    def test_cli_pack_determinism_and_cn_sorted_lockstep(self):
        days = _trading_days('2026-01-05', 36)
        with tempfile.TemporaryDirectory() as tmp:
            pack = Path(tmp) / 'pack'
            (pack / 'us').mkdir(parents=True)
            syms = ('US.SPY', 'US.AAA', 'US.BBB', 'US.CCC')
            with gzip.open(pack / 'us' / 'daily.csv.gz', 'wt', encoding='utf-8', newline='') as fhd, \
                 gzip.open(pack / 'us' / 'bars_5m.csv.gz', 'wt', encoding='utf-8', newline='') as fhb:
                wd, wb = csv.writer(fhd), csv.writer(fhb)
                wd.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                wb.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for idx, sym in enumerate(syms):
                    raw_5m, d_bars = _gen_martingale_bars(500 + idx, days, step_min=5, sigma_bar=0.0025)
                    for b in d_bars:
                        wd.writerow([sym, b.time_key, b.open, b.high, b.low, b.close, b.volume])
                    for b in raw_5m:
                        wb.writerow([sym, b.time_key, b.open, b.high, b.low, b.close, b.volume])

            out1 = Path(tmp) / 'run1'
            out2 = Path(tmp) / 'run2'
            with patch.object(sys, 'stdout', io.StringIO()):
                rc1 = wev.main(['--market', 'us', '--pack-dir', str(pack), '--out', str(out1)])
                rc2 = wev.main(['--market', 'us', '--pack-dir', str(pack), '--out', str(out2)])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertEqual((out1 / 'report.json').read_bytes(), (out2 / 'report.json').read_bytes())
            self.assertEqual((out1 / 'REPORT.md').read_bytes(), (out2 / 'REPORT.md').read_bytes())

            rep = json.loads((out1 / 'report.json').read_text(encoding='utf-8'))
            self.assertEqual(rep['meta']['standard_version'], wev.STANDARD_VERSION)
            self.assertEqual(rep['gates']['W-G1_causality']['status'], 'PASS')
            self.assertEqual(rep['meta']['synchronized_symbol_count'], 3)
            self.assertTrue(rep['meta']['calendar_is_authoritative'])  # backed by US.SPY index!
            self.assertIn('daily_series', rep['portfolio']['mtf'])

            cn15 = Path(tmp) / 'cn15.csv.gz'
            cn60 = Path(tmp) / 'cn60.csv.gz'
            with gzip.open(cn15, 'wt', encoding='utf-8', newline='') as f15, \
                 gzip.open(cn60, 'wt', encoding='utf-8', newline='') as f60:
                w15, w60 = csv.writer(f15), csv.writer(f60)
                w15.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                w60.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for sym in ('SH.600001', 'SH.600519', 'SZ.000001'):
                    w15.writerow([sym, f'{days[0]} 09:45:00', '10', '11', '9', '10.5', '100'])
                for sym in ('SH.600519', 'SZ.000001'):
                    w60.writerow([sym, f'{days[0]} 10:30:00', '10', '11', '9', '10.5', '100'])
            got = [c for c, _, _ in wev._iter_multi_symbol_cn_files(cn15, cn60, 'SH.000300', None, max_symbols=1)]
            self.assertEqual(got, ['SH.600519'])

    def test_ast_safety_no_trade_api_or_history_kline(self):
        src = (ROOT / 'studies' / 'watch_signal' / 'code' / 'watch_eval.py').read_text(encoding='utf-8')
        tree = ast.parse(src)
        forbidden = {
            'OpenSecTradeContext', 'place_order', 'unlock_trade', 'modify_order',
            'request_history_kline',
        }
        used = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                used.add(node.attr)
            elif isinstance(node, ast.Name):
                used.add(node.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                used.update(a.name for a in node.names)
        self.assertFalse(used & forbidden, f'Forbidden API reference found: {used & forbidden}')


if __name__ == '__main__':
    unittest.main()
