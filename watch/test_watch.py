#!/usr/bin/env python3
"""Unified behavioral tests for watch/ (feeds, radar, legacy 1m, registry, market_watch)."""
from __future__ import annotations

import ast
import gzip
import io
import json
import math
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from watch import feeds
from watch import hk_index_live as idx
from watch import hk_index_sources as hkex
from watch import market_watch as mw
from watch import mtf_radar as radar
from watch import registry as reg
from watch import smc_watch as smc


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


class TestHKIndexV5(unittest.TestCase):
    day = date(2026, 12, 2)

    def bar(self, hm, o=20000.0, h=20001.0, l=19999.0, c=20000.0, day=None):
        return feeds.Bar(f"{day or self.day} {hm}:00", o, h, l, c, 1.0)

    def test_portfolios_and_exact_thresholds(self):
        truth = json.loads((ROOT / "studies/hk_index_internals/notes/FROZEN_V5_LS_FACTORS.json").read_text())
        f = {
            "t1_hsio_vol_pcr": 1.4,
            "hsim_ah_ret_bp": 55,
            "ax5_etf3033_prem_bp": -16,
            "ax4_vrp_20d": 0.002,
            "ax2_dw_vs_cbbc_div": 0.45,
            "ax8_var_ratio_5m": 0.90,
            "ax5_hsif_roll_chg3d": 5,
            "ax2_cbbc_bull_mag_atr": 0.80,
            "ax1_charm_flow": -0.60,
        }
        for symbol, name in idx.PORTFOLIOS.items():
            p = truth["portfolios"][name]
            self.assertCountEqual(idx.triggers(symbol, f), p["short_legs"] + p["long_legs"])
            self.assertEqual(idx.triggers(symbol, {}), [])
        misses = dict(zip(f, [1.399, 54.999, -15.999, 0.002001, 0.44999, 0.90001, 4.999, 0.80001, -0.60001]))
        self.assertFalse(idx.triggers(idx.HTI, misses))
        self.assertFalse(idx.triggers(idx.HSI, misses))
        self.assertIn("L_AX2_cbbc_near", idx.triggers(idx.HSI, {"ax2_cbbc_bull_mag_atr": 0}))
        self.assertFalse(idx.triggers(idx.HSI, {"ax2_cbbc_bull_mag_atr": -0.001}))
        self.assertFalse(idx.triggers(idx.HSI, {"ax1_charm_flow": 1, "ax5_hsif_roll_chg3d": 10}))

    def option_rows(self):
        rows = [["01 DEC 2026, TUESDAY", "02 DEC 2026, WEDNESDAY"], ["CONTRACT MONTH"]]
        for month, vol in (("DEC-26", 4), ("JAN-27", 6), ("FEB-27", 10)):
            for i in range(12):
                cp = "C" if i % 2 == 0 else "P"
                row = [""] * 20
                row[:3] = [month, str(19995 + i), cp]
                row[13], row[17], row[18] = str(15 + i), str(vol * (1 if cp == "C" else 2)), "200"
                rows.append(row)
        return rows

    def test_hkex_surface_and_futures_reports(self):
        options = hkex.parse_daily("hsio", self.day, self.option_rows())
        self.assertEqual(options["pcr"], 2)
        self.assertEqual(list(options["chains"]), ["DEC-26", "JAN-27", "FEB-27"])
        self.assertAlmostEqual(hkex.atm_iv(options["chains"]), 0.205)
        with self.assertRaisesRegex(ValueError, "report date"):
            hkex.parse_daily("hsio", date(2026, 12, 3), self.option_rows())
        rows = self.option_rows()[:2]
        for name, settle, ah, volume in (("DEC-26", 20000, 20200, 400), ("JAN-27", 19900, 20250, 100)):
            row = [""] * 17
            row[0], row[1], row[4], row[10], row[14] = name, "19920", str(ah), str(settle), str(volume)
            rows.append(row)
        futures = hkex.parse_daily("hsif", self.day, rows)
        self.assertEqual(futures, {"ah_open": 19920, "ah_close": 20200, "ah_session": "2026-12-01", "roll": 50})
        blank = list(rows[2])
        blank[0], blank[10] = "NOV-26", "-"
        expiry = hkex.parse_daily("hsif", self.day, [*rows, blank])
        self.assertEqual(expiry["roll"], 50)
        bad = self.option_rows()
        bad[2][17] = "-"
        self.assertIsNone(hkex.parse_daily("hsio", self.day, bad)["pcr"])

    def test_rollover_charm_chain_dte_and_no_expired_substitution(self):
        day = date(2026, 11, 30)
        prev = date(2026, 11, 27)
        self.assertEqual(hkex.live_month(prev), ("NOV-26", 0))
        self.assertEqual(hkex.live_month(day), ("DEC-26", 21))
        expired = [(20000, "C", 20, 1, 300), (20000, "P", 20, 1, 600)]
        new = [(20000, "C", 20, 1, 600), (20000, "P", 20, 1, 300)]
        chains = {"NOV-26": expired, "DEC-26": new}
        issues = set()
        legs, dte = idx.charm_inputs(chains, day, prev, 20000.0, issues)
        t = 21 / 252
        d1 = 0.1 * math.sqrt(t)
        wanted = math.exp(-0.5 * d1**2) / math.sqrt(2 * math.pi) * -d1 / (2 * t) / 3
        self.assertAlmostEqual(idx.charm_flow(20000, legs, dte), wanted)
        self.assertFalse(issues)
        self.assertEqual(idx.charm_inputs({"NOV-26": expired}, day, prev, 20000.0, issues), ([], None))
        self.assertIn("rollover_day_charm_skipped", issues)

    def test_option_inputs_with_sparse_oi_iv_and_later_liquid_month(self):
        rows = self.option_rows()
        for row in rows[2:]:
            if row[0] != "FEB-27":
                row[13] = "-"
            row[18] = "-"
        # One low-strike contract with a very large OI determines the ATM reference.
        liquid = rows[-12:]
        for row in liquid:
            row[1], row[13] = "21000", "30"
        liquid[0][1], liquid[0][13], liquid[0][18] = "20000", "12", "10000"
        liquid[1][1], liquid[1][13] = "20000", "20"
        chains = hkex.parse_daily("hsio", self.day, rows)["chains"]
        self.assertAlmostEqual(hkex.atm_iv(chains), .16)
        chain = [(20000, "C", None, 0, 100), (20000, "P", None, 0, 150),
                 (22000, "C", 30, 1, None)]
        legs, _ = idx.charm_inputs({"DEC-26": chain}, self.day, self.day - hkex.DAY, 20000, set())
        self.assertEqual(legs, [(20000, 100, .22), (20000, -150, .22)])
        chain.append((20100, "P", 18, 1, None))
        legs, _ = idx.charm_inputs({"DEC-26": chain}, self.day, self.day - hkex.DAY, 20000, set())
        self.assertEqual(legs, [(20000, 100, .18), (20000, -150, .18)])

        # Without an ATM quote the frozen per-side unit check runs after filling missing strikes.
        mixed = chain[:2] + [(22000, "C", 18, 1, 100), (23000, "C", 24, 1, 100)]
        legs, _ = idx.charm_inputs({"DEC-26": mixed}, self.day, self.day - hkex.DAY, 20000, set())
        self.assertIn((20000, 100, .08), legs)
        self.assertIn((20000, -150, .22), legs)
        self.assertIn((22000, 100, .18), legs)

    def test_retail_flow_inventory_and_causal_zscore(self):
        def row(side, qty, sold, bought):
            return {
                "Trade Date": str(self.day),
                "Underlying": "HSI",
                "Bull/Bear": side,
                "Ent. Ratio^": "100",
                "Call Level": "19939",
                "MCE": "Y",
                "Delisting Date**": "2000-01-01",
                "No. of CBBC Bought *": str(bought),
                "No. of CBBC Sold *": str(sold),
                "No. of CBBC still out in market *": str(qty),
            }

        rows = [row("Bull", 500000, -50000, 20000), row("Bear", 500000, -5000, 15000)]
        result = hkex.parse_retail(rows, "CBBC", "2026-12")[str(self.day)]
        self.assertEqual(result["bins"], {"19900": 100})
        self.assertEqual(result["flow"], 8 / 200)
        for r in rows:
            r["MCE"], r["Delisting Date**"] = "N", "-"
        self.assertEqual(hkex.parse_retail(rows, "CBBC", "2026-12")[str(self.day)], result)
        rows[0]["No. of CBBC Sold *"] = "-"
        self.assertIsNone(hkex.parse_retail(rows, "CBBC", "2026-12")[str(self.day)]["flow"])
        dw_row = {
            "Trade Date": str(self.day),
            "Underlying": "HSI",
            "Call/Put": "Put",
            "Ent. Ratio^": "100",
            "No. of Warrants Bought *": "25000",
            "No. of Warrants Sold *": "-50000",
            "No. of Warrants still out in market *": "50000",
        }
        self.assertEqual(hkex.parse_retail([dw_row], "DW", "2026-12")[str(self.day)]["flow"], -5)
        dates = [f"2026-11-{n:02d}" for n in range(1, 12)]
        cb = {d: {"flow": i} for i, d in enumerate(dates)}
        dw = {d: {"flow": i if i < 9 else i + 2} for i, d in enumerate(dates)}
        self.assertAlmostEqual(hkex.divergence(cb, dw, dates[9]), 2 / (math.sqrt(60 / 9) + 1e-6))
        self.assertIsNone(hkex.divergence(cb, dw, dates[8]))
        self.assertIsNone(hkex.divergence(cb, {}, dates[9]))

    def test_overnight_scope_and_fallback(self):
        prev = date(2026, 11, 27)  # Friday overnight belongs to Monday
        bars = [
            self.bar("17:16", day=prev),
            self.bar("03:00", c=20200, day=prev + hkex.DAY),
            self.bar("09:15", c=10000, day=date(2026, 11, 30)),
            self.bar("17:00", c=10000),
        ]
        ret, source = idx.overnight(bars, prev, {})
        self.assertAlmostEqual(ret, 100.0)
        self.assertEqual(source, "opend_overnight")
        report = {"ah_open": 20000, "ah_close": 20110, "ah_session": str(prev)}
        ret, source = idx.overnight(bars[1:], prev, report)
        self.assertAlmostEqual(ret, 55.0)
        self.assertEqual(source, "hsif_overnight")
        self.assertEqual(idx.overnight([], prev, dict(report, ah_open=None)), (None, None))
        self.assertEqual(idx.overnight([], prev, dict(report, ah_session="2026-11-26")), (None, None))

    def test_daily_atr_vrp_and_strict_session_history(self):
        hist = list(hkex.sessions(date(2026, 10, 1), self.day - hkex.DAY))
        bars = [self.bar("00:00", h=20200, l=19800, c=20000 + 100 * (i % 2), day=d) for i, d in enumerate(hist)]
        expected = 0.2**2 - 252 * math.log(20100 / 20000) ** 2
        bars.append(self.bar("00:00", h=1e8, c=1e8))
        self.assertAlmostEqual(idx.vrp20(0.2, bars, hist), expected)
        self.assertEqual(idx.atr14(bars, hist), 400)
        self.assertIsNone(idx.atr14(bars[:-2], hist))
        self.assertIsNone(idx.vrp20(0.2, bars[-20:], hist))

    def test_intraday_panel_prefix_etf_variance_and_cbbc(self):
        hist = list(hkex.sessions(date(2026, 10, 1), self.day - hkex.DAY))
        grid = idx.day_grid(self.day, False)[:68]

        def mapped(price):
            return {
                ts: feeds.Bar(ts, 20000.0, max(20000.0, price(i)) + 1, min(20000.0, price(i)) - 1, price(i), 1)
                for i, ts in enumerate(grid)
            }

        series = {
            idx.HSI: mapped(lambda i: 20000 + i + 5 * (i % 3)),
            idx.CASH: mapped(lambda i: 20000),
            idx.TECH: mapped(lambda i: 20000),
            idx.ETF: mapped(lambda i: 20000 if i < 10 else 19000),
        }
        prev_grid = idx.day_grid(hist[-1], False) + [str(hist[-1]) + " 16:00:00"]
        series[idx.CASH].update({ts: feeds.Bar(ts, 20000, 20200, 19940, 20000, 1) for ts in prev_grid})
        daily = {idx.CASH: [self.bar("00:00", h=20200, l=19800, day=d) for d in hist]}
        reports = {"bull_bins": {"19950": 999, "19800": 300, "19500": 100}}
        panel, _ = idx.features(grid, series, daily, hist, reports, set())
        self.assertEqual(panel[grid[15]]["ax5_etf3033_prem_bp"], -200)
        self.assertEqual(panel[grid[15]]["ax2_cbbc_bull_mag_atr"], 0.125)
        self.assertIsNone(panel[grid[59]]["ax8_var_ratio_5m"])
        prices = [series[idx.HSI][ts].close for ts in grid[:61]]

        def var(step):
            logs = [math.log(prices[i] / prices[i - step]) for i in range(step, 61, step)]
            mean = sum(logs) / len(logs)
            return sum((r - mean) ** 2 for r in logs) / len(logs)

        self.assertAlmostEqual(panel[grid[60]]["ax8_var_ratio_5m"], max(0.1, min(3, var(5) / (5 * var(1)))))
        prefix, _ = idx.features(grid[:61], series, daily, hist, reports, set())
        self.assertEqual(prefix, {ts: panel[ts] for ts in grid[:61]})
        del series[idx.ETF][grid[15]]
        del series[idx.CASH][prev_grid[5]]
        panel, _ = idx.features(grid, series, daily, hist, reports, set())
        self.assertNotIn("ax5_etf3033_prem_bp", panel[grid[15]])
        self.assertEqual(panel[grid[15]]["ax2_cbbc_bull_mag_atr"], .125)
        # A touch at today's 09:30 eliminates the largest bin for the entire session.
        series[idx.CASH][grid[0]] = self.bar("09:30", l=19950)
        series[idx.ETF][grid[0]] = self.bar("09:30", o=19900)
        panel, _ = idx.features(grid, series, daily, hist, reports, set())
        self.assertEqual(panel[grid[10]]["ax2_cbbc_bull_mag_atr"], .5)
        self.assertAlmostEqual(panel[grid[1]]["ax5_etf3033_prem_bp"], (20000 / 19900 - 1) * 10000)
        del series[idx.TECH][grid[0]]
        panel, _ = idx.features(grid, series, daily, hist, reports, set())
        self.assertNotIn("ax5_etf3033_prem_bp", panel[grid[0]])
        self.assertEqual(panel[grid[1]]["ax5_etf3033_prem_bp"], 0)

    def test_one_position_and_first_hit_netting(self):
        stamps = [self.bar(hm).time_key for hm in ("09:45", "09:46", "09:47")]
        bars = {k: self.bar(k[11:16]) for k in stamps}
        panel = dict(
            zip(
                stamps,
                [
                    {"t1_hsio_vol_pcr": 1.5, "ax2_cbbc_bull_mag_atr": 0.3},
                    {"hsim_ah_ret_bp": 60, "cash_hsi_px": 19800},
                    {"ax5_etf3033_prem_bp": -20},
                ],
            )
        )
        state = {}
        idx.advance(idx.HSI, bars, panel, 100, False, state)
        self.assertEqual([e["event_type"] for e in state["events"]], ["CONFLICT", "ENTRY_SIGNAL"])
        self.assertTrue(state["events"][0]["conflict_cancelled"])
        card = state["position"]
        self.assertEqual(card["signal_id"], "S_AX3_ah_gap")
        self.assertEqual((card["entry_px"], card["hard_stop_px"], card["fixed_tp_px"]), (20004, 20054, 19924))
        self.assertEqual(card["breakeven_trigger_px"], 19964)
        self.assertEqual(card["safe_ko_boundary_px"], 20800)
        idx.advance(idx.HSI, bars, panel, 100, False, state)
        self.assertEqual(len(state["events"]), 2)

    def open_card(self, symbol, side, scalp=False, half=False):
        leg = "S_AX1_vol_pcr" if scalp else ("L_AX2_cbbc_near" if side > 0 else "S_AX2_dw_div")
        card = idx.entry_card(symbol, self.bar("09:45").time_key, [leg], side, 20000.0, 100.0, half)
        idx.levels(card, 20000)
        card.update(status="open", bars_held=1, fill_time=self.bar("09:46").time_key, active_stop_px=card["hard_stop_px"])
        return card

    def test_execution_price_levels_limit_timeout_and_fill_bar_order(self):
        for symbol, side, limit, chase in [(idx.HSI, 1, 19996, 3), (idx.HTI, -1, 20008, 5)]:
            leg = "L_AX2_cbbc_near" if side > 0 else "S_AX5_3033_disc"
            card = idx.entry_card(symbol, self.bar("09:45").time_key, [leg], side, 20000.0, 100.0, False)
            self.assertEqual((card["limit_px"], card["chase_after_min"]), (limit, chase))
            events = []
            for i in range(chase):
                idx.step_position(card, self.bar(f"09:{46 + i}"), events)
            self.assertFalse(events)
            idx.step_position(card, self.bar(f"09:{46 + chase}"), events)
            self.assertEqual(events[0]["fill_method"], "timeout_open")
            self.assertEqual(card["entry_px"], 20000)
            if side < 0:
                self.assertEqual(
                    (card["hard_stop_px"], card["fixed_tp_px"], card["max_hold_bars"]), (20035, 19930, 90)
                )
                self.assertNotIn("safe_ko_boundary_px", card)
                self.assertEqual(card["cbbc_note"], idx.TECH_NOTE)
        card = idx.entry_card(idx.HSI, self.bar("09:45").time_key, ["L_AX2_cbbc_near"], 1, 20000, 450, False)
        self.assertEqual(card["min_safe_ko_dist_pts"], 1200)
        events = []
        idx.step_position(card, self.bar("09:46", o=19970, l=19960, h=21000), events, cash_anchor=19700)
        self.assertEqual([e["event_type"] for e in events], ["ENTRY_FILL"])
        self.assertEqual(card["entry_px"], 19970)
        self.assertEqual(card["cash_hsi_anchor_px"], 19700)
        self.assertEqual(card["safe_ko_boundary_px"], 18500)

    def test_exits_stop_first_fixed_tp_breakeven_trail_and_clock(self):
        for side in (-1, 1):
            card = self.open_card(idx.HSI, side)
            events = []
            self.assertIsNone(idx.step_position(card, self.bar("09:47", h=20200, l=19800), events))
            self.assertEqual(
                (events[-1]["event_type"], events[-1]["exit_px"]), ("HIT_HARD_STOP", 20000 - side * 50)
            )
            card = self.open_card(idx.HSI, side)
            tp_bar = self.bar("09:47", h=20080) if side > 0 else self.bar("09:47", l=19920)
            self.assertIsNone(idx.step_position(card, tp_bar, events))
            self.assertEqual(events[-1]["event_type"], "HIT_FIXED_TP")
            card = self.open_card(idx.HSI, side)
            lock = self.bar("09:47", h=20040) if side > 0 else self.bar("09:47", l=19960)
            idx.step_position(card, lock, events)
            self.assertEqual(events[-1]["event_type"], "HIT_BREAKEVEN_LOCK")
            self.assertEqual(card["active_stop_px"], 20000 + side * 5)
            self.assertIsNone(idx.step_position(card, self.bar("09:48"), events))
            self.assertEqual(events[-1]["event_type"], "HIT_TRAIL_EXIT")
        for fill, last in (("09:46", "11:15"), ("11:46", "14:15")):
            card = idx.entry_card(idx.HTI, self.bar("09:45").time_key, ["S_AX1_vol_pcr"], -1, 20000, 100, False)
            events = []
            stamps = [ts for ts in idx.day_grid(self.day, False) if ts[11:16] >= fill][:90]
            for count, ts in enumerate(stamps, 1):
                card = idx.step_position(card, self.bar(ts[11:16], h=20010), events)
                if count < 90:
                    self.assertEqual(card["bars_held"], count)
            self.assertIsNone(card)
            self.assertEqual([e["event_type"] for e in events], ["ENTRY_FILL", "TIME_EXIT_90M"])
            self.assertEqual(events[-1]["time"][11:16], last)
            self.assertEqual(events[-1]["exit_px"], 20000)
            self.assertEqual(events[-1]["frozen_research_template"], "E1_fast_scalp")
            self.assertEqual(events[-1]["live_exit_profile"], "scalp_sl035_tp070_90bars")
        for half, hour in [(False, "15"), (True, "11")]:
            card = self.open_card(idx.HTI, -1, half=half)
            events = []
            for minute in ("55", "56", "59"):
                card = idx.step_position(card, self.bar(hour + ":" + minute), events)
            self.assertIsNone(card)
            self.assertEqual([e["event_type"] for e in events], ["EOD_FLATTEN_REMINDER", "EOD_FLAT"])

    def test_cutoff_scan_state_cli_and_notifications(self):
        hist = list(hkex.sessions(date(2026, 10, 1), self.day - hkex.DAY))
        daily = {s: [self.bar("00:00", h=20100, l=19900, day=d) for d in hist] for s in idx.SYMBOLS}
        daily[idx.TECH] = daily[idx.TECH][:-1]
        mins = {s: [self.bar("09:30"), self.bar("09:45"), self.bar("09:46", h=20100)] for s in idx.SYMBOLS}
        now = datetime(2026, 12, 2, 9, 46, 40, tzinfo=feeds.HKT)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(idx, "fetch_quotes", return_value=(mins, daily)),
            patch.object(hkex, "load_reports", return_value={"options": {"pcr": 1.4}}),
        ):
            path = str(Path(tmp) / "state.json")
            snap = idx.scan("localhost", 11111, path, now)
            self.assertEqual([e["event_type"] for e in snap["events"]], ["ENTRY_SIGNAL"])
            event = snap["events"][0]
            self.assertEqual(event["time"], self.bar("09:45").time_key)
            self.assertTrue(
                all(e["gate_status"] == "dev_observation_only" for e in [snap, event, *snap["instruments"]])
            )
            self.assertTrue(any(idx.HTI in w and "ATR14" in w for w in snap["warnings"]))
            self.assertIn("观察期", mw._format_human(snap))
            self.assertIn("熊证收回价", mw._format_human(snap))
            # A late report or a restarted process cannot replace a pending entry.
            with patch.object(hkex, "load_reports", return_value={}):
                later = idx.scan("localhost", 11111, path, now + timedelta(minutes=1))
            self.assertEqual(
                [e["event_type"] for e in later["events"]], ["ENTRY_SIGNAL", "ENTRY_FILL", "HIT_HARD_STOP"]
            )
            self.assertEqual(mw._dedup_state(snap, path), [event])
            with (
                patch.object(idx, "scan", return_value=snap) as scan,
                patch("scripts.wxpusher_notify.send_wxpusher") as send,
            ):
                for alias in ("HK_INDEX", "hk-index"):
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(
                            mw.main(["--scan", alias, "--live", "--once", "--notify", "--state-file", path]), 0
                        )
                    self.assertEqual(json.loads(output.getvalue())["mode"], "hk_index")
                self.assertEqual(scan.call_count, 2)
                send.assert_called_once()
                self.assertIn("固定止盈", send.call_args.args[1])
            seen = json.loads(Path(path).read_text())["seen_events"]
            self.assertIn("HK.HSImain|2026-12-02|ENTRY_SIGNAL|S_AX1_vol_pcr", seen)
            for n in range(1, 19):
                event = dict(event, date=f"2026-11-{n:02d}")
                mw._dedup_state(dict(snap, events=[event]), path)
            self.assertEqual(len(json.loads(Path(path).read_text())["seen_events"]), 14)

    def test_both_books_evaluate_all_eight_after_variance_warmup(self):
        history = list(hkex.sessions(date(2026, 10, 1), self.day - hkex.DAY))
        daily = {s: [self.bar("00:00", h=20100, l=19900, day=d) for d in history] for s in idx.SYMBOLS}
        grid = idx.day_grid(self.day, False)[:61]
        minutes = {s: [self.bar(ts[11:16], c=20000 + i % 3) for i, ts in enumerate(grid)] for s in idx.SYMBOLS}
        minutes[idx.HSI].extend([self.bar("17:16", day=history[-1]), self.bar("03:00")])
        reports = {"options": hkex.parse_daily("hsio", self.day, self.option_rows()),
                   "bull_bins": {"19900": 2}, "divergence": 0.2, "roll_change": 4}
        now = datetime(2026, 12, 2, 10, 31, tzinfo=feeds.HKT)
        with patch.object(idx, "fetch_quotes", return_value=(minutes, daily)), patch.object(
            hkex, "load_reports", return_value=reports
        ):
            snap = idx.scan("test", 1, "", now)
        self.assertEqual(snap["warnings"], [])
        self.assertIn("已评估 8/8", mw._format_human(snap))
        for book in snap["instruments"]:
            self.assertEqual(book["missing_inputs"], [])
            self.assertEqual(book["through"], grid[-1])
        self.assertEqual([len(i["evaluated_factors"]) for i in snap["instruments"]], [6, 7])

    def test_cash_scaled_execution_and_retry_after_missing_atr(self):
        history = list(hkex.sessions(date(2026, 10, 1), self.day - hkex.DAY))
        daily = {s: [self.bar("00:00", h=20200, l=19800, day=d) for d in history] for s in idx.SYMBOLS}
        daily[idx.HTI] = [self.bar("00:00", h=20700, l=19300, day=d) for d in history]
        minutes = {s: [self.bar("09:30"), self.bar("09:45")] for s in idx.SYMBOLS}
        minutes[idx.HTI][0] = self.bar("09:30", o=21000)
        minutes[idx.HSI][0] = self.bar("09:30", o=22000)
        minutes[idx.CASH][-1] = self.bar("09:45", c=19400)
        now = datetime(2026, 12, 2, 9, 46, tzinfo=feeds.HKT)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(idx, "fetch_quotes", return_value=(minutes, daily)),
            patch.object(hkex, "load_reports", return_value={"options": {"pcr": 2}}),
        ):
            path = Path(tmp) / "state"
            last_daily = daily[idx.CASH].pop()
            snap = idx.scan("test", 1, path, now)
            hsi, hti = snap["instruments"]
            self.assertIsNone(hsi["through"])
            self.assertIn("atr14", hsi["missing_inputs"])
            self.assertIn("S_AX1_vol_pcr", hsi["evaluated_factors"])
            book = json.loads(path.read_text())["hk_index"][idx.HSI]
            self.assertEqual(book["evaluation_time"][11:16], "09:45")
            self.assertIn("atr14", book["missing_inputs"])
            self.assertFalse(any("fallback" in w for w in snap["warnings"]))
            self.assertAlmostEqual(hti["atr14"], 420)
            daily[idx.CASH].append(last_daily)
            snap = idx.scan("test", 1, path, now)
            fresh = idx.scan("test", 1, "", now)
            self.assertEqual(snap["events"], fresh["events"])
            hsi = snap["instruments"][0]
            self.assertAlmostEqual(hsi["atr14"], 440)
            self.assertEqual(hsi["through"][11:16], "09:45")
            self.assertNotIn("atr14", hsi["missing_inputs"])
            card = hsi["position"]
            self.assertEqual(card["cash_hsi_anchor_px"], 19400)
            self.assertEqual(card["safe_ko_boundary_px"], 19400 + 1100)
            self.assertAlmostEqual(card["entry_px"], 20000 + .04 * 440)
            self.assertEqual(card["signal_time"][11:16], "09:45")
            del daily[idx.TECH]
            fallback = idx.scan("test", 1, "", now)
            self.assertEqual(fallback["instruments"][1]["atr14"], 1400)
            self.assertTrue(any(idx.TECH in w and "fallback" in w for w in fallback["warnings"]))

    def test_settled_stop_precedes_missing_deadline_across_restart(self):
        for rollover, missing_stop in ((False, False), (True, False), (True, True)):
            with self.subTest(rollover=rollover, missing_stop=missing_stop), tempfile.TemporaryDirectory() as tmp:
                card = self.open_card(idx.HSI, 1)
                self.assertEqual(card["frozen_research_template"], "E5_hold_eod")
                self.assertEqual(card["live_exit_profile"], "live_risk_sl050_tp080_be040_trail035")
                # Simulate a pre-upgrade state file.
                for field in ("frozen_research_template", "live_exit_profile", "cash_hsi_anchor_px", "bars_held"):
                    del card[field]
                state = {"through": self.bar("15:57").time_key, "position": card, "events": []}
                path = Path(tmp) / "state"
                feeds.save_state_file(path, {"hk_index": {"date": str(self.day), idx.HSI: state}})
                minutes = {idx.HSI: [] if missing_stop else [self.bar("15:58", l=19900)]}
                now = datetime(2026, 12, 3, 8, 0, tzinfo=feeds.HKT) if rollover else datetime(
                    2026, 12, 2, 16, 0, tzinfo=feeds.HKT)
                with patch.object(idx, "fetch_quotes", return_value=(minutes, {})), patch.object(
                    hkex, "load_reports", return_value={}
                ):
                    snap = idx.scan("test", 1, path, now)
                    again = idx.scan("test", 1, path, now)
                self.assertEqual(snap["events"], again["events"])
                self.assertIsNone(snap["instruments"][0]["position"])
                last = snap["events"][-1]
                self.assertEqual(last["date"], str(self.day))
                self.assertEqual(last["live_exit_profile"], "live_risk_sl050_tp080_be040_trail035")
                if missing_stop:
                    self.assertEqual(last["event_type"], "EOD_FLAT")
                    self.assertIsNone(last["exit_px"])
                else:
                    self.assertEqual([e["event_type"] for e in snap["events"]], ["HIT_HARD_STOP"])
                    self.assertEqual(last["time"][11:16], "15:58")
                    self.assertEqual(last["exit_px"], 19950)

    def test_cli_failure_is_a_gated_json_payload(self):
        out = io.StringIO()
        with patch.object(idx, "scan", side_effect=OSError("unavailable")), redirect_stdout(out):
            self.assertEqual(mw.main(["--scan", "HK-INDEX", "--json", "--once"]), 1)
        error = json.loads(out.getvalue())
        self.assertEqual(error["gate_status"], "dev_observation_only")
        self.assertEqual(error["error"], "unavailable")

    def test_monthly_cache_refresh_and_prior_year_rejection(self):
        def report(url, path):
            path.parent.mkdir(parents=True, exist_ok=True)
            body = (
                "Trade Date\tUnderlying\tCall/Put\tEnt. Ratio^\tNo. of Warrants Bought *\t"
                "No. of Warrants Sold *\tNo. of Warrants still out in market *\n"
                f"{date_in_file}\tHSI\tCall\t20\t3000\t1000\t100\n"
            )
            with ZipFile(path, "w") as archive:
                archive.writestr("DW12.csv", body.encode("utf-16"))

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(hkex, "CACHE", Path(tmp)),
            patch.object(hkex, "download", side_effect=report) as fetch,
        ):
            date_in_file = self.day
            result = hkex.retail_month("DW", self.day)
            self.assertEqual(result[str(self.day)]["flow"], -2)
            self.assertEqual(hkex.retail_month("DW", self.day), result)
            self.assertEqual(fetch.call_count, 1)
            summary = Path(tmp) / "2026/DW12.json.gz"
            self.assertFalse(list(Path(tmp).rglob("*.zip")))
            with gzip.open(summary, "rt") as f:
                self.assertEqual(json.load(f), result)
            date_in_file += hkex.DAY
            self.assertIn(str(date_in_file), hkex.retail_month("DW", date_in_file))
            with self.assertRaisesRegex(ValueError, "expected 2027"):
                hkex.retail_month("DW", date(2027, 12, 2))
            self.assertEqual(fetch.call_count, 3)
            previous = summary.read_bytes()
            with patch.object(hkex.time, "time", return_value=1800000000):
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "missing 2026"):
                        hkex.retail_month("DW", date(2026, 12, 4))
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(summary.read_bytes(), previous)
            self.assertEqual(hkex.retail_month("DW", self.day)[str(self.day)], result[str(self.day)])
            with patch.object(hkex.time, "time", return_value=1800000000 + hkex.RETRY_SECONDS):
                date_in_file = date(2026, 12, 4)
                self.assertIn(str(date_in_file), hkex.retail_month("DW", date_in_file))
            self.assertEqual(fetch.call_count, 5)
            self.assertFalse(list(Path(tmp).rglob("*.zip")))

    def test_daily_zip_validation_and_retry_preserve_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(hkex, "CACHE", Path(tmp)):
            path = Path(tmp) / "hsif261202.zip"
            with ZipFile(path, "w") as z:
                z.writestr("hsif261202.csv", "incomplete original report")
            before = path.read_bytes()

            def stale(url, candidate):
                self.assertNotEqual(candidate, path)
                with ZipFile(candidate, "w") as z:
                    z.writestr("hsif261202.csv", '"01 DEC 2026, TUESDAY"\n"Contract Month"\n')

            hkex.read_daily.cache_clear()
            with patch.object(hkex, "download", side_effect=stale) as fetch:
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "report date"):
                        hkex.read_daily("hsif", self.day)
                    self.assertEqual(path.read_bytes(), before)
                fetch.assert_called_once()
            self.assertEqual({p.suffix for p in Path(tmp).iterdir()}, {".zip", ".lock"})

    def test_upgrade_verified_monthly_summary_cleans_raw_without_download(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(hkex, "CACHE", Path(tmp)):
            path = Path(tmp) / "2026" / "CBBC12.zip"
            path.parent.mkdir()
            path.touch()
            data = {str(self.day): {"bins": {"19000": 1.0}, "flow": .2}}
            path.with_suffix(".json").write_text(json.dumps(data))
            with patch.object(hkex, "download") as fetch:
                self.assertEqual(hkex.retail_month("CBBC", self.day), data)
                fetch.assert_not_called()
            self.assertFalse(path.exists())
            self.assertFalse(path.with_suffix(".json").exists())
            with gzip.open(path.with_suffix(".json.gz"), "rt") as f:
                self.assertEqual(json.load(f), data)

    def test_missing_roll_endpoint_does_not_disable_pcr(self):
        history = list(hkex.sessions(date(2026, 11, 1), self.day - hkex.DAY))

        def reports(kind, d):
            if kind == "hsio":
                return {"pcr": 2}
            if d == history[-4]:
                raise ValueError("missing prior report")
            return {"roll": 5 if d == history[-5] else 12}

        warnings = []
        with (
            patch.object(hkex, "read_daily", side_effect=reports),
            patch.object(hkex, "retail_month", return_value={}),
        ):
            snap = hkex.load_reports(history, warnings)
        self.assertEqual(snap["options"]["pcr"], 2)
        self.assertEqual(snap["roll_change"], 7)
        self.assertIn(str(history[-4]), warnings[0])
        with (
            patch.object(hkex, "read_daily", side_effect=lambda kind, d: {"roll": 12 if d == history[-1] else 7}),
            patch.object(hkex, "retail_month", return_value={}),
        ):
            self.assertEqual(hkex.load_reports(history, [])["roll_change"], 5)

    def test_half_day_window_and_eod_data_outage(self):
        self.assertIn("2026-12-24", hkex.HALF_DAYS)
        self.assertNotIn("2026-12-24 13:01:00", idx.day_grid(date(2026, 12, 24), True))
        for half, last in [(True, "11:30"), (False, "15:35")]:
            mins = ["09:44", last, "11:31" if half else "15:36"]
            bars = {self.bar(t).time_key: self.bar(t) for t in mins}
            panel = {ts: {"t1_hsio_vol_pcr": 2} for ts in bars}
            state = {}
            idx.advance(idx.HTI, bars, panel, 100, half, state)
            self.assertEqual(state["events"][0]["time"][11:16], last)
            del panel[self.bar(last).time_key]
            state = {}
            idx.advance(idx.HTI, bars, panel, 100, half, state)
            self.assertEqual(state["events"], [])

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(idx, "fetch_quotes", return_value=({}, {})),
            patch.object(hkex, "load_reports", return_value={}),
        ):
            path = Path(tmp) / "state.json"
            state = {"position": self.open_card(idx.HSI, 1), "through": str(self.day) + " 15:52:00", "events": []}
            feeds.save_state_file(path, {"hk_index": {"date": str(self.day), idx.HSI: state}})
            snap = idx.scan("test", 1, path, datetime(2026, 12, 2, 16, 2, tzinfo=feeds.HKT))
            self.assertIsNone(snap["instruments"][0]["position"])
            self.assertEqual([e["event_type"] for e in snap["events"]], ["EOD_FLATTEN_REMINDER", "EOD_FLAT"])
            self.assertIsNone(snap["events"][-1]["exit_px"])
            self.assertIn("离场价未知", mw._format_human(snap))

    def test_failed_delivery_keeps_event_available_for_retry(self):
        stamp = self.bar("09:45").time_key
        card = idx.entry_card(idx.HTI, stamp, ["S_AX4_vrp20"], -1, 20000, 100, False)
        payload = {"mode": "hk_index", "events": [{**card, "time": stamp, "event_type": "ENTRY_SIGNAL"}]}
        with tempfile.TemporaryDirectory() as tmp, patch("scripts.wxpusher_notify.send_wxpusher") as send:
            path = str(Path(tmp) / "state")
            send.side_effect = [OSError("offline"), None]
            self.assertEqual(len(mw._dedup_state(payload, path, notify_index=True)), 1)
            self.assertEqual(payload["notify_error"], "offline")
            human = mw._format_human(dict(payload, instruments=[], as_of=stamp, warnings=[]))
            self.assertIn("notify_error", human)
            self.assertIn("offline", human)
            self.assertFalse(json.loads(Path(path).read_text())["notified_events"])
            self.assertFalse(mw._dedup_state(dict(payload, events=[]), path, notify_index=True))
            self.assertFalse(mw._dedup_state(payload, path, notify_index=True))
            self.assertEqual(send.call_count, 2)
            self.assertIn(idx.TECH_NOTE, send.call_args.args[1])

    def test_read_only_sources_and_subscription_isolation(self):
        forbidden = {"OpenSecTradeContext", "place_order", "unlock_trade", "modify_order", "request_history_kline"}
        for module in (idx, hkex):
            tree = ast.parse(Path(module.__file__).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual((node.module or "").split(".")[0], "custody")
                elif isinstance(node, ast.Import):
                    self.assertNotIn("custody", [n.name.split(".")[0] for n in node.names])
                elif isinstance(node, ast.Call):
                    self.assertNotIn(getattr(node.func, "attr", getattr(node.func, "id", None)), forbidden)
        self.assertEqual(hkex.CACHE, ROOT / ".cache/market_watch/hk_index")
        ft = SimpleNamespace(
            RET_OK=0,
            SubType=SimpleNamespace(K_1M="1", K_DAY="D"),
            KLType=SimpleNamespace(K_1M="1", K_DAY="D"),
            AuType=SimpleNamespace(NONE="N"),
        )
        ctx = Mock()
        ctx.subscribe.side_effect = lambda codes, kinds, **kw: (-1, "denied") if codes == [idx.ETF] else (0, None)
        ctx.get_cur_kline.return_value = (0, [])
        warnings = []
        with patch.object(idx, "open_opend_context", return_value=(ctx, ft)):
            mins, daily = idx.fetch_quotes("x", 1, warnings)
        self.assertEqual(
            {(call.args[0][0], call.args[1][0]) for call in ctx.subscribe.call_args_list},
            {(s, k) for s in ("HK.HSImain", "HK.HTImain", "HK.03033", "HK.800700", "HK.800000") for k in ("1", "D")},
        )
        self.assertEqual(ctx.subscribe.call_count, 10)
        self.assertNotIn(idx.ETF, mins)
        self.assertIn(idx.HSI, daily)
        self.assertTrue(warnings)
        ctx.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
