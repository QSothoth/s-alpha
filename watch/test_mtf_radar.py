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


class TestP1ResamplerAndHKParity(unittest.TestCase):
    def test_rejects_incompatible_timeframe_pairs(self):
        days = _trading_days('2026-01-05', 1)
        m1 = _gen_session_1m_bars('US', days)
        m15 = radar.resample_bars(m1, 'US', 15, source_tf=1)
        with self.assertRaises(ValueError):
            radar.resample_bars(m15, 'US', 65, source_tf=15)
        with self.assertRaises(ValueError):
            radar.resample_bars(m15, 'HK', 5, source_tf=15)

        eval_dir = Path(__file__).resolve().parents[1] / 'studies/watch_signal/code'
        if str(eval_dir) not in sys.path:
            sys.path.insert(0, str(eval_dir))
        import w36_mtf_eval as ev  # noqa: E402
        prof_us = radar.get_profile('US')
        with self.assertRaises(ValueError):
            ev.evaluate_symbol(
                code='US.BAD',
                profile=prof_us,
                input_tf='15m',
                daily_bars=[],
                raw_bars=m15,
            )

    def test_drops_off_grid_seconds_and_off_step_minutes(self):
        day = '2026-01-05'
        # Valid 5m bars for US first 15m bucket: 09:35, 09:40, 09:45
        valid = [
            Bar(f'{day} 09:35:00', 100.0, 101.0, 99.0, 100.5, 100.0),
            Bar(f'{day} 09:40:00', 100.5, 101.5, 100.0, 101.0, 100.0),
            Bar(f'{day} 09:45:00', 101.0, 102.0, 100.5, 101.5, 100.0),
        ]
        # Inject off-grid seconds (09:40:30) and off-step minute (09:37:00) with extreme prices
        corrupted = valid + [
            Bar(f'{day} 09:40:30', 500.0, 999.0, 1.0, 500.0, 99999.0),
            Bar(f'{day} 09:37:00', 500.0, 888.0, 2.0, 500.0, 99999.0),
        ]
        res = radar.resample_bars(corrupted, 'US', 15, source_tf=5)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].time_key, f'{day} 09:45:00')
        self.assertAlmostEqual(res[0].high, 102.0)
        self.assertAlmostEqual(res[0].low, 99.0)
        self.assertAlmostEqual(res[0].volume, 300.0)

    def test_rejects_partial_constituent_bucket_and_us_half_day_trailing_15m(self):
        day1, day2 = '2024-07-03', '2024-07-05'
        # Day 1 is a US half-day ending 13:00 (210 1m bars = 42 5m bars).
        # Day 2 is a full US day (390 1m bars) so cutoff is well past Day 1 13:50.
        half_day_1m = [
            Bar(f'{day1} {m // 60:02d}:{m % 60:02d}:00', 100.0, 101.0, 99.0, 100.5, 100.0)
            for m in range(571, 781)  # 09:31..13:00 (210 bars)
        ]
        full_day_1m = _gen_session_1m_bars('US', [day2], base_price=100.5)
        combined = half_day_1m + full_day_1m

        b65 = radar.resample_bars(combined, 'US', 65, source_tf=1)
        day1_65 = [b.time_key[11:16] for b in b65 if b.day == day1]
        # Must NOT emit a partial 15-minute bar stamped 13:50!
        self.assertEqual(day1_65, ['10:35', '11:40', '12:45'])

        b15 = radar.resample_bars(combined, 'US', 15, source_tf=1)
        day1_15 = [b.time_key[11:16] for b in b15 if b.day == day1]
        self.assertEqual(len(day1_15), 14)
        self.assertEqual(day1_15[-1], '13:00')

        # Partial outage: only 2 of 13 five-minute bars in a 65m bucket must be rejected.
        partial_5m = [
            Bar(f'{day1} 09:35:00', 100.0, 101.0, 99.0, 100.5, 100.0),
            Bar(f'{day1} 09:40:00', 100.5, 101.0, 99.5, 100.8, 100.0),
            Bar(f'{day2} 16:00:00', 101.0, 102.0, 100.0, 101.5, 100.0),
        ]
        self.assertEqual(radar.resample_bars(partial_5m, 'US', 65, source_tf=5), [])

    def test_hk_closing_bar_parity_and_auction_exclusion(self):
        days = _trading_days('2026-01-05', 2)
        d0, d1 = days[0], days[1]
        raw_1m = _gen_session_1m_bars('HK', [d0, d1], include_hk_auctions=True)
        prof = radar.get_profile('HK', hk_low_tf=15)

        # Offline 1m eval bars for today (d1)
        eval_mid = [b for b in radar.resample_bars(raw_1m, 'HK', 30, source_tf=1) if b.day == d1]
        eval_low = [b for b in radar.resample_bars(raw_1m, 'HK', 15, source_tf=1) if b.day == d1]

        # Simulated OpenD K_5M feed (includes fake closing auction 16:00 bar with extreme price!)
        k5m_clean = radar.resample_bars(raw_1m, 'HK', 5, source_tf=1)
        k5m_with_auction = [
            b for b in k5m_clean if b.time_key[11:16] != '15:59'
        ] + [
            Bar(f'{d0} 16:00:00', 1.0, 999.0, 1.0, 999.0, 9_999_999.0),
            Bar(f'{d1} 16:00:00', 1.0, 999.0, 1.0, 999.0, 9_999_999.0),
        ]
        today_k1m = [b for b in raw_1m if b.day == d1]

        live_mid, live_low = radar.build_hk_live_bars(k5m_with_auction, today_k1m, prof)
        # Today (d1) MUST match offline 1m eval bar-for-bar (ending 15:59, zero auction leak)
        live_mid_d1 = [b for b in live_mid if b.day == d1]
        live_low_d1 = [b for b in live_low if b.day == d1]
        self.assertEqual(live_mid_d1, eval_mid)
        self.assertEqual(live_low_d1, eval_low)
        self.assertEqual(live_mid_d1[-1].time_key, f'{d1} 15:59:00')

        # Prior day (d0) from K_5M MUST exclude 16:00 auction bar (ends 15:55, zero auction leak)
        live_mid_d0 = [b for b in live_mid if b.day == d0]
        self.assertEqual(len(live_mid_d0), 11)
        self.assertEqual(live_mid_d0[-1].time_key, f'{d0} 15:55:00')
        for b in live_mid + live_low:
            self.assertLess(b.high, 500.0)
            self.assertGreater(b.low, 5.0)

        # Fallback when K_1M is empty still excludes 16:00 auction cleanly
        fb_mid, fb_low = radar.build_hk_live_bars(k5m_with_auction, [], prof)
        self.assertEqual(len([b for b in fb_mid if b.day == d1]), 11)
        self.assertEqual([b for b in fb_mid if b.day == d1][-1].time_key, f'{d1} 15:55:00')
        for b in fb_mid + fb_low:
            self.assertLess(b.high, 500.0)
            self.assertGreater(b.low, 5.0)

        # P1.2 guard: auction-only 1m response (09:30 and/or 16:00, 0 continuous bars)
        # MUST NOT wipe out valid 5m bars for that trading day!
        auction_only_1m = [
            Bar(f'{d1} 09:30:00', 999.0, 999.0, 999.0, 999.0, 9_999_999.0),
            Bar(f'{d1} 16:00:00', 1.0, 1.0, 1.0, 1.0, 9_999_999.0),
        ]
        guard_mid, guard_low = radar.build_hk_live_bars(k5m_with_auction, auction_only_1m, prof)
        guard_mid_d1 = [b for b in guard_mid if b.day == d1]
        guard_low_d1 = [b for b in guard_low if b.day == d1]
        self.assertEqual(len(guard_mid_d1), 11)
        self.assertEqual(len(guard_low_d1), 22)
        self.assertEqual(guard_mid_d1[-1].time_key, f'{d1} 15:55:00')
        for b in guard_mid + guard_low:
            self.assertLess(b.high, 500.0)
            self.assertGreater(b.low, 5.0)

        # Truncated 1m response (only 09:31..09:45) must also NOT wipe out a full 5m day.
        truncated_1m = [b for b in today_k1m if b.time_key <= f'{d1} 09:45:00']
        trunc_mid, trunc_low = radar.build_hk_live_bars(k5m_with_auction, truncated_1m, prof)
        self.assertEqual(len([b for b in trunc_low if b.day == d1]), 22)
        self.assertEqual([b for b in trunc_mid if b.day == d1][-1].time_key, f'{d1} 15:55:00')

    def test_rejects_fractional_second_timestamps(self):
        # P2.1: fractional-second timestamps MUST NOT be truncated to on-grid :00.
        raw_frac = '2026-01-05 09:31:00.500'
        norm = radar.normalize_time_key(raw_frac)
        self.assertNotEqual(norm, '2026-01-05 09:31:00')
        self.assertIsNone(radar._parse_intraday_minute(norm))
        self.assertEqual(
            radar.coerce_bars([(raw_frac, 100.0, 101.0, 99.0, 100.5, 100.0)]),
            [],
        )
        self.assertEqual(
            radar.coerce_bars([Bar(raw_frac, 100.0, 101.0, 99.0, 100.5, 100.0)]),
            [],
        )
        # Clean ISO timezone offsets without fractional seconds still normalize cleanly.
        self.assertEqual(
            radar.normalize_time_key('2026-01-05T09:31:00+08:00'),
            '2026-01-05 09:31:00',
        )
        # Fractional-second row injected into resample_bars must be dropped, not merged.
        day = '2026-01-05'
        valid = [
            Bar(f'{day} 09:35:00', 100.0, 101.0, 99.0, 100.5, 100.0),
            Bar(f'{day} 09:40:00', 100.5, 101.5, 100.0, 101.0, 100.0),
            Bar(f'{day} 09:45:00', 101.0, 102.0, 100.5, 101.5, 100.0),
        ]
        corrupted = valid + [Bar(f'{day} 09:40:00.500', 500.0, 999.0, 1.0, 500.0, 99999.0)]
        res = radar.resample_bars(corrupted, 'US', 15, source_tf=5)
        self.assertEqual(len(res), 1)
        self.assertAlmostEqual(res[0].high, 102.0)
        self.assertAlmostEqual(res[0].low, 99.0)


class TestP1PreregRulesAndMemoryBounds(unittest.TestCase):
    def _make_mid_uptrend(self, n: int = 36, start: float = 100.0, step: float = 0.25) -> list[Bar]:
        days = _trading_days('2026-02-02', 12)
        slots = ['10:35:00', '11:40:00', '12:45:00', '13:50:00', '14:55:00', '16:00:00']
        bars = []
        p = start
        for k in range(n):
            ts = f'{days[k // 6]} {slots[k % 6]}'
            wave = 0.75 * math.sin(k * 1.1)
            c = p + step + wave
            o = c - 0.15
            bars.append(Bar(ts, o, max(o, c) + 0.85, min(o, c) - 0.85, c, 100_000.0))
            p += step
        return bars

    def test_breakdown_risk_persists_below_htf_low_and_long_ref_stop_present(self):
        prof = radar.get_profile('US')
        days = _trading_days('2026-01-02', 30)
        daily = _make_daily_bars(days, start_price=120.0, step=-0.4, spread=1.0)
        dctx = radar.compute_daily_context(daily, '2026-02-12')

        engine = radar.MTFRadarEngine(prof, code='US.PERSIST')
        for b in self._make_mid_uptrend(n=36, start=100.0, step=0.2):
            engine.push_mid(b)
        htf_low = engine.mid.htf_low[0]

        # Establish a deeper confirmed LTF low earlier or rely on mid.recent_lows below htf_low
        # so long_ref_stop is strictly below close even during BREAKDOWN_RISK.
        tss = [f'2026-02-12 {(585 + k * 15) // 60:02d}:{(585 + k * 15) % 60:02d}:00' for k in range(14)]
        for i in range(10):
            c = htf_low + 0.5
            engine.push_low(Bar(tss[i], c, c + 0.1, c - 0.1, c, 1000.0), dctx)

        # Bar 10 crosses below htf_low -> BREAKDOWN_RISK, alert=True
        s10 = engine.push_low(Bar(tss[10], htf_low + 0.1, htf_low + 0.1, htf_low - 0.6, htf_low - 0.5, 2000.0), dctx)
        self.assertEqual(s10['state'], 'BREAKDOWN_RISK')
        self.assertTrue(s10['alert'])

        # Bar 11 stays below unchanged htf_low (no new trigger) -> MUST remain BREAKDOWN_RISK, alert=False!
        s11 = engine.push_low(Bar(tss[11], htf_low - 0.5, htf_low - 0.3, htf_low - 0.7, htf_low - 0.4, 1000.0), dctx)
        self.assertEqual(s11['state'], 'BREAKDOWN_RISK')
        self.assertFalse(s11['alert'])
        # Direction-independent long_ref_stop must be strictly below close (using earlier mid.recent_lows)
        self.assertIsNotNone(s11['long_ref_stop'])
        self.assertLess(s11['long_ref_stop'], s11['close'])
        self.assertGreater(s11['ref_stop'], s11['close'])

    def test_in_support_zone_checks_most_recent_bull_fvg_only_and_no_60bar_expiry(self):
        prof = radar.get_profile('US')
        engine = radar.MTFRadarEngine(prof, code='US.FVG')
        days = _trading_days('2026-01-02', 40)
        slots = ['10:35:00', '11:40:00', '12:45:00', '13:50:00', '14:55:00', '16:00:00']
        # Push 20 flat mid bars at 100 to initialize ATR14 & EMA20
        idx = 0
        for _ in range(20):
            ts = f'{days[idx // 6]} {slots[idx % 6]}'
            engine.push_mid(Bar(ts, 100.0, 100.5, 99.5, 100.0, 100_000.0))
            idx += 1
        # Create OLD bullish FVG #1 around [100.5, 105.0] (impulse bar low overlaps 100.0)
        engine.push_mid(Bar(f'{days[idx // 6]} {slots[idx % 6]}', 100.2, 105.5, 100.0, 105.5, 100_000.0)); idx += 1
        engine.push_mid(Bar(f'{days[idx // 6]} {slots[idx % 6]}', 105.5, 106.5, 105.0, 106.0, 100_000.0)); idx += 1
        self.assertEqual(len(engine.mid.live_fvgs), 1)
        # Step smoothly up to 110 without creating intermediate FVGs, then advance 65 mid bars
        # well above FVG #1 (no mitigation) -> FVG #1 MUST still survive (no 60-bar expiry!)
        for lvl in (106.5, 107.0, 107.5, 108.0, 108.5, 109.0, 109.5):
            ts = f'{days[idx // 6]} {slots[idx % 6]}'
            engine.push_mid(Bar(ts, lvl, lvl + 0.9, lvl - 0.9, lvl, 100_000.0))
            idx += 1
        for _ in range(65):
            ts = f'{days[idx // 6]} {slots[idx % 6]}'
            engine.push_mid(Bar(ts, 110.0, 110.5, 109.5, 110.0, 100_000.0))
            idx += 1
        self.assertEqual(len(engine.mid.live_fvgs), 1)

        # Create NEWER bullish FVG #2 around [110.5, 118.0] (impulse bar low overlaps 110.0)
        engine.push_mid(Bar(f'{days[idx // 6]} {slots[idx % 6]}', 110.2, 118.5, 110.0, 118.5, 100_000.0)); idx += 1
        engine.push_mid(Bar(f'{days[idx // 6]} {slots[idx % 6]}', 118.5, 119.5, 118.0, 119.0, 100_000.0)); idx += 1
        self.assertEqual(len(engine.mid.live_fvgs), 2)

        # Now place price near OLD FVG #1 (~105.0), far from EMA20 (~111), SMA (~110), htf_low, AND NEW FVG #2 (118.0).
        # Because in_support_zone checks ONLY the most recent unfilled bullish FVG (#2), near_bull_fvg must be False!
        dctx = radar.compute_daily_context([], '2026-03-02')
        # Set htf_low below 104 so struct_intact is True
        engine.mid.htf_low = (98.0, 0, '2026-01-02 10:35:00')
        snap_old = engine.push_low(Bar('2026-03-02 09:45:00', 105.0, 105.2, 104.8, 105.0, 1000.0), dctx)
        self.assertFalse(snap_old['mid']['in_support_zone'])

        # Price inside NEW FVG #2 (117.8, > +0.9 ATR from EMA20) MUST trigger in_support_zone=True!
        snap_new = engine.push_low(Bar('2026-03-02 10:00:00', 117.5, 118.0, 117.2, 117.8, 1000.0), dctx)
        self.assertTrue(snap_new['mid']['in_support_zone'])

    def test_sweep_arm_no_arbitrary_3bar_timeout_and_cancels_on_new_low(self):
        prof = radar.get_profile('US')
        engine = radar.MTFRadarEngine(prof, code='US.SWP')
        dctx = radar.compute_daily_context([], '2026-02-12')
        tss = [f'2026-02-12 {(585 + k * 15) // 60:02d}:{(585 + k * 15) % 60:02d}:00' for k in range(25)]
        # Build 12 bars establishing confirmed ltf_low at 99.0
        for i in range(12):
            l = 99.0 if i == 5 else 99.6
            c = 100.0
            engine.push_low(Bar(tss[i], 100.0, 100.3, l, c, 1000.0), dctx)
        self.assertEqual(engine.ltf_low[0], 99.0)

        # Bar 12: sweeps below 99.0 (low=98.5) and closes back >= 99.0 weakly (bearish close at 99.1) -> arms bull_sweep_arm
        engine.push_low(Bar(tss[12], 99.5, 99.8, 98.5, 99.1, 1000.0), dctx)
        self.assertIsNotNone(engine.bull_sweep_arm)

        # Bars 13..17 (5 bars later, > old arbitrary 3-bar timeout): consolidate above 99.0 and below 99.8
        for i in range(13, 18):
            engine.push_low(Bar(tss[i], 99.3, 99.6, 99.1, 99.4, 1000.0), dctx)
        self.assertIsNotNone(engine.bull_sweep_arm)

        # Bar 18 (6 bars after sweep!): closes above 99.8 and above ema9/vwap -> MUST fire SWEEP_TURN!
        s18 = engine.push_low(Bar(tss[18], 99.5, 100.6, 99.4, 100.5, 1500.0), dctx)
        self.assertIn('SWEEP_TURN', s18['bull_triggers'])

        # Re-arm and confirm new lower low cancels arm immediately
        engine.ltf_low = (99.0, 10, tss[10])
        engine.push_low(Bar(tss[19], 99.5, 99.8, 98.6, 99.1, 1000.0), dctx)
        self.assertIsNotNone(engine.bull_sweep_arm)
        engine.push_low(Bar(tss[20], 99.0, 99.2, 98.4, 98.5, 1000.0), dctx)
        self.assertIsNone(engine.bull_sweep_arm)

    def test_avwap_rolling_state_bounded_to_5_days(self):
        days = _trading_days('2026-01-05', 15)
        raw = _gen_session_1m_bars('US', days, base_price=100.0)
        low_bars = radar.resample_bars(raw, 'US', 15, source_tf=1)
        prof = radar.get_profile('US')
        engine = radar.MTFRadarEngine(prof, code='US.MEM')
        dctx = radar.compute_daily_context([], days[0])
        for b in low_bars:
            engine.push_low(b, dctx)
        # 15 days * 26 bars = 390 bars processed, but AVWAP buffers must stay <= 5 days * 26 + 1 = 131!
        self.assertEqual(len(engine.avwap_days), 5)
        self.assertLessEqual(len(engine.avwap_cum_pv), 5 * 26 + 1)
        self.assertLessEqual(len(engine.avwap_cum_vol), 5 * 26 + 1)

    def test_strict_less_than_bearish_price_gate(self):
        # P2.2: bearish trigger gate requires strict `<` (close < max(ema9_ltf, vwap_day)),
        # matching W36_MTF_RADAR_PREREG.md Section 4.3.
        prof = radar.get_profile('US')
        dctx = radar.compute_daily_context([], '2026-02-12')
        tss = [f'2026-02-12 {(585 + k * 15) // 60:02d}:{(585 + k * 15) % 60:02d}:00' for k in range(25)]

        def _make_ready_engine():
            eng = radar.MTFRadarEngine(prof, code='US.BGATE')
            # 21 bars all closing at 100.0 (vwap_day == 100.0, ema9 == 100.0), with volume=1000
            # and lows >= 100.0 except bar 10 with low=100.001 so prior6 lows are 100.01.
            for i in range(21):
                eng.push_low(Bar(tss[i], 100.01, 100.05, 100.01, 100.01, 1000.0), dctx)
            # Force ltf_low at 100.005 so a bar closing at 100.0 crosses below ltf_low AND prior6 lows.
            eng.ltf_low = (100.005, 10, tss[10])
            eng.ltf_struct_bias = 'up'
            return eng

        # Case 1: close == ema9_after == vwap_day_after -> strict `<` MUST block bear_triggers!
        eng_eq = _make_ready_engine()
        # With volume=0 on bar 21? No, use high volume so BOS_VOL_DOWN also fires, and set TP so
        # vwap_day == close and compute exact close == max(ema9, vwap):
        # Even simpler: with vwap_day=None (zero volume all day), close == ema9_ready when
        # all bars have close=100.0 -> ema9=100.0!
        eng_eq_novol = radar.MTFRadarEngine(prof, code='US.BGATE0')
        for i in range(21):
            eng_eq_novol.push_low(Bar(tss[i], 100.0, 100.0, 100.0, 100.0, 0.0), dctx)
        # Override prev_close > ltf_low > close is impossible if close == 100.0 == prev_close,
        # so use SWEEP_TURN_DOWN: high > ltf_high >= close with bearish body, close == ema9 == 100.0!
        eng_eq_novol.ltf_high = (100.2, 10, tss[10])
        snap_eq = eng_eq_novol.push_low(Bar(tss[21], 100.4, 100.5, 99.9, 100.0, 0.0), dctx)
        self.assertAlmostEqual(snap_eq['low']['ema9'], 100.0, places=9)
        self.assertIsNone(snap_eq['mid']['vwap_day'])
        # close (100.0) == ema9 (100.0) -> strict `<` blocks SWEEP_TURN_DOWN!
        self.assertEqual(snap_eq['bear_triggers'], [])

        # Case 2: exact same setup with close = 99.99 < ema9 -> SWEEP_TURN_DOWN fires!
        eng_lt = radar.MTFRadarEngine(prof, code='US.BGATE1')
        for i in range(21):
            eng_lt.push_low(Bar(tss[i], 100.0, 100.0, 100.0, 100.0, 0.0), dctx)
        eng_lt.ltf_high = (100.2, 10, tss[10])
        snap_lt = eng_lt.push_low(Bar(tss[21], 100.4, 100.5, 99.9, 99.99, 0.0), dctx)
        self.assertLess(snap_lt['close'], snap_lt['low']['ema9'])
        self.assertIn('SWEEP_TURN_DOWN', snap_lt['bear_triggers'])

        # Case 3: with non-None vwap_day, close == max(ema9, vwap_day) is blocked; strictly `<` fires!
        eng_vwap_eq = radar.MTFRadarEngine(prof, code='US.BGATE2')
        for i in range(21):
            eng_vwap_eq.push_low(Bar(tss[i], 100.0, 100.0, 100.0, 100.0, 1000.0), dctx)
        eng_vwap_eq.ltf_high = (100.2, 10, tss[10])
        # Bar 21 has tp = (100.5 + 99.5 + 100.0)/3 = 100.0 -> vwap_day == 100.0 AND ema9 == 100.0 == close!
        snap_veq = eng_vwap_eq.push_low(Bar(tss[21], 100.4, 100.5, 99.5, 100.0, 1000.0), dctx)
        self.assertAlmostEqual(snap_veq['low']['ema9'], 100.0, places=9)
        self.assertAlmostEqual(snap_veq['mid']['vwap_day'], 100.0, places=9)
        self.assertEqual(snap_veq['bear_triggers'], [])


class TestP1EvaluatorFixes(unittest.TestCase):
    def setUp(self):
        eval_dir = Path(__file__).resolve().parents[1] / 'studies/watch_signal/code'
        if str(eval_dir) not in sys.path:
            sys.path.insert(0, str(eval_dir))
        import w36_mtf_eval as ev  # noqa: E402
        self.ev = ev

    def test_gap_through_stop_and_censored_trades_in_2r_1r(self):
        d0, d1, d2, d3, d4, d5 = _trading_days('2026-01-05', 6)
        cal = {d: i for i, d in enumerate([d0, d1, d2, d3, d4, d5])}
        complete = {d0, d1, d2, d3, d4, d5}

        # 1) Gap-through stop: entry=100, stop=98 (risk=2), next bar opens at 94 -> fill at 94 (-3.0R - cost_r)
        bars_gap = [
            Bar(f'{d0} 15:45:00', 99.5, 100.2, 99.2, 100.0, 1000.0),
            Bar(f'{d0} 16:00:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            Bar(f'{d1} 09:31:00', 94.0, 95.0, 93.5, 94.5, 1000.0),
        ]
        r_gap, cens_gap = self.ev._simulate_2r_1r(
            bars_gap, 1, d0, 100.0, 98.0, 0.0005, cal, complete
        )
        self.assertFalse(cens_gap)
        expected_r = (94.0 - 100.0) / 2.0 - (0.0005 * 100.0 / 2.0)
        self.assertAlmostEqual(r_gap, expected_r, places=6)
        self.assertLess(r_gap, -1.5)

        # 2) Zero post-entry bars -> censored (None, True)
        r_zero, cens_zero = self.ev._simulate_2r_1r(
            bars_gap[:2], 1, d0, 100.0, 98.0, 0.0005, cal, complete
        )
        self.assertIsNone(r_zero)
        self.assertTrue(cens_zero)

        # 3) Missing intervening trading session (d1 missing, jumps d0 -> d2) -> censored (None, True)
        bars_missing_day = [
            Bar(f'{d0} 16:00:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            Bar(f'{d2} 09:31:00', 101.0, 105.0, 100.5, 104.5, 1000.0),
        ]
        r_miss, cens_miss = self.ev._simulate_2r_1r(
            bars_missing_day, 0, d0, 100.0, 98.0, 0.0005, cal, complete
        )
        self.assertIsNone(r_miss)
        self.assertTrue(cens_miss)

        # 4) Data ends on d2 without hitting stop or target -> censored (None, True)
        bars_short = [
            Bar(f'{d0} 16:00:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            Bar(f'{d1} 16:00:00', 100.0, 101.0, 99.5, 100.5, 1000.0),
            Bar(f'{d2} 16:00:00', 100.5, 101.0, 99.5, 100.5, 1000.0),
        ]
        r_short, cens_short = self.ev._simulate_2r_1r(
            bars_short, 0, d0, 100.0, 98.0, 0.0005, cal, complete
        )
        self.assertIsNone(r_short)
        self.assertTrue(cens_short)

    def test_common_symbol_day_paired_t_stat(self):
        # Construct events where sym A and sym B have different counts and only common (sym, day) pair.
        ev_cls = self.ev.EvalEvent
        def _mk(code, day, ret_close):
            return ev_cls(code, day, f'{day} 10:00:00', 'PULLBACK_TURN', True,
                          None, ret_close, 0.0, 0.0, None, None, None, None, False)

        # Day1: A has mtf=+100bp, leg=+20bp (diff=+80bp); B has mtf only (unpaired -> excluded from common sd!)
        # Day2: A has mtf=+60bp, leg=+20bp (diff=+40bp); B has mtf=+80bp, leg=+20bp (diff=+60bp) -> day2 mean diff=+50bp
        # Day3: A has mtf=+70bp, leg=+10bp (diff=+60bp) -> day3 mean diff=+60bp
        mtf = [
            _mk('US.A', '2026-01-05', 0.0100),
            _mk('US.B', '2026-01-05', -0.0500),  # unpaired on Day1
            _mk('US.A', '2026-01-06', 0.0060),
            _mk('US.B', '2026-01-06', 0.0080),
            _mk('US.A', '2026-01-07', 0.0070),
        ]
        leg = [
            _mk('US.A', '2026-01-05', 0.0020),
            _mk('US.A', '2026-01-06', 0.0020),
            _mk('US.B', '2026-01-06', 0.0020),
            _mk('US.A', '2026-01-07', 0.0010),
        ]
        res = self.ev._paired_symbol_day_diff(mtf, leg, 'ret_close', 0.0, 0.0)
        self.assertEqual(res['n_paired_days'], 3)
        self.assertEqual(res['n_paired_symbol_days'], 4)
        # Day diffs = [+80bp, +50bp, +60bp] -> mean = +63.33bp, sd = 15.27525bp, t = 63.333 / (15.27525 / sqrt(3)) = 7.181
        self.assertAlmostEqual(res['diff_bp'], 63.33, places=2)
        self.assertAlmostEqual(res['paired_t'], 7.181, places=2)
        # Auxiliary pooled diagnostic should differ because US.B's -500bp unpaired day1 drags pooled down
        self.assertLess(res['pooled_mean_diff_bp'], 0.0)

    def test_independent_event_counting_and_official_daily_close_calendar(self):
        prof = radar.get_profile('HK', hk_low_tf=15)
        days = _trading_days('2026-01-05', 5)
        # Sparse intraday (only day0 and day4), full official daily (day0..day4 with distinct official closes)
        low_bars = [
            Bar(f'{days[0]} 15:45:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            Bar(f'{days[0]} 15:59:00', 100.0, 100.5, 99.5, 100.2, 1000.0),
            Bar(f'{days[4]} 15:45:00', 110.0, 110.5, 109.5, 110.0, 1000.0),
            Bar(f'{days[4]} 15:59:00', 110.0, 110.5, 109.5, 110.0, 1000.0),
        ]
        daily = [
            Bar(days[0], 99.0, 101.0, 99.0, 100.5, 10000.0),
            Bar(days[1], 100.5, 103.0, 100.0, 102.0, 10000.0),  # official +1d close = 102.0
            Bar(days[2], 102.0, 104.0, 101.0, 103.0, 10000.0),
            Bar(days[3], 103.0, 105.0, 102.0, 104.0, 10000.0),  # official +3d close = 104.0
            Bar(days[4], 104.0, 111.0, 104.0, 110.0, 10000.0),
        ]
        cal = self.ev._build_day_calendar(low_bars, daily, prof, 15)
        day_end_idx, _di, cal_days, cal_to_idx, close_map, is_off, consec_ok, comp = cal
        self.assertTrue(is_off)
        path_idx = {b.time_key: i for i, b in enumerate(low_bars)}

        # Signal on 15:45 -> enters on 15:59 (entry_px=100.2), so ret_close=None (0 bars left),
        # but +1d uses official days[1]=102.0 (NOT sparse days[4]=110.0!).
        ev1 = self.ev._measure_event(
            code='HK.00001', state='PULLBACK_TURN', bars_seq=low_bars, sig_idx=0,
            direction=1, tf_minutes=15, cost_dec=0.001, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=low_bars,
            path_time_to_idx=path_idx, complete_path_days=comp, stop_price=99.0,
        )
        self.assertTrue(ev1.has_entry)
        self.assertIsNone(ev1.ret_close)
        self.assertAlmostEqual(ev1.ret_1d, 102.0 / 100.2 - 1.0, places=6)
        self.assertAlmostEqual(ev1.ret_3d, 104.0 / 100.2 - 1.0, places=6)

        # Signal on 15:59 (last bar of session) -> NOT dropped! Counted in n_emitted with has_entry=False.
        ev2 = self.ev._measure_event(
            code='HK.00001', state='PULLBACK_TURN', bars_seq=low_bars, sig_idx=1,
            direction=1, tf_minutes=15, cost_dec=0.001, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=low_bars,
            path_time_to_idx=path_idx, complete_path_days=comp, stop_price=99.0,
        )
        self.assertFalse(ev2.has_entry)
        self.assertIsNone(ev2.ret_close)
        summary = self.ev._summarize_cohort(
            mtf_bull=[ev1, ev2], mtf_warn=[], placebo_bull=[],
            old_buy_all=[], old_buy_tpb2=[], old_sell_all=[], old_sell_tpb2=[],
            stock_days=2, cost_dec=0.001, has_old_1m=False,
        )
        self.assertEqual(summary['mtf_bull']['n_emitted'], 2)
        self.assertEqual(summary['mtf_bull']['intraday_close']['n'], 0)
        self.assertEqual(summary['mtf_bull']['day_1']['n'], 1)

    def test_placebo_horizon_matched_long_ref_stop_and_index_file(self):
        import csv
        import gzip
        days = _trading_days('2026-01-05', 30)
        raw_1m = _gen_session_1m_bars('US', days[-10:], base_price=100.0)
        daily = _make_daily_bars(days, start_price=95.0, step=0.25)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            k1_dir = tmp_p / 'k1m'
            kd_dir = tmp_p / 'kday'
            k1_dir.mkdir()
            kd_dir.mkdir()
            for fname in ('TEST1M.csv.gz', 'SPY.csv.gz'):
                with gzip.open(k1_dir / fname, 'wt', encoding='utf-8', newline='') as fh:
                    w = csv.writer(fh)
                    w.writerow(['time_key', 'open', 'high', 'low', 'close', 'volume'])
                    for b in raw_1m:
                        w.writerow([b.time_key, b.open, b.high, b.low, b.close, b.volume])
            with gzip.open(kd_dir / 'TEST1M.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['time_key', 'open', 'high', 'low', 'close', 'volume'])
                for b in daily:
                    w.writerow([b.time_key, b.open, b.high, b.low, b.close, b.volume])

            out_json = tmp_p / 'out_1m.json'
            buf = io.StringIO()
            with patch.object(sys, 'stdout', buf):
                rc = self.ev.main([
                    '--market', 'us',
                    '--input-tf', '1m',
                    '--bars-dir', str(k1_dir),
                    '--daily-dir', str(kd_dir),
                    '--index-file', str(k1_dir / 'SPY.csv.gz'),
                    '--out', str(out_json),
                ])
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding='utf-8'))
            self.assertEqual(rep['meta']['index_file'], str(k1_dir / 'SPY.csv.gz'))
            self.assertIn('index_regime_breakdown', rep['pooled'])
            mb = rep['pooled']['mtf_bull']
            pb = rep['pooled']['placebo_bull']
            # Horizon-matched placebo MUST have exact same n on +2h and to_close as mtf_bull!
            self.assertEqual(mb['n_emitted'], pb['n_emitted'])
            self.assertEqual(mb['intraday_2h']['n'], pb['intraday_2h']['n'])
            self.assertEqual(mb['intraday_close']['n'], pb['intraday_close']['n'])

    def test_symmetric_1m_path_resolution_catches_intrabar_stop_before_target(self):
        # Entry on 15m bar close at 09:45 (price=100, stop=98, target=104).
        # Next 15m bar (09:46..10:00) hits target at 09:50 (high=105) AFTER hitting stop at 09:47 (low=97.5)
        # OR hits target at 09:47 (high=105) BEFORE hitting stop at 09:50 (low=97.5)!
        # On coarse 15m bars, BOTH cases look like stop-first (-1R), whereas on 1m path resolution,
        # hitting target at 09:47 BEFORE stop at 09:50 resolves honestly as +2R!
        d0 = '2026-01-05'
        cal = {d0: 0}
        comp = {d0}
        m1_path = [
            Bar(f'{d0} 09:45:00', 99.5, 100.2, 99.5, 100.0, 1000.0),
            Bar(f'{d0} 09:46:00', 100.0, 101.0, 99.8, 100.8, 1000.0),
            Bar(f'{d0} 09:47:00', 100.8, 104.5, 100.5, 104.2, 1000.0),  # hits 2R target (104) first!
            Bar(f'{d0} 09:50:00', 104.0, 104.0, 97.5, 97.8, 1000.0),   # later hits stop
        ]
        r_1m, cens = self.ev._simulate_2r_1r(
            m1_path, 0, d0, 100.0, 98.0, 0.0005, cal, comp, market='US', path_tf=1, path_source_tf=1
        )
        self.assertFalse(cens)
        self.assertAlmostEqual(r_1m, 2.0 - (0.0005 * 100.0 / 2.0), places=6)

    def test_2r_1r_active_path_continuity_before_vs_after_resolution(self):
        # P1.5: missing bar BEFORE resolution -> censored; gap AFTER resolution -> NOT censored!
        days = _trading_days('2026-01-05', 8)
        d0, d1, d2, d3, d4, d5, d6, d7 = days
        cal = {d: i for i, d in enumerate(days)}
        comp = set(days)

        # 1) Missing 09:46 between entry 09:45 and +2R target 09:47 -> MUST return (None, True)!
        missing_before = [
            Bar(f'{d0} 09:45:00', 99.5, 100.2, 99.5, 100.0, 1000.0),
            Bar(f'{d0} 09:47:00', 100.8, 104.5, 100.5, 104.2, 1000.0),
        ]
        r_mb, cens_mb = self.ev._simulate_2r_1r(
            missing_before, 0, d0, 100.0, 98.0, 0.0005, cal, comp,
            market='US', path_tf=1, path_source_tf=1,
        )
        self.assertIsNone(r_mb)
        self.assertTrue(cens_mb)

        # 2) Contiguous 5-day hold through d5 16:00, followed by missing d6 (jumps d5 -> d7) ->
        #    MUST resolve cleanly at d5 16:00 (gap AFTER resolution must NOT censor)!
        path_5d = []
        for dd in [d0, d1, d2, d3, d4, d5]:
            for m in range(571, 961):
                tk = f'{dd} {m // 60:02d}:{m % 60:02d}:00'
                px = 100.0 if dd != d5 else 101.0
                path_5d.append(Bar(tk, px, px + 0.2, px - 0.2, px, 1000.0))
        # Append a bar on d7 (skipping d6 completely!)
        path_5d.append(Bar(f'{d7} 09:31:00', 101.0, 101.2, 100.8, 101.0, 1000.0))

        entry_idx = next(i for i, b in enumerate(path_5d) if b.time_key == f'{d0} 16:00:00')
        r_5d, cens_5d = self.ev._simulate_2r_1r(
            path_5d, entry_idx, d0, 100.0, 98.0, 0.0005, cal, comp,
            market='US', path_tf=1, path_source_tf=1,
        )
        self.assertFalse(cens_5d)
        self.assertAlmostEqual(r_5d, (101.0 - 100.0) / 2.0 - (0.0005 * 100.0 / 2.0), places=6)

    def test_true_market_calendar_missing_tuesday_and_partial_close_and_intraday_2h_guards(self):
        # P1.4:
        # 1) True market calendar: Mon..Fri open, symbol suspended Tue -> +1d from Mon MUST be None!
        prof = radar.get_profile('US')
        mon, tue, wed, thu, fri = _trading_days('2026-01-05', 5)
        market_cal = [mon, tue, wed, thu, fri]
        # Symbol daily has Mon, Wed, Thu, Fri (NO Tue!)
        sym_daily = [
            Bar(mon, 99.0, 101.0, 99.0, 100.0, 10000.0),
            Bar(wed, 101.0, 103.0, 101.0, 102.0, 10000.0),
            Bar(thu, 102.0, 105.0, 102.0, 104.0, 10000.0),
            Bar(fri, 104.0, 107.0, 104.0, 106.0, 10000.0),
        ]
        # Build Mon 15m bars with an outage at 10:15 & 10:30 to test scheduled +2h minutes!
        mon_15m_full = [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0 + 0.01 * i, 1000.0)
            for i, m in enumerate(range(585, 961, 15))
        ]
        # Drop 10:15 (615) and 10:30 (630); set distinct closes at 11:45 (105.0) vs 12:15 (120.0).
        mon_15m_gap = []
        for b in mon_15m_full:
            hhmm = b.time_key[11:16]
            if hhmm in ('10:15', '10:30'):
                continue
            if hhmm == '11:45':
                b = Bar(b.time_key, 104.5, 105.2, 104.2, 105.0, 1000.0)
            elif hhmm == '12:15':
                b = Bar(b.time_key, 119.5, 120.2, 119.2, 120.0, 1000.0)
            elif hhmm == '09:45':
                b = Bar(b.time_key, 99.8, 100.2, 99.7, 100.0, 1000.0)
            mon_15m_gap.append(b)
        # Also test truncated session (Wed ends at 10:15) -> to_close MUST be None!
        wed_trunc = [
            Bar(f'{wed} 09:45:00', 101.0, 101.5, 100.5, 101.0, 1000.0),
            Bar(f'{wed} 10:00:00', 101.0, 101.5, 100.5, 101.2, 1000.0),
            Bar(f'{wed} 10:15:00', 101.2, 102.0, 101.0, 101.8, 1000.0),
        ]
        bars_seq = mon_15m_gap + wed_trunc
        cal = self.ev._build_day_calendar(
            bars_seq, sym_daily, prof, 15, source_tf=1, market_calendar=market_cal
        )
        day_end_idx, _di, cal_days, cal_to_idx, close_map, is_off, consec_ok, comp_seq = cal
        t2i = {b.time_key: i for i, b in enumerate(bars_seq)}

        # Signal on Mon 09:30? No, Mon 09:45 -> wait: put signal at index 0 (09:45) -> entry at 10:00 (idx 1),
        # or test 09:45 entry by adding a signal at 09:45 -> entry 10:00 -> +2h is 12:00!
        # Let's check: entry at 10:00 -> +120 scheduled trading minutes = 12:00 (NOT 12:30!).
        idx_1200 = t2i[f'{mon} 12:00:00']
        bars_seq[idx_1200] = Bar(f'{mon} 12:00:00', 109.5, 110.2, 109.2, 110.0, 1000.0)
        ev_mon = self.ev._measure_event(
            code='US.GAP', state='PULLBACK_TURN', bars_seq=bars_seq, sig_idx=0,
            direction=1, tf_minutes=15, cost_dec=0.0005, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=bars_seq,
            path_time_to_idx=t2i, complete_path_days=comp_seq, stop_price=98.0,
            market='US', source_tf=1, path_tf=15, bars_time_to_idx=t2i, complete_seq_days=comp_seq,
        )
        ep_1000 = bars_seq[1].close
        # +2h must hit exact 12:00 (110.0), NOT jump 2 extra bars across the 10:15/10:30 gap!
        self.assertAlmostEqual(ev_mon.ret_2h, 110.0 / ep_1000 - 1.0, places=6)
        # +1d from Mon looks up Tue -> missing in sym_daily -> MUST be None (NOT Wed 102.0!)
        self.assertIsNone(ev_mon.ret_1d)
        # +3d from Mon looks up Thu (104.0) -> valid!
        self.assertAlmostEqual(ev_mon.ret_3d, 104.0 / ep_1000 - 1.0, places=6)

        # Truncated Wed ending at 10:15 -> to_close MUST be None!
        wed_sig_idx = t2i[f'{wed} 09:45:00']
        ev_wed = self.ev._measure_event(
            code='US.GAP', state='PULLBACK_TURN', bars_seq=bars_seq, sig_idx=wed_sig_idx,
            direction=1, tf_minutes=15, cost_dec=0.0005, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=bars_seq,
            path_time_to_idx=t2i, complete_path_days=comp_seq, stop_price=98.0,
            market='US', source_tf=1, path_tf=15, bars_time_to_idx=t2i, complete_seq_days=comp_seq,
        )
        self.assertIsNone(ev_wed.ret_close)
        self.assertIsNone(ev_wed.mfe)
        self.assertIsNone(ev_wed.mae)

        # 2) Partial intraday sessions (single 09:31 bar or truncated 10:15) MUST NOT be
        #    promoted to official/fallback daily closes when no official daily file exists!
        partial_1m = [
            Bar(f'{mon} 09:31:00', 100.0, 101.0, 99.0, 100.5, 1000.0),
            Bar(f'{tue} 09:31:00', 100.5, 101.0, 100.0, 100.8, 1000.0),
            Bar(f'{tue} 10:15:00', 100.8, 101.5, 100.5, 101.2, 1000.0),
        ]
        self.assertEqual(radar.aggregate_daily_from_intraday(partial_1m, 'US', source_tf=1), [])
        _de, _di, fb_days, _fbi, fb_closes, fb_off, _cok, _fc = self.ev._build_day_calendar(
            partial_1m, [], prof, 1, source_tf=1
        )
        self.assertFalse(fb_off)
        self.assertEqual(fb_closes, {})
        self.assertEqual(fb_days, [])

    def test_close_of_session_swing_entry_next_day_first_bar(self):
        # Close-of-session signal on d0 16:00 enters on d1 09:45 for swing horizons (+1d/+3d/2R1R)
        # while intraday horizons (+2h, to_close, mfe, mae) remain None.
        prof = radar.get_profile('US')
        d0, d1, d2, d3, d4, d5 = _trading_days('2026-01-05', 6)
        raw_1m = _gen_session_1m_bars('US', [d0, d1, d2, d3, d4, d5], base_price=100.0)
        low_15m = radar.resample_bars(raw_1m, 'US', 15, source_tf=1)
        daily = [
            Bar(d0, 99.0, 101.0, 99.0, 100.0, 10000.0),
            Bar(d1, 100.0, 102.0, 99.5, 101.0, 10000.0),
            Bar(d2, 101.0, 103.0, 100.5, 105.0, 10000.0),  # +1d after d1 entry
            Bar(d3, 105.0, 106.0, 104.0, 106.0, 10000.0),
            Bar(d4, 106.0, 110.0, 105.0, 110.0, 10000.0),  # +3d after d1 entry
            Bar(d5, 110.0, 112.0, 109.0, 112.0, 10000.0),
        ]
        cal = self.ev._build_day_calendar(low_15m, daily, prof, 15, source_tf=1, market_calendar=[d0, d1, d2, d3, d4, d5])
        day_end_idx, _di, cal_days, cal_to_idx, close_map, is_off, consec_ok, comp_seq = cal
        t2i = {b.time_key: i for i, b in enumerate(low_15m)}
        path_t2i = {b.time_key: i for i, b in enumerate(raw_1m)}

        sig_close_idx = day_end_idx[d0]  # d0 16:00:00 closing bar!
        self.assertEqual(low_15m[sig_close_idx].time_key, f'{d0} 16:00:00')
        next_open_bar = low_15m[sig_close_idx + 1]
        self.assertEqual(next_open_bar.time_key, f'{d1} 09:45:00')

        ev_sw = self.ev._measure_event(
            code='US.CLOSE', state='PULLBACK_TURN', bars_seq=low_15m, sig_idx=sig_close_idx,
            direction=1, tf_minutes=15, cost_dec=0.0005, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=raw_1m,
            path_time_to_idx=path_t2i, complete_path_days={d0, d1, d2, d3, d4, d5},
            stop_price=next_open_bar.close - 1.0,
            market='US', source_tf=1, path_tf=1, bars_time_to_idx=t2i, complete_seq_days=comp_seq,
        )
        self.assertTrue(ev_sw.has_entry)
        self.assertIsNone(ev_sw.ret_2h)
        self.assertIsNone(ev_sw.ret_close)
        self.assertIsNone(ev_sw.mfe)
        self.assertIsNone(ev_sw.mae)
        # +1d after d1 entry = d2 official close (105.0); +3d after d1 entry = d4 official close (110.0)
        self.assertAlmostEqual(ev_sw.ret_1d, 105.0 / next_open_bar.close - 1.0, places=6)
        self.assertAlmostEqual(ev_sw.ret_3d, 110.0 / next_open_bar.close - 1.0, places=6)

    def test_placebo_2r_1r_exact_matching_and_unified_pack_dir(self):
        # P1.7 + Bonus --pack-dir: test unified 7-column pack layout for US (5m) and CN (15m+60m)
        # AND verify exact placebo 2R/1R matching (equal n, 0 censored placebo draws).
        import csv
        import gzip
        days = _trading_days('2026-01-05', 32)
        us_1m = _gen_session_1m_bars('US', days[-12:], base_price=100.0)
        us_5m = radar.resample_bars(us_1m, 'US', 5, source_tf=1)
        us_daily = _make_daily_bars(days, start_price=95.0, step=0.25)

        cn_1m = _gen_session_1m_bars('CN', days[-12:], base_price=50.0)
        cn_15m = radar.resample_bars(cn_1m, 'CN', 15, source_tf=1)
        cn_60m = radar.resample_bars(cn_1m, 'CN', 60, source_tf=1)
        cn_daily = _make_daily_bars(days, start_price=48.0, step=0.1)

        with tempfile.TemporaryDirectory() as tmp:
            pack_root = Path(tmp) / 'pack'
            (pack_root / 'us').mkdir(parents=True)
            (pack_root / 'cn').mkdir(parents=True)

            # Write unified 7-column US pack (with US.SPY embedded!)
            with gzip.open(pack_root / 'us' / 'daily.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for code in ('US.PACKA', 'US.SPY'):
                    for b in us_daily:
                        w.writerow([code, b.time_key, b.open, b.high, b.low, b.close, b.volume])
            with gzip.open(pack_root / 'us' / 'bars_5m.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for code in ('US.PACKA', 'US.SPY'):
                    for b in us_5m:
                        w.writerow([code, b.time_key, b.open, b.high, b.low, b.close, b.volume])

            # Write unified 7-column CN pack (daily + bars_15m + bars_60m with SH.000300 embedded!)
            with gzip.open(pack_root / 'cn' / 'daily.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for code in ('SH.600519', 'SH.000300'):
                    for b in cn_daily:
                        w.writerow([code, b.time_key, b.open, b.high, b.low, b.close, b.volume])
            with gzip.open(pack_root / 'cn' / 'bars_15m.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for code in ('SH.600519', 'SH.000300'):
                    for b in cn_15m:
                        w.writerow([code, b.time_key, b.open, b.high, b.low, b.close, b.volume])
            with gzip.open(pack_root / 'cn' / 'bars_60m.csv.gz', 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                for code in ('SH.600519', 'SH.000300'):
                    for b in cn_60m:
                        w.writerow([code, b.time_key, b.open, b.high, b.low, b.close, b.volume])

            out_us = Path(tmp) / 'pack_us.json'
            out_cn = Path(tmp) / 'pack_cn.json'
            with patch.object(sys, 'stdout', io.StringIO()):
                rc_us = self.ev.main(['--market', 'us', '--pack-dir', str(pack_root), '--out', str(out_us)])
                rc_cn = self.ev.main(['--market', 'cn', '--pack-dir', str(pack_root), '--out', str(out_cn)])
            self.assertEqual(rc_us, 0)
            self.assertEqual(rc_cn, 0)

            rep_us = json.loads(out_us.read_text(encoding='utf-8'))
            self.assertEqual(rep_us['meta']['input_tf'], '5m')
            self.assertIn('US.PACKA', rep_us['per_symbol'])
            self.assertNotIn('US.SPY', rep_us['per_symbol'])
            self.assertIn('index_regime_breakdown', rep_us['pooled'])
            mb_us = rep_us['pooled']['mtf_bull']
            pb_us = rep_us['pooled']['placebo_bull']
            # Exact P1.7 matching: placebo 2R/1R has exact same n as real valid 2R/1R and 0 censored!
            self.assertEqual(pb_us['sim_2r_1r']['n'], mb_us['sim_2r_1r']['n'])
            self.assertEqual(pb_us['sim_2r_1r']['censored_count'], 0)
            self.assertEqual(pb_us['day_1']['n'], mb_us['day_1']['n'])
            self.assertEqual(pb_us['day_3']['n'], mb_us['day_3']['n'])

            rep_cn = json.loads(out_cn.read_text(encoding='utf-8'))
            self.assertEqual(rep_cn['meta']['input_tf'], '15m')
            self.assertIn('SH.600519', rep_cn['per_symbol'])
            self.assertNotIn('SH.000300', rep_cn['per_symbol'])
            self.assertIn('index_regime_breakdown', rep_cn['pooled'])
            mb_cn = rep_cn['pooled']['mtf_bull']
            pb_cn = rep_cn['pooled']['placebo_bull']
            self.assertEqual(pb_cn['sim_2r_1r']['n'], mb_cn['sim_2r_1r']['n'])
            self.assertEqual(pb_cn['sim_2r_1r']['censored_count'], 0)


class TestP1LiveAdaptersStateAndHygiene(unittest.TestCase):
    def test_tencent_unadjusted_price_basis_and_alignment(self):
        self.assertNotIn('qfq', radar.TENCENT_DAY_URL)
        payload = {
            'data': {
                'sh601318': {
                    'day': [['2026-09-09', '55.0', '56.0', '56.5', '54.5', '1000']],
                    'qfqday': [['2026-09-09', '54.0', '55.0', '55.5', '53.5', '1000']],
                }
            }
        }
        parsed = radar.parse_tencent_day(payload, 'sh601318')
        self.assertEqual(len(parsed), 1)
        self.assertAlmostEqual(parsed[0].close, 56.0)

        # If mismatched daily basis is ever supplied, align_daily_price_basis scales cleanly & causally
        # ONLY from a complete prior session closing at exact 15:00:00.
        daily_qfq = [
            Bar('2026-09-08', 50.0, 51.0, 49.0, 50.0, 1000.0),
            Bar('2026-09-09', 50.0, 52.0, 49.5, 50.0, 1000.0),
        ]
        # Partial prior session ending at 14:00:00 MUST NOT rescale D1 closes!
        intra_partial = [
            Bar('2026-09-09 14:00:00', 54.5, 55.5, 54.0, 55.0, 1000.0),
            Bar('2026-09-10 10:00:00', 55.0, 56.0, 54.5, 55.5, 1000.0),
        ]
        not_scaled = radar.align_daily_price_basis(daily_qfq, intra_partial, current_day='2026-09-10')
        self.assertAlmostEqual(not_scaled[-1].close, 50.0, places=6)
        self.assertAlmostEqual(not_scaled[-1].high, 52.0, places=6)

        # A lone 15:00:00 bar MUST NOT rescale D1 closes (requires complete prior session >= 4 bars for 60m)!
        intra_lone_close = [
            Bar('2026-09-09 15:00:00', 54.5, 55.5, 54.0, 55.0, 1000.0),
            Bar('2026-09-10 10:30:00', 55.0, 56.0, 54.5, 55.5, 1000.0),
        ]
        not_scaled_lone = radar.align_daily_price_basis(daily_qfq, intra_lone_close, current_day='2026-09-10')
        self.assertAlmostEqual(not_scaled_lone[-1].close, 50.0, places=6)
        self.assertEqual(
            radar.align_daily_price_basis(daily_qfq, intra_lone_close, current_day='2026-09-10', fail_closed=True),
            [],
        )

        # Complete 4-bar 60m prior session ending at 15:00:00 aligns mismatched basis cleanly.
        intra_raw = [
            Bar('2026-09-09 10:30:00', 54.0, 54.5, 53.5, 54.2, 1000.0),
            Bar('2026-09-09 11:30:00', 54.2, 54.8, 54.0, 54.5, 1000.0),
            Bar('2026-09-09 14:00:00', 54.5, 55.0, 54.2, 54.8, 1000.0),
            Bar('2026-09-09 15:00:00', 54.8, 55.5, 54.5, 55.0, 1000.0),  # ratio = 55/50 = 1.1
            Bar('2026-09-10 10:30:00', 55.0, 56.0, 54.5, 55.5, 1000.0),
        ]
        aligned = radar.align_daily_price_basis(daily_qfq, intra_raw, current_day='2026-09-10')
        self.assertAlmostEqual(aligned[-1].close, 55.0, places=6)
        self.assertAlmostEqual(aligned[-1].high, 52.0 * 1.1, places=6)

    def test_non_blocking_d1_timeout_tencent_and_opend(self):
        import time as _time
        days = _trading_days('2026-01-05', 4)
        cn_m1 = _gen_session_1m_bars('CN', days, base_price=100.0)
        cn_m60 = radar.resample_bars(cn_m1, 'CN', 60, source_tf=1)
        cn_m15 = radar.resample_bars(cn_m1, 'CN', 15, source_tf=1)

        def _fmt_tk(tk):
            return tk[:4] + tk[5:7] + tk[8:10] + tk[11:13] + tk[14:16]

        m60_payload = json.dumps({'data': {'sh600519': {
            'm60': [[_fmt_tk(b.time_key), b.open, b.close, b.high, b.low, b.volume] for b in cn_m60]
        }}}).encode('utf-8')
        m15_payload = json.dumps({'data': {'sh600519': {
            'm15': [[_fmt_tk(b.time_key), b.open, b.close, b.high, b.low, b.volume] for b in cn_m15]
        }}}).encode('utf-8')

        class _Resp:
            def __init__(self, body):
                self._body = body
            def read(self, _n=-1):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def _fake_urlopen(req, timeout=12):
            url = req.full_url
            if 'fqkline' in url:
                _time.sleep(2.5)  # simulate hung D1 endpoint
                return _Resp(b'{}')
            if 'm60' in url:
                return _Resp(m60_payload)
            return _Resp(m15_payload)

        t0 = _time.monotonic()
        with patch('urllib.request.urlopen', side_effect=_fake_urlopen):
            buf = io.StringIO()
            with patch.object(sys, 'stdout', buf):
                rc = radar.main(['SH.600519', '--once', '--json', '--d1-timeout', '0.15'])
        elapsed = _time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 1.0, 'Hung D1 endpoint must not block --once --json')
        obj = json.loads(buf.getvalue().strip())
        self.assertFalse(obj['daily']['daily_ready'])
        self.assertTrue(any('d1_fetch_failed:TimeoutError' in w for w in obj.get('warnings', [])))

        # OpenD non-blocking hung D1 timeout
        us_m1 = _gen_session_1m_bars('US', days, base_price=100.0)
        us_m5 = radar.resample_bars(us_m1, 'US', 5, source_tf=1)

        class _FakeFrame:
            def __init__(self, bars):
                self.columns = ('time_key', 'open', 'high', 'low', 'close', 'volume')
                self._d = {
                    'time_key': [b.time_key for b in bars],
                    'open': [b.open for b in bars],
                    'high': [b.high for b in bars],
                    'low': [b.low for b in bars],
                    'close': [b.close for b in bars],
                    'volume': [b.volume for b in bars],
                }
            def __len__(self):
                return len(self._d['time_key'])
            def __getitem__(self, k):
                return self._d[k]

        class _FakeFutu:
            RET_OK = 0
            class KLType:
                K_5M = 'K_5M'
                K_1M = 'K_1M'
                K_DAY = 'K_DAY'
            class AuType:
                QFQ = 'QFQ'

        class _FakeCtx:
            def get_cur_kline(self, code, num, ktype, autype):
                if ktype == 'K_DAY':
                    _time.sleep(2.5)  # simulate hung OpenD D1 endpoint
                    return 0, _FakeFrame([])
                return 0, _FakeFrame(us_m5)

        warns = []
        t1 = _time.monotonic()
        d_bars, k5_bars, k1_bars = radar.fetch_opend_inputs(
            _FakeCtx(), _FakeFutu, 'US.AAPL', radar.get_profile('US'),
            now_local=radar.datetime(2026, 2, 1, 17, 0, tzinfo=radar.ET),
            warnings=warns,
            d1_timeout=0.15,
        )
        self.assertLess(_time.monotonic() - t1, 1.0)
        self.assertEqual(d_bars, [])
        self.assertGreater(len(k5_bars), 0)
        self.assertEqual(k1_bars, [])
        self.assertTrue(any('d1_fetch_failed:TimeoutError' in w for w in warns))

    def test_state_file_preserves_cooldown_and_rejects_older_timestamps(self):
        # 1) Never forces alert=True when engine suppressed due to 4-bar cooldown
        prior = {
            'US.AAPL': {'state': 'PULLBACK_WAIT', 'time_key': '2026-01-05 10:15:00'},
        }
        suppressed_snap = {
            'code': 'US.AAPL',
            'market': 'US',
            'time_key': '2026-01-05 10:30:00',
            'close': 100.0,
            'state': 'PULLBACK_TURN',
            'prev_state': 'PULLBACK_WAIT',
            'transition': True,
            'alert': False,  # suppressed by engine 4-bar cooldown!
            'trigger': 'SWEEP_TURN',
            'ref_stop': 99.0,
            'nearest_support': 99.0,
            'nearest_resistance': 101.0,
            'daily': {'daily_ready': True, 'daily_bias': 'BULL'},
            'mid': {'tf': 65, 'mid_trend': 'UP', 'ext_atr': 0.2},
            'low': {'tf': 15, 'vol_ratio': 1.2},
        }
        out, entry = radar.apply_state_file(suppressed_snap, prior)
        self.assertTrue(out['transition'])
        self.assertFalse(out['alert'], 'apply_state_file must NOT override cooldown alert=False')
        self.assertEqual(entry['time_key'], '2026-01-05 10:30:00')

        # 2) Older timestamp must be rejected (no backward state movement)
        newer_prior = {
            'US.AAPL': {'state': 'TREND_HOLD', 'time_key': '2026-01-05 11:00:00', 'close': 102.0},
        }
        older_snap = dict(suppressed_snap, time_key='2026-01-05 10:45:00', alert=True)
        out_old, entry_old = radar.apply_state_file(older_snap, newer_prior)
        self.assertTrue(out_old['stale'])
        self.assertTrue(out_old['deduped'])
        self.assertFalse(out_old['alert'])
        self.assertFalse(out_old['transition'])
        self.assertEqual(entry_old['time_key'], '2026-01-05 11:00:00')
        self.assertEqual(entry_old['state'], 'TREND_HOLD')

        # 3) Atomic save leaves no leftover temp files
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / 'state.json'
            radar.save_state_file(sp, {'US.AAPL': entry})
            self.assertTrue(sp.is_file())
            self.assertEqual(list(Path(tmp).glob('*.tmp')), [])

    def test_concurrent_once_state_file_flock_preserves_monotonic_timestamp(self):
        # P1.10: Simulate two overlapping --once invocations where the older (09:45) run
        # starts polling BEFORE the newer (10:00) run, and commits AFTER the newer run.
        import threading
        import time as _time

        def _mk_snap(code, tk, state):
            return {
                'code': code,
                'market': 'US',
                'time_key': tk,
                'close': 100.0,
                'state': state,
                'prev_state': None,
                'transition': False,
                'alert': True,
                'trigger': 'SWEEP_TURN',
                'ref_stop': 99.0,
                'nearest_support': 99.0,
                'nearest_resistance': 101.0,
                'daily': {'daily_ready': True, 'daily_bias': 'BULL'},
                'mid': {'tf': 65, 'mid_trend': 'UP', 'ext_atr': 0.2},
                'low': {'tf': 15, 'vol_ratio': 1.2},
            }

        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / 'radar_state.json'
            radar.save_state_file(
                sp, {'US.AAPL': {'state': 'PULLBACK_WAIT', 'time_key': '2026-01-05 09:30:00'}}
            )

            b_done = threading.Event()
            a_started = threading.Event()
            res_a = {}
            res_b = {}

            def _worker_a_older_slow():
                a_started.set()
                # Wait until newer Process B has already committed 10:00!
                b_done.wait(timeout=3.0)
                snaps_a, _ = radar.commit_state_snapshots(
                    sp, [_mk_snap('US.AAPL', '2026-01-05 09:45:00', 'PULLBACK_TURN')]
                )
                res_a['snap'] = snaps_a[0]

            def _worker_b_newer_fast():
                a_started.wait(timeout=3.0)
                snaps_b, _ = radar.commit_state_snapshots(
                    sp,
                    [
                        _mk_snap('US.AAPL', '2026-01-05 10:00:00', 'TREND_HOLD'),
                        _mk_snap('US.MSFT', '2026-01-05 10:00:00', 'TREND_HOLD'),
                    ],
                )
                res_b['snaps'] = snaps_b
                b_done.set()

            ta = threading.Thread(target=_worker_a_older_slow)
            tb = threading.Thread(target=_worker_b_newer_fast)
            ta.start()
            tb.start()
            ta.join(timeout=5.0)
            tb.join(timeout=5.0)

            self.assertTrue(Path(f'{sp}.lock').is_file())
            final_state = radar.load_state_file(sp)
            # Newer 10:00 MUST NOT be overwritten by older 09:45, and US.MSFT must be preserved!
            self.assertEqual(final_state['US.AAPL']['time_key'], '2026-01-05 10:00:00')
            self.assertEqual(final_state['US.AAPL']['state'], 'TREND_HOLD')
            self.assertEqual(final_state['US.MSFT']['time_key'], '2026-01-05 10:00:00')
            self.assertTrue(res_a['snap']['stale'])
            self.assertTrue(res_a['snap']['deduped'])
            self.assertFalse(res_a['snap']['alert'])

            # Also verify mutual exclusion on concurrent writes to distinct symbols (no lost update).
            in_lock = threading.Event()
            overlap_err = []

            def _writer_1():
                def _hold():
                    in_lock.set()
                    _time.sleep(0.08)
                radar.commit_state_snapshots(
                    sp, [_mk_snap('US.NVDA', '2026-01-05 10:15:00', 'TREND_HOLD')],
                    before_merge_hook=_hold,
                )

            def _writer_2():
                in_lock.wait(timeout=3.0)
                try:
                    radar.commit_state_snapshots(
                        sp, [_mk_snap('US.AMD', '2026-01-05 10:15:00', 'TREND_HOLD')]
                    )
                except Exception as exc:
                    overlap_err.append(exc)

            t1 = threading.Thread(target=_writer_1)
            t2 = threading.Thread(target=_writer_2)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            self.assertEqual(overlap_err, [])
            both = radar.load_state_file(sp)
            self.assertIn('US.NVDA', both)
            self.assertIn('US.AMD', both)
            self.assertEqual(list(Path(tmp).glob('*.tmp')), [])

    def test_opend_silences_ftconsolelog_after_futu_import(self):
        import logging
        import types

        class _DummyCtx:
            def __init__(self, host, port):
                self.subs = []
            def subscribe(self, codes, subtypes, subscribe_push=False):
                self.subs.append((tuple(codes), tuple(subtypes)))
                return 0, 'ok'
            def close(self):
                pass

        # Simulate futu resetting FTConsoleLog level to INFO during import
        class _ImportingFutuModule(types.ModuleType):
            RET_OK = 0
            OpenQuoteContext = _DummyCtx
            class SubType:
                K_5M = 'K_5M'
                K_1M = 'K_1M'
                K_DAY = 'K_DAY'

        fake_ft = _ImportingFutuModule('futu')
        orig_import = __import__

        def _hooked_import(name, *args, **kwargs):
            if name == 'futu':
                logging.getLogger('FTConsoleLog').setLevel(logging.INFO)
                return fake_ft
            return orig_import(name, *args, **kwargs)

        logging.getLogger('FTConsoleLog').setLevel(logging.INFO)
        with patch('builtins.__import__', side_effect=_hooked_import):
            ctx, ft_mod = radar._open_opend_context(['HK.00700'], '127.0.0.1', 11111)
        self.assertIs(ft_mod, fake_ft)
        self.assertEqual(logging.getLogger('FTConsoleLog').level, logging.ERROR)
        # Verify HK subscribed K_1M and K_5M ONLY (K_DAY is deferred to bounded d1_timeout worker)
        sub_types = [st for _c, sts in ctx.subs for st in sts]
        self.assertIn('K_5M', sub_types)
        self.assertIn('K_1M', sub_types)
        self.assertNotIn('K_DAY', sub_types)

    def test_r3_p14_p15_p19_p21_and_pack_compat(self):
        """Targeted regression tests for Codex Round 3 fixes (Items 1-5)."""
        import csv
        import gzip
        import time as _time

        eval_dir = Path(__file__).resolve().parents[1] / 'studies/watch_signal/code'
        if str(eval_dir) not in sys.path:
            sys.path.insert(0, str(eval_dir))
        import w36_mtf_eval as ev  # noqa: E402

        # --- Item 1 (P1.4 & entry) ---
        # 1a) Truncated 10:15 last observation & US 13:00 missing-afternoon session MUST NOT
        #     allow next-day swing entry, to_close, or intraday-to-daily fallback close!
        prof_us = radar.get_profile('US')
        mon, tue, wed, thu, fri, next_mon = _trading_days('2026-01-05', 6)
        # Mon truncated at 10:15, Tue truncated at 13:00, Wed full regular session through 16:00
        mon_trunc = [
            Bar(f'{mon} 09:45:00', 100.0, 100.5, 99.5, 100.0, 1000.0),
            Bar(f'{mon} 10:00:00', 100.0, 100.5, 99.5, 100.2, 1000.0),
            Bar(f'{mon} 10:15:00', 100.2, 100.8, 100.0, 100.5, 1000.0),
        ]
        tue_1300 = [
            Bar(f'{tue} {m // 60:02d}:{m % 60:02d}:00', 101.0, 101.5, 100.5, 101.0, 1000.0)
            for m in range(585, 781, 15)  # 09:45..13:00
        ]
        wed_full = [
            Bar(f'{wed} {m // 60:02d}:{m % 60:02d}:00', 102.0, 102.5, 101.5, 102.0, 1000.0)
            for m in range(585, 961, 15)  # 09:45..16:00
        ]
        seq_us = mon_trunc + tue_1300 + wed_full
        daily_us = [
            Bar(d, 100.0, 103.0, 99.0, 100.0 + i, 10000.0)
            for i, d in enumerate([mon, tue, wed, thu, fri])
        ]
        cal = ev._build_day_calendar(seq_us, daily_us, prof_us, 15, source_tf=1, market_calendar=[mon, tue, wed, thu, fri])
        day_end_idx, _di, cal_days, cal_to_idx, close_map, is_off, consec_ok, comp_seq = cal
        t2i = {b.time_key: i for i, b in enumerate(seq_us)}

        # Truncated Mon 10:15 last bar -> NO next-day entry!
        ev_mon_last = ev._measure_event(
            code='US.T1', state='PULLBACK_TURN', bars_seq=seq_us, sig_idx=day_end_idx[mon],
            direction=1, tf_minutes=15, cost_dec=0.0005, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=seq_us,
            path_time_to_idx=t2i, complete_path_days=comp_seq, stop_price=98.0,
            market='US', source_tf=1, path_tf=15, bars_time_to_idx=t2i, complete_seq_days=comp_seq,
        )
        self.assertFalse(ev_mon_last.has_entry)

        # US 13:00 session -> to_close is None AND last bar 13:00 does NOT trigger next-day entry!
        ev_tue_mid = ev._measure_event(
            code='US.T1', state='PULLBACK_TURN', bars_seq=seq_us, sig_idx=t2i[f'{tue} 09:45:00'],
            direction=1, tf_minutes=15, cost_dec=0.0005, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=seq_us,
            path_time_to_idx=t2i, complete_path_days=comp_seq, stop_price=99.0,
            market='US', source_tf=1, path_tf=15, bars_time_to_idx=t2i, complete_seq_days=comp_seq,
        )
        self.assertTrue(ev_tue_mid.has_entry)
        self.assertIsNone(ev_tue_mid.ret_close)
        ev_tue_last = ev._measure_event(
            code='US.T1', state='PULLBACK_TURN', bars_seq=seq_us, sig_idx=day_end_idx[tue],
            direction=1, tf_minutes=15, cost_dec=0.0005, day_end_idx=day_end_idx,
            calendar_days=cal_days, calendar_day_to_idx=cal_to_idx, day_close_map=close_map,
            calendar_is_official=is_off, consec_ok=consec_ok, path_bars=seq_us,
            path_time_to_idx=t2i, complete_path_days=comp_seq, stop_price=99.0,
            market='US', source_tf=1, path_tf=15, bars_time_to_idx=t2i, complete_seq_days=comp_seq,
        )
        self.assertFalse(ev_tue_last.has_entry)

        # US intraday-to-daily fallback (no official daily) MUST reject 13:00 bar and accept only 16:00!
        _de, _di2, fb_days, _fbi, fb_closes, fb_off, _cok, _fc = ev._build_day_calendar(
            tue_1300 + wed_full, [], prof_us, 15, source_tf=1
        )
        self.assertFalse(fb_off)
        self.assertNotIn(tue, fb_closes)
        self.assertIn(wed, fb_closes)

        # 1b) Legacy HK 1m baseline: closing-bar signal at 15:59 skips 09:30 auction row to enter 09:31!
        hk_bars = [
            Bar(f'{mon} 15:58:00', 100.0, 100.5, 99.8, 100.2, 1000.0),
            Bar(f'{mon} 15:59:00', 100.2, 100.6, 100.0, 100.4, 1000.0),
            Bar(f'{tue} 09:30:00', 100.5, 100.5, 100.5, 100.5, 500.0),   # opening auction row
            Bar(f'{tue} 09:31:00', 100.5, 101.2, 100.4, 101.0, 1000.0),  # first continuous bar
        ]
        res_hk = ev._resolve_swing_entry(
            hk_bars, 1, {mon: 1, tue: 3}, {mon: 0, tue: 1},
            first_bar_min=571, reg_close_min=959,
        )
        self.assertIsNotNone(res_hk)
        self.assertEqual(res_hk[0], 3)
        self.assertEqual(res_hk[1].time_key, f'{tue} 09:31:00')
        self.assertEqual(res_hk[2], tue)
        self.assertFalse(res_hk[3])

        # 1c) Trading calendar: isolated single-symbol intraday-only fallback rejects missing weekday
        #     (Mon -> Wed skips Tue -> +1d is None), allows Fri -> Mon weekend, while official calendar
        #     with holiday (Thu -> Mon skipping Good Friday) allows +1d!
        mon_full = [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.5, 99.5, 100.0, 1000.0)
            for m in range(585, 961, 15)
        ]
        fri_full = [
            Bar(f'{fri} {m // 60:02d}:{m % 60:02d}:00', 104.0, 104.5, 103.5, 104.0, 1000.0)
            for m in range(585, 961, 15)
        ]
        nmon_full = [
            Bar(f'{next_mon} {m // 60:02d}:{m % 60:02d}:00', 106.0, 106.5, 105.5, 106.0, 1000.0)
            for m in range(585, 961, 15)
        ]
        # Intraday-only: Mon, Wed (Tue missing!), Fri (Thu missing!), Next Mon (normal weekend)
        _de3, _di3, fb_d, fb_idx, fb_cm, fb_is_off, fb_cok, _fc3 = ev._build_day_calendar(
            mon_full + wed_full + fri_full + nmon_full, [], prof_us, 15, source_tf=1
        )
        self.assertFalse(fb_is_off)
        # Mon -> Wed skipped Tue -> +1d MUST be None!
        self.assertIsNone(ev._advance_calendar_return(mon, 1, 100.0, 1, fb_d, fb_idx, fb_cm, fb_is_off, fb_cok))
        # Fri -> Next Mon is normal weekend -> +1d MUST succeed!
        r_wknd = ev._advance_calendar_return(fri, 1, 104.0, 1, fb_d, fb_idx, fb_cm, fb_is_off, fb_cok)
        self.assertIsNotNone(r_wknd)
        self.assertAlmostEqual(r_wknd, 106.0 / 104.0 - 1.0, places=6)
        # Official market calendar with a real holiday (Fri absent for all symbols -> Thu -> Next Mon valid!)
        hol_daily = [
            Bar(thu, 102.0, 103.0, 101.0, 103.0, 10000.0),
            Bar(next_mon, 103.0, 106.0, 102.0, 106.0, 10000.0),
        ]
        _de4, _di4, off_d, off_idx, off_cm, off_is_off, off_cok, _fc4 = ev._build_day_calendar(
            nmon_full, hol_daily, prof_us, 15, source_tf=1, market_calendar=[thu, next_mon]
        )
        self.assertTrue(off_is_off)
        r_hol = ev._advance_calendar_return(thu, 1, 103.0, 1, off_d, off_idx, off_cm, off_is_off, off_cok)
        self.assertIsNotNone(r_hol)
        self.assertAlmostEqual(r_hol, 106.0 / 103.0 - 1.0, places=6)

        # --- Item 2 (P1.5 _simulate_2r_1r) ---
        # 2a) Target hits at 09:46 BEFORE a missing afternoon (session ends 09:47) -> MUST return +2R immediately!
        cal2 = {mon: 0, tue: 1}
        hit_early_bars = [
            Bar(f'{mon} 09:45:00', 99.8, 100.2, 99.7, 100.0, 1000.0),
            Bar(f'{mon} 09:46:00', 100.2, 104.5, 100.1, 104.2, 1000.0),  # hits +2R (104.0)
            # Afternoon missing + gap to 10:30 after resolution!
            Bar(f'{mon} 10:30:00', 95.0, 95.5, 94.0, 94.5, 1000.0),
        ]
        r_hit, cens_hit = ev._simulate_2r_1r(
            hit_early_bars, 0, mon, 100.0, 98.0, 0.0005, cal2, set(),
            market='US', path_tf=1, path_source_tf=1,
        )
        self.assertFalse(cens_hit)
        self.assertAlmostEqual(r_hit, 2.0 - (0.0005 * 100.0 / 2.0), places=6)

        # 2b) Still open across US 13:00 missing afternoon -> Tue 09:31 MUST immediately censor!
        miss_pm_bars = [
            Bar(f'{mon} {m // 60:02d}:{m % 60:02d}:00', 100.0, 100.3, 99.7, 100.0, 1000.0)
            for m in range(571, 781)  # 09:31..13:00 (afternoon missing!)
        ] + [
            Bar(f'{tue} 09:31:00', 100.0, 100.4, 99.8, 100.2, 1000.0),
        ]
        r_pm, cens_pm = ev._simulate_2r_1r(
            miss_pm_bars, 0, mon, 100.0, 98.0, 0.0005, cal2, {mon, tue},
            market='US', path_tf=1, path_source_tf=1,
        )
        self.assertIsNone(r_pm)
        self.assertTrue(cens_pm)

        # --- Item 3 (P1.9 OpenD K_DAY subscribe inside d1_timeout + Tencent qfqday fail-closed) ---
        us_m1 = _gen_session_1m_bars('US', [mon, tue], base_price=100.0)
        us_m5 = radar.resample_bars(us_m1, 'US', 5, source_tf=1)

        class _FakeFrame2:
            def __init__(self, bars):
                self.columns = ('time_key', 'open', 'high', 'low', 'close', 'volume')
                self._d = {
                    'time_key': [b.time_key for b in bars],
                    'open': [b.open for b in bars],
                    'high': [b.high for b in bars],
                    'low': [b.low for b in bars],
                    'close': [b.close for b in bars],
                    'volume': [b.volume for b in bars],
                }
            def __len__(self):
                return len(self._d['time_key'])
            def __getitem__(self, k):
                return self._d[k]

        class _FakeFutuSub:
            RET_OK = 0
            class SubType:
                K_5M = 'K_5M'
                K_1M = 'K_1M'
                K_DAY = 'K_DAY'
            class KLType:
                K_5M = 'K_5M'
                K_1M = 'K_1M'
                K_DAY = 'K_DAY'
            class AuType:
                QFQ = 'QFQ'

        class _SlowDaySubCtx:
            def __init__(self):
                self.k5_fetched = False
                self.day_sub_called = False
            def subscribe(self, codes, subtypes, subscribe_push=False):
                if 'K_DAY' in subtypes:
                    self.day_sub_called = True
                    _time.sleep(2.5)  # hung K_DAY subscription!
                return 0, 'ok'
            def get_cur_kline(self, code, num, ktype, autype):
                if ktype == 'K_5M':
                    self.k5_fetched = True
                    return 0, _FakeFrame2(us_m5)
                return 0, _FakeFrame2([])

        slow_ctx = _SlowDaySubCtx()
        warns_od = []
        t0 = _time.monotonic()
        d_od, k5_od, _k1_od = radar.fetch_opend_inputs(
            slow_ctx, _FakeFutuSub, 'US.AAPL', prof_us,
            now_local=radar.datetime(2026, 2, 1, 17, 0, tzinfo=radar.ET),
            warnings=warns_od, d1_timeout=0.15,
        )
        self.assertLess(_time.monotonic() - t0, 1.0)
        self.assertTrue(slow_ctx.k5_fetched)
        self.assertTrue(slow_ctx.day_sub_called)
        self.assertGreater(len(k5_od), 0)
        self.assertEqual(d_od, [])
        self.assertTrue(any('d1_fetch_failed:TimeoutError' in w for w in warns_od))

        # Tencent qfqday-only with lone prior 15:00 bar -> daily_bars=[] -> daily_ready=False + warning!
        class _Resp2:
            def __init__(self, body):
                self._body = body
            def read(self, _n=-1):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        qfq_only_day = json.dumps({'data': {'sh600519': {
            'qfqday': [[f'2026-01-{d:02d}', '50.0', '51.0', '52.0', '49.0', '1000'] for d in range(1, 25)]
        }}}).encode('utf-8')
        lone_m60 = json.dumps({'data': {'sh600519': {
            'm60': [
                ['202601241500', '54.5', '55.0', '55.5', '54.0', '1000'],  # lone 15:00 bar!
                ['202601251030', '55.0', '55.5', '56.0', '54.5', '1000'],
            ]
        }}}).encode('utf-8')
        lone_m15 = json.dumps({'data': {'sh600519': {
            'm15': [
                ['202601241500', '54.5', '55.0', '55.5', '54.0', '1000'],
                ['202601250945', '55.0', '55.5', '56.0', '54.5', '1000'],
            ]
        }}}).encode('utf-8')

        def _fake_urlopen_qfq(req, timeout=12):
            u = req.full_url
            if 'fqkline' in u:
                return _Resp2(qfq_only_day)
            if 'm60' in u:
                return _Resp2(lone_m60)
            return _Resp2(lone_m15)

        warns_tx = []
        with patch('urllib.request.urlopen', side_effect=_fake_urlopen_qfq):
            d_tx, _m60_tx, _m15_tx = radar.fetch_tencent_inputs(
                'SH.600519',
                now_local=radar.datetime(2026, 1, 25, 11, 0, tzinfo=radar.CST),
                warnings=warns_tx,
            )
        self.assertEqual(d_tx, [])
        self.assertIn('d1_qfq_unaligned_session_incomplete', warns_tx)
        self.assertFalse(radar.compute_daily_context(d_tx, '2026-01-25')['daily_ready'])

        # --- Item 4 (P2.1 fractional-second timestamps rejected in CSV & index loaders) ---
        with tempfile.TemporaryDirectory() as tmp:
            idx_csv = Path(tmp) / 'index.csv'
            with idx_csv.open('w', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                w.writerow(['US.SPY', f'{mon} 09:31:00', '500', '501', '499', '500.5', '1000'])
                w.writerow(['US.SPY', f'{mon} 09:31:00.500', '500', '505', '499', '505.0', '1000'])
                w.writerow(['US.SPY', f'{mon} 09:32:00.250Z', '500', '506', '499', '506.0', '1000'])
                w.writerow(['US.SPY', f'{mon} 09:32:00', '500.5', '502', '500', '501.0', '1000'])
            loaded_bars = ev._load_single_csv(idx_csv, daily=False)
            self.assertEqual([b.time_key for b in loaded_bars], [f'{mon} 09:31:00', f'{mon} 09:32:00'])
            ictx = ev._load_index_context(idx_csv, 'US', 'US.SPY')
            self.assertIsNotNone(ictx)
            # At 09:31:00, must return 500.5/500 - 1 (NOT contaminated by 09:31:00.500 = 505.0!)
            self.assertAlmostEqual(ictx.intraday_return_at(mon, f'{mon} 09:31:00'), 500.5 / 500.0 - 1.0, places=6)

            # --- Item 5 (Pack compatibility: conflict check + CN max_symbols early stop) ---
            pack_dir = Path(tmp) / 'pack'
            pack_dir.mkdir()
            for bad_flag in (
                ['--bars-dir', tmp],
                ['--bars-file', str(idx_csv)],
                ['--daily-dir', tmp],
                ['--daily-file', str(idx_csv)],
            ):
                with patch.object(sys, 'stderr', io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        ev.main(['--market', 'us', '--pack-dir', str(pack_dir), *bad_flag, '--out', str(Path(tmp) / 'o.json')])
                self.assertEqual(cm.exception.code, 2)

            # CN loader filters max_symbols BEFORE reading/buffering remaining 60m symbols!
            cn15 = Path(tmp) / 'bars_15m.csv.gz'
            cn60 = Path(tmp) / 'bars_60m.csv.gz'
            with gzip.open(cn15, 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                w.writerow(['SH.600519', f'{mon} 09:45:00', '10', '11', '9', '10.5', '100'])
                w.writerow(['SH.601318', f'{mon} 09:45:00', '20', '21', '19', '20.5', '100'])
            with gzip.open(cn60, 'wt', encoding='utf-8', newline='') as fh:
                w = csv.writer(fh)
                w.writerow(['code', 'time_key', 'open', 'high', 'low', 'close', 'volume'])
                w.writerow(['SH.600519', f'{mon} 10:30:00', '10', '11', '9', '10.5', '100'])
                w.writerow(['SH.601318', f'{mon} 10:30:00', '20', '21', '19', '20.5', '100'])
                # Non-contiguous duplicate of SH.601318 later in file: would raise ValueError
                # ONLY if _iter_multi_symbol_cn_files failed to break after max_symbols=1!
                w.writerow(['SZ.000001', f'{mon} 10:30:00', '30', '31', '29', '30.5', '100'])
                w.writerow(['SH.601318', f'{mon} 11:30:00', '20', '21', '19', '20.5', '100'])
            cn_got = list(ev._iter_multi_symbol_cn_files(cn15, cn60, 'SH.000300', None, max_symbols=1))
            self.assertEqual([c for c, _m15, _m60 in cn_got], ['SH.600519'])


if __name__ == '__main__':
    unittest.main()
