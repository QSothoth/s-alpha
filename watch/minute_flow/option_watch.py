#!/usr/bin/env python3
"""Read-only intraday HK option block / unusual-activity monitor (0 subscriptions, 0 history quota).

Two independent sources, both explicitly tagged in every alert and JSONL record:
  1. `futu_option_event`: Futu `get_option_event(HK_SECURITY)` single-print unusual list.
  2. `snapshot_otm_block`: periodic `get_market_snapshot` delta scan over OTM contracts.
"""
from __future__ import annotations

import math
import json
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

SOURCE_LABELS_CN = {
    "futu_option_event": "富途异动接口",
    "snapshot_otm_block": "深虚快照增量",
}


def compute_otm_pct(option_type: str, strike: float, spot: float) -> float | None:
    if not spot or spot <= 0 or not strike or strike <= 0:
        return None
    kind = str(option_type).upper()
    if kind.startswith("P"):
        return (spot - strike) / spot * 100.0
    if kind.startswith("C"):
        return (strike - spot) / spot * 100.0
    return None


def infer_aggressor(avg_px: float | None, bid: float | None, ask: float | None) -> str:
    if avg_px is None or bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        return "NEUTRAL"
    span = ask - bid
    if span <= 1e-9:
        if avg_px >= ask:
            return "BUY"
        if avg_px <= bid:
            return "SELL"
        return "NEUTRAL"
    pos = (avg_px - bid) / span
    if pos >= 0.65:
        return "BUY"
    if pos <= 0.35:
        return "SELL"
    return "NEUTRAL"


def filter_futu_option_events(
    df: pd.DataFrame | None,
    *,
    day: str,
    pool: set[str],
    cfg: Mapping[str, Any],
) -> list[dict[str, Any]]:
    if df is None or df.empty or not cfg.get("enabled", True):
        return []
    min_otm = float(cfg.get("min_otm_pct", 10.0))
    max_otm = float(cfg.get("max_otm_pct", 45.0))
    min_vol = int(cfg.get("min_volume", 300))
    min_turn = float(cfg.get("min_turnover_hkd", 200_000.0))
    out: list[dict[str, Any]] = []
    if not {"option_code", "fill_time", "volume", "turnover", "otm"}.issubset(df):
        return []
    numeric = ("volume", "turnover", "otm", "strike_price", "underlying_price",
               "price", "iv", "vo_ratio", "dte")
    fields = ("option_code", "fill_time", "owner_code", "option_type", "strike_time",
              "ticker_type", "sentiment", *numeric)
    for record in df.loc[:, [key for key in fields if key in df]].to_dict("records"):
        row = {key: value for key, value in record.items()
               if pd.api.types.is_scalar(value) and pd.notna(value)}
        if not row.get("option_code") or any(key not in row for key in ("volume", "turnover", "otm")):
            continue
        try:
            for key in numeric:
                if key not in row:
                    continue
                row[key] = float(row[key])
                if not math.isfinite(row[key]):
                    raise ValueError(key)
        except (TypeError, ValueError):
            continue
        fill_time = str(row.get("fill_time") or "")
        if not fill_time.startswith(day):
            continue
        owner = str(row.get("owner_code") or "")
        if pool and owner not in pool:
            continue
        otm_val = row["otm"]
        if not (min_otm <= otm_val <= max_otm):
            continue
        vol = int(row.get("volume") or 0)
        turn = float(row.get("turnover") or 0.0)
        if vol < min_vol or turn < min_turn:
            continue
        out.append({
            "source": "futu_option_event",
            "source_label_cn": SOURCE_LABELS_CN["futu_option_event"],
            "day": day,
            "time": fill_time,
            "symbol": owner,
            "option_code": str(row.get("option_code") or ""),
            "option_type": str(row.get("option_type") or "").upper(),
            "strike_price": float(row.get("strike_price") or 0.0),
            "strike_time": str(row.get("strike_time") or ""),
            "spot_px": float(row.get("underlying_price") or 0.0),
            "otm_pct": round(otm_val, 2),
            "side": str(row.get("ticker_type") or "NEUTRAL").upper(),
            "sentiment": str(row.get("sentiment") or "").upper(),
            "volume": vol,
            "turnover_hkd": round(turn, 2),
            "price": float(row.get("price") or 0.0),
            "iv": round(float(row.get("iv") or 0.0), 2),
            "vo_ratio": round(row["vo_ratio"], 2) if "vo_ratio" in row else None,
            "dte": int(row.get("dte") or 0),
            "paired": False,
        })
    return out


class SnapshotOtmBlockDetector:
    """Stateful delta detector over periodic `get_market_snapshot` polls."""

    def __init__(self, cfg: Mapping[str, Any]):
        self.cfg = cfg
        self.prev: dict[str, tuple[int, float]] = {}
        self.last_alert: dict[str, tuple[float, int]] = {}  # option_code -> (ts_sec, d_vol)

    def select_candidates(self, chains_df: pd.DataFrame, spot_by_owner: Mapping[str, float]) -> list[str]:
        if chains_df is None or chains_df.empty:
            return []
        lo = float(self.cfg.get("prefilter_min_otm_pct", 8.0))
        hi = float(self.cfg.get("max_otm_pct", 45.0))
        if not {"code", "stock_owner", "strike_price", "option_type"}.issubset(chains_df):
            return []
        spot = pd.to_numeric(chains_df.stock_owner.map(spot_by_owner), errors="coerce")
        strike = pd.to_numeric(chains_df.strike_price, errors="coerce")
        kind = chains_df.option_type.astype("string").str.upper()
        put = kind.str.startswith("P", na=False)
        call = kind.str.startswith("C", na=False)
        pct = (strike - spot).where(call, spot - strike) / spot.where(spot > 0) * 100
        valid = (put | call) & (strike > 0) & pct.between(lo, hi)
        return chains_df.code[valid].dropna().astype(str).loc[lambda x: x != ""].unique().tolist()

    def update(
        self,
        snap_df: pd.DataFrame | None,
        spot_by_owner: Mapping[str, float],
        *,
        day: str,
        now_str: str,
        now_ts: float,
    ) -> list[dict[str, Any]]:
        if snap_df is None or snap_df.empty or not self.cfg.get("enabled", True):
            return []
        min_otm = float(self.cfg.get("min_otm_pct", 10.0))
        max_otm = float(self.cfg.get("max_otm_pct", 45.0))
        min_vol = int(self.cfg.get("min_volume", 500))
        min_turn = float(self.cfg.get("min_turnover_hkd", 200_000.0))
        min_vol_only = int(self.cfg.get("min_volume_only", 1000))
        min_rel = float(self.cfg.get("min_rel_jump", 0.25))
        cooldown_sec = float(self.cfg.get("cooldown_min", 30)) * 60.0

        alerts: list[dict[str, Any]] = []
        if not {"code", "volume", "turnover"}.issubset(snap_df):
            return alerts
        volumes = pd.to_numeric(snap_df.volume, errors="coerce").to_numpy(dtype=float, na_value=float("nan"))
        turnovers = pd.to_numeric(snap_df.turnover, errors="coerce").to_numpy(dtype=float, na_value=float("nan"))
        for i, (code, volume, turn) in enumerate(zip(snap_df.code, volumes, turnovers)):
            if not isinstance(code, str) or not code or not math.isfinite(volume) or not math.isfinite(turn):
                continue
            vol = int(volume)
            previous = self.prev.get(code)
            self.prev[code] = (vol, turn)
            if previous is None:
                continue
            prev_vol, prev_turn = previous
            d_vol = vol - prev_vol
            d_turn = turn - prev_turn
            # Volume without matching turnover (seen live: +1047 lots, +0 HKD) has no price or side; skip it.
            if d_vol <= 0 or d_turn <= 0:
                continue
            if not ((d_vol >= min_vol and d_turn >= min_turn) or d_vol >= min_vol_only):
                continue
            if prev_vol > 0 and (d_vol / prev_vol) < min_rel:
                continue
            row = snap_df.iloc[i].dropna().to_dict()
            try:
                for key in ("option_strike_price", "strike_price", "option_contract_multiplier",
                            "last_price", "bid_price", "ask_price", "option_implied_volatility"):
                    if key in row:
                        row[key] = float(row[key])
                        if not math.isfinite(row[key]):
                            raise ValueError(key)
            except (TypeError, ValueError):
                continue
            owner = str(row.get("stock_owner") or "")
            spot = float(spot_by_owner.get(owner) or 0.0)
            opt_type = str(row.get("option_type") or "").upper()
            strike = float(row.get("option_strike_price") or row.get("strike_price") or 0.0)
            otm = compute_otm_pct(opt_type, strike, spot)
            if otm is None or not (min_otm <= otm <= max_otm):
                continue

            paired = False
            last = self.last_alert.get(code)
            if last is not None:
                last_ts, last_vol = last
                if now_ts - last_ts < cooldown_sec:
                    # Allow paired print (same size within 10%) to break cooldown and highlight
                    if last_vol > 0 and abs(d_vol - last_vol) / last_vol <= 0.10:
                        paired = True
                    else:
                        continue
            self.last_alert[code] = (now_ts, d_vol)

            mult = float(row.get("option_contract_multiplier") or 0.0)
            avg_px = d_turn / (d_vol * mult) if mult > 0 else None
            bid = float(row.get("bid_price") or 0.0) or None
            ask = float(row.get("ask_price") or 0.0) or None
            side = infer_aggressor(avg_px, bid, ask)
            sentiment = ""
            if opt_type.startswith("P") and side == "SELL":
                sentiment = "BULLISH"
            elif opt_type.startswith("C") and side == "BUY":
                sentiment = "BULLISH"
            elif opt_type.startswith("P") and side == "BUY":
                sentiment = "BEARISH"
            elif opt_type.startswith("C") and side == "SELL":
                sentiment = "BEARISH"

            alerts.append({
                "source": "snapshot_otm_block",
                "source_label_cn": SOURCE_LABELS_CN["snapshot_otm_block"],
                "day": day,
                "time": now_str,
                "symbol": owner,
                "option_code": code,
                "option_type": opt_type,
                "strike_price": strike,
                "strike_time": str(row.get("strike_time") or ""),
                "spot_px": spot,
                "otm_pct": round(otm, 2),
                "side": side,
                "sentiment": sentiment,
                "volume": d_vol,
                "total_volume": vol,
                "turnover_hkd": round(d_turn, 2),
                "price": round(avg_px, 4) if avg_px is not None else float(row.get("last_price") or 0.0),
                "bid_price": bid,
                "ask_price": ask,
                "iv": round(float(row.get("option_implied_volatility") or 0.0), 2),
                "paired": paired,
            })
        return alerts


def format_option_alert_push(ev: Mapping[str, Any], name_cn: str = "") -> tuple[str, str]:
    src_label = ev.get("source_label_cn") or SOURCE_LABELS_CN.get(str(ev.get("source", "")), str(ev.get("source", "")))
    opt_type = str(ev.get("option_type") or "")
    side_cn = {"BUY": "偏买", "SELL": "偏卖"}.get(str(ev.get("side") or ""), "方向不明")
    sent_cn = {"BULLISH": "看多", "BEARISH": "看空"}.get(str(ev.get("sentiment") or ""), "")
    pair_tag = "⚡成对大宗 " if ev.get("paired") else ""
    head = f"🟡期权异动·观察 {pair_tag}{ev['symbol']} {name_cn}".strip()
    summary = f"{head} {opt_type} +{ev['volume']}张 {sent_cn}".strip()[:95]
    trade = f"{str(ev.get('time', ''))[11:16]} +{ev['volume']:,} 张"
    if ev.get("turnover_hkd"):
        trade += f" / {float(ev['turnover_hkd']) / 1e4:,.0f} 万港元"
    expiry = str(ev.get("strike_time") or "")[:10]
    if expiry[:4] == str(ev.get("time", ""))[:4]:
        expiry = expiry[5:]
    lines = [
        f"### {head}",
        "",
        f"- **合约**：{opt_type} {float(ev.get('strike_price') or 0):g} · {expiry} 到期 · 虚值 {float(ev.get('otm_pct') or 0):.1f}%",
        f"- **成交**：{trade}，均价 {ev.get('price')}，IV {float(ev.get('iv') or 0):.0f}%",
        f"- **方向**：{side_cn}{f'（{sent_cn}）' if sent_cn else ''}",
        f"- **正股**：现价 {ev.get('spot_px')}",
    ]
    if ev.get("vo_ratio") is not None:
        lines.append(f"- **量仓比**：{ev['vo_ratio']}（距到期 {ev.get('dte')} 天）")
    lines.append(f"- **来源**：{src_label}")
    return summary, "\n".join(lines)


def load_alerted_option_codes(jsonl_path: Path) -> list[str]:
    if not jsonl_path.is_file():
        return []
    codes: list[str] = []
    seen: set[str] = set()
    with jsonl_path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            c = str(rec.get("option_code") or "")
            if c and c not in seen:
                seen.add(c)
                codes.append(c)
    return codes
