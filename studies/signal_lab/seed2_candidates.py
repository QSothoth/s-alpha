"""Predeclared pure-OHLCV Seed 2 schools; no selection or data access here.

Each row is a distinct mechanism, not a threshold sweep. Direction substitution
renders each mechanism as one pure long or pure short rule. Missing features suppress both directions
through signal_spec's finite mask. Relative-strength rules require real indices.
"""
from __future__ import annotations

import ast

from .signal_spec import SignalSpec, validate_signal_spec
from .sources import FIELD_TO_SOURCE

# Common round thresholds. Only parameters actually used by a rule are exported.
_THRESHOLDS = {
    "volume_min": 1.5, "quiet_max": 0.8, "wick_min": 0.5,
    "body_min": 0.5, "position_min": 0.2, "move_min": 0.002,
    "squeeze_max": 0.7, "expansion_min": 1.5, "balance_min": 0.3,
    "gap_min": 0.005, "stretch_min": 0.005,
    "oversold_min": 0.05, "exhaust_min": 0.03, "daily_volume_min": 2.0,
}

# (slug, expression template, mechanism). W1 freezes five mechanisms per school;
# W2 freezes four different mechanisms per school before its evaluation.
_RULES = {
    "sweep": {
        "W1": [
            ("wick_reclaim", "m5_{sweep} > 0 and m5_{wick} >= wick_min", "扫此前至多六根已观察棒极值后长影线收回"),
            ("volume_reclaim", "m5_{sweep} > 0 and m5_vol_ratio >= volume_min and m5_ret * {s} > 0", "扫单放量并收在反转方向"),
            ("fifteen_reclaim", "m15_{sweep} > 0 and m5_ret * {s} > 0", "十五分钟扫单后五分钟确认"),
            ("thirty_reclaim", "m30_{sweep} > 0 and (m5_close_pos - 0.5) * {s} >= position_min", "三十分钟极值收回并获小周期确认"),
            ("trend_reclaim", "m5_{sweep} > 0 and m30_trend * {s} > 0 and m5_ret * {s} > 0", "顺三十分钟趋势的流动性扫单"),
        ],
        "W2": [
            ("vwap_reclaim", "m5_{sweep} > 0 and intra_vwap_dev * {s} > 0", "扫单后重新站到成交均价有利一侧"),
            ("dual_sweep", "m5_{sweep} > 0 and m15_{sweep} > 0", "两个闭合周期共同扫单"),
            ("counterstretch", "m5_{sweep} > 0 and m60_ret * {s} < -move_min", "一小时逆向伸展后的五分钟扫单"),
            ("daily_context", "m15_{sweep} > 0 and d1_dist_ma20 * {s} > 0", "昨日均线背景中的十五分钟扫单"),
        ],
    },
    "squeeze": {
        "W1": [
            ("release", "m5_prev_range_ratio <= squeeze_max and m5_range_ratio >= expansion_min and m5_ret * {s} > 0", "前棒收缩后当前棒扩张"),
            ("quiet_break", "m15_range_ratio <= squeeze_max and m5_{break5} > 0 and m5_vol_ratio >= volume_min", "十五分钟压缩中五分钟放量突破"),
            ("thirty_cover", "m30_range_ratio <= squeeze_max and cov_5m_over_30m * {s} > 0", "压缩三十分钟棒被小周期覆盖"),
            ("volume_release", "m5_prev_range_ratio <= squeeze_max and m5_vol_ratio >= volume_min and m5_body_ratio >= body_min and m5_ret * {s} > 0", "缩幅后实体与成交量同步扩张"),
            ("hour_cover", "m60_range_ratio <= squeeze_max and cov_15m_over_60m * {s} > 0", "一小时收缩后十五分钟覆盖"),
        ],
        "W2": [
            ("nested_release", "m15_prev_range_ratio <= squeeze_max and m5_prev_range_ratio <= squeeze_max and m5_range_ratio >= expansion_min and m5_ret * {s} > 0", "大小周期共同收缩后小周期释放"),
            ("obv_release", "m15_range_ratio <= squeeze_max and m5_obv_balance * {s} >= balance_min and m5_ret * {s} > 0", "压缩期间成交量方向先行"),
            ("trend_release", "m30_range_ratio <= squeeze_max and m60_trend * {s} > 0 and m5_{break5} > 0", "大趋势中的中周期收缩突破"),
            ("vwap_release", "m5_prev_range_ratio <= squeeze_max and intra_vwap_cross * {s} > 0 and m5_vol_ratio >= volume_min", "缩幅后放量穿越成交均价"),
        ],
    },
    "absorption": {
        "W1": [
            ("high_volume_wick", "m5_vol_ratio >= volume_min and m5_{wick} >= wick_min and m5_ret * {s} > 0", "高成交长影线与反向收盘"),
            ("small_body", "m15_vol_ratio >= volume_min and m15_body_ratio <= 0.3 and (m15_close_pos - 0.5) * {s} >= position_min", "大成交小实体靠近有利端收盘"),
            ("narrow_effort", "m5_vol_ratio >= volume_min and m5_range_ratio <= squeeze_max and m5_ret * {s} > 0", "高成交低位移后的方向选择"),
            ("thirty_wick", "m30_{wick} >= wick_min and m30_vol_ratio >= volume_min and m5_ret * {s} > 0", "中周期承接或派发影线获小周期确认"),
            ("balance_divergence", "m5_ret * {s} > 0 and m5_obv_balance * {s} < -balance_min and m5_{wick} >= wick_min", "近期成交方向相反但当前拒绝继续推进"),
        ],
        "W2": [
            ("vwap_absorption", "m15_vol_ratio >= volume_min and m15_{wick} >= wick_min and intra_vwap_cross * {s} > 0", "中周期吸收后穿越成交均价"),
            ("hour_absorption", "m60_{wick} >= wick_min and m5_body_ratio >= body_min and m5_ret * {s} > 0", "小时影线背景下小周期实体确认"),
            ("daily_reversal", "d1_ret_1d * {s} < -move_min and m15_{wick} >= wick_min and m15_vol_ratio >= volume_min and m5_ret * {s} > 0", "昨日逆向运行后盘中吸收"),
            ("sweep_absorption", "m15_{sweep} > 0 and m5_range_ratio <= squeeze_max and m5_obv_balance * {s} >= balance_min", "扫单后缩幅但成交方向累积"),
        ],
    },
    "trend_pullback": {
        "W1": [
            ("five_into_thirty", "m30_trend * {s} > 0 and m5_{pullback} > 0", "三十分钟趋势里的五分钟缩量回调"),
            ("fifteen_into_hour", "m60_trend * {s} > 0 and m15_{pullback} > 0", "小时趋势里的十五分钟回调"),
            ("turn_after_pullback", "m15_{pullback} > 0 and m5_ret * {s} > 0 and m60_trend * {s} > 0", "回调中小周期转回大周期方向"),
            ("daily_pullback", "d1_dist_ma20 * {s} > 0 and m15_{pullback} > 0 and m5_ret * {s} > 0", "日线趋势内盘中回调转向"),
            ("quiet_retest", "m60_trend * {s} > 0 and m5_vol_ratio <= quiet_max and m5_{wick} >= wick_min", "大趋势中缩量影线回测"),
        ],
        "W2": [
            ("vwap_hold", "m30_trend * {s} > 0 and m5_{pullback} > 0 and intra_vwap_dev * {s} > 0", "成交均价有利侧的趋势回调"),
            ("daily_hour_alignment", "d1_dist_ma20 * {s} > 0 and m60_trend * {s} > 0 and m5_{pullback} > 0", "日线小时同向后的短周期回调"),
            ("cover_restart", "m30_{pullback} > 0 and cov_5m_over_15m * {s} > 0", "中周期回调后小周期覆盖重启"),
            ("balance_hold", "m15_{pullback} > 0 and m30_obv_balance * {s} >= balance_min and m5_ret * {s} > 0", "中周期成交方向保留的回调"),
        ],
    },
    "relative_strength": {
        "W1": [
            ("hsi_break", "intra_rel_hsi * {s} >= move_min and m5_{break5} > 0", "相对恒指领先并突破"),
            ("tech_cover", "intra_rel_hstech * {s} >= move_min and cov_5m_over_30m * {s} > 0", "相对科指领先并覆盖大周期"),
            ("dual_index", "intra_rel_hsi * {s} >= move_min and intra_rel_hstech * {s} >= move_min and m15_ret * {s} > 0", "相对两个指数同向领先"),
            ("daily_intraday", "(d1_ret_1d - d1_hsi_ret_1d) * {s} > 0 and intra_rel_hsi * {s} >= move_min and m5_ret * {s} > 0", "昨日与盘中相对强弱延续"),
            ("relative_pullback", "intra_rel_hsi * {s} >= move_min and m15_{pullback} > 0 and m5_ret * {s} > 0", "相对领先中的缩量回调"),
        ],
        "W2": [
            ("relative_sweep", "intra_rel_hsi * {s} >= move_min and m5_{sweep} > 0", "相对领先时扫单收回"),
            ("relative_vwap", "intra_rel_hstech * {s} >= move_min and intra_vwap_cross * {s} > 0", "相对科指领先后穿越成交均价"),
            ("market_countermove", "d1_hsi_ret_1d * {s} < -move_min and intra_rel_hsi * {s} >= move_min and m15_ret * {s} > 0", "昨日市场逆向后的个股独立运行"),
            ("relative_volume", "intra_rel_hsi * {s} >= move_min and m15_obv_balance * {s} >= balance_min and m5_vol_ratio >= volume_min", "相对领先与成交方向共振"),
        ],
    },
    "hk_session": {
        "W1": [
            ("opening_range", "intra_is_morning > 0 and intra_{or_dev} * {s} > 0 and m5_vol_ratio >= volume_min", "上午十五分钟开盘区间放量突破"),
            ("afternoon_restart", "intra_is_morning == 0 and intra_pm_open_ret * {s} >= move_min and m5_ret * {s} > 0", "午休后重新定价同向推进"),
            ("morning_extreme", "intra_is_morning == 0 and intra_{am_dev} * {s} > 0 and m5_vol_ratio >= volume_min", "下午突破上午已知极值"),
            ("early_cover", "intra_min_of_day >= 30 and intra_min_of_day <= 90 and cov_5m_over_30m * {s} > 0", "早盘闭合半小时后的覆盖"),
            ("late_trend", "intra_min_of_day >= 270 and m30_trend * {s} > 0 and m5_ret * {s} > 0 and intra_vwap_dev * {s} > 0", "尾盘顺中周期及成交均价方向"),
        ],
        "W2": [
            ("opening_rejection", "intra_is_morning > 0 and intra_min_of_day <= 90 and m15_{sweep} > 0", "早盘对初始区间的拒绝"),
            ("afternoon_vwap", "intra_is_morning == 0 and intra_min_of_day <= 210 and intra_vwap_cross * {s} > 0 and m5_vol_ratio >= volume_min", "午后首小时放量重穿均价"),
            ("afternoon_pullback", "intra_is_morning == 0 and intra_pm_open_ret * {s} >= move_min and m5_{pullback} > 0", "午后趋势中的第一次类型回调"),
            ("late_absorption", "intra_min_of_day >= 270 and m15_{wick} >= wick_min and m15_vol_ratio >= volume_min and m5_ret * {s} > 0", "尾盘成交集中时的吸收反转"),
        ],
    },
    "vwap": {
        "W1": [
            ("cross_volume", "intra_vwap_cross * {s} > 0 and m5_vol_ratio >= volume_min", "放量跨越当日成交均价"),
            ("slope_trend", "intra_vwap_slope_5m * {s} > 0 and intra_vwap_dev * {s} > 0 and m15_trend * {s} > 0", "均价斜率和十五分钟趋势一致"),
            ("stretched_rejection", "intra_vwap_dev * {s} < -stretch_min and m5_{wick} >= wick_min and m5_ret * {s} > 0", "远离均价后影线拒绝与反转"),
            ("cross_cover", "intra_vwap_cross * {s} > 0 and cov_5m_over_15m * {s} > 0", "成交均价跨越与小周期覆盖同步"),
            ("hold_pullback", "intra_vwap_dev * {s} > 0 and intra_vwap_slope_5m * {s} > 0 and m5_{pullback} > 0", "倾斜均价有利侧的缩量回测"),
        ],
        "W2": [
            ("cross_daily", "intra_vwap_cross * {s} > 0 and d1_dist_ma20 * {s} > 0", "昨日趋势方向的当日均价收复"),
            ("cross_absorption", "intra_vwap_cross * {s} > 0 and m15_{wick} >= wick_min", "均价收复伴随中周期吸收"),
            ("balance_trend", "intra_vwap_dev * {s} > 0 and m30_obv_balance * {s} >= balance_min and m5_ret * {s} > 0", "均价有利侧持续成交积累"),
            ("stretch_sweep", "intra_vwap_dev * {s} < -stretch_min and m15_{sweep} > 0", "偏离均价后的中周期扫单回归"),
        ],
    },
    "gaps": {
        "W1": [
            ("continuation", "(intra_day_open / d1_prev_close - 1) * {s} >= gap_min and m15_ret * {s} > 0 and m5_vol_ratio >= volume_min", "跳空后的同向量价延续"),
            ("fade", "(intra_day_open / d1_prev_close - 1) * {s} <= -gap_min and m5_ret * {s} > 0 and m5_{wick} >= wick_min", "逆跳空方向的影线修复"),
            ("filled_reclaim", "(intra_day_open / d1_prev_close - 1) * {s} <= -gap_min and (intra_day_close - d1_prev_close) * {s} >= 0 and intra_vwap_cross * {s} > 0", "缺口回补后跨越成交均价"),
            ("gap_pullback", "(intra_day_open / d1_prev_close - 1) * {s} >= gap_min and m5_{pullback} > 0 and m30_trend * {s} > 0", "同向跳空趋势的缩量回调"),
            ("gap_cover", "(intra_day_open / d1_prev_close - 1) * {s} >= gap_min and cov_15m_over_60m * {s} > 0", "跳空后中周期覆盖小时结构"),
        ],
        "W2": [
            ("unfilled_trend", "(intra_day_open / d1_prev_close - 1) * {s} >= gap_min and {unfilled} and intra_vwap_slope_5m * {s} > 0 and m5_ret * {s} > 0", "缺口未补且成交均价继续倾斜"),
            ("gap_absorption", "(intra_day_open / d1_prev_close - 1) * {s} <= -gap_min and m15_vol_ratio >= volume_min and m15_{wick} >= wick_min", "逆向跳空后的大成交拒绝"),
            ("daily_gap_alignment", "(intra_day_open / d1_prev_close - 1) * {s} >= gap_min and d1_ret_3d * {s} > 0 and m5_{break5} > 0", "既有日线动量上的跳空突破"),
            ("gap_pm_repair", "(intra_day_open / d1_prev_close - 1) * {s} <= -gap_min and intra_is_morning == 0 and intra_pm_open_ret * {s} >= move_min and m15_ret * {s} > 0", "早盘逆向缺口在午后修复"),
        ],
    },
    "volume_sequence": {
        "W1": [
            ("signed_accumulation", "m5_obv_balance * {s} >= balance_min and m5_ret * {s} > 0 and m5_vol_ratio >= volume_min", "短周期成交方向累积后再放量"),
            ("fifteen_accumulation", "m15_obv_balance * {s} >= balance_min and m5_{break5} > 0", "中周期成交累积后小周期突破"),
            ("quiet_to_loud", "m15_vol_ratio <= quiet_max and m5_vol_ratio >= volume_min and m5_ret * {s} > 0", "中周期安静后短周期成交突增"),
            ("direction_streak", "cov_5m_turn_count * {s} >= 3 and m5_vol_ratio >= volume_min and m30_trend * {s} > 0", "顺中周期的连续同向放量序列"),
            ("dual_balance", "m5_obv_balance * {s} >= balance_min and m30_obv_balance * {s} >= balance_min and m5_ret * {s} > 0", "快慢成交方向累积同向"),
        ],
        "W2": [
            ("balance_reversal", "m30_obv_balance * {s} < -balance_min and m5_obv_balance * {s} >= balance_min and m5_ret * {s} > 0", "慢周期成交相反但快周期先转向"),
            ("quiet_pullback_restart", "m15_{pullback} > 0 and m5_vol_ratio >= volume_min and m5_ret * {s} > 0", "缩量回调后放量重启"),
            ("hour_participation", "m60_obv_balance * {s} >= balance_min and m15_vol_ratio >= volume_min and m15_ret * {s} > 0", "小时成交累积与中周期参与度共振"),
            ("sweep_sequence", "m5_{sweep} > 0 and m15_obv_balance * {s} >= balance_min and m5_vol_ratio >= volume_min", "既有成交累积中的扫单放量"),
        ],
    },
}


def _render(template: str, side: int) -> str:
    return template.format(
        s=side, sweep="sweep_low" if side > 0 else "sweep_high",
        wick="lower_wick" if side > 0 else "upper_wick",
        pullback="pullback_up" if side > 0 else "pullback_down",
        break5="break_high_6" if side > 0 else "break_low_6",
        or_dev="or15_hi_dev" if side > 0 else "or15_lo_dev",
        am_dev="am_high_dev" if side > 0 else "am_low_dev",
        unfilled="intra_day_low > d1_prev_close" if side > 0 else "intra_day_high < d1_prev_close",
    )


def _spec(family: str, wave: str, slug: str, template: str, rationale: str, side: int) -> SignalSpec:
    if family == "gaps":
        template = "d1_prev_close > 0 and " + template
    long_expr = "m5_closed >= 1 and " + _render(template, 1)
    short_expr = "m5_closed >= 1 and " + _render(template, -1)
    names = {n.id for expr in (long_expr, short_expr)
             for n in ast.walk(ast.parse(expr, mode="eval")) if isinstance(n, ast.Name)}
    params = {k: v for k, v in _THRESHOLDS.items() if k in names}
    if not params:
        long_expr += " and m5_body_ratio >= body_min"
        short_expr += " and m5_body_ratio >= body_min"
        names.add("m5_body_ratio")
        params["body_min"] = _THRESHOLDS["body_min"]
    sources = tuple(sorted({FIELD_TO_SOURCE[n] for n in names if n in FIELD_TO_SOURCE}))
    if family == "gaps":
        sources = tuple(sorted(set(sources) | {"daily_bars"}))
    spec = SignalSpec(
        signal_id=f"seed2_{wave.lower()}_{family}_{slug}",
        name=f"{family}/{slug}", description=rationale, sources=sources,
        long_expr=long_expr if side > 0 else "",
        short_expr=short_expr if side < 0 else "", params=params,
        metadata={"family": family, "wave": wave, "rationale": rationale,
                  "seed": "seed2", "stage": "predeclared", "ohlcv_only": True,
                  "side": "long" if side > 0 else "short"},
    )
    validate_signal_spec(spec)
    return spec


def bare_seed() -> SignalSpec:
    """Original naked Seed 2, before school additions; identical to evolve.py."""
    return SignalSpec(
        signal_id="seed2_raw_xray", name="Seed 2 Raw X-Ray",
        description="闭合五分钟覆盖三十分钟结构，并伴随成交量及实体扩张。",
        sources=("intraday_bars",),
        long_expr="m5_closed >= 1 and cov_5m_over_30m >= 1 and m5_vol_ratio >= vr_min and m5_body_ratio >= body_min and intra_min_of_day >= min_start and intra_min_of_day <= min_end",
        short_expr="m5_closed >= 1 and cov_5m_over_30m <= -1 and m5_vol_ratio >= vr_min and m5_body_ratio >= body_min and intra_min_of_day >= min_start and intra_min_of_day <= min_end",
        params={"vr_min": 1.6, "body_min": 0.5, "min_start": 35.0, "min_end": 280.0},
        metadata={"family": "seed2", "wave": "bare", "seed": "seed2", "stage": "raw_xray", "ohlcv_only": True},
    )


def candidate_specs(wave: str = "W1") -> list[SignalSpec]:
    """Return one frozen wave (45 W1 / 36 W2); unknown waves fail closed."""
    wave = wave.upper()
    if wave not in ("W1", "W2"):
        raise ValueError(f"Unknown candidate wave {wave!r}")
    return [_spec(family, wave, *row, side=1 if (family_index + row_index + (wave == "W2")) % 2 == 0 else -1)
            for family_index, (family, waves) in enumerate(_RULES.items())
            for row_index, row in enumerate(waves[wave])]


def all_candidates() -> list[SignalSpec]:
    return candidate_specs("W1") + candidate_specs("W2")


def audit_candidates() -> list[SignalSpec]:
    """Two additional asymmetric W2 hypotheses; excluded from original 36."""
    return [
        _spec("sweep", "W2", "audit_daily_oversold_long",
              "d1_ret_3d <= -oversold_min and d1_dist_ma20 <= -oversold_min and m5_sweep_low_6 > 0 and m5_lower_wick >= wick_min",
              "日线三日下跌与均线超跌后，严格六根前棒低点扫单承接", side=1),
        _spec("sweep", "W2", "audit_daily_volume_exhaust_short",
              "d1_ret_1d >= exhaust_min and d1_vol_ratio_15d >= daily_volume_min and m5_sweep_high_6 > 0 and m5_upper_wick >= wick_min",
              "昨日大成交上涨后，严格六根前棒高点扫单拒绝追涨", side=-1),
    ]
