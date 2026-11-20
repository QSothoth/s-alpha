"""Disjoint PF1 inputs and a representative raw feature for each family."""
from studies.martin_luk.flow.rounds.PF0 import features as pf0, models

FAMILIES = {
    'momentum': ('best_prior60_gain_pct perf1_pct perf5_pct perf21_pct perf63_pct '
                 'rs_line_from_high63_pct up_days20 rs5_vs_qqq_pct rs_pos_days20 adx14 '
                 'di_spread14 stochastic_rsi macd_hist_pct macd_hist_change5 cci20 rsi2 '
                 'ibd_rs_percentile beta60 signed_streak'),
    'trend': ('ext_ema9_adr ext_ema50_adr ema_stack above_ema21_days20 avwap_base_high_adr '
              'avwap_base_low_adr avwap_big_gap_adr supertrend_distance supertrend_flip_days '
              'ichimoku_cloud_position ema21_slope10_pct sma50_slope10_pct sma200_slope10_pct '
              'avwap_high252_distance_adr avwap_low252_distance_adr avwap_gap_distance_adr '
              'ema21_retest_count'),
    'volatility': ('adr20_pct range_today_adr contract3_adr inside_day nr7 gap_today_adr '
                   'lod_stop_pct bollinger_width_percentile252 choppiness14 ttm_squeeze_days '
                   'outside_day vcp_contractions pullback_depth_adr drawdown5_adr'),
    'liquidity': 'dollar_vol20_M price',
    'volume': ('rvol3_20 rvol20 obv_high20_distance cmf20 mfi14 volume_profile_poc_distance_adr '
               'up_down_volume50 pvi_sma255_distance_pct chip_profit_share chip_concentration90'),
    'structure': ('base_length close_pos from_high252_pct new_high252 new_high50 over_prior_high_adr '
                  'days_since_10pct_gap from_high20_pct from_high50_adr '
                  'high50_distance_pct low252_distance_pct unfilled_gap_above_distance_adr '
                  'rising_swing_lows darvas_breakout high20_days bullish_engulfing pin_bar upper_pin_bar '
                  'doji bullish_marubozu morning_star chan_bottom_fractal chan_buy2 '
                  'chan_pivot_distance_adr smc_bos smc_choch smc_fvg_distance_adr '
                  'smc_order_block_distance_adr smc_low_sweep low20_lift'),
    'weekly': ('weekly_pivot_position weekly_rsi14 weekly_macd_hist_pct chan_weekly_buy '
               'weinstein_stage inside_week weekly_pin_bar weekly_close_position'),
    'peers': ('theme_strength_percentile theme_peers_scope theme_peers_moving theme_peer_ret5 '
              'theme_peer_ret1'
              ),
    'regime': 'stock_stage market_stage etf_stage',
}
FAMILIES = {name: tuple(fields.split()) for name, fields in FAMILIES.items()}
all_fields = [field for fields in FAMILIES.values() for field in fields]
assert len(all_fields) == len(set(all_fields)) and set(all_fields) == set(pf0.NAMES), (
    set(pf0.NAMES) - set(all_fields), set(all_fields) - set(pf0.NAMES))


def columns(name, family=()):
    if name == 'full':
        return tuple(range(len(models.TECHNICAL))), True
    fields = set(family) if name == 'only' else set(pf0.NAMES) - set(family)
    return tuple(i for i, field in enumerate(models.TECHNICAL) if field in fields), (
        set(pf0.STAGES) <= fields)
