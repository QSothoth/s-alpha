#!/usr/bin/env python3
"""Unit & Stress Tests for Verify v2 (V2-G0 .. V2-G7 + Mechanical Guards)."""
from __future__ import annotations

import datetime
from pathlib import Path
import random
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
CODE_DIR = ROOT / 'studies' / 'watch_signal' / 'code'
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

import signal_verify_v2 as v2  # noqa: E402


def _make_synthetic_market(
    n_days: int = 80,
    n_symbols: int = 12,
    seed: int = 42,
) -> tuple[list[str], dict[str, list[v2.DailyBarV2]]]:
    rng = random.Random(seed)
    start = datetime.date(2026, 1, 2)
    days = []
    cur = start
    while len(days) < n_days:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur += datetime.timedelta(days=1)

    bars: dict[str, list[v2.DailyBarV2]] = {}
    for s in range(n_symbols):
        sym = f'HK.{1000 + s:05d}'
        px = 100.0
        s_bars: list[v2.DailyBarV2] = []
        for d in days:
            ret = rng.gauss(0.0, 0.015)
            op = px
            cl = max(1.0, op * (1.0 + ret))
            hi = max(op, cl) * (1.0 + abs(rng.gauss(0.0, 0.008)))
            lo = min(op, cl) * (1.0 - abs(rng.gauss(0.0, 0.008)))
            atr = px * 0.02
            s_bars.append(v2.DailyBarV2(day=d, open=op, high=hi, low=lo, close=cl, atr14_prev=atr))
            px = cl
        bars[sym] = s_bars
    return days, bars


class TestVerifyV2Guards(unittest.TestCase):
    def test_v2_g0_random_noise_rejected(self) -> None:
        """Pure random signals on a zero-drift market MUST be REJECTED."""
        days, bars = _make_synthetic_market(n_days=90, n_symbols=12, seed=101)
        rng = random.Random(202)
        syms = sorted(bars.keys())
        events = []
        for d in days[5:-5]:
            for sym in rng.sample(syms, 2):
                events.append(v2.SignalEventV2(
                    day=d, symbol=sym, side=rng.choice((-1, 1)),
                    score=rng.uniform(50.0, 90.0), tier='STRONG',
                ))
        rep = v2.evaluate_verify_v2(
            events, bars, market='HK', n_trials=1,
            causality_audit={'status': 'PASS', 'detail': 'synthetic'},
            is_oos=True, permutation_runs=200, seed=7,
        )
        self.assertEqual(rep['verdict'], 'REJECT', f'Random noise should be REJECTED, got {rep}')

    def test_v2_g0_fake_high_winrate_trap_rejected(self) -> None:
        """Small-win / rare-crash trap (80% tiny wins, 20% huge loss) MUST be REJECTED."""
        # Build bars where 4 out of 5 days drift +0.3% (TIME exit tiny win), 1 out of 5 crashes -6% (SL hit)
        days = [f'2026-01-{i+1:02d}' for i in range(60)]
        bars: dict[str, list[v2.DailyBarV2]] = {}
        events: list[v2.SignalEventV2] = []
        for s in range(6):
            sym = f'HK.{2000 + s:05d}'
            s_bars = []
            for idx, d in enumerate(days):
                # Every 5th entry crashes hard
                if idx % 5 == 4:
                    s_bars.append(v2.DailyBarV2(day=d, open=100.0, high=100.2, low=90.0, close=92.0, atr14_prev=2.0))
                else:
                    s_bars.append(v2.DailyBarV2(day=d, open=100.0, high=100.4, low=99.8, close=100.25, atr14_prev=2.0))
            bars[sym] = s_bars
        for idx in range(0, 50, 1):
            d = days[idx]
            events.append(v2.SignalEventV2(
                day=d, symbol=f'HK.{2000 + (idx % 6):05d}', side=1, score=80.0, tier='STRONG',
            ))
        rep = v2.evaluate_verify_v2(
            events, bars, market='HK', n_trials=1,
            causality_audit={'status': 'PASS', 'detail': 'synthetic'},
            is_oos=True, permutation_runs=100, seed=9,
        )
        self.assertEqual(rep['verdict'], 'REJECT')
        self.assertEqual(rep['gates']['V2-G5_triple_barrier']['status'], 'FAIL')

    def test_v2_g0_genuine_edge_accepted(self) -> None:
        """Implanted genuine directional edge across symbols and halves MUST be ACCEPTED."""
        days, bars = _make_synthetic_market(n_days=80, n_symbols=15, seed=303)
        syms = sorted(bars.keys())
        events: list[v2.SignalEventV2] = []
        # Create a signal that picks the genuinely best-performing next-day stocks ~75% of the time
        rng = random.Random(404)
        for i in range(5, len(days) - 5):
            d = days[i]
            # Rank symbols by next-3-day return to simulate an informative oracle with noise
            scored = []
            for sym in syms:
                b_next = bars[sym][i + 1]
                b_end = bars[sym][i + 3]
                r = b_end.close / b_next.open - 1.0
                noisy = r + rng.gauss(0.0, 0.015)
                scored.append((noisy, sym))
            scored.sort(reverse=True)
            top_sym = scored[0][1]
            bot_sym = scored[-1][1]
            events.append(v2.SignalEventV2(day=d, symbol=top_sym, side=1, score=90.0, tier='STRONG', is_expiry_eve=(i % 5 == 0)))
            events.append(v2.SignalEventV2(day=d, symbol=bot_sym, side=-1, score=85.0, tier='STRONG', is_high_iv=(i % 3 == 0)))

        rep = v2.evaluate_verify_v2(
            events, bars, market='HK', n_trials=3,
            causality_audit={'status': 'PASS', 'detail': 'synthetic'},
            is_oos=True, permutation_runs=200, seed=11,
        )
        self.assertEqual(rep['verdict'], 'ACCEPT', f'Genuine edge should ACCEPT, got {rep}')

    def test_v2_g1_static_ast_lint_catches_lookahead_and_blind_leak(self) -> None:
        bad_code = """
def train_signal_model(df, split):
    fut = df['close'].shift(-1)
    cut = split.blind_start
    mode = 'blind'
    return fut, cut, mode
"""
        viols = v2.lint_source_for_leakage(bad_code, filename='bad_opt.py')
        self.assertGreaterEqual(len(viols), 3)
        self.assertTrue(any('[V2-L1]' in msg for msg in viols))
        self.assertTrue(any('[V2-L2]' in msg for msg in viols))

        good_code = """
def train_signal_model(df, split):
    lag = df['close'].shift(1)
    cut = split.train_end
    return lag, cut
"""
        self.assertEqual(v2.lint_source_for_leakage(good_code, filename='good_opt.py'), [])

    def test_v2_g1_prefix_causality_catches_leak(self) -> None:
        full = [
            v2.SignalEventV2(day='2026-05-01', symbol='HK.00700', side=1, score=80.0),
            v2.SignalEventV2(day='2026-05-04', symbol='HK.00700', side=1, score=85.0),
        ]
        # Causal function reproduces prefix exactly
        ok = v2.audit_prefix_causality(lambda cut: [e for e in full if e.day <= cut], full, ['2026-05-01', '2026-05-04'])
        self.assertEqual(ok['status'], 'PASS')

        # Leaky function changes score when future is truncated
        leaky = v2.audit_prefix_causality(
            lambda cut: [v2.SignalEventV2(day='2026-05-01', symbol='HK.00700', side=1, score=75.0)],
            full,
            ['2026-05-01'],
        )
        self.assertEqual(leaky['status'], 'FAIL')

    def test_v2_g2_split_lock_and_blind_one_shot(self) -> None:
        sp = v2.SplitSpec(
            train_start='2025-06-01', train_end='2026-04-30',
            val_start='2026-05-01', val_end='2026-07-31',
            blind_start='2026-08-01', blind_end='2026-09-30',
        )
        # Valid train dates pass
        sp.assert_no_blind_access('train', ['2025-06-02', '2026-04-30'])
        # Leaking even 1 blind date raises SplitLeakageError
        with self.assertRaises(v2.SplitLeakageError):
            sp.assert_no_blind_access('train', ['2026-04-30', '2026-08-01'])

        with tempfile.TemporaryDirectory() as td:
            lock_p = Path(td) / 'blind_lock.json'
            v2.assert_blind_one_shot(lock_p, sp.split_hash())
            v2.write_blind_lock(lock_p, sp.split_hash(), {'verdict': 'ACCEPT'})
            with self.assertRaises(v2.SplitLeakageError):
                v2.assert_blind_one_shot(lock_p, sp.split_hash())

    def test_v2_g3_trial_ledger_inflates_z(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / 'trial_ledger.jsonl'
            c1 = v2.record_trial(lp, run_id='r1', stage='train', split_hash='abc', n_candidates_tested=5, description='init')
            c2 = v2.record_trial(lp, run_id='r2', stage='train', split_hash='abc', n_candidates_tested=15, description='round2')
            self.assertEqual(c1, 5)
            self.assertEqual(c2, 20)
            self.assertGreater(v2.adjusted_wilson_z(c2), v2.adjusted_wilson_z(1))

    def test_v2_g4_daily_top_k_cap_and_strong_only(self) -> None:
        evs = [
            v2.SignalEventV2(day='2026-06-01', symbol=f'HK.{i:05d}', side=1, score=float(100 - i), tier='STRONG')
            for i in range(1, 8)
        ]
        evs.append(v2.SignalEventV2(day='2026-06-01', symbol='HK.09999', side=1, score=999.0, tier='WATCH'))
        kept = v2.select_daily_top_k(evs, max_daily=v2.MAX_DAILY_SIGNALS, only_strong=True)
        self.assertEqual(len(kept), v2.MAX_DAILY_SIGNALS)
        self.assertEqual([e.symbol for e in kept], ['HK.00001', 'HK.00002', 'HK.00003'])

    def test_shadow_snapshot_immutable_and_decay_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / 'shadow'
            ev = v2.SignalEventV2(day='2026-11-27', symbol='HK.00700', side=1, score=88.0, tier='STRONG', reason='test')
            p = v2.write_shadow_snapshot(sdir, '2026-11-27', [ev])
            self.assertTrue(p.is_file())
            with self.assertRaises(v2.SplitLeakageError):
                v2.write_shadow_snapshot(sdir, '2026-11-27', [ev])

        # Build 25 decayed outcomes (all losing) -> must trigger DOWNGRADE_WATCH_ONLY + notify_user
        outs = [
            v2.BarrierOutcome(
                event=v2.SignalEventV2(day=f'2026-10-{i+1:02d}', symbol='HK.00700', side=1, score=80.0),
                entry_day=f'2026-10-{i+1:02d}', entry_ts=f'2026-10-{i+1:02d} 09:30:00', entry_price=100.0,
                exit_day=f'2026-10-{i+2:02d}', exit_ts=f'2026-10-{i+2:02d} 16:00:00', exit_price=97.0,
                hit='SL', gross_ret=-0.03, net_ret=-0.0312, max_adverse_ret=-0.03,
            )
            for i in range(25)
        ]
        dec = v2.check_live_decay(outs)
        self.assertEqual(dec['status'], 'DECAYED')
        self.assertEqual(dec['action'], 'DOWNGRADE_WATCH_ONLY')
        self.assertTrue(dec['notify_user'])

    def test_v21_data_availability_lag_blocks_early_option_use(self) -> None:
        # HKEX EOD option published at 20:00 on 2026-06-01 CANNOT be used at 14:00 on 2026-06-01
        bad = [v2.SignalEventV2(
            day='2026-06-01', time_key='2026-06-01 14:00:00',
            data_ready_ts='2026-06-01 20:00:00', symbol='HK.00700', side=1, score=80.0,
        )]
        with self.assertRaises(v2.CausalityViolationError):
            v2.assert_data_availability(bad)
        # Valid next morning at 09:45
        good = [v2.SignalEventV2(
            day='2026-06-02', time_key='2026-06-02 09:45:00',
            data_ready_ts='2026-06-01 20:00:00', symbol='HK.00700', side=1, score=80.0,
        )]
        v2.assert_data_availability(good)

    def test_v21_intraday_session_buffer_zero_vol_gap_and_human_latency(self) -> None:
        # Build 1m bars on 2026-06-02 morning session 09:45..10:05
        m_bars = [
            v2.MinuteBarV2('2026-06-02 09:45:00', 100.0, 100.2, 99.9, 100.0, 1000.0, 2.0),
            # 09:46: immediate entry at 100.1 -> jumps to 103.5 at 09:47 (great for bot!)
            v2.MinuteBarV2('2026-06-02 09:46:00', 100.1, 100.5, 100.0, 100.4, 1200.0, 2.0),
            v2.MinuteBarV2('2026-06-02 09:47:00', 100.4, 103.5, 100.3, 103.2, 2000.0, 2.0),
            # 09:48 (+2m human entry!): enters at 103.3, then crashes back to 99.0 (SL hit for human!)
            v2.MinuteBarV2('2026-06-02 09:48:00', 103.3, 103.4, 99.0, 99.2, 1500.0, 2.0),
            v2.MinuteBarV2('2026-06-02 09:49:00', 99.2, 99.5, 98.5, 98.8, 1000.0, 2.0),
        ]
        ev = v2.SignalEventV2(
            day='2026-06-02', time_key='2026-06-02 09:45:00',
            signal_close=100.0, symbol='HK.00700', side=1, score=90.0,
        )
        out = v2.evaluate_intraday_triple_barrier(ev, m_bars, market='HK', cost_bp=12.0)
        self.assertIsNotNone(out)
        assert out is not None
        self.assertEqual(out.hit, 'TP')        # Bot catches the +3% spike
        self.assertGreater(out.net_ret, 0.02)
        self.assertIsNotNone(out.human_net_ret)
        assert out.human_net_ret is not None
        self.assertLess(out.human_net_ret, -0.02)  # Human entering 2m later hits SL!

        # Near lunch break (11:50 < 15m before 12:00) MUST be UNFILLABLE
        lunch_ev = v2.SignalEventV2(
            day='2026-06-02', time_key='2026-06-02 11:50:00',
            signal_close=100.0, symbol='HK.00700', side=1, score=90.0,
        )
        out_lunch = v2.evaluate_intraday_triple_barrier(lunch_ev, m_bars, market='HK', cost_bp=12.0)
        self.assertIsNotNone(out_lunch)
        assert out_lunch is not None
        self.assertEqual(out_lunch.hit, 'UNFILLABLE')
        self.assertEqual(out_lunch.unfillable_reason, 'session_end_buffer_or_closed')

    def test_v21_deoverlap_suppresses_same_symbol_overlapping_trades(self) -> None:
        o1 = v2.BarrierOutcome(
            event=v2.SignalEventV2(day='2026-06-01', symbol='HK.00700', side=1, score=85.0),
            entry_day='2026-06-02', entry_ts='2026-06-02 09:30:00', entry_price=100.0,
            exit_day='2026-06-04', exit_ts='2026-06-04 16:00:00', exit_price=103.0,
            hit='TP', gross_ret=0.03, net_ret=0.0288, max_adverse_ret=-0.005,
        )
        o2_overlap = v2.BarrierOutcome(
            event=v2.SignalEventV2(day='2026-06-02', symbol='HK.00700', side=1, score=88.0),
            entry_day='2026-06-03', entry_ts='2026-06-03 09:30:00', entry_price=101.0,
            exit_day='2026-06-05', exit_ts='2026-06-05 16:00:00', exit_price=104.0,
            hit='TP', gross_ret=0.03, net_ret=0.0288, max_adverse_ret=-0.005,
        )
        o3_after = v2.BarrierOutcome(
            event=v2.SignalEventV2(day='2026-06-05', symbol='HK.00700', side=1, score=82.0),
            entry_day='2026-06-08', entry_ts='2026-06-08 09:30:00', entry_price=102.0,
            exit_day='2026-06-10', exit_ts='2026-06-10 16:00:00', exit_price=105.0,
            hit='TP', gross_ret=0.03, net_ret=0.0288, max_adverse_ret=-0.005,
        )
        kept = v2._deoverlap_outcomes([o1, o2_overlap, o3_after])
        self.assertEqual([o.entry_day for o in kept], ['2026-06-02', '2026-06-08'])

    def test_v21_ast_lint_catches_forward_bar_index_in_feature_fn(self) -> None:
        bad_feat = """
def compute_features_hk(bars, i):
    a = bars[i + 1].close
    b = bars[1 + i].close
    return a - b
def search_best_params(df, split):
    x = df.shift(periods=-1)
    return x, split.blind_start
"""
        viols = v2.lint_source_for_leakage(bad_feat, filename='bad_feat.py')
        self.assertTrue(any('[V2-L1]' in msg for msg in viols))
        self.assertTrue(any('[V2-L2]' in msg for msg in viols))
        self.assertTrue(any('[V2-L3]' in msg for msg in viols))

    def test_v21_adversary_regressions(self) -> None:
        # Reg 1: Empty bars_by_symbol pool MUST NOT auto-pass permutation test
        days, bars = _make_synthetic_market(n_days=40, n_symbols=4, seed=77)
        evs = [v2.SignalEventV2(day=days[i], symbol='HK.01000', side=1, score=80.0) for i in range(5, 25)]
        rep_empty = v2.evaluate_verify_v2(
            evs, {}, market='HK', causality_audit={'status': 'PASS', 'detail': 'ok'},
            is_oos=True, permutation_runs=100,
        )
        self.assertEqual(rep_empty['gates']['V2-G6_permutation']['status'], 'FAIL')

        # Reg 2: SplitLock blocks arbitrary non-blind stage names (e.g. 'tune_v2')
        with self.assertRaises(v2.SplitLeakageError):
            v2.HK_V21_SPLIT.assert_no_blind_access('tune_v2', ['2026-06-01'])

        # Reg 3: write_blind_lock refuses overwriting an existing lock
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / 'blind.json'
            v2.write_blind_lock(lp, 'hash123', {'verdict': 'REJECT'})
            with self.assertRaises(v2.SplitLeakageError):
                v2.write_blind_lock(lp, 'hash123', {'verdict': 'ACCEPT'})

        # Reg 4: Intraday halt (>2m gap after signal) MUST be UNFILLABLE
        halted_bars = [
            v2.MinuteBarV2('2026-06-02 09:45:00', 100.0, 100.1, 99.9, 100.0, 1000.0, 2.0),
            v2.MinuteBarV2('2026-06-02 10:15:00', 100.0, 104.0, 100.0, 103.5, 1000.0, 2.0),
        ]
        ev_halt = v2.SignalEventV2(day='2026-06-02', time_key='2026-06-02 09:45:00', symbol='HK.00700', side=1, score=90.0)
        out_h = v2.evaluate_intraday_triple_barrier(ev_halt, halted_bars, market='HK', cost_bp=12.0)
        self.assertIsNotNone(out_h)
        assert out_h is not None
        self.assertEqual(out_h.hit, 'UNFILLABLE')


if __name__ == '__main__':
    unittest.main()
