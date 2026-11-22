#!/usr/bin/env python3
"""Unit tests for watch/mtf_radar.py (zero third-party / futu dependency)."""
from __future__ import annotations

import ast
from datetime import date, timedelta
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402


def _trading_days(start: str, n: int) -> list[str]:
    d = date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_daily_bars(
    days: list[str],
    start_price: float = 100.0,
    step: float = 0.4,
    spread: float = 1.0,
) -> list[Bar]:
    bars = []
    p = start_price
    for d in days:
        o = p
        c = p + step
        h = max(o, c) + spread
        l = min(o, c) - spread
        bars.append(Bar(d, o, h, l, c, 1_000_000.0))
        p = c
    return bars


def _gen_session_1m_bars(
    market: str,
    days: list[str],
    *,
    base_price: float = 100.0,
    include_hk_auctions: bool = True,
) -> list[Bar]:
    """Generate realistic multi-day 1m OHLCV stream with waves, sweeps & spikes."""
    out: list[Bar] = []
    p = base_price
    idx = 0
    for d_i, day in enumerate(days):
        if market == 'US':
            mins = list(range(571, 961))
        elif market == 'CN':
            mins = list(range(571, 691)) + list(range(781, 901))
        elif market == 'HK':
            mins = ([570] if include_hk_auctions else []) + list(range(571, 721)) + list(range(781, 960)) + (
                [960] if include_hk_auctions else []
            )
        else:
            raise ValueError(market)

        for m in mins:
            tk = f'{day} {m // 60:02d}:{m % 60:02d}:00'
            if market == 'HK' and m == 570:
                # Opening auction print O=H=L=C with extreme fake price to prove exclusion.
                out.append(Bar(tk, 999.0, 999.0, 999.0, 999.0, 9_999_999.0))
                continue
            if market == 'HK' and m == 960:
                # Closing auction print with extreme fake price/vol to prove exclusion.
                out.append(Bar(tk, 1.0, 1.0, 1.0, 1.0, 9_999_999.0))
                continue
            # Smooth wave + trend + occasional volatility & volume bursts
            drift = 0.015 * math.sin(idx / 37.0) + 0.008 * math.cos(idx / 11.0) + (0.004 if d_i < 5 else -0.006)
            o = p
            c = max(5.0, o + drift)
            wick = 0.08 + (0.25 if idx % 29 == 0 else 0.0)
            h = max(o, c) + wick
            l = max(1.0, min(o, c) - wick)
            vol = 1000.0 * (3.5 if idx % 31 == 0 else 1.0 + 0.3 * (idx % 5))
            out.append(Bar(tk, o, h, l, c, vol))
            p = c
            idx += 1
    return out


class TestBarAlignmentAndResampling(unittest.TestCase):
    def test_us_alignment_1m_and_5m(self):
        days = _trading_days('2026-01-05', 2)
        m1 = _gen_session_1m_bars('US', days)
        self.assertEqual(len(m1), 2 * 390)

        b65_from_1m = radar.resample_bars(m1, 'US', 65, source_tf=1)
        b15_from_1m = radar.resample_bars(m1, 'US', 15, source_tf=1)
        b5_from_1m = radar.resample_bars(m1, 'US', 5, source_tf=1)

        self.assertEqual(len(b65_from_1m), 2 * 6)
        self.assertEqual(len(b15_from_1m), 2 * 26)
        self.assertEqual(len(b5_from_1m), 2 * 78)

        day0_65 = [b.time_key[11:16] for b in b65_from_1m if b.day == days[0]]
        self.assertEqual(day0_65, ['10:35', '11:40', '12:45', '13:50', '14:55', '16:00'])

        # 5m -> 65m and 5m -> 15m MUST match 1m -> 65m and 1m -> 15m exactly.
        b65_from_5m = radar.resample_bars(b5_from_1m, 'US', 65, source_tf=5)
        b15_from_5m = radar.resample_bars(b5_from_1m, 'US', 15, source_tf=5)
        self.assertEqual(len(b65_from_5m), len(b65_from_1m))
        for a, b in zip(b65_from_1m, b65_from_5m):
            self.assertEqual(a.time_key, b.time_key)
            self.assertAlmostEqual(a.open, b.open, places=9)
            self.assertAlmostEqual(a.high, b.high, places=9)
            self.assertAlmostEqual(a.low, b.low, places=9)
            self.assertAlmostEqual(a.close, b.close, places=9)
            self.assertAlmostEqual(a.volume, b.volume, places=6)
        self.assertEqual(len(b15_from_5m), len(b15_from_1m))

    def test_cn_alignment_no_lunch_bleed(self):
        days = _trading_days('2026-01-05', 2)
        m1 = _gen_session_1m_bars('CN', days)
        self.assertEqual(len(m1), 2 * 240)

        b60 = radar.resample_bars(m1, 'CN', 60, source_tf=1)
        b120 = radar.resample_bars(m1, 'CN', 120, source_tf=1)
        b120_from_60 = radar.resample_bars(b60, 'CN', 120, source_tf=60)
        b15 = radar.resample_bars(m1, 'CN', 15, source_tf=1)

        self.assertEqual(len(b60), 2 * 4)
        self.assertEqual(len(b120), 2 * 2)
        self.assertEqual(len(b15), 2 * 16)
        self.assertEqual(
            [b.time_key[11:16] for b in b60 if b.day == days[0]],
            ['10:30', '11:30', '14:00', '15:00'],
        )
        self.assertEqual(
            [b.time_key[11:16] for b in b120 if b.day == days[0]],
            ['11:30', '15:00'],
        )
        self.assertEqual(b120, b120_from_60)

    def test_hk_excludes_auctions_and_aligns_30m_no_lunch_bleed(self):
        days = _trading_days('2026-01-05', 2)
        m1 = _gen_session_1m_bars('HK', days, include_hk_auctions=True)
        self.assertEqual(len(m1), 2 * 331)

        b30 = radar.resample_bars(m1, 'HK', 30, source_tf=1)
        b15 = radar.resample_bars(m1, 'HK', 15, source_tf=1)
        b5 = radar.resample_bars(m1, 'HK', 5, source_tf=1)

        self.assertEqual(len(b30), 2 * 11)
        self.assertEqual(len(b15), 2 * 22)
        self.assertEqual(len(b5), 2 * 66)

        day0_30 = [b.time_key[11:16] for b in b30 if b.day == days[0]]
        self.assertEqual(
            day0_30,
            ['10:00', '10:30', '11:00', '11:30', '12:00',
             '13:30', '14:00', '14:30', '15:00', '15:30', '15:59'],
        )
        # Ensure neither 09:30 fake high=999 nor 16:00 fake low=1 leaked into any resampled bar.
        for seq in (b30, b15, b5):
            for b in seq:
                self.assertLess(b.high, 500.0)
                self.assertGreater(b.low, 5.0)


class TestHardCausalityPrefixInvariance(unittest.TestCase):
    """Prefix-invariance (zero lookahead) test across US, HK, and CN."""

    def _assert_prefix_invariant(self, market: str, hk_low_tf: int | None = None):
        all_days = _trading_days('2026-01-05', 34)
        daily = _make_daily_bars(all_days, start_price=95.0, step=0.25, spread=1.2)
        intra_days = all_days[25:]  # 9 trading days (>5d SMA warmup)
        raw_1m = _gen_session_1m_bars(market, intra_days, base_price=102.0)

        full_snaps = radar.replay_series(
            raw_bars=raw_1m,
            daily_bars=daily,
            market=market,
            code=f'{market}.TEST',
            source_tf=1,
            hk_low_tf=hk_low_tf,
        )
        self.assertGreater(len(full_snaps), 100)

        # Map each low-TF completion timestamp to index in raw_1m
        snap_by_ts = {s['time_key']: s for s in full_snaps}
        # Test a dense grid across the full series (every single bar on days 0, 5, 8 + stride across rest)
        checked = 0
        for cut in range(1, len(raw_1m) + 1):
            ts = raw_1m[cut - 1].time_key
            if ts not in snap_by_ts:
                continue
            day_idx = intra_days.index(ts[:10])
            if day_idx not in (0, 5, 8) and (checked % 17 != 0):
                checked += 1
                continue
            pref_snap = radar.evaluate_snapshot(
                raw_bars=raw_1m[:cut],
                daily_bars=daily,
                market=market,
                code=f'{market}.TEST',
                source_tf=1,
                hk_low_tf=hk_low_tf,
            )
            self.assertEqual(
                pref_snap,
                snap_by_ts[ts],
                f'Causality violation in {market} at {ts} (cut={cut})',
            )
            checked += 1
        self.assertGreater(checked, 60)

        # Also verify mid-bar partial prefix (midway through an incomplete low-TF bar)
        # matches the immediately preceding completed low-TF bar identically.
        for cut in (400, 1200, 2100):
            if cut >= len(raw_1m):
                continue
            ts = raw_1m[cut - 1].time_key
            expected_list = [s for s in full_snaps if s['time_key'] <= ts]
            pref_snap = radar.evaluate_snapshot(
                raw_bars=raw_1m[:cut],
                daily_bars=daily,
                market=market,
                code=f'{market}.TEST',
                source_tf=1,
                hk_low_tf=hk_low_tf,
            )
            self.assertEqual(pref_snap, expected_list[-1] if expected_list else None)

    def test_us_prefix_invariance(self):
        self._assert_prefix_invariant('US')

    def test_cn_prefix_invariance(self):
        self._assert_prefix_invariant('CN')

    def test_hk_prefix_invariance_5m_and_15m(self):
        self._assert_prefix_invariant('HK', hk_low_tf=15)
        self._assert_prefix_invariant('HK', hk_low_tf=5)

    def test_daily_context_ignores_today_and_future(self):
        days = _trading_days('2026-01-05', 25)
        daily = _make_daily_bars(days, start_price=100.0, step=0.5)
        # Corrupt current day with extreme crash; must NOT affect daily_ctx for that day.
        today = days[-1]
        corrupted = list(daily[:-1]) + [Bar(today, 10.0, 10.0, 1.0, 1.0, 999999.0)]
        ctx_clean = radar.compute_daily_context(daily[:-1], today)
        ctx_corrupt = radar.compute_daily_context(corrupted, today)
        self.assertEqual(ctx_clean, ctx_corrupt)
        self.assertTrue(ctx_clean['daily_ready'])
        self.assertEqual(ctx_clean['last_day'], days[-2])


class TestAllSevenRadarStates(unittest.TestCase):
    """Clean synthetic scenarios verifying every one of the 7 radar states."""

    def _make_mid_uptrend(self, n: int = 35, start: float = 100.0, step: float = 0.25) -> list[Bar]:
        """Build completed 65m US mid-TF bars with steady uptrend and clear confirmed swings."""
        days = _trading_days('2026-02-02', 10)
        slots = ['10:35:00', '11:40:00', '12:45:00', '13:50:00', '14:55:00', '16:00:00']
        bars = []
        p = start
        for k in range(n):
            d = days[k // 6]
            ts = f'{d} {slots[k % 6]}'
            # Inject gentle overlapping waves so 2L/2R swings form without artificial gap FVGs.
            wave = 0.75 * math.sin(k * 1.1)
            c = p + step + wave
            o = c - 0.15
            h = max(o, c) + 0.85
            l = min(o, c) - 0.85
            bars.append(Bar(ts, o, h, l, c, 100_000.0))
            p += step
        return bars

    def _low_ts(self, day: str, count: int, start_min: int = 585) -> list[str]:
        out = []
        for k in range(count):
            m = start_min + k * 15
            out.append(f'{day} {m // 60:02d}:{m % 60:02d}:00')
        return out

    def test_trend_hold_and_pullback_wait_and_pullback_turn(self):
        prof = radar.get_profile('US')
        days = _trading_days('2026-01-02', 30)
        daily = _make_daily_bars(days, start_price=95.0, step=0.4, spread=1.0)
        mid = self._make_mid_uptrend(n=36, start=100.0, step=0.25)
        eval_day = '2026-02-11'
        dctx = radar.compute_daily_context(daily, eval_day)
        self.assertEqual(dctx['daily_bias'], 'BULL')

        engine = radar.MTFRadarEngine(prof, code='US.SYN')
        for b in mid:
            engine.push_mid(b)
        ema20 = engine.mid.ema20
        atr14 = engine.mid.atr14
        self.assertIsNotNone(ema20)
        self.assertIsNotNone(atr14)

        # Feed 25 low-TF bars on eval_day:
        # 1) Well above EMA20 & support levels (+1.65 ATR, not extended < 2.0) -> TREND_HOLD
        tss = self._low_ts(eval_day, 26)
        snaps = []
        base_hold = max(
            ema20 + 1.65 * atr14,
            (engine.mid.htf_low[0] + 0.8 * atr14) if engine.mid.htf_low else 0.0,
        )
        # Keep strictly below extended threshold (< 2.0 ATR)
        base_hold = min(base_hold, ema20 + 1.9 * atr14)
        for i in range(12):
            c = base_hold + 0.02 * (i % 3)
            snaps.append(engine.push_low(Bar(tss[i], c - 0.05, c + 0.1, c - 0.1, c, 1000.0), dctx))
        self.assertEqual(snaps[-1]['state'], 'TREND_HOLD')

        # 2) Pull back gently into support zone (+0.2 ATR) with no bull trigger -> PULLBACK_WAIT
        sup_px = ema20 + 0.25 * atr14
        # Create a small LTF swing high at bar 12 and swing low at bar 16 while declining gently.
        seq = [
            (sup_px + 0.30, sup_px + 0.45, sup_px + 0.20, sup_px + 0.25, 1000.0),
            (sup_px + 0.25, sup_px + 0.35, sup_px + 0.10, sup_px + 0.15, 1000.0),
            (sup_px + 0.15, sup_px + 0.25, sup_px - 0.05, sup_px + 0.05, 1000.0),
            (sup_px + 0.05, sup_px + 0.15, sup_px - 0.10, sup_px - 0.02, 1000.0),
            (sup_px - 0.02, sup_px + 0.10, sup_px - 0.20, sup_px - 0.05, 1000.0),  # swing low candidate
            (sup_px - 0.05, sup_px + 0.08, sup_px - 0.12, sup_px + 0.00, 1000.0),
            (sup_px + 0.00, sup_px + 0.10, sup_px - 0.08, sup_px + 0.02, 1000.0),  # confirms swing low
        ]
        for j, (o, h, l, c, v) in enumerate(seq):
            snaps.append(engine.push_low(Bar(tss[12 + j], o, h, l, c, v), dctx))
        self.assertIn('PULLBACK_WAIT', [s['state'] for s in snaps[12:]])

        # 3) Sweep below confirmed ltf_low and close strongly in upper half above EMA9 -> PULLBACK_TURN
        ltf_low = engine.ltf_low[0]
        turn_close = max(engine.ema9 + 0.15, sup_px + 0.20)
        turn_bar = Bar(tss[19], ltf_low + 0.05, turn_close + 0.05, ltf_low - 0.15, turn_close, 1500.0)
        snap_turn = engine.push_low(turn_bar, dctx)
        self.assertEqual(snap_turn['state'], 'PULLBACK_TURN')
        self.assertTrue(snap_turn['alert'])
        self.assertIn('SWEEP_TURN', snap_turn['bull_triggers'])

    def test_base_breakout_state(self):
        prof = radar.get_profile('US')
        days = _trading_days('2026-01-02', 30)
        daily = _make_daily_bars(days, start_price=95.0, step=0.2, spread=1.0)
        eval_day = '2026-02-12'
        dctx = radar.compute_daily_context(daily, eval_day)

        # Build mid bars: wide bars first (big ATR), then 4 very tight flat bars (is_tight=True, mid_trend=RANGE).
        mid_days = _trading_days('2026-02-02', 10)
        slots = ['10:35:00', '11:40:00', '12:45:00', '13:50:00', '14:55:00', '16:00:00']
        engine = radar.MTFRadarEngine(prof, code='US.BASE')
        for k in range(30):
            ts = f'{mid_days[k // 6]} {slots[k % 6]}'
            c = 100.0 + (1.2 if k % 2 == 0 else -1.2)
            engine.push_mid(Bar(ts, c, c + 2.0, c - 2.0, c, 100_000.0))
        # Last 4 mid bars: super tight contraction around 100.0 -> avg_range_4 << 0.75 * atr14
        for k in range(30, 34):
            ts = f'{mid_days[k // 6]} {slots[k % 6]}'
            engine.push_mid(Bar(ts, 100.0, 100.2, 99.8, 100.0, 50_000.0))

        # Feed 21 quiet low-TF bars around 100.0 so vol_ratio has 20-bar baseline,
        # then a high-volume breakout bar above 6-bar high with ext_atr in (0.9, 1.2] (not in_support_zone).
        tss = self._low_ts(eval_day, 24)
        for i in range(21):
            engine.push_low(Bar(tss[i], 100.0, 100.2, 99.8, 100.0, 1000.0), dctx)
        # Ensure ext_atr lands in (0.9, 1.15] so in_support_zone is False (otherwise PULLBACK_TURN wins)
        # while is_tight remains True (ext_atr <= 1.2).
        target_close = engine.mid.ema20 + 1.05 * engine.mid.atr14
        # Make sure htf_low is far enough below and no bull FVG near target_close.
        brk = Bar(tss[21], 100.1, target_close + 0.1, 100.0, target_close, 5000.0)
        snap = engine.push_low(brk, dctx)
        self.assertEqual(snap['state'], 'BASE_BREAKOUT', snap)
        self.assertTrue(snap['alert'])
        self.assertIn('BOS_VOL', snap['bull_triggers'])

    def test_extended_warn_state(self):
        prof = radar.get_profile('US')
        days = _trading_days('2026-01-02', 30)
        daily = _make_daily_bars(days, start_price=95.0, step=0.3, spread=1.0)
        mid = self._make_mid_uptrend(n=36, start=100.0, step=0.25)
        eval_day = '2026-02-12'
        dctx = radar.compute_daily_context(daily, eval_day)

        engine = radar.MTFRadarEngine(prof, code='US.EXT')
        for b in mid:
            engine.push_mid(b)
        ext_px = engine.mid.ema20 + 2.6 * engine.mid.atr14
        tss = self._low_ts(eval_day, 20)
        # Rally sharply to extended zone, then 2 consecutive closes below EMA9 -> EXTENDED_WARN.
        for i in range(12):
            c = ext_px + 0.15 * i
            engine.push_low(Bar(tss[i], c - 0.1, c + 0.15, c - 0.15, c, 1000.0), dctx)
        s1 = engine.push_low(Bar(tss[12], ext_px + 1.5, ext_px + 1.6, ext_px + 0.8, ext_px + 0.9, 1000.0), dctx)
        s2 = engine.push_low(Bar(tss[13], ext_px + 0.9, ext_px + 1.0, ext_px + 0.5, ext_px + 0.6, 1000.0), dctx)
        self.assertEqual(s2['state'], 'EXTENDED_WARN', (s1, s2))
        self.assertTrue(s2['alert'])

    def test_breakdown_risk_and_range_chop_states(self):
        prof = radar.get_profile('US')
        days = _trading_days('2026-01-02', 30)
        daily = _make_daily_bars(days, start_price=120.0, step=-0.4, spread=1.0)
        eval_day = '2026-02-12'
        dctx = radar.compute_daily_context(daily, eval_day)
        self.assertEqual(dctx['daily_bias'], 'BEAR')

        mid = self._make_mid_uptrend(n=36, start=100.0, step=0.2)
        engine = radar.MTFRadarEngine(prof, code='US.BRK')
        for b in mid:
            engine.push_mid(b)
        htf_low = engine.mid.htf_low[0]
        tss = self._low_ts(eval_day, 15)

        # Quiet bars above htf_low with BEAR daily_bias -> RANGE_CHOP
        for i in range(10):
            c = htf_low + 0.5
            s = engine.push_low(Bar(tss[i], c, c + 0.1, c - 0.1, c, 1000.0), dctx)
        self.assertEqual(s['state'], 'RANGE_CHOP')

        # Sharp break below htf_low -> BREAKDOWN_RISK
        s_brk = engine.push_low(Bar(tss[10], htf_low + 0.2, htf_low + 0.2, htf_low - 1.5, htf_low - 1.2, 3000.0), dctx)
        self.assertEqual(s_brk['state'], 'BREAKDOWN_RISK')
        self.assertTrue(s_brk['alert'])

    def test_alert_4bar_same_direction_cooldown(self):
        prof = radar.get_profile('US')
        days = _trading_days('2026-01-02', 30)
        daily = _make_daily_bars(days, start_price=95.0, step=0.4, spread=1.0)
        mid = self._make_mid_uptrend(n=36, start=100.0, step=0.25)
        eval_day = '2026-02-12'
        dctx = radar.compute_daily_context(daily, eval_day)

        engine = radar.MTFRadarEngine(prof, code='US.CD')
        for b in mid:
            engine.push_mid(b)
        sup_px = engine.mid.ema20 + 0.2 * engine.mid.atr14
        tss = self._low_ts(eval_day, 26)
        # Warm up 12 bars with a clear swing low
        lows_seq = [0.2, 0.15, 0.1, 0.05, 0.0, 0.05, 0.1, 0.12, 0.1, 0.08, 0.09, 0.1]
        for i, off in enumerate(lows_seq):
            c = sup_px + off
            engine.push_low(Bar(tss[i], c, c + 0.08, c - 0.08, c, 1000.0), dctx)
        ltf_low = engine.ltf_low[0]
        # Bar 12: first SWEEP_TURN -> PULLBACK_TURN with alert=True
        c1 = max(engine.ema9 + 0.1, sup_px + 0.15)
        s12 = engine.push_low(Bar(tss[12], ltf_low + 0.02, c1 + 0.02, ltf_low - 0.1, c1, 1200.0), dctx)
        self.assertEqual(s12['state'], 'PULLBACK_TURN')
        self.assertTrue(s12['alert'])
        # Bar 13: quiet bar -> leaves PULLBACK_TURN into PULLBACK_WAIT
        s13 = engine.push_low(Bar(tss[13], c1, c1 + 0.05, c1 - 0.05, c1, 1000.0), dctx)
        self.assertEqual(s13['state'], 'PULLBACK_WAIT')
        # Bar 14 (only 2 bars after bar 12 < 4 cooldown): sweep again -> state=PULLBACK_TURN, alert=False!
        c2 = max(engine.ema9 + 0.1, sup_px + 0.15)
        s14 = engine.push_low(Bar(tss[14], ltf_low + 0.02, c2 + 0.02, ltf_low - 0.1, c2, 1200.0), dctx)
        self.assertEqual(s14['state'], 'PULLBACK_TURN')
        self.assertFalse(s14['alert'], '4-bar cooldown must suppress duplicate alert')
        # Bar 15: quiet -> PULLBACK_WAIT
        engine.push_low(Bar(tss[15], c2, c2 + 0.05, c2 - 0.05, c2, 1000.0), dctx)
        # Bar 16 (4 bars after bar 12): sweep below latest confirmed ltf_low -> alert=True!
        cur_low = engine.ltf_low[0]
        c3 = max(engine.ema9 + 0.1, sup_px + 0.15)
        s16 = engine.push_low(Bar(tss[16], cur_low + 0.02, c3 + 0.02, cur_low - 0.1, c3, 1200.0), dctx)
        self.assertEqual(s16['state'], 'PULLBACK_TURN')
        self.assertTrue(s16['alert'], 'alert should re-arm after 4-bar cooldown')


class TestGracefulDegradationAndCLI(unittest.TestCase):
    def test_missing_daily_degrades_gracefully(self):
        days = _trading_days('2026-01-05', 3)
        raw = _gen_session_1m_bars('HK', days)
        snap = radar.evaluate_snapshot(raw_bars=raw, daily_bars=[], market='HK', code='HK.00001')
        self.assertIsNotNone(snap)
        self.assertFalse(snap['daily']['daily_ready'])
        self.assertEqual(snap['daily']['daily_bias'], 'NEUTRAL')
        self.assertIn(snap['state'], radar.RADAR_STATES)

    def test_once_state_file_transitions_dedup_and_json_output(self):
        days = _trading_days('2026-01-05', 25)
        daily = _make_daily_bars(days, start_price=100.0, step=0.3)
        cn_m1 = _gen_session_1m_bars('CN', days[-7:], base_price=107.0)
        cn_m60 = radar.resample_bars(cn_m1, 'CN', 60, source_tf=1)
        cn_m15 = radar.resample_bars(cn_m1, 'CN', 15, source_tf=1)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / 'radar_state.json'

            # Run 1: initial --once run -> writes state file and emits 1 JSON line.
            buf1 = io.StringIO()
            with patch.object(sys, 'stdout', buf1):
                rc = radar.main(
                    ['SH.600519', '--once', '--json', '--state-file', str(state_path)],
                    fetch_cn=lambda code: (daily, cn_m60, cn_m15),
                )
            self.assertEqual(rc, 0)
            lines1 = [l for l in buf1.getvalue().splitlines() if l.strip()]
            self.assertEqual(len(lines1), 1)
            obj1 = json.loads(lines1[0])
            self.assertEqual(obj1['code'], 'SH.600519')
            self.assertTrue(state_path.is_file())

            # Run 2: same bar -> deduped=True, alert=False, transition=False.
            buf2 = io.StringIO()
            with patch.object(sys, 'stdout', buf2):
                rc = radar.main(
                    ['SH.600519', '--once', '--json', '--state-file', str(state_path)],
                    fetch_cn=lambda code: (daily, cn_m60, cn_m15),
                )
            self.assertEqual(rc, 0)
            obj2 = json.loads(buf2.getvalue().strip())
            self.assertTrue(obj2['deduped'])
            self.assertFalse(obj2['alert'])
            self.assertFalse(obj2['transition'])

            # Run 3: mutate saved state to a different state -> transition=True.
            saved = json.loads(state_path.read_text(encoding='utf-8'))
            other = 'BREAKDOWN_RISK' if obj1['state'] != 'BREAKDOWN_RISK' else 'TREND_HOLD'
            saved['SH.600519']['state'] = other
            saved['SH.600519']['time_key'] = '2026-01-01 10:00:00'
            state_path.write_text(json.dumps(saved), encoding='utf-8')

            buf3 = io.StringIO()
            with patch.object(sys, 'stdout', buf3):
                rc = radar.main(
                    ['SH.600519', '--once', '--json', '--state-file', str(state_path)],
                    fetch_cn=lambda code: (daily, cn_m60, cn_m15),
                )
            self.assertEqual(rc, 0)
            obj3 = json.loads(buf3.getvalue().strip())
            self.assertEqual(obj3['prev_state'], other)
            self.assertTrue(obj3['transition'])

            # TTY card rendering sanity
            board_txt = radar.render_board([obj3], width=100)
            self.assertIn('SH.600519', board_txt)

    def test_ast_safety_no_trade_api_no_history_kline_no_top_level_futu(self):
        src_path = Path(__file__).resolve().parent / 'mtf_radar.py'
        tree = ast.parse(src_path.read_text(encoding='utf-8'))

        # No top-level futu import
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, 'futu')
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, 'futu')

        # Never touches trade APIs or request_history_kline anywhere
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
        self.assertFalse(used & forbidden, f'Forbidden symbols found: {used & forbidden}')

    def test_w36_mtf_eval_5m_mode_end_to_end(self):
        """Verify studies/watch_signal/code/w36_mtf_eval.py runs cleanly in US 5m mode."""
        import csv
        import gzip
        eval_dir = Path(__file__).resolve().parents[1] / 'studies/watch_signal/code'
        sys.path.insert(0, str(eval_dir))
        import w36_mtf_eval as ev  # noqa: E402

        days = _trading_days('2026-01-05', 28)
        raw_1m = _gen_session_1m_bars('US', days[-10:], base_price=100.0)
        bars_5m = radar.resample_bars(raw_1m, 'US', 5, source_tf=1)
        daily = _make_daily_bars(days, start_price=95.0, step=0.25)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            k5_dir = tmp_p / 'k5m'
            kd_dir = tmp_p / 'kday'
            k5_dir.mkdir()
            kd_dir.mkdir()
            with gzip.open(k5_dir / 'TEST5M.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in bars_5m:
                    w.writerow([b.time_key, b.open, b.high, b.low, b.close, b.volume])
            with gzip.open(kd_dir / 'TEST5M.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in daily:
                    w.writerow([b.time_key, b.open, b.high, b.low, b.close, b.volume])
            out_json = tmp_p / 'out_5m.json'
            buf = io.StringIO()
            with patch.object(sys, 'stdout', buf):
                rc = ev.main([
                    '--market', 'us',
                    '--input-tf', '5m',
                    '--bars-dir', str(k5_dir),
                    '--daily-dir', str(kd_dir),
                    '--out', str(out_json),
                ])
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding='utf-8'))
            self.assertEqual(rep['meta']['input_tf'], '5m')
            self.assertEqual(rep['meta']['mid_tf'], 65)
            self.assertEqual(rep['meta']['low_tf'], 15)
            self.assertIn('US.TEST5M', rep['per_symbol'])
            self.assertIn('cohort_c_warning_separation', rep['pooled'])


if __name__ == '__main__':
    unittest.main()
