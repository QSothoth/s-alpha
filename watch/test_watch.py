#!/usr/bin/env python3
"""Unified behavioral tests for watch/ (feeds, radar, legacy 1m, registry, market_watch)."""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from watch import feeds, market_watch as mw, mtf_radar as radar, registry as reg, smc_watch as smc


def _make_hk_1m_day(day: str, start_px: float = 100.0, step: float = 0.05) -> list[feeds.Bar]:
    bars: list[feeds.Bar] = []
    px = start_px
    for s, e in ((571, 720), (781, 959)):
        for m in range(s, e + 1):
            nxt = round(px + step, 4)
            bars.append(feeds.Bar(f"{day} {m // 60:02d}:{m % 60:02d}:00", px, max(px, nxt) + 0.1, min(px, nxt) - 0.1, nxt, 10000.0))
            px = nxt
    return bars


def _make_daily(n: int = 30, start_px: float = 95.0, step: float = 0.4) -> list[feeds.Bar]:
    bars: list[feeds.Bar] = []
    px = start_px
    for i in range(n):
        d = f"2026-10-{i + 1:02d}" if i < 28 else f"2026-11-{i - 27:02d}"
        nxt = round(px + step, 4)
        bars.append(feeds.Bar(d, px, nxt + 0.5, px - 0.5, nxt, 1_000_000.0))
        px = nxt
    return bars


class TestFeedsAndResampling(unittest.TestCase):
    def test_symbol_normalization_and_market_inference(self) -> None:
        self.assertEqual(feeds.canonical_code("600519"), "SH.600519")
        self.assertEqual(feeds.canonical_code("sz300795"), "SZ.300795")
        self.assertEqual(feeds.canonical_code("hk.00700"), "HK.00700")
        self.assertEqual(feeds.infer_market("SH.600519"), "CN")
        self.assertEqual(feeds.infer_market("US.AAPL"), "US")
        self.assertEqual(feeds.infer_market("HK.02513"), "HK")
        with self.assertRaises(ValueError):
            feeds.infer_market("UNKNOWN")

    def test_hk_resampler_excludes_auctions_and_incomplete_buckets(self) -> None:
        day = "2026-11-10"
        bars = [feeds.Bar(f"{day} 09:30:00", 100, 100, 100, 100, 50000)]
        bars.extend(_make_hk_1m_day(day))
        bars.append(feeds.Bar(f"{day} 16:00:00", 200, 200, 200, 200, 99999))
        m15 = feeds.resample_bars(bars, "HK", 15, source_tf=1)
        self.assertEqual(m15[0].time_key, f"{day} 09:45:00")
        self.assertEqual(m15[-1].time_key, f"{day} 15:59:00")
        self.assertLess(m15[-1].close, 190.0)  # 16:00 auction excluded
        with self.assertRaises(ValueError):
            feeds.validate_timeframe_pair(15, 65)

    def test_hk_live_merge_guard_keeps_5m_when_1m_is_truncated(self) -> None:
        day = "2026-11-10"
        prof = feeds.get_profile("HK")
        m1 = _make_hk_1m_day(day)
        k5m = feeds.resample_bars(m1, "HK", 5, source_tf=1)
        # Truncated 1m with only 5 bars must NOT overwrite full 5m session
        _, low = feeds.build_hk_live_bars(k5m, m1[:5], prof)
        self.assertEqual(len(low), len(feeds.resample_bars(k5m, "HK", 15, source_tf=5)))

    def test_align_daily_price_basis_fail_closed_on_incomplete_session(self) -> None:
        d1 = [feeds.Bar("2026-11-09", 10, 11, 9, 10, 1000)]
        incomplete_60m = [feeds.Bar("2026-11-09 10:30:00", 20, 21, 19, 20, 1000)]
        self.assertEqual(feeds.align_daily_price_basis(d1, incomplete_60m, current_day="2026-11-10", fail_closed=True), [])
        complete_60m = [
            feeds.Bar("2026-11-09 10:30:00", 20, 21, 19, 20, 1000),
            feeds.Bar("2026-11-09 11:30:00", 20, 21, 19, 20, 1000),
            feeds.Bar("2026-11-09 14:00:00", 20, 21, 19, 20, 1000),
            feeds.Bar("2026-11-09 15:00:00", 20, 21, 19, 20, 1000),
        ]
        aligned = feeds.align_daily_price_basis(d1, complete_60m, current_day="2026-11-10", fail_closed=True)
        self.assertEqual(len(aligned), 1)
        self.assertAlmostEqual(aligned[0].close, 20.0)


class TestRadarAndLegacy1m(unittest.TestCase):
    def test_mtf_radar_causality_prefix_invariance(self) -> None:
        d1 = _make_daily(30)
        m1 = _make_hk_1m_day("2026-11-05", 105.0, 0.02) + _make_hk_1m_day("2026-11-06", 110.0, -0.04)
        full = radar.replay_series(raw_bars=m1, daily_bars=d1, market="HK", code="HK.00700", source_tf=1)
        self.assertGreater(len(full), 15)
        cut = full[12]["time_key"]
        prefix = radar.replay_series(raw_bars=m1, daily_bars=d1, market="HK", code="HK.00700", source_tf=1, as_of=cut)
        self.assertEqual(prefix[-1], full[12])

    def test_mtf_radar_state_file_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "state.json"
            s1 = {
                "code": "HK.02513", "state": "BREAKDOWN_RISK", "time_key": "2026-12-01 11:45:00",
                "close": 340.0, "trigger": "BELOW_HTF_LOW", "transition": True, "alert": True,
                "nearest_support": 330.0, "nearest_resistance": 350.0, "ref_stop": 360.0,
                "daily": {"daily_ready": False, "daily_bias": "NEUTRAL"},
                "mid": {"tf": 30, "mid_trend": "RANGE", "ext_atr": None},
                "low": {"tf": 15, "vol_ratio": None},
            }
            out1 = radar.commit_state_snapshots(sf, [s1])
            self.assertTrue(out1[0]["alert"])
            out2 = radar.commit_state_snapshots(sf, [s1])
            self.assertFalse(out2[0]["alert"])
            self.assertFalse(out2[0]["transition"])

    def test_legacy_smc_marks_and_ticks_and_grade(self) -> None:
        self.assertEqual(smc.hk_tick(8.0, "2025-01-10"), 0.01)
        self.assertEqual(smc.hk_tick(8.0, "2026-08-03"), 0.005)
        self.assertEqual(smc.hk_tick(30.0, "2025-08-04"), 0.02)
        self.assertEqual(smc.us_tick(150.0), 0.01)
        self.assertEqual(smc.a_tick(12.0), 0.01)
        self.assertIsNone(smc.signal_grade("BUY", None, 0.01, 0.02, 0.01, 0.02))
        self.assertIn(smc.signal_grade("BUY", 2.0, 0.02, 0.02, 0.03, 0.03), (4, 5))
        bars = [(b.time_key, b.open, b.high, b.low, b.close, b.volume) for b in _make_hk_1m_day("2026-11-10", 50.0, 0.08)]
        ms, last = smc.marks(bars, tick=smc.hk_tick)
        self.assertTrue(all(m["i"] >= smc.WARMUP_BARS for m in ms))
        self.assertIsNotNone(last)


class TestRegistryAndUnifiedMarketWatch(unittest.TestCase):
    def test_registry_loads_approved_hk_and_preserves_us_cn_unverified_radars(self) -> None:
        entries = reg.load_registry()
        hk_active, _ = reg.filter_active_expr_entries(entries, "HK")
        us_active, _ = reg.filter_active_expr_entries(entries, "US")
        cn_active, _ = reg.filter_active_expr_entries(entries, "CN")
        self.assertEqual(len(hk_active), 4)
        self.assertEqual(len(us_active), 0)
        self.assertEqual(len(cn_active), 0)
        radars = [e for e in entries if e.kind == "builtin_mtf_radar"]
        self.assertEqual(len(radars), 1)
        self.assertEqual(radars[0].gate_status, "unverified_radar")
        for mkt in ("HK", "US", "CN"):
            self.assertTrue(radars[0].applies_to(mkt))
        # Every approved HK expr signal must have a non-empty auto-extracted T-1 precheck
        for e in hk_active:
            self.assertTrue(e.t1_precheck_expr, f"missing t1 precheck for {e.signal_id}")

    def test_blind_failed_and_missing_sources_strictly_blocked(self) -> None:
        entries = [
            reg.FactorEntry(
                signal_id="failed_sig", name="Failed", markets=("HK",), kind="expr",
                gate_status="blind_failed", grade=5, sources=("intraday_bars",),
            ),
            reg.FactorEntry(
                signal_id="opt_sig", name="Opt", markets=("HK",), kind="expr",
                gate_status="approved", grade=5, sources=("hkex_options", "intraday_bars"),
                spec_dict={
                    "signal_id": "opt_sig", "name": "Opt", "description": "Opt",
                    "sources": ["hkex_options", "intraday_bars"],
                    "long_expr": "opt_call_share >= 0.5 and intra_min_of_day <= 200",
                    "short_expr": "", "params": {},
                },
            ),
        ]
        active, skipped = reg.filter_active_expr_entries(entries, "HK")
        self.assertEqual([e.signal_id for e in active], ["opt_sig"])
        self.assertEqual(skipped[0]["reason"], "blind_failed")
        trigs, sk2, preq = mw.scan_day_intraday_signals(
            "HK.00008", _make_hk_1m_day("2026-11-10")[:30], {}, frozenset({"intraday_bars"}), active,
        )
        self.assertEqual(trigs, [])
        self.assertEqual(preq, [])
        self.assertEqual(sk2[0]["missing_sources"], ["hkex_options"])

    def test_full_day_intraday_scan_catches_midday_trigger_missed_by_close_only(self) -> None:
        entry = reg.FactorEntry(
            signal_id="am_only", name="AM Only", markets=("HK",), kind="expr",
            gate_status="approved", grade=5, sources=("intraday_bars",),
            spec_dict={
                "signal_id": "am_only", "name": "AM Only", "description": "Fires before noon only",
                "sources": ["intraday_bars"],
                "long_expr": "intra_min_of_day <= 120 and m5_ret > 0",
                "short_expr": "", "params": {},
            },
        )
        full_day_bars = _make_hk_1m_day("2026-11-10", 100.0, 0.05)
        trigs, _, _ = mw.scan_day_intraday_signals(
            "HK.00700", full_day_bars, {}, frozenset({"intraday_bars"}), [entry],
        )
        self.assertEqual(len(trigs), 1)
        self.assertLessEqual(trigs[0]["time"], "2026-11-10 11:30:00")

    def test_publish_from_study_json_only_accepts_approved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            reg_p = Path(td) / "reg.json"
            res = reg.publish_from_study_json(
                ROOT / "studies" / "signal_lab" / "approved_signals.json",
                reg_p, markets=("HK",), eval_report_ref="test_ref.md",
            )
            self.assertEqual(res["added"], 4)
            self.assertEqual(res["skipped_non_approved"], 10)
            loaded = reg.load_registry(reg_p)
            self.assertEqual(len(loaded), 4)
            self.assertTrue(all(e.gate_status == "approved" for e in loaded))

    def test_watch_never_imports_trade_api(self) -> None:
        forbidden = ("OpenSecTradeContext", "place_order", "unlock_trade", "modify_order")
        for p in (ROOT / "watch").glob("*.py"):
            if p.name.startswith("test_"):
                continue
            src = p.read_text(encoding="utf-8")
            for tok in forbidden:
                self.assertNotIn(tok, src, f"{p.name} must never reference {tok}")

    def test_codex_r1_regressions(self) -> None:
        # #3: Two-sided rule & m1_ret intraday field must never drop valid short triggers or crash
        self.assertEqual(reg.extract_t1_precheck_expr("d1_ret_5d > 0.05", "d1_ret_5d < -0.05"), "")
        self.assertEqual(reg.extract_t1_precheck_expr("d1_ret_5d > 0.05 and m1_ret > 0.01", ""), "d1_ret_5d > 0.05")
        # #4: Republication revokes previously approved signal that became blind_failed
        with tempfile.TemporaryDirectory() as td:
            reg_p = Path(td) / "reg.json"
            st_p = Path(td) / "study.json"
            reg.publish_from_study_json(ROOT / "studies/signal_lab/approved_signals.json", reg_p, markets=("HK",))
            st_p.write_text(json.dumps([{"status": "blind_failed", "signal_id": "w2_f1_deep_call_pm_exhaust_sw", "spec": {"signal_id": "w2_f1_deep_call_pm_exhaust_sw", "sources": ["intraday_bars"], "long_expr": "m5_ret > 0"}}]), encoding="utf-8")
            rev = reg.publish_from_study_json(st_p, reg_p, markets=("HK",))
            self.assertEqual(rev["revoked"], 1)
            by_id = {e.signal_id: e for e in reg.load_registry(reg_p)}
            self.assertEqual(by_id["w2_f1_deep_call_pm_exhaust_sw"].gate_status, "blind_failed")
            # #8: Reject unsupported market/source at publish time unless allow_offline_only=True
            with self.assertRaises(ValueError):
                reg.publish_from_study_json(ROOT / "studies/signal_lab/approved_signals.json", reg_p, markets=("US",))
        # #5: Missing volume (None) rejected rather than coerced to 0.0; exact T-1 daily alignment required
        self.assertEqual(feeds.coerce_bars([("2026-11-10 09:31:00", 10, 11, 9, 10, None)]), [])
        self.assertFalse(mw._has_exact_t1_daily({"2026-11-05"}, ["2026-11-05", "2026-11-06", "2026-11-09"], "2026-11-09"))
        self.assertTrue(mw._has_exact_t1_daily({"2026-11-06"}, ["2026-11-05", "2026-11-06", "2026-11-09"], "2026-11-09"))
        # #7: Older radar snapshot never rolls back state; cooldown-suppressed alert stays False; >500 triggers stay deduped
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "state.json"
            base = {
                "code": "HK.02513", "state": "BREAKDOWN_RISK", "time_key": "2026-12-01 11:45:00",
                "close": 340.0, "trigger": "BELOW_HTF_LOW", "transition": True, "alert": True,
                "nearest_support": 330.0, "nearest_resistance": 350.0, "ref_stop": 360.0,
                "daily": {"daily_ready": False, "daily_bias": "NEUTRAL"},
                "mid": {"tf": 30, "mid_trend": "RANGE", "ext_atr": None}, "low": {"tf": 15, "vol_ratio": None},
            }
            radar.commit_state_snapshots(sf, [base])
            older = dict(base, state="RANGE_CHOP", time_key="2026-12-01 11:30:00", alert=True)
            out_old = radar.commit_state_snapshots(sf, [older])
            self.assertFalse(out_old[0]["alert"])
            self.assertEqual(feeds.load_state_file(sf)["HK.02513"]["time_key"], "2026-12-01 11:45:00")
            # Cooldown-suppressed alert on newer bar must remain False
            suppressed = dict(base, state="PULLBACK_TURN", time_key="2026-12-01 12:00:00", alert=False)
            out_sup = radar.commit_state_snapshots(sf, [suppressed])
            self.assertFalse(out_sup[0]["alert"])
            # >500 triggers on same day must NOT replay on second pass
            sf2 = Path(td) / "trig_state.json"
            big_payload = {"mode": "universe_scan", "triggers": [{"symbol": f"HK.{i:05d}", "date": "2026-12-01", "signal_id": "s1"} for i in range(600)]}
            self.assertEqual(len(mw._dedup_state(big_payload, str(sf2))), 600)
            self.assertEqual(len(mw._dedup_state(big_payload, str(sf2))), 0)
        # #9: Derivative code is never treated as equity fallback
        self.assertFalse(mw._is_equity_code("US.AAPL261218C200000"))
        self.assertFalse(mw._is_equity_code("HK.KAT261230C600000"))
        self.assertFalse(mw._is_equity_code("HK.15964"))
        self.assertTrue(mw._is_equity_code("HK.02513"))
        self.assertTrue(mw._is_equity_code("US.AAPL"))
        # #10: Offline TTY renderer handles `symbols` payload & watchlist TTY prints radar gate label
        off_txt = mw._format_human({"mode": "offline", "as_of_date": "2026-11-27", "catalog_count": 4, "symbols": [{"symbol": "HK.02513", "available_sources": ["daily_bars"], "day_triggers": []}]})
        self.assertIn("HK.02513", off_txt)
        wl_txt = mw._format_human({"mode": "watchlist", "days": 1, "items": [{"symbol": "US.AAPL", "market": "US", "approved_pool_count": 0, "radar": {"summary_cn": "[震荡观望]", "gate_label_cn": "未过收益门禁·结构雷达"}}]})
        self.assertIn("未过收益门禁·结构雷达", wl_txt)
        # Round 2 regressions: benchmark 09:31 guard, spec-less revoke, 2-sided source gate, no-state notify
        self.assertEqual(mw._index_intra_from_bars([feeds.Bar("2026-12-01 09:30:00", 100, 100, 100, 100, 10), feeds.Bar("2026-12-01 09:32:00", 101, 101, 101, 101, 10)]), {})
        two_sided_opt = reg.FactorEntry(
            signal_id="ts_opt", name="TwoSidedOpt", markets=("HK",), kind="expr", gate_status="approved",
            grade=5, sources=("hkex_options", "intraday_bars"), t1_precheck_expr="",
            spec_dict={"signal_id": "ts_opt", "sources": ["hkex_options", "intraday_bars"], "long_expr": "opt_call_share > 0.6 and m5_ret > 0", "short_expr": "opt_call_share < 0.4 and m5_ret < 0"},
        )
        self.assertFalse(reg.evaluate_t1_precheck(two_sided_opt, {}, frozenset({"daily_bars"})))
        with tempfile.TemporaryDirectory() as td:
            reg_p, st_p = Path(td) / "reg.json", Path(td) / "st.json"
            reg.publish_from_study_json(ROOT / "studies/signal_lab/approved_signals.json", reg_p, markets=("HK",))
            st_p.write_text(json.dumps([{"status": "blind_failed", "signal_id": "w2_f1_deep_call_pm_exhaust_sw"}]), encoding="utf-8")
            self.assertEqual(reg.publish_from_study_json(st_p, reg_p, markets=("HK",))["revoked"], 1)
        self.assertEqual(len(mw._dedup_state({"mode": "universe_scan", "triggers": [{"symbol": "HK.02513", "date": "2026-12-01", "signal_id": "s1"}]}, "")), 1)


if __name__ == "__main__":
    unittest.main()
