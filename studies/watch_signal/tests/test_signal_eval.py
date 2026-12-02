#!/usr/bin/env python3
"""Unit, calibration & contract tests for Pure-Signal Standard v1 (`signal-eval-v1`)."""
from __future__ import annotations

from datetime import date, timedelta
import math
from pathlib import Path
import random
import sys
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'watch'))
sys.path.insert(0, str(ROOT / 'studies' / 'watch_signal' / 'code'))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402
import signal_eval as sev  # noqa: E402
import watch_eval as wev  # noqa: E402


def _trading_days(start: str, n: int) -> list[str]:
    d = date.fromisoformat(start)
    out: list[str] = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _gen_us_intraday_martingale(
    seed: int,
    days: list[str],
    *,
    step_min: int = 15,
    sigma_bar: float = 0.004,
) -> tuple[list[Bar], list[Bar]]:
    """Zero-drift synthetic US intraday & daily bars strictly for S-G0 null tests."""
    rng = random.Random(seed)
    p = 100.0
    intra: list[Bar] = []
    daily: list[Bar] = []
    for day in days:
        do = dh = dl = p
        dv = 0.0
        for m in range(570 + step_min, 961, step_min):
            o = p
            r = rng.gauss(-0.5 * sigma_bar * sigma_bar, sigma_bar)
            c = o * math.exp(r)
            hi = max(o, c) * math.exp(abs(rng.gauss(0.0, sigma_bar * 0.2)))
            lo = min(o, c) * math.exp(-abs(rng.gauss(0.0, sigma_bar * 0.2)))
            v = rng.lognormvariate(9.0, 0.4)
            intra.append(Bar(f'{day} {m // 60:02d}:{m % 60:02d}:00', o, hi, lo, c, v))
            dh = max(dh, hi)
            dl = min(dl, lo)
            dv += v
            p = c
        daily.append(Bar(day, do, dh, dl, p, dv))
    return intra, daily


def _gen_planted_tiered_bars(
    seed: int,
    days: list[str],
    symbols: list[str],
) -> tuple[list[dict], dict[tuple[str, str], tuple[int, int]]]:
    """Synthetic US 15m panel where signal level L1/L2/L3 monotonically predicts +3d excess."""
    rng = random.Random(seed)
    planted_sigs: dict[tuple[str, str], tuple[int, int]] = {}
    drift_schedule: dict[tuple[str, str], float] = {}
    for d_i in range(0, len(days) - 4, 4):
        day = days[d_i]
        for s_i, sym in enumerate(symbols):
            slot = (d_i // 4 + s_i) % 6
            if slot == 0:
                lvl, side, d_bp = 3, 1, 0.0100
            elif slot == 1:
                lvl, side, d_bp = 2, 1, 0.0045
            elif slot == 2:
                lvl, side, d_bp = 1, 1, 0.0012
            elif slot == 3:
                lvl, side, d_bp = 3, -1, -0.0100
            elif slot == 4:
                lvl, side, d_bp = 2, -1, -0.0045
            else:
                lvl, side, d_bp = 1, -1, -0.0012
            sig_tk = f'{day} 10:15:00'
            planted_sigs[(sym, sig_tk)] = (side, lvl)
            for k in (1, 2, 3):
                drift_schedule[(sym, days[d_i + k])] = drift_schedule.get((sym, days[d_i + k]), 0.0) + d_bp

    items: list[dict] = []
    for sym in symbols:
        p = 100.0
        intra: list[Bar] = []
        daily: list[Bar] = []
        for day in days:
            do = dh = dl = p
            dv = 0.0
            day_drift = drift_schedule.get((sym, day), 0.0) / 26.0
            for m in range(585, 961, 15):
                o = p
                r = day_drift + rng.gauss(0.0, 0.0038)
                c = o * math.exp(r)
                hi = max(o, c) * 1.0005
                lo = min(o, c) * 0.9995
                v = 10000.0
                intra.append(Bar(f'{day} {m // 60:02d}:{m % 60:02d}:00', o, hi, lo, c, v))
                dh = max(dh, hi)
                dl = min(dl, lo)
                dv += v
                p = c
            daily.append(Bar(day, do, dh, dl, p, dv))
        items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})
    return items, planted_sigs


def _make_flat_panel(days: list[str], syms: list[str], *, step_min: int = 15) -> list[dict]:
    items = []
    for sym in syms:
        intra: list[Bar] = []
        daily: list[Bar] = []
        for day in days:
            for m in range(570 + step_min, 961, step_min):
                intra.append(Bar(f'{day} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.1, 99.9, 100.0, 1000.0))
            daily.append(Bar(day, 100.0, 100.1, 99.9, 100.0, 26000.0))
        items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})
    return items


class TestSignalEvalDocConsistency(unittest.TestCase):
    def test_standard_doc_mirrors_all_frozen_constants(self):
        doc_path = ROOT / 'docs' / 'SIGNAL_EVAL_STANDARD_CN.md'
        self.assertTrue(doc_path.is_file(), doc_path)
        text = doc_path.read_text(encoding='utf-8')
        needles = (
            sev.STANDARD_VERSION,
            f'{sev.MARKET_COST_BP["US"]} bp',
            f'{sev.MARKET_COST_BP["HK"]} bp',
            f'{sev.MARKET_COST_BP["CN"]} bp',
            f'COARSE_OPEN_SLIPPAGE_BP = {sev.COARSE_OPEN_SLIPPAGE_BP}',
            f'ENTRY_LATENCY_1M_BARS = {sev.ENTRY_LATENCY_1M_BARS}',
            f'MIN_TO_CLOSE_BARS = {sev.MIN_TO_CLOSE_BARS}',
            f'MAX_LEVELS_SWING = {sev.MAX_LEVELS_SWING}',
            f'MAX_LEVELS_INTRADAY = {sev.MAX_LEVELS_INTRADAY}',
            'COOLDOWN_BARS_BY_TF',
            *(f'{k}: {v}' for k, v in sev.COOLDOWN_BARS_BY_TF.items()),
            'HORIZONS',
            *sev.HORIZONS,
            'NW_LAGS_BY_HORIZON',
            *(f'{k}: {v}' for k, v in sev.NW_LAGS_BY_HORIZON.items()),
            f'ZERO_EPS_BP = {sev.ZERO_EPS_BP:g}'.replace('e-0', 'e-'),
            f'ZERO_EPS_RET = {sev.ZERO_EPS_RET:g}'.replace('e-0', 'e-'),
            f'ZERO_EPS_ACC = {sev.ZERO_EPS_ACC:g}'.replace('e-0', 'e-'),
            f'GATE_NULL_MAX_ABS_T = {sev.GATE_NULL_MAX_ABS_T}',
            f'GATE_MIN_ACC_WEIGHTED`（`{sev.GATE_MIN_ACC_WEIGHTED:.2f}',
            f'GATE_MIN_ACC_RAW`（`{sev.GATE_MIN_ACC_RAW:.2f}',
            f'GATE_MIN_ACC_NW_T`（`{sev.GATE_MIN_ACC_NW_T}',
            f'GATE_MIN_WEIGHT_LIFT`（`{sev.GATE_MIN_WEIGHT_LIFT}',
            f'GATE_MIN_TOP_LEVEL_ACC`（`{sev.GATE_MIN_TOP_LEVEL_ACC:.2f}',
            f'GATE_MAX_LEVEL_INVERSION`（`{sev.GATE_MAX_LEVEL_INVERSION}',
            f'GATE_MIN_NET_EXCESS_BP`（`{sev.GATE_MIN_NET_EXCESS_BP}',
            f'GATE_MIN_EXCESS_NW_T`（`{sev.GATE_MIN_EXCESS_NW_T}',
            'MIN_EVENTS_PER_STOCK_DAY', 'MAX_EVENTS_PER_STOCK_DAY',
            f'[{sev.MIN_EVENTS_PER_STOCK_DAY}, {sev.MAX_EVENTS_PER_STOCK_DAY}]',
            f'MIN_VALID_SIGNALS`（`{sev.MIN_VALID_SIGNALS}',
            f'MIN_TOP_LEVEL_SIGNALS`（`{sev.MIN_TOP_LEVEL_SIGNALS}',
            f'MIN_ACTIVE_DAYS`（`{sev.MIN_ACTIVE_DAYS}',
            f'MIN_SYNC_SYMBOLS`（`{sev.MIN_SYNC_SYMBOLS}',
            f'MIN_SIDE_SIGNALS_WATCH = {sev.MIN_SIDE_SIGNALS_WATCH}',
            'S-G0', 'S-G1', 'S-G2', 'S-G3', 'S-G4', 'S-G5', 'S-G6',
            'INVALID', 'ACCEPT', 'PROVISIONAL', 'WATCH_ONLY', 'REJECT',
        )
        for needle in needles:
            self.assertIn(needle, text, f'Missing spec contract in SIGNAL_EVAL_STANDARD_CN.md: {needle}')


class TestDeduplicationAndStatistics(unittest.TestCase):
    def test_cooldown_dedup_suppresses_same_or_lower_and_allows_upgrade_or_flip(self):
        days = _trading_days('2026-01-05', 1)
        d0 = days[0]
        tks = [f'{d0} {m // 60:02d}:{m % 60:02d}:00' for m in range(585, 750, 15)]
        t_to_idx = {tk: i for i, tk in enumerate(tks)}
        raw = [
            sev.SignalEvent('US.AAA', tks[0], d0, 1, 1, 30.0, 'L1'),   # idx 0 -> EMIT (L1)
            sev.SignalEvent('US.AAA', tks[1], d0, 1, 1, 35.0, 'L1'),   # idx 1 -> SUPPRESS
            sev.SignalEvent('US.AAA', tks[2], d0, 1, 2, 65.0, 'L2'),   # idx 2 -> EMIT (upgrade L2)
            sev.SignalEvent('US.AAA', tks[3], d0, 1, 2, 70.0, 'L2'),   # idx 3 -> SUPPRESS
            sev.SignalEvent('US.AAA', tks[4], d0, -1, 1, -30.0, 'S1'), # idx 4 -> EMIT (flip SHORT)
            sev.SignalEvent('US.AAA', tks[9], d0, -1, 1, -35.0, 'S1'), # idx 9 -> EMIT (cooldown expired)
        ]
        dedup = sev.deduplicate_signals(raw, t_to_idx, cooldown_bars=4, max_levels=3)
        self.assertEqual([e.time_key for e in dedup], [tks[0], tks[2], tks[4], tks[9]])
        self.assertEqual([(e.side, e.level) for e in dedup], [(1, 1), (1, 2), (-1, 1), (-1, 1)])

    def test_dedup_rejects_invalid_cooldown_level_side_and_duplicate_timestamp(self):
        days = _trading_days('2026-01-05', 1)
        d0 = days[0]
        tk = f'{d0} 10:00:00'
        t_to_idx = {tk: 0}
        with self.assertRaises(ValueError):
            sev.deduplicate_signals([], t_to_idx, cooldown_bars=0, max_levels=3)
        with self.assertRaises(ValueError):
            sev.deduplicate_signals(
                [sev.SignalEvent('US.AAA', tk, d0, 1, 3, 90.0, 'bad')],
                t_to_idx, cooldown_bars=4, max_levels=2,
            )
        with self.assertRaises(ValueError):
            sev.deduplicate_signals(
                [sev.SignalEvent('US.AAA', tk, d0, 1, 1.5, 45.0, 'fractional')],
                t_to_idx, cooldown_bars=4, max_levels=3,
            )
        with self.assertRaises(ValueError):
            sev.deduplicate_signals(
                [sev.SignalEvent('US.AAA', tk, d0, 0, 1, 0.0, 'flat')],
                t_to_idx, cooldown_bars=4, max_levels=3,
            )
        with self.assertRaises(ValueError):
            sev.deduplicate_signals(
                [
                    sev.SignalEvent('US.AAA', tk, d0, 1, 1, 30.0, 'a'),
                    sev.SignalEvent('US.AAA', tk, d0, -1, 2, -60.0, 'b'),
                ],
                t_to_idx, cooldown_bars=4, max_levels=3,
            )

    def test_cooldown_carries_across_warmup_window_boundary(self):
        days = _trading_days('2026-01-05', 2)
        items = _make_flat_panel(days, ['US.AAA', 'US.BBB'], step_min=15)
        # Emit on last bar of days[0] and first bar of days[1] -> within 4 bars, should suppress on days[1]
        def boundary_fn(view: dict) -> list[sev.SignalEvent]:
            out = []
            for b in view['raw_bars']:
                if b.time_key in (f'{days[0]} 15:45:00', f'{days[1]} 09:45:00'):
                    out.append(sev.SignalEvent(view['code'], b.time_key, b.day, 1, 2, 60.0, '边界'))
            return out

        rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=radar.get_profile('US'),
            input_tf='15m',
            primary_horizon='ret_close',
            cooldown_bars=4,
            start_date=days[1],
            end_date=days[1],
            signal_fn=boundary_fn,
            run_causality_audit=False,
        )
        # Because days[0] 15:45 emitted L2, days[1] 09:45 (2 bars later) MUST be suppressed!
        self.assertEqual(rep['meta']['n_emitted'], 0)

    def test_exact_weighted_newey_west_dense_and_gapped(self):
        cal_days = _trading_days('2026-01-05', 5)
        cal_map = {d: i for i, d in enumerate(cal_days)}
        # Exact manual calculation for dense 3 active days (indices 0, 1, 2) with lag=1
        # Day 0: (2, 1.0), Day 1: (1, 0.0), Day 2: (1, 1.0) => total_w=4, mu=(2+0+1)/4=0.75
        # u = [(2-1.5)/4=0.125, (0-0.75)/4=-0.1875, (1-0.75)/4=0.0625]
        # quad = u0^2+u1^2+u2^2 + 2*0.5*(u0*u1 + u1*u2)
        pairs_dense = {
            cal_days[0]: [(2.0, 1.0)],
            cal_days[1]: [(1.0, 0.0)],
            cal_days[2]: [(1.0, 1.0)],
        }
        mu, se, t, se_zero = sev.weighted_newey_west_clustered(pairs_dense, cal_map, max_lag=1, null_mean=0.5)
        u0, u1, u2 = 0.125, -0.1875, 0.0625
        exp_quad_dense = u0**2 + u1**2 + u2**2 + 2.0 * 0.5 * (u0 * u1 + u1 * u2)
        exp_se_dense = math.sqrt((3.0 / 2.0) * exp_quad_dense)
        self.assertAlmostEqual(mu, 0.75, places=12)
        self.assertAlmostEqual(se, exp_se_dense, places=12)
        self.assertAlmostEqual(t, (0.75 - 0.5) / exp_se_dense, places=12)
        self.assertFalse(se_zero)

        # Gapped case: Day 0, Day 2, Day 4 (gap=2 > max_lag=1 => NO cross terms!)
        pairs_gapped = {
            cal_days[0]: [(2.0, 1.0)],
            cal_days[2]: [(1.0, 0.0)],
            cal_days[4]: [(1.0, 1.0)],
        }
        mu_g, se_g, t_g, _ = sev.weighted_newey_west_clustered(pairs_gapped, cal_map, max_lag=1, null_mean=0.5)
        exp_se_gap = math.sqrt((3.0 / 2.0) * (u0**2 + u1**2 + u2**2))
        self.assertAlmostEqual(mu_g, 0.75, places=12)
        self.assertAlmostEqual(se_g, exp_se_gap, places=12)
        self.assertNotAlmostEqual(se_g, se, places=6)

        # Zero variance case
        pairs_zero = {d: [(2.0, 0.5)] for d in cal_days[:3]}
        muz, sez, tz, sz = sev.weighted_newey_west_clustered(pairs_zero, cal_map, max_lag=1, null_mean=0.5)
        self.assertAlmostEqual(muz, 0.5)
        self.assertEqual(sez, 0.0)
        self.assertIsNone(tz)
        self.assertTrue(sz)

    def test_spearman_rank_ic_handles_ties_and_monotonic_perfect(self):
        self.assertAlmostEqual(sev.spearman_rank_ic([10, 20, 30, 40], [1, 2, 3, 4]), 1.0)
        self.assertAlmostEqual(sev.spearman_rank_ic([10, 20, 30, 40], [4, 3, 2, 1]), -1.0)
        self.assertIsNone(sev.spearman_rank_ic([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]))

    def test_supplemental_winrates_do_not_credit_breakeven_as_half_win(self):
        days = _trading_days('2026-01-05', 3)
        items = _make_flat_panel(days, ['US.AAA', 'US.BBB'], step_min=15)
        rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=radar.get_profile('US'),
            input_tf='15m',
            primary_horizon='ret_close',
            cost_bp_override=0.0,
            signal_fn=lambda v: [
                sev.SignalEvent(v['code'], f'{days[0]} 10:15:00', days[0], 1, 1, 30.0, '平盘')
            ],
            run_causality_audit=False,
        )
        sc = rep['scorecard']
        # Flat prices & 0 cost => exact 0 return & 0 net excess: acc_raw=0.5, yet raw_dir_acc=0.0 & net_cost_acc=0.0!
        self.assertAlmostEqual(sc['acc_raw'], 0.5)
        self.assertEqual(sc['raw_dir_acc'], 0.0)
        self.assertEqual(sc['net_cost_acc'], 0.0)


class TestCalibrationAndGates(unittest.TestCase):
    def test_sg0_zero_drift_random_walk_unbiased(self):
        days = _trading_days('2026-01-05', 45)
        syms = [f'US.SYN{i}' for i in range(6)]
        items = []
        for idx, sym in enumerate(syms):
            intra, daily = _gen_us_intraday_martingale(20261123 + idx * 17, days, step_min=15)
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})

        def causal_random_tiered_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            sigs: list[sev.SignalEvent] = []
            bars = view['raw_bars']
            for i, b in enumerate(bars):
                if b.time_key.endswith('10:15:00'):
                    lvl = (i % 3) + 1
                    h = zlib.crc32(f'{code}|{b.day}'.encode('utf-8'))
                    side = 1 if (h % 2 == 0) else -1
                    sigs.append(sev.SignalEvent(code, b.time_key, b.day, side, lvl, side * lvl * 25.0, '随机测试'))
            return sigs

        rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=radar.get_profile('US'),
            input_tf='15m',
            primary_horizon='ret_3d',
            signal_fn=causal_random_tiered_fn,
            cost_bp_override=0.0,
            is_oos=True,
        )
        self.assertEqual(rep['gates']['S-G1_causality']['status'], 'PASS')
        sc = rep['scorecard']
        self.assertIsNotNone(sc['acc_nw_t'])
        self.assertIsNotNone(sc['net_excess_nw_t'])
        self.assertLessEqual(abs(sc['acc_nw_t']), sev.GATE_NULL_MAX_ABS_T)
        self.assertLessEqual(abs(sc['net_excess_nw_t']), sev.GATE_NULL_MAX_ABS_T)
        self.assertLessEqual(abs(sc['weight_lift']), 0.05)
        self.assertNotEqual(rep['verdict'], 'ACCEPT')

    def test_sg0_planted_tiered_signal_accepts_and_orders_levels(self):
        days = _trading_days('2026-01-05', 100)
        syms = [f'US.PLT{i}' for i in range(6)]
        items, planted = _gen_planted_tiered_bars(99123, days, syms)

        def planted_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            out: list[sev.SignalEvent] = []
            for b in view['raw_bars']:
                spec = planted.get((code, b.time_key))
                if spec is not None:
                    side, lvl = spec
                    out.append(sev.SignalEvent(code, b.time_key, b.day, side, lvl, side * lvl * 30.0, f'植入L{lvl}'))
            return out

        rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=radar.get_profile('US'),
            input_tf='15m',
            primary_horizon='ret_3d',
            signal_fn=planted_fn,
            is_oos=True,
        )
        self.assertEqual(rep['verdict'], 'ACCEPT', rep['gates'])
        sc = rep['scorecard']
        l1 = sc['by_level']['L1']['acc_raw']
        l2 = sc['by_level']['L2']['acc_raw']
        l3 = sc['by_level']['L3']['acc_raw']
        self.assertGreater(l3, l2)
        self.assertGreater(l2, l1)
        self.assertGreater(sc['weight_lift'], 0.0)
        self.assertIn('纯信号成绩单', sev.format_scorecard_md(rep))

        # Same exact planted signal with is_oos=False or discounted cost -> PROVISIONAL (NEVER ACCEPT!)
        rep_in = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_3d',
            signal_fn=planted_fn, is_oos=False, run_causality_audit=True,
        )
        self.assertEqual(rep_in['verdict'], 'PROVISIONAL')

        rep_disc = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_3d',
            signal_fn=planted_fn, cost_bp_override=4.999999995, is_oos=True, run_causality_audit=True,
        )
        self.assertTrue(rep_disc['meta']['is_discounted_cost'])
        self.assertEqual(rep_disc['verdict'], 'PROVISIONAL')

        # Overnight fill on end_date close (sig_day == end_date) MUST NOT be dropped from split-half!
        # Full planted_fn across ALL bars up to days[75] has signals on days[72]; restrict end_date=days[72] -> entry on days[73]
        rep_end = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_3d',
            start_date=days[0], end_date=days[72],
            signal_fn=lambda v: [
                sev.SignalEvent(v['code'], f'{days[72]} 16:00:00', days[72], 1, 2, 60.0, '尾盘')
            ],
            is_oos=True, run_causality_audit=True,
        )
        sh_end = rep_end['robustness']['split_half']
        self.assertEqual(sh_end['first_half']['n'] + sh_end['second_half']['n'], rep_end['scorecard']['n'])

    def test_sg1_catches_lookahead_and_strips_precomputed_signals(self):
        days = _trading_days('2026-01-05', 25)
        syms = [f'US.LK{i}' for i in range(5)]
        items = []
        for i, sym in enumerate(syms):
            intra, daily = _gen_us_intraday_martingale(500 + i, days, step_min=15)
            # Attach precomputed lookahead signals onto item!
            pre_sigs = [
                sev.SignalEvent(sym, intra[j].time_key, intra[j].day,
                                1 if intra[j + 1].close >= intra[j].close else -1, 2, 50.0, '预计算作弊')
                for j in range(len(intra) - 1) if intra[j].time_key.endswith('10:15:00')
            ]
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily, 'signals': pre_sigs})

        def leaky_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            bars = view['raw_bars']
            out: list[sev.SignalEvent] = []
            for idx in range(len(bars) - 1):
                b = bars[idx]
                if b.time_key.endswith('10:15:00'):
                    side = 1 if bars[idx + 1].close >= b.close else -1
                    out.append(sev.SignalEvent(code, b.time_key, b.day, side, 2, side * 50.0, '偷看下一根'))
            return out

        rep_leak = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_3d', signal_fn=leaky_fn, is_oos=True,
        )
        self.assertEqual(rep_leak['gates']['S-G1_causality']['status'], 'FAIL')
        self.assertEqual(rep_leak['verdict'], 'INVALID')

        # If a callback tries to cheat via view['signals'], view['signals'] is stripped -> EMPTY -> INVALID!
        rep_pre = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_3d',
            signal_fn=lambda view: list(view.get('signals', ())),
            is_oos=True,
        )
        self.assertEqual(rep_pre['gates']['S-G1_causality']['status'], 'EMPTY')
        self.assertEqual(rep_pre['verdict'], 'INVALID')

        # Skipped audit -> INVALID
        rep_skip = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_3d',
            signal_fn=leaky_fn, is_oos=True, run_causality_audit=False,
        )
        self.assertEqual(rep_skip['gates']['S-G1_causality']['status'], 'SKIPPED')
        self.assertEqual(rep_skip['verdict'], 'INVALID')

    def test_sg5_requires_scored_active_days_and_sg3_rejects_empty_middle_tier(self):
        # 25 trading days in window, 30 symbols firing ONLY on 2 days -> n=60, L3_n=30, rate=0.08/sd,
        # YET active_days=2 < 20 -> S-G5 MUST be INSUFFICIENT! Also L2 is empty with positive lift -> S-G3 FAIL!
        days = _trading_days('2026-01-05', 25)
        syms = [f'US.D{i:02d}' for i in range(30)]
        items = []
        for s_i, sym in enumerate(syms):
            intra = []
            daily = []
            p = 100.0
            for d_i, d in enumerate(days):
                do = p
                for m in range(585, 961, 15):
                    # Give L3 (13:00 bar) a clear positive gain vs peers on even symbols so L3 > L1 and lift > 0
                    if d_i < 2 and m == 960 and (s_i % 2 == 0):
                        c = p * 1.005
                    else:
                        c = p
                    intra.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', p, max(p, c), min(p, c), c, 1000.0))
                    p = c
                daily.append(Bar(d, do, max(do, p), min(do, p), p, 26000.0))
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})

        def two_day_no_l2_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            s_i = int(code.replace('US.D', ''))
            out = []
            for d in days[:2]:
                if s_i % 2 == 1:
                    out.append(sev.SignalEvent(code, f'{d} 10:00:00', d, 1, 1, 30.0, 'L1'))
                else:
                    out.append(sev.SignalEvent(code, f'{d} 13:00:00', d, 1, 3, 90.0, 'L3'))
            return out

        rep = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_close', max_levels=3,
            signal_fn=two_day_no_l2_fn, is_oos=True, max_audit_symbols=5,
        )
        self.assertEqual(rep['scorecard']['n'], 60)
        self.assertGreater(rep['scorecard']['weight_lift'], 0.0)
        self.assertIn('active_days=2 ', rep['gates']['S-G5_sufficiency']['detail'])
        self.assertEqual(rep['gates']['S-G5_sufficiency']['status'], 'INSUFFICIENT')
        self.assertEqual(rep['gates']['S-G3_level_monotonicity']['status'], 'FAIL')
        self.assertEqual(rep['gates']['S-G3_level_monotonicity']['recommend_contract_levels'], 2)

    def test_zero_var_and_infinite_t_rejected_by_gates(self):
        days = _trading_days('2026-01-05', 25)
        syms = [f'US.ZV{i}' for i in range(6)]
        items = []
        for s_i, sym in enumerate(syms):
            intra = []
            daily = []
            p = 100.0
            for d in days:
                do = p
                for m in range(585, 961, 15):
                    # Exact deterministic +50bp on symbol 0 and 0bp on others -> constant identical hit=1.0 every day (SE=0, nw_t=None)!
                    c = p * 1.005 if (s_i == 0 and m == 960) else p
                    intra.append(Bar(f'{d} {m // 60:02d}:{m % 60:02d}:00', p, max(p, c), min(p, c), c, 1000.0))
                    p = c
                daily.append(Bar(d, do, max(do, p), min(do, p), p, 26000.0))
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})

        rep = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_close', max_levels=2,
            signal_fn=lambda v: (
                [sev.SignalEvent(v['code'], f'{d} 10:15:00', d, 1, 2, 80.0, '恒定') for d in days]
                if v['code'] == 'US.ZV0' else []
            ),
            is_oos=True,
        )
        # SE=0 -> nw_t is None -> S-G2 and S-G4 MUST NOT pass!
        self.assertIsNone(rep['scorecard']['acc_nw_t'])
        self.assertEqual(rep['gates']['S-G2_weighted_accuracy']['status'], 'FAIL')
        self.assertEqual(rep['gates']['S-G4_net_excess']['status'], 'FAIL')

        # Direct +inf t-stat guard in _evaluate_signal_gates
        fake_blk = {
            'n': 100, 'days': 25,
            'acc_raw': 0.7, '_raw_acc_raw': 0.7,
            'acc_weighted': 0.8, '_raw_acc_weighted': 0.8,
            'acc_nw_t': float('inf'), '_raw_acc_nw_t': float('inf'), '_raw_acc_se_zero': False,
            'weight_lift': 0.1, '_raw_weight_lift': 0.1,
            'net_excess_bp_raw': 20.0, '_raw_net_excess_bp_raw': 20.0,
            'net_excess_bp_weighted': 30.0, '_raw_net_excess_bp_weighted': 30.0,
            'net_excess_nw_t': float('inf'), '_raw_net_excess_nw_t': float('inf'), '_raw_net_se_zero': False,
            'by_side': {
                'LONG': {'n': 100, 'days': 25, '_raw_acc_weighted': 0.8, '_raw_acc_nw_t': float('inf'), '_raw_net_excess_bp_weighted': 30.0, '_raw_net_excess_nw_t': float('inf')},
                'SHORT': {'n': 0, 'days': 0, '_raw_acc_weighted': None, '_raw_acc_nw_t': None, '_raw_net_excess_bp_weighted': None, '_raw_net_excess_nw_t': None},
            },
            'by_level': {
                'L1': {'n': 50, '_raw_acc_raw': 0.6, 'acc_raw': 0.6, '_raw_net_excess_bp_raw': 10.0, 'net_excess_bp_raw': 10.0},
                'L2': {'n': 50, '_raw_acc_raw': 0.8, 'acc_raw': 0.8, '_raw_net_excess_bp_raw': 30.0, 'net_excess_bp_raw': 30.0},
            },
        }
        gates_inf, verd_inf, _ = sev._evaluate_signal_gates(
            primary_horizon='ret_close', all_scored=[], total_cost_bp=7.0,
            horizon_summaries={'ret_close': fake_blk}, horizon_obs={'ret_close': []},
            max_levels=2, events_per_stock_day=0.5, eval_days=days,
            cal_to_idx={d: i for i, d in enumerate(days)}, accum=None,
            best_slot_rets_fn=lambda _c: {}, causality_status='PASS', causality_detail='ok',
            is_oos=True, is_discounted_cost=False,
        )
        self.assertEqual(gates_inf['S-G2_weighted_accuracy']['status'], 'FAIL')
        self.assertEqual(gates_inf['S-G4_net_excess']['status'], 'FAIL')
        self.assertEqual(verd_inf, 'REJECT')

    def test_sg6_peer_benchmark_removal_and_zero_var_gate_rejection(self):
        # Best contributor shorts a -100bp stock while 4 flat peers emit LONGs.
        # Removing best_sym must recompute peers' benchmark so remaining longs show 0 excess (FAIL S-G6)!
        days = _trading_days('2026-01-05', 25)
        syms = ['US.SHORT0', 'US.FLAT1', 'US.FLAT2', 'US.FLAT3', 'US.FLAT4']
        items = []
        for sym in syms:
            intra: list[Bar] = []
            daily: list[Bar] = []
            p = 100.0
            for day in days:
                do = p
                for m in range(585, 961, 15):
                    if sym == 'US.SHORT0' and m == 630:
                        c = p * 0.99  # -100bp during 10:15->10:30 bar
                    else:
                        c = p
                    intra.append(Bar(f'{day} {m // 60:02d}:{m % 60:02d}:00', p, max(p, c), min(p, c), c, 1000.0))
                    p = c
                daily.append(Bar(day, do, max(do, p), min(do, p), p, 26000.0))
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})

        def peer_skew_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            out = []
            for d in days:
                if code == 'US.SHORT0':
                    out.append(sev.SignalEvent(code, f'{d} 10:15:00', d, -1, 3, -90.0, '空'))
                else:
                    out.append(sev.SignalEvent(code, f'{d} 10:15:00', d, 1, 1, 30.0, '多'))
            return out

        rep = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_close', max_levels=3,
            signal_fn=peer_skew_fn, is_oos=True,
        )
        # After removing US.SHORT0, US.FLAT1..4 all have 0 gross excess -> S-G6 MUST FAIL!
        self.assertEqual(rep['gates']['S-G6_robustness']['status'], 'FAIL')
        self.assertEqual(rep['robustness']['leave_best_symbol_out']['removed_symbol'], 'US.SHORT0')
        self.assertEqual(rep['robustness']['leave_best_symbol_out']['acc_weighted'], 0.5)

    def test_cost_trap_and_single_side_watch_only_fallback(self):
        days = _trading_days('2026-01-05', 30)
        syms = [f'US.TRP{i}' for i in range(5)]
        items = []
        for s_i, sym in enumerate(syms):
            intra: list[Bar] = []
            daily: list[Bar] = []
            p = 100.0
            for d_i, day in enumerate(days):
                do = p
                for m in range(585, 961, 15):
                    if s_i == 0 and m == 615 and (d_i % 3 == 0):
                        c = p * 0.90
                    elif s_i == 1 and m == 960:
                        c = p * 1.008  # Strong consistent LONG winner on US.TRP1? Wait: vary noise for finite SE
                    else:
                        c = p * (1.0002 if m == 960 else 1.0)
                    intra.append(Bar(f'{day} {m // 60:02d}:{m % 60:02d}:00', p, max(p, c), min(p, c), c, 1000.0))
                    p = c
                daily.append(Bar(day, do, do * 1.001, min(do, p), p, 26000.0))
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})

        def trap_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            return [
                sev.SignalEvent(code, f'{d} 10:00:00', d, 1, 3 if code == 'US.TRP0' else 1, 30.0, '成本陷阱')
                for d in days
            ]

        rep = sev.evaluate_signal_streams(
            symbol_items=items, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_close', max_levels=3,
            signal_fn=trap_fn, is_oos=True,
        )
        self.assertEqual(rep['gates']['S-G1_causality']['status'], 'PASS')
        self.assertEqual(rep['gates']['S-G4_net_excess']['status'], 'FAIL')

        # Single-side WATCH_ONLY fallback when LONG passes independently while SHORT drags overall
        days_w = _trading_days('2026-01-05', 40)
        syms_w = [f'US.WO{i}' for i in range(6)]
        items_m = []
        for s_i, sym in enumerate(syms_w):
            intra, daily = _gen_us_intraday_martingale(800 + s_i, days_w, step_min=15, sigma_bar=0.002)
            new_intra = []
            for b in intra:
                d_i = days_w.index(b.day)
                mult = 1.0
                if (d_i % 2 == 0) and s_i < 3 and b.time_key.endswith('16:00:00'):
                    mult = 1.008  # LONG symbols rally into close
                elif (d_i % 2 == 1) and s_i >= 3 and b.time_key.endswith('16:00:00'):
                    mult = 1.009  # SHORT symbols ALSO rally into close -> SHORT loses big
                new_intra.append(Bar(b.time_key, b.open, max(b.high, b.close * mult), min(b.low, b.close * mult), b.close * mult, b.volume))
            items_m.append({'code': sym, 'raw_bars': new_intra, 'daily_bars': daily})

        def one_side_only_fn(view: dict) -> list[sev.SignalEvent]:
            code = view['code']
            s_i = syms_w.index(code)
            out = []
            for d_i, d in enumerate(days_w):
                if d_i % 2 == 0 and s_i < 3:
                    out.append(sev.SignalEvent(code, f'{d} 10:15:00', d, 1, 2, 60.0, '有效多'))
                elif d_i % 2 == 1 and s_i >= 3:
                    out.append(sev.SignalEvent(code, f'{d} 10:15:00', d, -1, 2, -60.0, '失效空'))
            return out

        rep_wo = sev.evaluate_signal_streams(
            symbol_items=items_m, profile=radar.get_profile('US'),
            input_tf='15m', primary_horizon='ret_close', max_levels=3,
            signal_fn=one_side_only_fn, is_oos=True,
        )
        self.assertEqual(rep_wo['verdict'], 'WATCH_ONLY', rep_wo['scorecard']['by_side'])

    def test_mixed_bar_width_rejected(self):
        days = _trading_days('2026-01-05', 5)
        intra, daily = _gen_us_intraday_martingale(111, days, step_min=15)
        with self.assertRaises(ValueError):
            sev.evaluate_signal_streams(
                symbol_items=[{'code': 'US.MIX', 'low_bars': intra, 'daily_bars': daily}],
                profile=radar.get_profile('US'),
                input_tf='5m',
                decision_tf=15,
                primary_horizon='ret_close',
                signal_fn=lambda v: [],
                run_causality_audit=False,
            )
        with self.assertRaises(ValueError):
            sev.evaluate_signal_streams(
                symbol_items=[{'code': 'US.MIX2', 'raw_bars': intra, 'daily_bars': daily, 'input_tf': '15m'}],
                profile=radar.get_profile('US'),
                input_tf='5m',
                decision_tf=15,
                primary_horizon='ret_close',
                signal_fn=lambda v: [],
                run_causality_audit=False,
            )

    def test_mtf_radar_adapter_smoke(self):
        days = _trading_days('2026-01-05', 35)
        syms = [f'US.MTF{i}' for i in range(5)]
        items = []
        for i, sym in enumerate(syms):
            intra, daily = _gen_us_intraday_martingale(700 + i, days, step_min=5, sigma_bar=0.0025)
            items.append({'code': sym, 'raw_bars': intra, 'daily_bars': daily})
        prof = radar.get_profile('US')
        rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=prof,
            input_tf='5m',
            decision_tf=15,
            primary_horizon='ret_3d',
            signal_fn=lambda item: sev.mtf_radar_to_signals(item, prof),
            is_oos=False,
        )
        self.assertIn(rep['verdict'], ('INVALID', 'ACCEPT', 'PROVISIONAL', 'WATCH_ONLY', 'REJECT'))
        self.assertEqual(rep['gates']['S-G1_causality']['status'], 'PASS')


if __name__ == '__main__':
    unittest.main()
