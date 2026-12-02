#!/usr/bin/env python3
"""Modular Parameterized Multi-Factor Signal Engine (W37).

Maps strictly causal continuous factor vectors (`[-1, +1]`) computed by
`feature_panel` into user-facing directional signals (`多/空 L1..L3` or
intraday `L1..L2`) with short Chinese factor attribution.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / 'watch') not in sys.path:
    sys.path.insert(0, str(ROOT / 'watch'))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import feature_panel as fp  # noqa: E402
import mtf_radar as radar  # noqa: E402
import signal_eval as sev  # noqa: E402

MAX_ACTIVE_FACTORS = 6
ALLOWED_WEIGHT_VALUES = (-2, -1, 1, 2)
ALLOWED_D1_FILTERS = ('none', 'cap_l1', 'strict')

# Descriptive state labels when factor f_k > 0 (index 0) vs f_k < 0 (index 1)
FACTOR_STATE_LABELS_CN: dict[str, tuple[str, str]] = {
    'd1_trend': ('日线趋势偏多', '日线趋势偏空'),
    'mid_trend': ('中周期趋势上行', '中周期趋势下行'),
    'mtf_align': ('多周期顺势共振', '多周期共振走弱'),
    'bos_breakout': ('放量突破前高结构', '放量跌破前低结构'),
    'pullback_reclaim': ('顺势回踩收回', '反弹受阻回落'),
    'squeeze_release': ('波动挤压向上释放', '波动挤压向下破位'),
    'atr_compression': ('缩波蓄势向上突破', '缩波蓄势向下破位'),
    'rvol_tod': ('同时段放量走强', '同时段放量走弱'),
    'vwap_zscore': ('站稳VWAP上方延伸', '跌破VWAP深幅偏离'),
    'mid_ext_atr': ('中周期上方延伸扩张', '中周期下方深幅偏离'),
    'clv_absorption': ('下影放量承接收高', '上影放量抛压收低'),
    'cmf_mfi_flow': ('盘中量价资金净流入', '盘中量价资金净流出'),
    'mom_divergence': ('底背离动能修复', '顶背离动能衰减'),
    'realized_skew': ('短线正偏度脉冲上冲', '短线负偏度急杀释放'),
    'rs_vs_index': ('相对大盘走强', '相对大盘走弱'),
    'rs_intraday_rank': ('同池截面领涨', '同池截面领跌'),
    'us_opt_sweep_flow': ('美股期权大单看涨净流', '美股期权大单看跌净流'),
    'us_opt_sweep_burst': ('当日Call异动买盘突增', '当日Put异动买盘突增'),
    'us_opt_pc_z': ('美股P/C偏高(情绪偏空/恐慌)', '美股P/C偏低(看涨拥挤)'),
    'us_opt_iv_hv': ('美股隐含波动率溢价走高', '美股隐含波动率回落折价'),
    'us_opt_oi_skew': ('美股Call净增仓占优', '美股Put净增仓占优'),
    'us_opt_vol_surge': ('美股期权放量看涨倾斜', '美股期权放量看跌倾斜'),
    'us_cap_flow_z': ('美股前日主力净流入放量', '美股前日主力净流出'),
    'hk_cap_flow_z': ('港股前日主力净流入放量', '港股前日主力净流出'),
    'hk_opt_pc_z': ('港股P/C偏高', '港股P/C偏低'),
    'hk_opt_iv_hv': ('港股IV/HV溢价走高', '港股IV/HV溢价走低'),
    'hk_liquidity_tpb': ('港股盘口价位流动性充裕', '港股价位跨度偏窄'),
    'hk_otm_cp_z': ('港股虚值Call成交偏强', '港股虚值Put成交偏强'),
    'hk_otm_oi_skew': ('港股虚值Call净增仓占优', '港股虚值Put净增仓占优'),
    'hk_otm_iv_skew_chg': ('港股虚值Call IV相对走强', '港股虚值Put IV相对走强'),
    'hk_otm_vol_surge': ('港股深度虚值Call放量倾斜', '港股深度虚值Put放量倾斜'),
    'cn_index_rs': ('相对沪深300超额走强', '相对沪深300超额走弱'),
    'cn_style_spread': ('创业板/成长风格占优', '沪深300/大盘风格占优'),
    'cn_overext_fade': ('高位相对5日高点过热', '相对近高点回落偏低'),
}


@dataclass(frozen=True)
class SignalConfig:
    """Immutable signal parameterization for a single market and decision timeframe."""

    market: str
    decision_tf: int
    max_levels: int
    weights: dict[str, int]
    thresholds: tuple[float, ...]
    short_thresh_mult: float = 1.0
    min_agree_factors: int = 1
    d1_filter: str = 'none'
    skip_open_bars: int = 0
    skip_close_bars: int = 0
    cooldown_bars: int = 4
    allow_long: bool = True
    allow_short: bool = True
    include_featured: bool = True
    name: str = ''

    def __post_init__(self) -> None:
        mkt = self.market.upper()
        object.__setattr__(self, 'market', mkt)
        if mkt not in ('US', 'HK', 'CN'):
            raise ValueError(f'Unsupported market {self.market!r}')
        if self.decision_tf not in (5, 15, 30, 60):
            raise ValueError(f'Unsupported decision_tf={self.decision_tf}')
        if self.max_levels not in (2, 3):
            raise ValueError(f'max_levels must be 2 or 3, got {self.max_levels}')

        clean_w: dict[str, int] = {}
        allowed = set(fp.factors_for_market(mkt, include_featured=self.include_featured))
        for k, v in sorted(self.weights.items()):
            iv = int(v)
            if iv == 0:
                continue
            if k not in allowed:
                raise ValueError(f'Factor {k!r} not allowed for {mkt} (include_featured={self.include_featured})')
            if iv not in ALLOWED_WEIGHT_VALUES:
                raise ValueError(f'Weight for {k!r} must be in {ALLOWED_WEIGHT_VALUES}, got {iv}')
            clean_w[k] = iv
        if not (1 <= len(clean_w) <= MAX_ACTIVE_FACTORS):
            raise ValueError(f'Active factors must be in [1, {MAX_ACTIVE_FACTORS}], got {len(clean_w)}')
        object.__setattr__(self, 'weights', clean_w)

        th = tuple(float(x) for x in self.thresholds)
        if len(th) != self.max_levels:
            raise ValueError(f'Expected {self.max_levels} thresholds, got {len(th)}')
        for i, x in enumerate(th):
            if not (0.0 < x <= 100.0):
                raise ValueError(f'Threshold {x} out of (0, 100]')
            if i > 0 and x <= th[i - 1]:
                raise ValueError(f'Thresholds must be strictly increasing: {th}')
        object.__setattr__(self, 'thresholds', th)

        if self.short_thresh_mult <= 0.0:
            raise ValueError(f'short_thresh_mult must be > 0, got {self.short_thresh_mult}')
        if self.min_agree_factors < 1:
            raise ValueError(f'min_agree_factors must be >= 1, got {self.min_agree_factors}')
        if self.d1_filter not in ALLOWED_D1_FILTERS:
            raise ValueError(f'd1_filter must be in {ALLOWED_D1_FILTERS}, got {self.d1_filter!r}')
        if self.skip_open_bars < 0 or self.skip_close_bars < 0:
            raise ValueError('skip_open_bars and skip_close_bars must be >= 0')
        if self.cooldown_bars < 1:
            raise ValueError(f'cooldown_bars must be >= 1, got {self.cooldown_bars}')

    def weight_sum_abs(self) -> int:
        return sum(abs(v) for v in self.weights.values())

    def to_dict(self) -> dict:
        return {
            'name': self.name,
            'market': self.market,
            'decision_tf': self.decision_tf,
            'max_levels': self.max_levels,
            'weights': dict(self.weights),
            'thresholds': list(self.thresholds),
            'short_thresh_mult': self.short_thresh_mult,
            'min_agree_factors': self.min_agree_factors,
            'd1_filter': self.d1_filter,
            'skip_open_bars': self.skip_open_bars,
            'skip_close_bars': self.skip_close_bars,
            'cooldown_bars': self.cooldown_bars,
            'allow_long': self.allow_long,
            'allow_short': self.allow_short,
            'include_featured': self.include_featured,
        }

    @classmethod
    def from_dict(cls, obj: dict) -> 'SignalConfig':
        return cls(
            market=str(obj['market']),
            decision_tf=int(obj['decision_tf']),
            max_levels=int(obj['max_levels']),
            weights={str(k): int(v) for k, v in obj['weights'].items()},
            thresholds=tuple(float(x) for x in obj['thresholds']),
            short_thresh_mult=float(obj.get('short_thresh_mult', 1.0)),
            min_agree_factors=int(obj.get('min_agree_factors', 1)),
            d1_filter=str(obj.get('d1_filter', 'none')),
            skip_open_bars=int(obj.get('skip_open_bars', 0)),
            skip_close_bars=int(obj.get('skip_close_bars', 0)),
            cooldown_bars=int(obj.get('cooldown_bars', 4)),
            allow_long=bool(obj.get('allow_long', True)),
            allow_short=bool(obj.get('allow_short', True)),
            include_featured=bool(obj.get('include_featured', True)),
            name=str(obj.get('name', '')),
        )


def regular_close_minute_for_tf(market: str, decision_tf: int) -> int:
    """Return regular scheduled final decision-bar close minute for static close gating."""
    prof = radar.get_profile(market)
    sessions = prof.sessions_for(decision_tf)
    s_start, s_end = sessions[-1]
    anchor = s_start - 1
    return anchor + ((s_end - anchor) // decision_tf) * decision_tf


def _build_reason_cn(
    feat_row: dict[str, float],
    weights: dict[str, int],
    side: int,
    d1_bias: str,
) -> str:
    """Summarize top 1-2 aligned factors in concise plain Chinese."""
    ranked: list[tuple[float, str, int, float]] = []
    for k, w in weights.items():
        val = float(feat_row.get(k, 0.0))
        contrib = side * w * val
        if contrib > 0.05:
            ranked.append((contrib, k, w, val))
    ranked.sort(key=lambda x: x[0], reverse=True)
    if not ranked:
        # Fallback to largest absolute weight factor
        top_k, top_w = max(weights.items(), key=lambda kv: abs(kv[1]))
        lbl = fp.FACTOR_LABELS_CN.get(top_k, top_k)
        return f'{lbl}({"多" if side > 0 else "空"})'

    parts: list[str] = []
    top_c = ranked[0][0]
    for idx, (contrib, k, w, val) in enumerate(ranked[:2]):
        if idx == 1 and contrib < 0.30 * top_c:
            break
        pair = FACTOR_STATE_LABELS_CN.get(k)
        if pair is not None:
            desc = pair[0] if val >= 0.0 else pair[1]
        else:
            desc = fp.FACTOR_LABELS_CN.get(k, k)
        if w < 0:
            desc = f'{desc}(逆向)'
        parts.append(desc)
    text = ' + '.join(parts)
    if (side == 1 and d1_bias == 'BEAR') or (side == -1 and d1_bias == 'BULL'):
        text += f' [逆D1:{d1_bias}]'
    return text


def evaluate_bar_decision(
    feat_row: dict[str, float],
    d1_bias: str,
    config: SignalConfig,
    *,
    denom: float | None = None,
) -> tuple[int, int, float, int]:
    """Compute `(side, level, signed_score, agree_count)` for one bar. Returns `side=0, level=0` when idle."""
    w_denom = denom if denom is not None else float(config.weight_sum_abs())
    if w_denom <= 0.0:
        return 0, 0, 0.0, 0

    raw = 0.0
    for k, w in config.weights.items():
        raw += w * float(feat_row.get(k, 0.0))
    score = max(-100.0, min(100.0, 100.0 * raw / w_denom))

    if score > 0.0:
        if not config.allow_long:
            return 0, 0, score, 0
        side = 1
        mag = score
        thresh_seq = config.thresholds
    elif score < 0.0:
        if not config.allow_short:
            return 0, 0, score, 0
        side = -1
        mag = -score
        thresh_seq = tuple(t * config.short_thresh_mult for t in config.thresholds)
    else:
        return 0, 0, 0.0, 0

    if mag < thresh_seq[0]:
        return 0, 0, score, 0

    if config.d1_filter == 'strict':
        if (side == 1 and d1_bias == 'BEAR') or (side == -1 and d1_bias == 'BULL'):
            return 0, 0, score, 0

    level = 1
    for idx in range(1, len(thresh_seq)):
        if mag >= thresh_seq[idx]:
            level = idx + 1

    agree = 0
    for k, w in config.weights.items():
        if side * w * float(feat_row.get(k, 0.0)) > 0.15:
            agree += 1
    if level >= 2 and agree < config.min_agree_factors:
        level = 1

    if config.d1_filter == 'cap_l1':
        if (side == 1 and d1_bias == 'BEAR') or (side == -1 and d1_bias == 'BULL'):
            level = 1

    return side, min(level, config.max_levels), score, agree


def score_symbol_config(
    item: dict,
    config: SignalConfig,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[sev.SignalEvent]:
    """Score one symbol strictly causally under `config`, emitting deduplicated SignalEvents.

    Uses precomputed `_dec_bars`/`_feat_rows`/`_d_biases` ONLY when `_feat_decision_tf`
    matches `config.decision_tf`. Otherwise recomputes features cleanly via
    `feature_panel.compute_symbol_features` (required for `S-G1` prefix audit).
    """
    code = item['code']
    prof = radar.get_profile(config.market)
    use_cache = (
        '_dec_bars' in item
        and '_feat_rows' in item
        and '_d_biases' in item
        and item.get('_feat_decision_tf') == config.decision_tf
    )
    if use_cache:
        dec_bars = item['_dec_bars']
        feat_rows = item['_feat_rows']
        d_biases = item['_d_biases']
    else:
        dec_bars, feat_rows, d_biases = fp.compute_symbol_features(
            item,
            market=config.market,
            decision_tf=config.decision_tf,
            mid_tf=prof.mid_tf,
            include_featured=config.include_featured,
        )

    if not dec_bars:
        return []

    last_close_min = regular_close_minute_for_tf(config.market, config.decision_tf)
    skip_after_min = last_close_min - config.skip_close_bars * config.decision_tf
    denom = float(config.weight_sum_abs())

    raw_events: list[sev.SignalEvent] = []
    cur_day: str | None = None
    day_bar_idx = 0
    for b, frow, dbias in zip(dec_bars, feat_rows, d_biases):
        if b.day != cur_day:
            cur_day = b.day
            day_bar_idx = 0
        else:
            day_bar_idx += 1

        if day_bar_idx < config.skip_open_bars:
            continue
        if config.skip_close_bars > 0:
            bm = radar._parse_intraday_minute(b.time_key)
            if bm is not None and bm > skip_after_min:
                continue

        side, level, score, _agree = evaluate_bar_decision(frow, dbias, config, denom=denom)
        if side == 0 or level <= 0:
            continue
        reason = _build_reason_cn(frow, config.weights, side, dbias)
        raw_events.append(
            sev.SignalEvent(
                code=code,
                time_key=b.time_key,
                day=b.day,
                side=side,
                level=level,
                score=round(score, 2),
                reason=reason,
                archetype=config.name or f'{config.market}_{config.decision_tf}M_L{config.max_levels}',
            )
        )

    t2idx = {b.time_key: i for i, b in enumerate(dec_bars)}
    deduped = sev.deduplicate_signals(
        raw_events, t2idx, cooldown_bars=config.cooldown_bars, max_levels=config.max_levels
    )
    if start_date is not None or end_date is not None:
        deduped = [
            ev for ev in deduped
            if (start_date is None or ev.day >= start_date)
            and (end_date is None or ev.day <= end_date)
        ]
    return deduped


def render_signal_card_preview(
    ev: sev.SignalEvent | None,
    *,
    code: str | None = None,
    price: float | None = None,
    score_idle: float | None = None,
) -> str:
    """Format a user-friendly Chinese watch-signal card line (`多 L3` / `空 L2` / `观望`)."""
    sym = ev.code if ev is not None else (code or 'UNKNOWN')
    px_str = f' @ {price:.2f}' if price is not None else ''
    if ev is None:
        sc_str = f' (得分 {score_idle:+.1f})' if score_idle is not None else ''
        return f'[{sym}]{px_str} 观望{sc_str}: 未达到触发强度阈值'
    side_cn = '多' if ev.side > 0 else '空'
    return f'[{ev.time_key}] {sym}{px_str} | {side_cn} L{ev.level} (得分 {ev.score:+.1f}) | 理由: {ev.reason}'
