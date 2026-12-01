#!/usr/bin/env python3
"""Standalone read-only live signal watch (Signal Lab v1).

Strict rules:
- Completely independent from watch/smc_watch.py, watch/mtf_radar.py, and custody/.
- Zero LLM calls at runtime: pure local white-box arithmetic (millisecond latency).
- Auto-loads approved signals strictly where `set(signal.sources) <= available_sources(symbol)`.
- Never fill-zeros missing sources or fabricates OHLC from single-price prints.
- Loads real HK.800000 / HK.800700 index context so relative-strength features stay accurate.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from studies.signal_lab.signal_spec import (
    SignalSpec,
    evaluate_signal_scalar,
    load_signals_json,
    validate_signal_spec,
)
from studies.signal_lab.sources import (
    DEFAULT_CACHE_DIR,
    DEFAULT_DATA_ROOT,
    DEV_DQE_FILENAME,
    _index_daily_stats,
    _index_intraday_ret_open,
    build_daily_features_for_symbol,
    build_flow_and_vol_features,
    build_hkex_option_features_for_symbol,
    compute_non_repainting_intraday_features,
)

DEFAULT_CATALOG_PATH = ROOT / "studies" / "signal_lab" / "approved_signals.json"


def available_sources(
    symbol: str,
    *,
    has_intraday: bool,
    has_daily: bool,
    has_hkex_options: bool,
    has_opend_flow: bool,
    has_opend_vol: bool,
) -> frozenset[str]:
    """Inventory the exact set of whitelisted data sources genuinely available for `symbol` right now."""
    avail: set[str] = set()
    if has_intraday:
        avail.add("intraday_bars")
    if has_daily:
        avail.add("daily_bars")
    if has_hkex_options:
        avail.add("hkex_options")
    if has_opend_flow:
        avail.add("opend_flow")
    if has_opend_vol:
        avail.add("opend_vol")
    return frozenset(avail)


def evaluate_symbol_snapshot(
    symbol: str,
    features: Mapping[str, float],
    avail_sources: frozenset[str],
    catalog: Sequence[tuple[SignalSpec, Mapping[str, Any]]],
    *,
    as_of: str = "",
    min_grade: int = 1,
    include_observation: bool = False,
) -> dict[str, Any]:
    """Evaluate all approved & source-compatible signals for one symbol with zero fill-zero.

    By default (`min_grade=1`, `include_observation=False`), Grade-0 / `dev_observation_only`
    entries are NOT activated until the user approves a threshold.
    """
    loaded: list[str] = []
    skipped: list[dict[str, Any]] = []
    active_signals: list[dict[str, Any]] = []

    for spec, meta in catalog:
        validate_signal_spec(spec)
        sig_grade = int(meta.get("best_grade", meta.get("grade", 0)))
        sig_status = str(meta.get("status") or "missing_status")
        if sig_status == "dev_observation_only":
            if not include_observation:
                skipped.append({
                    "signal_id": spec.signal_id,
                    "name": spec.name,
                    "reason": "dev_observation_only",
                    "missing_sources": [],
                })
                continue
        elif sig_status != "approved":
            skipped.append({
                "signal_id": spec.signal_id,
                "name": spec.name,
                "reason": sig_status,
                "missing_sources": [],
            })
            continue
        if sig_grade < min_grade:
            skipped.append({
                "signal_id": spec.signal_id,
                "name": spec.name,
                "reason": f"grade<{min_grade} ({sig_grade})",
                "missing_sources": [],
            })
            continue

        req = set(spec.sources)
        missing = sorted(req - set(avail_sources))
        if missing:
            skipped.append({
                "signal_id": spec.signal_id,
                "name": spec.name,
                "reason": "missing_sources",
                "missing_sources": missing,
            })
            continue

        loaded.append(spec.signal_id)
        direction, used_vals = evaluate_signal_scalar(spec, features, avail_sources)
        if direction != 0:
            best_board = str(meta.get("best_board", meta.get("board", "absolute")))
            active_signals.append({
                "signal_id": spec.signal_id,
                "name": spec.name,
                "direction": direction,
                "direction_label": "LONG (+1)" if direction > 0 else "SHORT (-1)",
                "grade_label": meta.get("grade_label", "dev_grade"),
                "grade": sig_grade,
                "board": best_board,
                "plateau_window": meta.get("plateau_window") or (
                    meta.get(best_board, {}).get("plateau_window")
                ),
                "sources": list(spec.sources),
                "trigger_reason": used_vals,
            })

    return {
        "symbol": symbol,
        "as_of": as_of,
        "available_sources": sorted(avail_sources),
        "loaded_signals": loaded,
        "skipped_signals": skipped,
        "active_signals": active_signals,
    }


def _read_csv_gz(path: Path) -> list[dict[str, str]]:
    opener = gzip.open if path.suffix == ".gz" else open
    rows: list[dict[str, str]] = []
    with opener(path, "rt", encoding="utf-8") as f:
        header = f.readline().strip().split(",")
        for ln in f:
            parts = ln.strip().split(",")
            if len(parts) == len(header):
                rows.append(dict(zip(header, parts)))
    return rows


def _detect_latest_date(data_root: Path) -> str:
    """Detect latest available trading date in index daily file (never hardcoded)."""
    idx_path = data_root / "index" / "HK.800000_daily.csv.gz"
    if idx_path.is_file():
        rows = _read_csv_gz(idx_path)
        if rows:
            return rows[-1]["time_key"][:10]
    return datetime.now(timezone.utc).date().isoformat()


def _load_symbol_snapshot(
    symbol: str,
    data_root: Path,
    as_of_date: str,
    cal_dates_pair: Sequence[str],
    raw_dqe_map: Mapping[str, Mapping[str, Any]],
    fallback_opt_map: Mapping[str, Mapping[str, Any]],
    hsi_daily: Mapping[str, dict[str, float]],
    hstech_daily: Mapping[str, dict[str, float]],
    hsi_intra: Mapping[str, dict[str, float]],
    hstech_intra: Mapping[str, dict[str, float]],
    breadth_by_date: Mapping[str, float],
    extra_1m_dir: Path | None = None,
) -> tuple[dict[str, float], frozenset[str], str]:
    """Load latest strictly-causal feature snapshot for `symbol` with real index context."""
    daily_path = data_root / "daily" / f"{symbol}.csv.gz"
    b1m_path = data_root / "bars_1m" / f"{symbol}.csv.gz"
    if not b1m_path.is_file() and extra_1m_dir is not None:
        for cand in (extra_1m_dir / f"{symbol}.csv.gz", extra_1m_dir / f"{symbol}.csv"):
            if cand.is_file():
                b1m_path = cand
                break
    feat_path = data_root / "features" / f"{symbol}_daily.json"

    features: dict[str, float] = {}
    has_daily = False
    has_intraday = False
    has_hkex = False
    has_flow = False
    has_vol = False
    as_of_ts = as_of_date

    d_rows: list[dict[str, str]] = []
    if daily_path.is_file():
        d_rows = [r for r in _read_csv_gz(daily_path) if r["time_key"][:10] <= as_of_date]
    else:
        alt_hk = data_root.parent / "trader-data-v1" / "hk" / "bars_qfq.csv.gz"
        if alt_hk.is_file():
            with gzip.open(alt_hk, "rt", encoding="utf-8") as f:
                hdr = f.readline().strip().split(",")
                idx_s = hdr.index("symbol") if "symbol" in hdr else 0
                for ln in f:
                    if not ln.startswith(symbol + ",") and f",{symbol}," not in ln:
                        continue
                    parts = ln.strip().split(",")
                    if len(parts) == len(hdr) and parts[idx_s] == symbol:
                        row = dict(zip(hdr, parts))
                        tk = row.get("date", row.get("time_key", ""))[:10]
                        if tk and tk <= as_of_date:
                            d_rows.append({
                                "time_key": tk,
                                "open": row["open"], "high": row["high"],
                                "low": row["low"], "close": row["close"], "volume": row["volume"],
                            })

    if d_rows:
        d1_feats, _ = build_daily_features_for_symbol(
            d_rows, hsi_daily, hstech_daily, breadth_by_date, [as_of_date]
        )
        if as_of_date in d1_feats:
            features.update(d1_feats[as_of_date])
            has_daily = True

    if b1m_path.is_file():
        day_bars: list[tuple[str, float, float, float, float, float]] = []
        opener = gzip.open if b1m_path.suffix == ".gz" else open
        with opener(b1m_path, "rt", encoding="utf-8") as f:
            hdr = f.readline().strip().split(",")
            has_code = (hdr[0] == "code")
            for ln in f:
                parts = ln.strip().split(",")
                if has_code and len(parts) >= 7:
                    tk, o, h, l, c, v = parts[1], parts[2], parts[3], parts[4], parts[5], parts[6]
                elif not has_code and len(parts) >= 6:
                    tk, o, h, l, c, v = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
                else:
                    continue
                if tk[:10] == as_of_date:
                    day_bars.append((tk, float(o), float(h), float(l), float(c), float(v)))
        if day_bars:
            tks = [b[0] for b in day_bars]
            hsi_d = hsi_intra.get(as_of_date, {})
            hst_d = hstech_intra.get(as_of_date, {})
            # Use NaN (never 0.0) when same-minute index bar is missing so RS signals do not false-trigger!
            hsi_arr = np.array([hsi_d.get(tk[11:16], float("nan")) for tk in tks], dtype=np.float64)
            hst_arr = np.array([hst_d.get(tk[11:16], float("nan")) for tk in tks], dtype=np.float64)
            intra_map = compute_non_repainting_intraday_features(
                tks,
                np.array([b[1] for b in day_bars], dtype=np.float64),
                np.array([b[2] for b in day_bars], dtype=np.float64),
                np.array([b[3] for b in day_bars], dtype=np.float64),
                np.array([b[4] for b in day_bars], dtype=np.float64),
                np.array([b[5] for b in day_bars], dtype=np.float64),
                hsi_arr,
                hst_arr,
                prev_close=features.get("d1_prev_close") if has_daily else None,
            )
            last_idx = len(day_bars) - 1
            for k, arr in intra_map.items():
                features[k] = float(arr[last_idx])
            has_intraday = True
            as_of_ts = tks[last_idx]

    sym_raw_opt = raw_dqe_map.get(symbol, {})
    sym_fb_opt = fallback_opt_map.get(symbol, {})
    if sym_raw_opt or sym_fb_opt:
        # Pass [prev_trading_day, as_of_date] so missing T-1 NEVER replays T-2 expired 1DTE!
        opt_feats = build_hkex_option_features_for_symbol(sym_raw_opt, sym_fb_opt, cal_dates_pair)
        if as_of_date in opt_feats:
            features.update(opt_feats[as_of_date])
            has_hkex = True

    if feat_path.is_file() and d_rows:
        raw_feat = {d: v for d, v in json.loads(feat_path.read_text(encoding="utf-8")).items() if d <= as_of_date}
        fl, vl = build_flow_and_vol_features(raw_feat, d_rows, cal_dates_pair)
        if as_of_date in fl:
            features.update(fl[as_of_date])
            has_flow = True
        if as_of_date in vl:
            features.update(vl[as_of_date])
            has_vol = True

    avail = available_sources(
        symbol,
        has_intraday=has_intraday,
        has_daily=has_daily,
        has_hkex_options=has_hkex,
        has_opend_flow=has_flow,
        has_opend_vol=has_vol,
    )
    return features, avail, as_of_ts


def run_once(
    symbols: Sequence[str],
    catalog_path: Path,
    *,
    data_root: Path = DEFAULT_DATA_ROOT,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    as_of_date: str = "latest",
    extra_1m_dir: Path | None = None,
    min_grade: int = 1,
    include_observation: bool = False,
) -> dict[str, Any]:
    """Run one stateless scan across `symbols` and return structured JSON payload."""
    resolved_date = _detect_latest_date(data_root) if as_of_date == "latest" else as_of_date
    catalog = load_signals_json(catalog_path) if catalog_path.is_file() else []

    hsi_daily = _index_daily_stats(data_root / "index" / "HK.800000_daily.csv.gz") if (data_root / "index" / "HK.800000_daily.csv.gz").is_file() else {}
    hstech_daily = _index_daily_stats(data_root / "index" / "HK.800700_daily.csv.gz") if (data_root / "index" / "HK.800700_daily.csv.gz").is_file() else {}
    hsi_intra = _index_intraday_ret_open(data_root / "index" / "HK.800000_1m.csv.gz", resolved_date) if (data_root / "index" / "HK.800000_1m.csv.gz").is_file() else {}
    hstech_intra = _index_intraday_ret_open(data_root / "index" / "HK.800700_1m.csv.gz", resolved_date) if (data_root / "index" / "HK.800700_1m.csv.gz").is_file() else {}

    cal_sorted = sorted(d for d in hsi_daily.keys() if d <= resolved_date)
    prev_td = [d for d in cal_sorted if d < resolved_date]
    cal_dates_pair = ([prev_td[-1], resolved_date] if prev_td else [resolved_date])

    # Compute causal T-1 market breadth across full daily universe (100% parity with research)
    breadth_by_date: dict[str, float] = {}
    daily_dir = data_root / "daily"
    if daily_dir.is_dir():
        up_by_d: dict[str, int] = {}
        tot_by_d: dict[str, int] = {}
        for p in sorted(daily_dir.glob("*.csv.gz")):
            rows = [r for r in _read_csv_gz(p) if r["time_key"][:10] < resolved_date]
            if len(rows) >= 2:
                c0, c1 = float(rows[-2]["close"]), float(rows[-1]["close"])
                d1 = rows[-1]["time_key"][:10]
                if c0 > 0:
                    tot_by_d[d1] = tot_by_d.get(d1, 0) + 1
                    if c1 > c0:
                        up_by_d[d1] = up_by_d.get(d1, 0) + 1
        for d1, tc in tot_by_d.items():
            breadth_by_date[d1] = up_by_d.get(d1, 0) / max(1, tc)

    raw_dqe_map: dict[str, Any] = {}
    for cand in (cache_dir / "hkex_dqe_raw_full.json.gz", cache_dir / DEV_DQE_FILENAME, cache_dir / "hkex_dqe_dev.json.gz"):
        if cand.is_file():
            with gzip.open(cand, "rt", encoding="utf-8") as f:
                raw_all = json.load(f)
            for s, dm in raw_all.items():
                raw_dqe_map[s] = {d: v for d, v in dm.items() if d <= resolved_date}
            break

    fb_map: dict[str, Any] = {}
    fb_path = data_root / "hkex_otm_daily_all.json.gz"
    if fb_path.is_file():
        with gzip.open(fb_path, "rt", encoding="utf-8") as f:
            raw_fb = json.load(f)
        for s, dm in raw_fb.items():
            fb_map[s] = {d: v for d, v in dm.items() if d <= resolved_date}

    results: list[dict[str, Any]] = []
    for sym in symbols:
        feats, avail, as_of_ts = _load_symbol_snapshot(
            sym, data_root, resolved_date, cal_dates_pair, raw_dqe_map, fb_map,
            hsi_daily, hstech_daily, hsi_intra, hstech_intra, breadth_by_date,
            extra_1m_dir=extra_1m_dir,
        )
        results.append(evaluate_symbol_snapshot(
            sym, feats, avail, catalog, as_of=as_of_ts,
            min_grade=min_grade, include_observation=include_observation,
        ))

    return {
        "ts_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "catalog_path": str(catalog_path),
        "catalog_count": len(catalog),
        "as_of_date": resolved_date,
        "symbols": results,
    }


def _format_human(payload: Mapping[str, Any]) -> str:
    lines = [
        f"[Signal Watch v1] as_of={payload['as_of_date']} | catalog={payload['catalog_count']} signals"
    ]
    for item in payload["symbols"]:
        lines.append(
            f"  {item['symbol']} ({item['as_of']}): "
            f"sources={item['available_sources']} | "
            f"loaded={len(item['loaded_signals'])} | skipped={len(item['skipped_signals'])}"
        )
        for sk in item["skipped_signals"]:
            detail = (
                f"missing: {', '.join(sk['missing_sources'])}"
                if sk.get("missing_sources")
                else sk.get("reason", "skipped")
            )
            lines.append(f"    [SKIP] {sk['signal_id']} ({detail})")
        if not item["active_signals"]:
            lines.append("    (no active trigger)")
        for act in item["active_signals"]:
            lines.append(
                f"    [TRIGGER] {act['direction_label']} {act['signal_id']} "
                f"| {act['grade_label']}={act['grade']} ({act['board']}) "
                f"| plateau={act['plateau_window']} | reason={act['trigger_reason']}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Standalone read-only white-box signal watch.")
    ap.add_argument("--symbols", default="HK.00700,HK.00008", help="Comma-separated symbols (default: option + non-option)")
    ap.add_argument("--signals", default=str(DEFAULT_CATALOG_PATH), help="Path to approved signals JSON")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_ROOT), help="Local data root")
    ap.add_argument("--as-of-date", default="latest", help="Snapshot date YYYY-MM-DD or 'latest' (default: latest)")
    ap.add_argument("--extra-1m-dir", default="", help="Optional directory containing real 1m OHLC CSVs for non-option stocks")
    ap.add_argument("--min-grade", type=int, default=1, help="Minimum dev/sealed grade to activate (default: 1)")
    ap.add_argument("--include-observation", action="store_true", help="Include dev_observation_only candidates (for dry-run)")
    ap.add_argument("--once", action="store_true", help="Run once and exit")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output only")
    args = ap.parse_args(argv)

    syms = [s.strip() for s in args.symbols.split(",") if s.strip()]
    payload = run_once(
        syms,
        Path(args.signals),
        data_root=Path(args.data_dir),
        as_of_date=args.as_of_date,
        extra_1m_dir=Path(args.extra_1m_dir) if args.extra_1m_dir else None,
        min_grade=args.min_grade,
        include_observation=args.include_observation,
    )
    if args.as_json or not sys.stdout.isatty():
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(_format_human(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
