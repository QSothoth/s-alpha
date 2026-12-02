#!/usr/bin/env python3
"""Multi-Market Causal Feature Panel & Compact Cache Builder (W37).

Builds memory-bounded caches under `data/watch-signal-w37-cache/{us,hk,cn}/`
with ZERO OpenD `request_history_kline` calls, and computes strictly causal
normalized features (`[-1.0, +1.0]`) for US, HK, and CN signal optimization.

Causality contract:
  - Daily bars and daily featured data (`option_stats`, `iv`, `capital_flow`)
    available on intraday bar `D HH:MM:SS` are STRICTLY restricted to `date < D`.
  - Intraday option sweeps are STRICTLY restricted to `fill_time <= bar.time_key`.
  - Intraday time-of-day volume medians (`rvol_tod`) use strictly prior sessions.
  - Cross-sectional pool snapshots (`pool_stats`) at `tk` aggregate strictly
    bars with `time_key == tk` from prior-or-current `<= tk` closes.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict, deque
import csv
from dataclasses import dataclass
import gzip
import json
import math
from pathlib import Path
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / 'watch') not in sys.path:
    sys.path.insert(0, str(ROOT / 'watch'))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import mtf_radar as radar  # noqa: E402
from mtf_radar import Bar  # noqa: E402
import smc_watch  # noqa: E402
import watch_eval as wev  # noqa: E402

CACHE_ROOT = ROOT / 'data' / 'watch-signal-w37-cache'

# Frozen W37 Universes (mirrored in studies/watch_signal/notes/W37_SIGNAL_PREREG.md)
US_70 = (
    'ACMR', 'AEO', 'AMKR', 'ANET', 'APO', 'ARM', 'AS', 'ASML', 'ASTS', 'B',
    'BA', 'BAC', 'BB', 'BBWI', 'BE', 'BEKE', 'BIDU', 'BMNR', 'BTU', 'BYND',
    'CCJ', 'COHR', 'COIN', 'CRSP', 'CRWV', 'DELL', 'DPRO', 'EOSE', 'F', 'FCEL',
    'GME', 'HOOD', 'JD', 'MARA', 'MRNA', 'MRVL', 'MSTR', 'NBIS', 'NFLX', 'NKE',
    'NOK', 'NVAX', 'NVO', 'OKTA', 'ONDS', 'ONON', 'ORCL', 'OSCR', 'PCG', 'PDD',
    'PFE', 'PLTR', 'RCL', 'RDDT', 'RH', 'RILY', 'RIVN', 'RKLB', 'ROKU', 'S',
    'SCCO', 'SIG', 'SMMT', 'SOFI', 'TOST', 'TSM', 'WBD', 'WMT', 'WULF', 'ZS',
)

HK_40 = (
    'HK.00005', 'HK.00100', 'HK.00175', 'HK.00388', 'HK.00700', 'HK.00857',
    'HK.00883', 'HK.00939', 'HK.00941', 'HK.00981', 'HK.00992', 'HK.01024',
    'HK.01093', 'HK.01211', 'HK.01299', 'HK.01347', 'HK.01378', 'HK.01398',
    'HK.01801', 'HK.01810', 'HK.02208', 'HK.02259', 'HK.02269', 'HK.02318',
    'HK.02513', 'HK.02628', 'HK.02899', 'HK.03690', 'HK.03750', 'HK.03988',
    'HK.03993', 'HK.06160', 'HK.06869', 'HK.09660', 'HK.09868', 'HK.09888',
    'HK.09926', 'HK.09988', 'HK.09992', 'HK.09999',
)

CN_40 = (
    'SH.600176', 'SH.600183', 'SH.600309', 'SH.600487', 'SH.600519', 'SH.600522',
    'SH.600584', 'SH.601138', 'SH.601318', 'SH.601899', 'SH.603259', 'SH.603986',
    'SH.688008', 'SH.688012', 'SH.688256', 'SH.688498', 'SH.688825', 'SH.688981',
    'SZ.000001', 'SZ.000063', 'SZ.000333', 'SZ.000725', 'SZ.000858', 'SZ.000938',
    'SZ.000977', 'SZ.001309', 'SZ.002156', 'SZ.002281', 'SZ.002384', 'SZ.002415',
    'SZ.002475', 'SZ.002594', 'SZ.300285', 'SZ.300308', 'SZ.300394', 'SZ.300408',
    'SZ.300476', 'SZ.300502', 'SZ.300750', 'SZ.300795',
)

COMMON_KLINE_FACTORS = (
    'd1_trend',
    'mid_trend',
    'mtf_align',
    'bos_breakout',
    'pullback_reclaim',
    'squeeze_release',
    'atr_compression',
    'rvol_tod',
    'vwap_zscore',
    'mid_ext_atr',
    'clv_absorption',
    'cmf_mfi_flow',
    'mom_divergence',
    'realized_skew',
    'rs_vs_index',
    'rs_intraday_rank',
)

US_FEATURED_FACTORS = (
    'us_opt_sweep_flow',
    'us_opt_sweep_burst',
    'us_opt_pc_z',
    'us_opt_iv_hv',
    'us_opt_oi_skew',
    'us_opt_vol_surge',
    'us_cap_flow_z',
)

HK_FEATURED_FACTORS = (
    'hk_cap_flow_z',
    'hk_opt_pc_z',
    'hk_opt_iv_hv',
    'hk_liquidity_tpb',
    'hk_otm_cp_z',
    'hk_otm_oi_skew',
    'hk_otm_iv_skew_chg',
    'hk_otm_vol_surge',
)

CN_FEATURED_FACTORS = (
    'cn_index_rs',
    'cn_style_spread',
    'cn_overext_fade',
)

FACTOR_LABELS_CN = {
    'd1_trend': '日线趋势',
    'mid_trend': '中周期趋势',
    'mtf_align': '多周期共振',
    'bos_breakout': '放量结构突破',
    'pullback_reclaim': '顺势回踩收回',
    'squeeze_release': '波动挤压释放',
    'atr_compression': '缩波放量突破',
    'rvol_tod': '同时段放量',
    'vwap_zscore': '盘中VWAP偏离',
    'mid_ext_atr': '中周期延伸偏离',
    'clv_absorption': 'K线实体承接/抛压',
    'cmf_mfi_flow': '盘中量价资金流',
    'mom_divergence': '动量背离',
    'realized_skew': '短线收益偏度',
    'rs_vs_index': '相对大盘强弱',
    'rs_intraday_rank': '同池截面强弱',
    'us_opt_sweep_flow': '美股期权大单净流',
    'us_opt_sweep_burst': '当日Call/Put异动突增',
    'us_opt_pc_z': '美股P/C成交比偏离',
    'us_opt_iv_hv': '美股隐含/历史波动差',
    'us_opt_oi_skew': '美股Call/Put未平仓差',
    'us_opt_vol_surge': '美股期权放量倾向',
    'us_cap_flow_z': '美股主力日资金流',
    'hk_cap_flow_z': '港股主力日资金流',
    'hk_opt_pc_z': '港股P/C成交比偏离',
    'hk_opt_iv_hv': '港股隐含/历史波动差',
    'hk_liquidity_tpb': '港股价位流动性质量',
    'hk_otm_cp_z': '港股虚值C/P成交偏离',
    'hk_otm_oi_skew': '港股虚值净增仓偏斜',
    'hk_otm_iv_skew_chg': '港股虚值IV偏度变化',
    'hk_otm_vol_surge': '港股虚值流动性放量倾斜',
    'cn_index_rs': 'A股相对沪深300强弱',
    'cn_style_spread': 'A股成长/大盘风格共振',
    'cn_overext_fade': 'A股高位过热偏离',
}

MARKET_SPLITS = {
    'US': {
        'train': ('2025-10-01', '2026-03-31'),
        'val': ('2026-04-01', '2026-06-30'),
        'blind': ('2026-07-01', '2026-09-25'),
        'warmup_start': '2025-06-01',
    },
    'HK': {
        'train': ('2025-06-02', '2026-04-30'),
        'val': ('2026-05-01', '2026-07-31'),
        'blind': ('2026-08-01', '2026-09-23'),
        'warmup_start': '2025-02-01',
    },
    'CN': {
        'train': ('2026-07-27', '2026-09-30'),
        'val': ('2026-10-08', '2026-10-30'),
        'blind': ('2026-11-02', '2026-11-23'),
        'warmup_start': '2026-03-01',
    },
}


def factors_for_market(market: str, *, include_featured: bool = True) -> tuple[str, ...]:
    mkt = market.upper()
    if not include_featured:
        return COMMON_KLINE_FACTORS
    if mkt == 'US':
        return COMMON_KLINE_FACTORS + US_FEATURED_FACTORS
    if mkt == 'HK':
        return COMMON_KLINE_FACTORS + HK_FEATURED_FACTORS
    if mkt == 'CN':
        return COMMON_KLINE_FACTORS + CN_FEATURED_FACTORS
    raise ValueError(f'Unknown market {market!r}')


def _tanh(x: float, scale: float = 1.0) -> float:
    if not math.isfinite(x):
        return 0.0
    if scale <= 0:
        return 0.0
    return math.tanh(x / scale)


def _write_bars_csv_gz(path: Path, bars: list[Bar], *, extra_col: str | None = None, extra_vals: list[float] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, 'wt', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        hdr = ['time_key', 'open', 'high', 'low', 'close', 'volume']
        if extra_col:
            hdr.append(extra_col)
        w.writerow(hdr)
        for i, b in enumerate(bars):
            row = [b.time_key, f'{b.open:.6f}', f'{b.high:.6f}', f'{b.low:.6f}', f'{b.close:.6f}', f'{b.volume:.3f}']
            if extra_col and extra_vals is not None:
                row.append(f'{extra_vals[i]:.4f}')
            w.writerow(row)


def _read_bars_csv_gz(path: Path, *, daily: bool = False) -> tuple[list[Bar], dict[str, float]]:
    bars: list[Bar] = []
    extra: dict[str, float] = {}
    op = gzip.open if path.suffix == '.gz' else open
    with op(path, 'rt', encoding='utf-8-sig', newline='') as f:
        r = csv.DictReader(f)
        for row in r:
            tk = radar.normalize_time_key(row.get('time_key') or row.get('date') or row.get('time') or '')
            if not tk:
                continue
            if daily:
                tk = tk[:10]
            try:
                b = Bar(
                    tk,
                    float(row['open']),
                    float(row['high']),
                    float(row['low']),
                    float(row['close']),
                    float(row.get('volume') or 0.0),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if b.open > 0 and b.high > 0 and b.low > 0 and b.close > 0:
                bars.append(b)
                if 'tpb' in row and row['tpb']:
                    try:
                        extra[tk] = float(row['tpb'])
                    except ValueError:
                        pass
    bars.sort(key=lambda x: x.time_key)
    return bars, extra


# ---------------------------------------------------------------------------
# Cache Builders (ZERO request_history_kline)
# ---------------------------------------------------------------------------

def _opend_call_retry(fn, *args, **kwargs):
    for attempt in range(5):
        res = fn(*args, **kwargs)
        ret = res[0]
        if ret == 0:
            return res
        msg = str(res[1])
        if '频率' in msg or 'frequen' in msg.lower() or 'too many' in msg.lower():
            time.sleep(2.5 + 2.5 * attempt)
            continue
        return res
    return res


def _fetch_opend_daily_features(codes: list[str], out_dir: Path, *, begin_date: str, end_date: str, fetch_options: bool) -> None:
    """Foreground 0-history-kline-quota fetch for capital_flow(DAY) & optional option stats/IV."""
    import futu as ft
    out_dir.mkdir(parents=True, exist_ok=True)
    q = ft.OpenQuoteContext(host='127.0.0.1', port=11111)
    try:
        for idx, code in enumerate(codes):
            out_path = out_dir / f'{code}_opend.json'
            if out_path.is_file():
                continue
            rec: dict[str, dict] = {}
            try:
                # 1. Capital flow (DAY)
                res_cf = _opend_call_retry(q.get_capital_flow, code, period_type=ft.PeriodType.DAY, start=begin_date, end=end_date)
                if res_cf[0] == 0 and res_cf[1] is not None and len(res_cf[1]) > 0:
                    for row in res_cf[1].to_dict('records'):
                        d = str(row.get('capital_flow_item_time', ''))[:10]
                        if len(d) == 10:
                            slot = rec.setdefault(d, {})
                            slot['main_in_flow'] = float(row.get('main_in_flow') or 0.0)
                            slot['super_in_flow'] = float(row.get('super_in_flow') or 0.0)
                            slot['in_flow'] = float(row.get('in_flow') or 0.0)
                time.sleep(0.40)

                if fetch_options:
                    # 2. Option his statistic (paginated 3-tuple!)
                    pk = None
                    for _page in range(8):
                        res_st = _opend_call_retry(q.get_option_underlying_his_statistic, code, begin_time=begin_date, end_time=end_date, page_req_key=pk)
                        if res_st[0] != 0 or res_st[1] is None or len(res_st[1]) == 0:
                            break
                        for row in res_st[1].to_dict('records'):
                            d = str(row.get('time', ''))[:10]
                            if len(d) == 10:
                                slot = rec.setdefault(d, {})
                                slot['option_volume'] = float(row.get('option_volume') or 0.0)
                                slot['call_volume'] = float(row.get('call_volume') or 0.0)
                                slot['put_volume'] = float(row.get('put_volume') or 0.0)
                                slot['call_oi'] = float(row.get('call_open_interest') or 0.0)
                                slot['put_oi'] = float(row.get('put_open_interest') or 0.0)
                        pk = res_st[2] if len(res_st) > 2 else None
                        if not pk:
                            break
                        time.sleep(0.40)

                    # 3. Option his volatility (paginated 3-tuple!)
                    pk = None
                    for _page in range(8):
                        res_iv = _opend_call_retry(q.get_option_underlying_his_volatility, code, begin_time=begin_date, end_time=end_date, page_req_key=pk)
                        if res_iv[0] != 0 or res_iv[1] is None or len(res_iv[1]) == 0:
                            break
                        for row in res_iv[1].to_dict('records'):
                            d = str(row.get('time', ''))[:10]
                            if len(d) == 10:
                                slot = rec.setdefault(d, {})
                                slot['iv'] = float(row.get('iv') or 0.0)
                                slot['hv'] = float(row.get('hv') or 0.0)
                        pk = res_iv[2] if len(res_iv) > 2 else None
                        if not pk:
                            break
                        time.sleep(0.40)
            except Exception as exc:
                print(f'  [opend_feat WARN] {code}: {exc}')
                rec = {}

            out_path.write_text(json.dumps(rec, sort_keys=True), encoding='utf-8')
            if (idx + 1) % 10 == 0:
                print(f'  [opend_feat] fetched {idx + 1}/{len(codes)} ({code})')
    finally:
        q.close()


def build_us_cache(*, fetch_opend: bool = True) -> Path:
    us_dir = CACHE_ROOT / 'us'
    (us_dir / 'bars_5m').mkdir(parents=True, exist_ok=True)
    (us_dir / 'daily').mkdir(parents=True, exist_ok=True)
    (us_dir / 'index').mkdir(parents=True, exist_ok=True)
    (us_dir / 'features').mkdir(parents=True, exist_ok=True)
    (us_dir / 'option_events').mkdir(parents=True, exist_ok=True)

    prof = radar.get_profile('US')
    warmup = MARKET_SPLITS['US']['warmup_start']
    end_bound = MARKET_SPLITS['US']['blind'][1]

    # 1. Extract 5m RTH bars per symbol (streaming 1 file at a time)
    for sym in US_70:
        out_p = us_dir / 'bars_5m' / f'US.{sym}.csv.gz'
        if not out_p.is_file():
            p3_p = ROOT / 'data' / 'p3-k5-validation-raw' / 'k5' / f'{sym}.csv'
            k5_p = ROOT / 'data' / 'martin-luk-k5-r8' / f'{sym}.csv.gz'
            src_p = p3_p if p3_p.is_file() else k5_p
            if not src_p.is_file():
                raise FileNotFoundError(f'Missing 5m file for US.{sym}')
            op = gzip.open if src_p.suffix == '.gz' else open
            raw_b: list[Bar] = []
            with op(src_p, 'rt', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    tk = row['time_key'][:19]
                    d = tk[:10]
                    if d < warmup or d > '2026-10-05':
                        continue
                    b = Bar(tk, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row['volume']))
                    raw_b.append(b)
            clean_5m = wev._filter_continuous_path_bars(raw_b, prof, 5)
            _write_bars_csv_gz(out_p, clean_5m)

    # 2. Extract daily QFQ bars for US_70 from trader-data-v1/us/bars_qfq.csv.gz (streaming single pass!)
    need_daily = {f'US.{s}' for s in US_70 if not (us_dir / 'daily' / f'US.{s}.csv.gz').is_file()}
    if need_daily:
        by_sym: dict[str, list[Bar]] = defaultdict(list)
        with gzip.open(ROOT / 'data' / 'trader-data-v1' / 'us' / 'bars_qfq.csv.gz', 'rt', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                c = row['code']
                if c in need_daily:
                    d = row['date'][:10]
                    if '2024-12-01' <= d <= '2026-10-16':
                        by_sym[c].append(Bar(d, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row.get('volume') or 0.0)))
        for c in need_daily:
            bs = sorted(by_sym.get(c, []), key=lambda x: x.time_key)
            _write_bars_csv_gz(us_dir / 'daily' / f'{c}.csv.gz', bs)

    # 3. Build QQQ 5m RTH benchmark from trullas-qqq-k1/QQQ_k1_raw.csv.gz + QQQ & SPY daily
    qqq_5m_p = us_dir / 'index' / 'US.QQQ_5m.csv.gz'
    if not qqq_5m_p.is_file():
        qqq_1m: list[Bar] = []
        with gzip.open(ROOT / 'data' / 'trullas-qqq-k1' / 'QQQ_k1_raw.csv.gz', 'rt', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                tk = row['time'][:19]
                d = tk[:10]
                if d < warmup or d > '2026-10-05':
                    continue
                qqq_1m.append(Bar(tk, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row['volume'])))
        clean_1m = wev._filter_continuous_path_bars(qqq_1m, prof, 1)
        qqq_5m = radar.resample_bars(clean_1m, 'US', 5, source_tf=1)
        _write_bars_csv_gz(qqq_5m_p, qqq_5m)

    qqq_d_p = us_dir / 'index' / 'US.QQQ_daily.csv.gz'
    if not qqq_d_p.is_file():
        qb: list[Bar] = []
        with open(ROOT / 'data' / 'martin-luk-benchmarks-v1' / 'US.QQQ.csv', 'r', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                d = row['time_key'][:10]
                if '2024-12-01' <= d <= '2026-10-16':
                    qb.append(Bar(d, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row.get('volume') or 0.0)))
        _write_bars_csv_gz(qqq_d_p, sorted(qb, key=lambda x: x.time_key))

    # 4. Option events sorted ascending by (fill_time, fill_timestamp)
    for sym in US_70:
        op_out = us_dir / 'option_events' / f'US.{sym}.json'
        if not op_out.is_file():
            src_op = ROOT / 'data' / 'p3-option-events-raw' / f'{sym}.json'
            rows_clean: list[dict] = []
            if src_op.is_file():
                obj = json.loads(src_op.read_text(encoding='utf-8'))
                for r in obj.get('rows', []):
                    ft = str(r.get('fill_time', ''))[:19]
                    if len(ft) != 19:
                        continue
                    rows_clean.append({
                        'fill_time': ft,
                        'option_type': str(r.get('option_type', '')).upper(),
                        'ticker_type': str(r.get('ticker_type', '')).upper(),
                        'turnover': float(r.get('turnover') or 0.0),
                        'dte': int(r.get('dte') or 0),
                    })
                rows_clean.sort(key=lambda x: x['fill_time'])
            op_out.write_text(json.dumps(rows_clean), encoding='utf-8')

    # 5. Merge trader-options-v1 daily IV/stat + OpenD daily capital flow
    if fetch_opend:
        _fetch_opend_daily_features([f'US.{s}' for s in US_70], us_dir / 'features', begin_date='2025-11-20', end_date='2026-10-05', fetch_options=False)

    for sym in US_70:
        merged_p = us_dir / 'features' / f'US.{sym}_daily.json'
        if merged_p.is_file():
            continue
        rec: dict[str, dict] = {}
        stat_p = ROOT / 'data' / 'trader-options-v1' / 'us' / 'stat' / f'US.{sym}.csv'
        if stat_p.is_file():
            with open(stat_p, 'r', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    d = row['time'][:10]
                    if '2025-01-01' <= d <= '2026-10-16':
                        slot = rec.setdefault(d, {})
                        slot['option_volume'] = float(row.get('option_volume') or 0.0)
                        slot['call_volume'] = float(row.get('call_volume') or 0.0)
                        slot['put_volume'] = float(row.get('put_volume') or 0.0)
                        slot['call_oi'] = float(row.get('call_open_interest') or 0.0)
                        slot['put_oi'] = float(row.get('put_open_interest') or 0.0)
        iv_p = ROOT / 'data' / 'trader-options-v1' / 'us' / 'iv' / f'US.{sym}.csv'
        if iv_p.is_file():
            with open(iv_p, 'r', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    d = row['time'][:10]
                    if '2025-01-01' <= d <= '2026-10-16':
                        slot = rec.setdefault(d, {})
                        slot['iv'] = float(row.get('iv') or 0.0)
                        slot['hv'] = float(row.get('hv') or 0.0)
        od_p = us_dir / 'features' / f'US.{sym}_opend.json'
        if od_p.is_file():
            od = json.loads(od_p.read_text(encoding='utf-8'))
            for d, vals in od.items():
                slot = rec.setdefault(d, {})
                slot.update(vals)
        merged_p.write_text(json.dumps(rec, sort_keys=True), encoding='utf-8')
    print(f'[US cache ready] {us_dir} ({len(US_70)} symbols, blind_end={end_bound})')
    return us_dir


def build_hk_cache(*, fetch_opend: bool = True) -> Path:
    hk_dir = CACHE_ROOT / 'hk'
    (hk_dir / 'bars_15m').mkdir(parents=True, exist_ok=True)
    (hk_dir / 'daily').mkdir(parents=True, exist_ok=True)
    (hk_dir / 'index').mkdir(parents=True, exist_ok=True)
    (hk_dir / 'features').mkdir(parents=True, exist_ok=True)

    prof = radar.get_profile('HK')
    target_set = set(HK_40)
    need_15m = {c for c in HK_40 if not (hk_dir / 'bars_15m' / f'{c}.csv.gz').is_file()}
    if need_15m:
        # Stream 1m packs once, filtering strictly to HK_40, aggregating 15m + causal tpb!
        by_sym_15m: dict[str, dict[str, tuple[Bar, float]]] = {c: {} for c in need_15m}
        pack_files = [
            ROOT / 'data' / 'watch-hk1m-holdout-2025h2-v1' / 'bars_1m.csv.gz',
            ROOT / 'data' / 'watch-hk1m-train-v1' / 'bars_1m.csv.gz',
            ROOT / 'data' / 'watch-hk1m-valid-v1' / 'bars_1m.csv.gz',
        ]
        # Build 15m bucket slot map for regular HK sessions: 09:31..12:00 and 13:01..15:45 (plus 15:46..15:59 stays excluded from 15m or wait: match radar.resample_bars!)
        for pf in pack_files:
            sym_1m_buf: dict[str, list[Bar]] = defaultdict(list)
            with gzip.open(pf, 'rt', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    c = row['code']
                    if c not in need_15m:
                        continue
                    tk = row['time_key'][:19]
                    sym_1m_buf[c].append(Bar(tk, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row['volume'])))
            for c, raw_1m in sym_1m_buf.items():
                clean_1m = wev._filter_continuous_path_bars(raw_1m, prof, 1)
                # Compute per-15m-bucket mean 1m tpb strictly from 1m bars in that bucket
                day_buckets: dict[str, list[Bar]] = defaultdict(list)
                for b in clean_1m:
                    day_buckets[b.day].append(b)
                b15_list = radar.resample_bars(clean_1m, 'HK', 15, source_tf=1)
                # Compute causal tpb per 15m bar using smc_watch.hk_tick on each 1m bar;
                # align cleanly to HK regular 15m grid ending <= 15:45 (sessions_coarse)
                b15_map = {
                    b.time_key: b for b in b15_list
                    if (radar._parse_intraday_minute(b.time_key) or 0) <= 945
                }
                tpb_acc: dict[str, list[float]] = defaultdict(list)
                for d, d1m in day_buckets.items():
                    for b1 in d1m:
                        m = radar._parse_intraday_minute(b1.time_key)
                        if m is None:
                            continue
                        tick = smc_watch.hk_tick(b1.close, day=d)
                        if tick <= 0:
                            continue
                        ticks_span = (b1.high - b1.low) / tick
                        # Determine owning 15m bucket end time
                        if 571 <= m <= 720:
                            b_end = 570 + ((m - 571) // 15 + 1) * 15
                        elif 781 <= m <= 945:
                            b_end = 780 + ((m - 781) // 15 + 1) * 15
                        else:
                            continue
                        b_tk = f'{d} {b_end // 60:02d}:{b_end % 60:02d}:00'
                        tpb_acc[b_tk].append(ticks_span)
                for tk15, b15 in b15_map.items():
                    vals = tpb_acc.get(tk15)
                    mean_tpb = (sum(vals) / len(vals)) if vals else 0.0
                    by_sym_15m[c][tk15] = (b15, mean_tpb)
            sym_1m_buf.clear()

        for c in need_15m:
            items_sorted = [by_sym_15m[c][k] for k in sorted(by_sym_15m[c])]
            _write_bars_csv_gz(
                hk_dir / 'bars_15m' / f'{c}.csv.gz',
                [x[0] for x in items_sorted],
                extra_col='tpb',
                extra_vals=[x[1] for x in items_sorted],
            )

    # 2. HK daily QFQ bars from trader-data-v1/hk
    need_d = {c for c in HK_40 if not (hk_dir / 'daily' / f'{c}.csv.gz').is_file()}
    if need_d:
        by_sym_d: dict[str, list[Bar]] = defaultdict(list)
        with gzip.open(ROOT / 'data' / 'trader-data-v1' / 'hk' / 'bars_qfq.csv.gz', 'rt', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                c = row['code']
                if c in need_d and '2024-12-01' <= row['date'][:10] <= '2026-10-16':
                    by_sym_d[c].append(Bar(row['date'][:10], float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row.get('volume') or 0.0)))
        for c in need_d:
            _write_bars_csv_gz(hk_dir / 'daily' / f'{c}.csv.gz', sorted(by_sym_d.get(c, []), key=lambda x: x.time_key))

    # 3. HK.800000 daily + available intraday
    hsi_d_p = hk_dir / 'index' / 'HK.800000_daily.csv.gz'
    if not hsi_d_p.is_file():
        hsi_map: dict[str, Bar] = {}
        for p in (ROOT / 'data' / 'watch-mtf-train-v1' / 'hk' / 'daily.csv.gz', ROOT / 'data' / 'watch-mtf-test-v1' / 'hk' / 'daily.csv.gz'):
            with gzip.open(p, 'rt', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    if row['code'] == 'HK.800000':
                        d = row['time_key'][:10]
                        hsi_map[d] = Bar(d, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row.get('volume') or 0.0))
        _write_bars_csv_gz(hsi_d_p, [hsi_map[k] for k in sorted(hsi_map)])

    hsi_15m_p = hk_dir / 'index' / 'HK.800000_15m.csv.gz'
    if not hsi_15m_p.is_file():
        hsi_15_map: dict[str, Bar] = {}
        for p in (ROOT / 'data' / 'watch-mtf-train-v1' / 'hk' / 'bars_15m.csv.gz', ROOT / 'data' / 'watch-mtf-test-v1' / 'hk' / 'bars_15m.csv.gz'):
            with gzip.open(p, 'rt', encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    if row['code'] == 'HK.800000':
                        tk = row['time_key'][:19]
                        hsi_15_map[tk] = Bar(tk, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row.get('volume') or 0.0))
        _write_bars_csv_gz(hsi_15m_p, [hsi_15_map[k] for k in sorted(hsi_15_map)])

    # 4. OpenD 0-quota daily capital flow + option stats/IV
    if fetch_opend:
        _fetch_opend_daily_features(list(HK_40), hk_dir / 'features', begin_date='2025-05-01', end_date='2026-09-25', fetch_options=True)

    for c in HK_40:
        merged_p = hk_dir / 'features' / f'{c}_daily.json'
        od_p = hk_dir / 'features' / f'{c}_opend.json'
        if not merged_p.is_file():
            if od_p.is_file():
                merged_p.write_text(od_p.read_text(encoding='utf-8'), encoding='utf-8')
            else:
                merged_p.write_text('{}', encoding='utf-8')
    print(f'[HK cache ready] {hk_dir} ({len(HK_40)} symbols)')
    return hk_dir


def parse_tencent_m60_and_day(obj60: dict, objd: dict, tsym: str) -> tuple[list[Bar], list[Bar]]:
    """Parse Tencent mkline (`m60`) and unadjusted daily (`day`) payloads safely via `mtf_radar`."""
    bars60 = radar.parse_tencent_kline(obj60, tsym, 'm60')
    barsd = radar.parse_tencent_day(objd, tsym)
    return bars60, barsd


def _fetch_tencent_m60_day(tsym: str) -> tuple[list[Bar], list[Bar]]:
    headers = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://gu.qq.com/'}
    # 1. 60m (320 unadjusted bars ~ 80 trading days)
    url60 = radar.TENCENT_KLINE_URL % (tsym, 'm60', 320)
    req60 = urllib.request.Request(url60, headers=headers)
    with urllib.request.urlopen(req60, timeout=10) as resp:
        obj60 = json.loads(resp.read().decode('utf-8'))
    # 2. Unadjusted daily (250 bars matching unadjusted m60 basis)
    objd = {}
    for urld in (
        f'https://ifzq.gtimg.cn/appstock/app/kline/kline?param={tsym},day,,,250',
        radar.TENCENT_DAY_URL % (tsym, 250),
    ):
        try:
            reqd = urllib.request.Request(urld, headers=headers)
            with urllib.request.urlopen(reqd, timeout=10) as resp:
                objd = json.loads(resp.read().decode('utf-8'))
            break
        except Exception:
            continue
    return parse_tencent_m60_and_day(obj60, objd, tsym)


def build_cn_cache(*, fetch_tencent: bool = True) -> Path:
    cn_dir = CACHE_ROOT / 'cn'
    (cn_dir / 'bars_60m').mkdir(parents=True, exist_ok=True)
    (cn_dir / 'daily').mkdir(parents=True, exist_ok=True)
    (cn_dir / 'index').mkdir(parents=True, exist_ok=True)
    (cn_dir / 'features').mkdir(parents=True, exist_ok=True)

    prof = radar.get_profile('CN')
    # Load existing trader-data-v1/cn daily QFQ bars for warmup
    need_td = {c for c in CN_40 if not (cn_dir / 'daily' / f'{c}.csv.gz').is_file()}
    td_daily: dict[str, dict[str, Bar]] = defaultdict(dict)
    if need_td:
        with gzip.open(ROOT / 'data' / 'trader-data-v1' / 'cn' / 'bars_qfq.csv.gz', 'rt', encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                c = row['code']
                if c in need_td and row['date'][:10] >= '2025-10-01':
                    d = row['date'][:10]
                    td_daily[c][d] = Bar(d, float(row['open']), float(row['high']), float(row['low']), float(row['close']), float(row.get('volume') or 0.0))

    if fetch_tencent:
        for idx, c in enumerate(CN_40):
            p60 = cn_dir / 'bars_60m' / f'{c}.csv.gz'
            pd = cn_dir / 'daily' / f'{c}.csv.gz'
            if p60.is_file() and pd.is_file():
                continue
            tsym = radar.tencent_symbol(c)
            assert tsym is not None
            b60, bd = _fetch_tencent_m60_day(tsym)
            clean60 = wev._filter_continuous_path_bars(b60, prof, 60)
            _write_bars_csv_gz(p60, clean60)
            if len(bd) >= 80:
                daily_out = sorted({db.day: db for db in bd}.values(), key=lambda x: x.day)
            else:
                merged_d = dict(td_daily.get(c, {}))
                for db in bd:
                    merged_d[db.day] = db
                daily_out = [merged_d[k] for k in sorted(merged_d)]
            _write_bars_csv_gz(pd, daily_out)
            time.sleep(0.15)
            if (idx + 1) % 10 == 0:
                print(f'  [tencent_cn] fetched {idx + 1}/{len(CN_40)}')

        # Indices: SH.000300, SH.000905, SZ.399006
        for code, tsym in (('SH.000300', 'sh000300'), ('SH.000905', 'sh000905'), ('SZ.399006', 'sz399006')):
            p60 = cn_dir / 'index' / f'{code}_60m.csv.gz'
            pd = cn_dir / 'index' / f'{code}_daily.csv.gz'
            if p60.is_file() and pd.is_file():
                continue
            b60, bd = _fetch_tencent_m60_day(tsym)
            clean60 = wev._filter_continuous_path_bars(b60, prof, 60)
            _write_bars_csv_gz(p60, clean60)
            _write_bars_csv_gz(pd, sorted({db.day: db for db in bd}.values(), key=lambda x: x.day))
            time.sleep(0.15)
    print(f'[CN cache ready] {cn_dir} ({len(CN_40)} symbols)')
    return cn_dir


# ---------------------------------------------------------------------------
# Strictly Causal Feature Matrix Computation
# ---------------------------------------------------------------------------

def _ema_update(prev: float | None, val: float, span: int) -> float:
    k = 2.0 / (span + 1.0)
    return val if prev is None else (prev + k * (val - prev))


def _rolling_rsi(closes: list[float], period: int = 14) -> list[float]:
    n = len(closes)
    out = [50.0] * n
    if n < 2:
        return out
    gains = 0.0
    losses = 0.0
    avg_g = None
    avg_l = None
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        g = max(0.0, diff)
        l = max(0.0, -diff)
        if i <= period:
            gains += g
            losses += l
            if i == period:
                avg_g = gains / period
                avg_l = losses / period
        else:
            avg_g = (avg_g * (period - 1) + g) / period
            avg_l = (avg_l * (period - 1) + l) / period
        if avg_g is not None and avg_l is not None:
            if avg_l <= 1e-12:
                out[i] = 100.0 if avg_g > 0 else 50.0
            else:
                rs = avg_g / avg_l
                out[i] = 100.0 - 100.0 / (1.0 + rs)
    return out


def compute_pool_stats(
    bars_by_code: dict[str, list[Bar]],
    *,
    lookback_bars: int = 4,
) -> dict[str, tuple[float, float]]:
    """Compute strictly causal cross-sectional `(mean, std)` of `lookback_bars` return at each `time_key`."""
    by_tk: dict[str, list[float]] = defaultdict(list)
    for _code, bars in bars_by_code.items():
        for i in range(lookback_bars, len(bars)):
            c0 = bars[i - lookback_bars].close
            c1 = bars[i].close
            if c0 > 0:
                by_tk[bars[i].time_key].append(c1 / c0 - 1.0)
    stats: dict[str, tuple[float, float]] = {}
    for tk, vals in by_tk.items():
        n = len(vals)
        if n < 2:
            continue
        mu = sum(vals) / n
        var = sum((x - mu) ** 2 for x in vals) / (n - 1)
        stats[tk] = (mu, math.sqrt(var) if var > 0 else 0.0)
    return stats


def _build_daily_indicator_timeline(
    daily_bars: list[Bar],
    daily_features: dict[str, dict],
) -> tuple[list[str], dict[str, dict]]:
    """Precompute EOD daily state keyed by bar day `d`.

    Callers on trading day `D` MUST query the strictly prior day (`day < D`).
    """
    ordered = sorted({b.day: b for b in daily_bars if b.close > 0}.values(), key=lambda x: x.day)
    days = [b.day for b in ordered]
    out: dict[str, dict] = {}
    ema20 = None
    ema50 = None
    atr14 = None
    prev_c = None
    c_hist: deque[float] = deque(maxlen=6)
    hi5_hist: deque[float] = deque(maxlen=5)
    turn_hist: deque[float] = deque(maxlen=20)
    pc_hist: deque[float] = deque(maxlen=20)
    iv_spread_hist: deque[float] = deque(maxlen=20)
    iv_hist: deque[float] = deque(maxlen=6)
    opt_vol_hist: deque[float] = deque(maxlen=20)
    oi_skew_hist: deque[float] = deque(maxlen=20)
    prev_coi = None
    prev_poi = None
    cap_hist: deque[float] = deque(maxlen=20)
    otm_cp_hist: deque[float] = deque(maxlen=20)
    otm_oi_hist: deque[float] = deque(maxlen=20)
    otm_iv_skew_hist: deque[float] = deque(maxlen=20)
    otm_vol_hist: deque[float] = deque(maxlen=20)

    def _zscore(hist: deque[float], val: float) -> float:
        if len(hist) < 5:
            return 0.0
        mu = sum(hist) / len(hist)
        var = sum((x - mu) ** 2 for x in hist) / (len(hist) - 1)
        sd = math.sqrt(var) if var > 0 else 0.0
        return (val - mu) / sd if sd > 1e-12 else 0.0

    for db in ordered:
        c = db.close
        tr = (db.high - db.low) if prev_c is None else max(db.high - db.low, abs(db.high - prev_c), abs(db.low - prev_c))
        atr14 = tr if atr14 is None else ((atr14 * 13.0 + tr) / 14.0)
        ema20 = _ema_update(ema20, c, 20)
        ema50 = _ema_update(ema50, c, 50)
        ret5 = (c / c_hist[-5] - 1.0) if len(c_hist) >= 5 and c_hist[-5] > 0 else 0.0
        c_hist.append(c)
        hi5_hist.append(db.high)
        dollar_turn = c * max(0.0, db.volume)
        if dollar_turn > 0:
            turn_hist.append(dollar_turn)
        avg_turn20 = (sum(turn_hist) / len(turn_hist)) if turn_hist else max(1.0, dollar_turn)

        # Daily bias matching mtf_radar semantics
        bias = 'NEUTRAL'
        if len(c_hist) >= 2 and ema20 > 0 and atr14 > 0:
            if c > ema20 and c >= ema50:
                bias = 'BULL'
            elif c < ema20 and c <= ema50:
                bias = 'BEAR'

        d1_trend = _tanh(((c - ema20) / max(1e-6, atr14)) + 0.5 * ((ema20 - ema50) / max(1e-6, atr14)), 2.0)

        dfeat = daily_features.get(db.day, {})
        # Option daily features
        pc_z = 0.0
        iv_hv_score = 0.0
        oi_skew_z = 0.0
        opt_vol_surge = 0.0
        if 'call_volume' in dfeat and 'put_volume' in dfeat:
            cv = float(dfeat.get('call_volume') or 0.0)
            pv = float(dfeat.get('put_volume') or 0.0)
            tot_ov = cv + pv
            if tot_ov > 0:
                log_pc = math.log((pv + 1.0) / (cv + 1.0))
                pc_z = _tanh(_zscore(pc_hist, log_pc), 2.0)
                pc_hist.append(log_pc)

                avg_ov = (sum(opt_vol_hist) / len(opt_vol_hist)) if len(opt_vol_hist) >= 5 else tot_ov
                tilt = (cv - pv) / tot_ov
                opt_vol_surge = _tanh((tot_ov / max(1.0, avg_ov) - 1.0) * tilt, 1.5)
                opt_vol_hist.append(tot_ov)

        if 'iv' in dfeat and 'hv' in dfeat:
            iv = float(dfeat.get('iv') or 0.0)
            hv = float(dfeat.get('hv') or 0.0)
            if iv > 0 and hv > 0:
                spr = (iv - hv) / max(1.0, hv)
                iv_d5 = (iv - iv_hist[-5]) / max(1.0, iv_hist[-5]) if len(iv_hist) >= 5 else 0.0
                iv_hv_score = _tanh(_zscore(iv_spread_hist, spr) + 0.5 * iv_d5, 2.0)
                iv_spread_hist.append(spr)
                iv_hist.append(iv)

        if 'call_oi' in dfeat and 'put_oi' in dfeat:
            coi = float(dfeat.get('call_oi') or 0.0)
            poi = float(dfeat.get('put_oi') or 0.0)
            if prev_coi is not None and prev_poi is not None and (coi + poi) > 0:
                d_skew = ((coi - prev_coi) - (poi - prev_poi)) / max(1.0, coi + poi)
                oi_skew_z = _tanh(_zscore(oi_skew_hist, d_skew), 2.0)
                oi_skew_hist.append(d_skew)
            prev_coi, prev_poi = coi, poi

        cap_z = 0.0
        if 'main_in_flow' in dfeat:
            mf = float(dfeat.get('main_in_flow') or 0.0)
            cap_ratio = mf / max(1e5, avg_turn20)
            cap_z = _tanh(_zscore(cap_hist, cap_ratio), 2.0)
            cap_hist.append(cap_ratio)

        otm_cp_z = 0.0
        otm_oi_skew = 0.0
        otm_iv_skew_chg = 0.0
        otm_vol_surge = 0.0
        if 'otm_cv' in dfeat and 'otm_pv' in dfeat:
            ocv = float(dfeat.get('otm_cv') or 0.0)
            opv = float(dfeat.get('otm_pv') or 0.0)
            ocd = float(dfeat.get('otm_cd') or 0.0)
            opd = float(dfeat.get('otm_pd') or 0.0)
            tot_otm = ocv + opv
            if tot_otm > 0:
                log_cp = math.log((ocv + 1.0) / (opv + 1.0))
                otm_cp_z = _tanh(_zscore(otm_cp_hist, log_cp), 2.0)
                otm_cp_hist.append(log_cp)

                oi_ratio = (ocd - opd) / max(100.0, tot_otm)
                otm_oi_skew = _tanh(_zscore(otm_oi_hist, oi_ratio), 2.0)
                otm_oi_hist.append(oi_ratio)

                avg_otm = (sum(otm_vol_hist) / len(otm_vol_hist)) if len(otm_vol_hist) >= 5 else tot_otm
                surge = (tot_otm / max(50.0, avg_otm)) - 1.0
                tilt = (ocv - opv) / tot_otm
                liq = min(1.0, float(dfeat.get('tot_vol') or tot_otm) / 10000.0)
                otm_vol_surge = _tanh(surge * tilt * liq, 1.5)
                otm_vol_hist.append(tot_otm)

            iv_c5 = float(dfeat.get('iv_c5') or 0.0)
            iv_p5 = float(dfeat.get('iv_p5') or 0.0)
            if iv_c5 > 0 and iv_p5 > 0:
                iv_sk = iv_c5 - iv_p5
                otm_iv_skew_chg = _tanh(_zscore(otm_iv_skew_hist, iv_sk), 2.0)
                otm_iv_skew_hist.append(iv_sk)

        out[db.day] = {
            'close': c,
            'atr14': atr14,
            'atr_pct': atr14 / c,
            'hi5': max(hi5_hist),
            'avg_turn20': avg_turn20,
            'd1_bias': bias,
            'd1_trend': d1_trend,
            'ret5': ret5,
            'opt_pc_z': pc_z,
            'opt_iv_hv': iv_hv_score,
            'opt_oi_skew': oi_skew_z,
            'opt_vol_surge': opt_vol_surge,
            'cap_flow_z': cap_z,
            'otm_cp_z': otm_cp_z,
            'otm_oi_skew': otm_oi_skew,
            'otm_iv_skew_chg': otm_iv_skew_chg,
            'otm_vol_surge': otm_vol_surge,
        }
        prev_c = c
    return days, out


def compute_symbol_features(
    item: dict,
    *,
    market: str,
    decision_tf: int,
    mid_tf: int,
    include_featured: bool = True,
) -> tuple[list[Bar], list[dict[str, float]], list[str]]:
    """Compute strictly causal feature dicts aligned 1-to-1 with `decision_bars`.

    Returns `(dec_bars, feat_rows, daily_biases)` where every element of
    `feat_rows[i]` uses ONLY data with `bar.time_key <= dec_bars[i].time_key`
    and daily features strictly `< dec_bars[i].day`.
    """
    prof = radar.get_profile(market)
    raw_bars = item.get('raw_bars') or item.get('path_bars') or []
    src_tf = item.get('_src_tf')
    if src_tf is None:
        src_tf = _infer_item_tf(item, decision_tf)
    clean_src = wev._filter_continuous_path_bars(raw_bars, prof, src_tf)
    if item.get('decision_bars') is not None:
        dec_bars = wev._filter_continuous_path_bars(item['decision_bars'], prof, decision_tf)
    elif src_tf == decision_tf:
        dec_bars = clean_src
    else:
        dec_bars = radar.resample_bars(clean_src, prof.market, decision_tf, source_tf=src_tf)

    if item.get('mid_bars') is not None:
        mid_bars = wev._filter_continuous_path_bars(item['mid_bars'], prof, mid_tf)
    elif mid_tf == decision_tf:
        mid_bars = dec_bars
    elif src_tf <= mid_tf and (mid_tf % src_tf == 0):
        mid_bars = radar.resample_bars(clean_src, prof.market, mid_tf, source_tf=src_tf)
    else:
        mid_bars = dec_bars

    official_daily = [
        nb for b in item.get('daily_bars', [])
        if (nb := wev._normalize_valid_bar(b, daily=True)) is not None
    ]
    merged_daily = wev._merge_prefix_invariant_daily(official_daily, clean_src or dec_bars, prof, src_tf if clean_src else decision_tf)
    daily_features = item.get('daily_features') or {}
    d_days, d_map = _build_daily_indicator_timeline(merged_daily, daily_features)

    # Pre-index mid bars by time_key (strictly advancing pointer m_ptr as m.time_key <= b.time_key)
    mid_ema20_seq: list[float] = []
    mid_atr14_seq: list[float] = []
    m_ema = None
    m_atr = None
    m_prev_c = None
    for mb in mid_bars:
        m_ema = _ema_update(m_ema, mb.close, 20)
        mtr = (mb.high - mb.low) if m_prev_c is None else max(mb.high - mb.low, abs(mb.high - m_prev_c), abs(mb.low - m_prev_c))
        m_atr = mtr if m_atr is None else ((m_atr * 13.0 + mtr) / 14.0)
        mid_ema20_seq.append(m_ema)
        mid_atr14_seq.append(max(1e-6, m_atr))
        m_prev_c = mb.close

    # Index benchmark intraday & daily lookup (strictly <= tk and < day)
    idx_intra_bars: list[Bar] = item.get('index_intraday_bars') or []
    idx_close_by_tk = {b.time_key: b.close for b in idx_intra_bars}
    idx_day_prev_close: dict[str, float] = {}
    idx_daily_sorted = sorted(item.get('index_daily_bars') or [], key=lambda x: x.day)
    idx_d_days = [b.day for b in idx_daily_sorted]
    idx_d_closes = [b.close for b in idx_daily_sorted]

    # Secondary CN style spread index (e.g. SZ.399006 ChiNext vs SH.000300)
    aux_idx_bars: list[Bar] = item.get('aux_index_intraday_bars') or []
    aux_close_by_tk = {b.time_key: b.close for b in aux_idx_bars}

    pool_stats: dict[str, tuple[float, float]] = item.get('pool_stats') or {}
    tpb_map: dict[str, float] = item.get('tpb_map') or {}

    # Pre-sorted option sweep events for US (cursor advances strictly <= b.time_key)
    opt_events = item.get('option_events') or []
    opt_ptr = 0
    # Rolling 3-day sweep buckets keyed by date
    sweep_day_signed: dict[str, float] = defaultdict(float)
    sweep_hist_20d: deque[float] = deque(maxlen=20)
    prev_sweep_day: str | None = None

    # Decision-bar rolling indicators
    closes = [b.close for b in dec_bars]
    rsis = _rolling_rsi(closes, 14)

    n = len(dec_bars)
    feat_rows: list[dict[str, float]] = []
    d_biases: list[str] = []

    ltf_ema20 = None
    ltf_atr14 = None
    ltf_atr5 = None
    prev_c = None
    sqz_prev = False
    sqz_decay = 0.0
    bb_win: deque[float] = deque(maxlen=20)
    ret_win: deque[float] = deque(maxlen=12)
    vol_win: deque[float] = deque(maxlen=20)
    tod_vols: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=20))
    pending_tod_day: str | None = None
    pending_tod_vols: list[tuple[str, float]] = []

    vwap_num = 0.0
    vwap_den = 0.0
    cur_vwap_day: str | None = None
    m_ptr = -1
    idx_hist_tks: deque[str] = deque(maxlen=8)

    # For CN style beta / stock intraday returns
    for i, b in enumerate(dec_bars):
        day = b.day
        hhmm = b.time_key[11:16]

        # Update time-of-day prior-session median cache ONLY when day strictly advances!
        if pending_tod_day is not None and day != pending_tod_day:
            for slot_hhmm, sv in pending_tod_vols:
                tod_vols[slot_hhmm].append(sv)
            pending_tod_vols.clear()
        pending_tod_day = day

        # Daily context strictly < day
        d_pos = bisect_right(d_days, day)
        # Note: bisect_left would exclude == day, let's be explicit with strictly < day:
        while d_pos > 0 and d_days[d_pos - 1] >= day:
            d_pos -= 1
        d_ctx = d_map[d_days[d_pos - 1]] if d_pos > 0 else None
        d_bias = d_ctx['d1_bias'] if d_ctx else 'NEUTRAL'
        d_biases.append(d_bias)

        # Advance mid pointer strictly m.time_key <= b.time_key
        while (m_ptr + 1) < len(mid_bars) and mid_bars[m_ptr + 1].time_key <= b.time_key:
            m_ptr += 1

        # Reset intraday VWAP on new day
        if day != cur_vwap_day:
            vwap_num = 0.0
            vwap_den = 0.0
            cur_vwap_day = day
        typ = (b.high + b.low + b.close) / 3.0
        vwap_num += typ * max(0.0, b.volume)
        vwap_den += max(0.0, b.volume)
        vwap = (vwap_num / vwap_den) if vwap_den > 0 else b.close

        # Decision bar ATR & EMA20
        tr = (b.high - b.low) if prev_c is None else max(b.high - b.low, abs(b.high - prev_c), abs(b.low - prev_c))
        ltf_atr14 = tr if ltf_atr14 is None else ((ltf_atr14 * 13.0 + tr) / 14.0)
        ltf_atr5 = tr if ltf_atr5 is None else ((ltf_atr5 * 4.0 + tr) / 5.0)
        ltf_ema20 = _ema_update(ltf_ema20, b.close, 20)
        atr_eff = max(1e-6, ltf_atr14)

        bb_win.append(b.close)
        if prev_c is not None and prev_c > 0:
            ret_win.append(math.log(b.close / prev_c))

        # 1. Multi-TF Trend & Structure
        f_d1 = d_ctx['d1_trend'] if d_ctx else 0.0
        if m_ptr >= 0:
            m_close = mid_bars[m_ptr].close
            m_ema = mid_ema20_seq[m_ptr]
            m_atr = mid_atr14_seq[m_ptr]
            m_slope = (mid_ema20_seq[m_ptr] - mid_ema20_seq[max(0, m_ptr - 3)]) / m_atr
            f_mid = _tanh(((b.close - m_ema) / m_atr) + 0.5 * m_slope, 2.0)
            f_mid_ext = _tanh((b.close - m_ema) / m_atr, 2.2)
            mid_sup_band = m_ema - 0.5 * m_atr
        else:
            f_mid = 0.0
            f_mid_ext = 0.0
            mid_sup_band = ltf_ema20
            m_atr = atr_eff

        f_ltf_pos = _tanh((b.close - ltf_ema20) / atr_eff, 2.0)
        f_mtf = (0.4 * f_d1 + 0.35 * f_mid + 0.25 * f_ltf_pos)

        # TOD relative volume
        slot_hist = tod_vols.get(hhmm)
        if slot_hist and len(slot_hist) >= 3:
            s_sorted = sorted(slot_hist)
            base_vol = s_sorted[len(s_sorted) // 2]
        elif len(vol_win) >= 5:
            s_sorted = sorted(vol_win)
            base_vol = s_sorted[len(s_sorted) // 2]
        else:
            base_vol = max(1.0, b.volume)
        vr = b.volume / max(1e-9, base_vol)
        bar_rng = max(1e-9, b.high - b.low)
        bar_dir = (b.close - b.open) / bar_rng
        f_rvol = _tanh(math.log1p(vr) * bar_dir, 1.4)

        # BOS breakout over prior 8 bars
        f_bos = 0.0
        if i >= 8:
            hi8 = max(dec_bars[j].high for j in range(i - 8, i))
            lo8 = min(dec_bars[j].low for j in range(i - 8, i))
            if b.close > hi8:
                f_bos = _tanh(math.sqrt(max(0.5, vr)) * (b.close - hi8) / atr_eff, 1.0)
            elif b.close < lo8:
                f_bos = -_tanh(math.sqrt(max(0.5, vr)) * (lo8 - b.close) / atr_eff, 1.0)

        # Pullback reclaim
        f_pb = 0.0
        if i >= 4 and m_ptr >= 0:
            min3 = min(dec_bars[j].low for j in range(i - 3, i))
            max3 = max(dec_bars[j].high for j in range(i - 3, i))
            clv_now = (2.0 * b.close - b.high - b.low) / bar_rng
            if f_mid > 0.15 and min3 <= mid_sup_band and b.close > dec_bars[i - 1].high and b.close > b.open:
                f_pb = _tanh(0.6 + 0.4 * clv_now + 0.3 * math.log1p(vr), 1.5)
            elif f_mid < -0.15 and max3 >= (mid_ema20_seq[m_ptr] + 0.5 * m_atr) and b.close < dec_bars[i - 1].low and b.close < b.open:
                f_pb = -_tanh(0.6 - 0.4 * clv_now + 0.3 * math.log1p(vr), 1.5)

        # TTM Squeeze release
        sqz_on = False
        if len(bb_win) >= 20:
            mu20 = sum(bb_win) / 20.0
            sd20 = math.sqrt(sum((x - mu20) ** 2 for x in bb_win) / 20.0)
            sqz_on = (2.0 * sd20) < (1.5 * atr_eff)
        f_sqz = 0.0
        if sqz_prev and not sqz_on and prev_c is not None:
            f_sqz = _tanh((b.close - prev_c) / atr_eff, 0.8)
            sqz_decay = f_sqz * 0.6
        elif abs(sqz_decay) > 1e-6:
            f_sqz = sqz_decay
            sqz_decay *= 0.5
        sqz_prev = sqz_on

        # ATR compression breakout
        comp_ratio = max(0.0, 1.0 - (ltf_atr5 / atr_eff))
        f_atr_comp = _tanh(comp_ratio * ((b.close - b.open) / max(1e-6, ltf_atr5)) * 2.0, 1.0)

        # VWAP z-score
        f_vwap = _tanh((b.close - vwap) / atr_eff, 1.8)

        # 3-bar volume-weighted CLV absorption
        clv_num = 0.0
        clv_den = 0.0
        for j in range(max(0, i - 2), i + 1):
            bj = dec_bars[j]
            rj = max(1e-9, bj.high - bj.low)
            clvj = (2.0 * bj.close - bj.high - bj.low) / rj
            wj = max(1.0, bj.volume)
            clv_num += wj * clvj
            clv_den += wj
        f_clv = (clv_num / clv_den) if clv_den > 0 else 0.0

        # 14-bar CMF + MFI
        cmf_num = 0.0
        cmf_den = 0.0
        pos_mf = 0.0
        neg_mf = 0.0
        for j in range(max(0, i - 13), i + 1):
            bj = dec_bars[j]
            rj = max(1e-9, bj.high - bj.low)
            clvj = (2.0 * bj.close - bj.high - bj.low) / rj
            cmf_num += bj.volume * clvj
            cmf_den += bj.volume
            if j > 0:
                tp_cur = (bj.high + bj.low + bj.close) / 3.0
                tp_prv = (dec_bars[j - 1].high + dec_bars[j - 1].low + dec_bars[j - 1].close) / 3.0
                mf_v = tp_cur * bj.volume
                if tp_cur > tp_prv:
                    pos_mf += mf_v
                elif tp_cur < tp_prv:
                    neg_mf += mf_v
        cmf = (cmf_num / cmf_den) if cmf_den > 0 else 0.0
        mfi = (100.0 * pos_mf / (pos_mf + neg_mf) - 50.0) / 50.0 if (pos_mf + neg_mf) > 0 else 0.0
        f_cmf_mfi = max(-1.0, min(1.0, 0.5 * cmf + 0.5 * mfi))

        # Momentum divergence (10-bar)
        f_div = 0.0
        if i >= 12:
            prev_hi = max(dec_bars[j].high for j in range(i - 10, i))
            prev_lo = min(dec_bars[j].low for j in range(i - 10, i))
            prev_rsi_hi = max(rsis[j] for j in range(i - 10, i - 2))
            prev_rsi_lo = min(rsis[j] for j in range(i - 10, i - 2))
            if b.high >= prev_hi and rsis[i] < prev_rsi_hi - 5.0:
                f_div = -_tanh((prev_rsi_hi - rsis[i]) / 15.0, 1.0)
            elif b.low <= prev_lo and rsis[i] > prev_rsi_lo + 5.0:
                f_div = _tanh((rsis[i] - prev_rsi_lo) / 15.0, 1.0)

        # Realized skewness (12-bar)
        f_skew = 0.0
        if len(ret_win) >= 8:
            mr = sum(ret_win) / len(ret_win)
            m2 = sum((x - mr) ** 2 for x in ret_win) / len(ret_win)
            if m2 > 1e-14:
                m3 = sum((x - mr) ** 3 for x in ret_win) / len(ret_win)
                skew = m3 / (m2 ** 1.5)
                f_skew = _tanh(skew, 1.8)

        # Cross-asset relative strength
        f_rs_idx = 0.0
        if i >= 4 and dec_bars[i - 4].close > 0:
            st_r4 = b.close / dec_bars[i - 4].close - 1.0
            tk4 = dec_bars[i - 4].time_key
            idx_c_now = idx_close_by_tk.get(b.time_key)
            idx_c_prev = idx_close_by_tk.get(tk4)
            atr_pct = d_ctx['atr_pct'] if d_ctx else (atr_eff / b.close * 3.0)
            if idx_c_now and idx_c_prev and idx_c_prev > 0:
                f_rs_idx = _tanh((st_r4 - (idx_c_now / idx_c_prev - 1.0)) / max(0.005, atr_pct), 1.2)
            elif b.time_key in pool_stats:
                f_rs_idx = _tanh((st_r4 - pool_stats[b.time_key][0]) / max(0.005, atr_pct), 1.2)

        f_rs_rank = 0.0
        if i >= 4 and dec_bars[i - 4].close > 0 and b.time_key in pool_stats:
            st_r4 = b.close / dec_bars[i - 4].close - 1.0
            pmu, psd = pool_stats[b.time_key]
            f_rs_rank = _tanh((st_r4 - pmu) / max(0.002, psd), 2.0)

        row_feat: dict[str, float] = {
            'd1_trend': f_d1,
            'mid_trend': f_mid,
            'mtf_align': f_mtf,
            'bos_breakout': f_bos,
            'pullback_reclaim': f_pb,
            'squeeze_release': f_sqz,
            'atr_compression': f_atr_comp,
            'rvol_tod': f_rvol,
            'vwap_zscore': f_vwap,
            'mid_ext_atr': f_mid_ext,
            'clv_absorption': f_clv,
            'cmf_mfi_flow': f_cmf_mfi,
            'mom_divergence': f_div,
            'realized_skew': f_skew,
            'rs_vs_index': f_rs_idx,
            'rs_intraday_rank': f_rs_rank,
        }

        if include_featured:
            if market.upper() == 'US':
                # Advance option sweep cursor strictly <= b.time_key
                while opt_ptr < len(opt_events) and opt_events[opt_ptr]['fill_time'] <= b.time_key:
                    ev = opt_events[opt_ptr]
                    opt_ptr += 1
                    ev_day = ev['fill_time'][:10]
                    if prev_sweep_day is not None and ev_day != prev_sweep_day:
                        sweep_hist_20d.append(abs(sweep_day_signed.get(prev_sweep_day, 0.0)))
                    prev_sweep_day = ev_day
                    ot = ev['option_type']
                    tt = ev['ticker_type']
                    sgn = 0.0
                    if (ot == 'CALL' and tt == 'BUY') or (ot == 'PUT' and tt == 'SELL'):
                        sgn = 1.0
                    elif (ot == 'PUT' and tt == 'BUY') or (ot == 'CALL' and tt == 'SELL'):
                        sgn = -1.0
                    sweep_day_signed[ev_day] += sgn * float(ev['turnover'])

                avg_turn = d_ctx['avg_turn20'] if d_ctx else max(1e7, b.close * max(1.0, b.volume) * 10.0)
                # Trailing 3 distinct sweep days <= day
                rel_days = sorted((d for d in sweep_day_signed if d <= day), reverse=True)[:3]
                flow_3d = 0.0
                for rank_d, sd in enumerate(rel_days):
                    flow_3d += sweep_day_signed[sd] * (0.5 ** rank_d)
                f_sw_flow = _tanh(flow_3d / max(5e5, 0.03 * avg_turn), 1.0)

                today_sw = sweep_day_signed.get(day, 0.0)
                avg20_sw = (sum(sweep_hist_20d) / len(sweep_hist_20d)) if sweep_hist_20d else 1e6
                f_sw_burst = _tanh(today_sw / max(2e5, avg20_sw), 1.5)

                row_feat['us_opt_sweep_flow'] = f_sw_flow
                row_feat['us_opt_sweep_burst'] = f_sw_burst
                row_feat['us_opt_pc_z'] = d_ctx['opt_pc_z'] if d_ctx else 0.0
                row_feat['us_opt_iv_hv'] = d_ctx['opt_iv_hv'] if d_ctx else 0.0
                row_feat['us_opt_oi_skew'] = d_ctx['opt_oi_skew'] if d_ctx else 0.0
                row_feat['us_opt_vol_surge'] = d_ctx['opt_vol_surge'] if d_ctx else 0.0
                row_feat['us_cap_flow_z'] = d_ctx['cap_flow_z'] if d_ctx else 0.0

            elif market.upper() == 'HK':
                tpb_val = tpb_map.get(b.time_key, 2.0)
                row_feat['hk_cap_flow_z'] = d_ctx['cap_flow_z'] if d_ctx else 0.0
                row_feat['hk_opt_pc_z'] = d_ctx['opt_pc_z'] if d_ctx else 0.0
                row_feat['hk_opt_iv_hv'] = d_ctx['opt_iv_hv'] if d_ctx else 0.0
                row_feat['hk_liquidity_tpb'] = _tanh(tpb_val - 2.0, 3.0)
                row_feat['hk_otm_cp_z'] = d_ctx['otm_cp_z'] if d_ctx else 0.0
                row_feat['hk_otm_oi_skew'] = d_ctx['otm_oi_skew'] if d_ctx else 0.0
                row_feat['hk_otm_iv_skew_chg'] = d_ctx['otm_iv_skew_chg'] if d_ctx else 0.0
                row_feat['hk_otm_vol_surge'] = d_ctx['otm_vol_surge'] if d_ctx else 0.0

            elif market.upper() == 'CN':
                row_feat['cn_index_rs'] = f_rs_idx
                f_style = 0.0
                if i >= 4:
                    tk4 = dec_bars[i - 4].time_key
                    c300_now = idx_close_by_tk.get(b.time_key)
                    c300_prv = idx_close_by_tk.get(tk4)
                    caux_now = aux_close_by_tk.get(b.time_key)
                    caux_prv = aux_close_by_tk.get(tk4)
                    if c300_now and c300_prv and caux_now and caux_prv and c300_prv > 0 and caux_prv > 0:
                        spread = (caux_now / caux_prv - 1.0) - (c300_now / c300_prv - 1.0)
                        f_style = _tanh(spread, 0.015)
                row_feat['cn_style_spread'] = f_style
                hi5_prev = d_ctx['hi5'] if d_ctx else b.high
                atr_d = d_ctx['atr14'] if d_ctx else atr_eff * 2.0
                row_feat['cn_overext_fade'] = _tanh(((b.close - hi5_prev) / max(1e-6, atr_d)) + 0.5 * f_vwap, 1.5)

        feat_rows.append(row_feat)
        vol_win.append(b.volume)
        pending_tod_vols.append((hhmm, b.volume))
        prev_c = b.close

    return dec_bars, feat_rows, d_biases


def _infer_item_tf(item: dict, default_tf: int) -> int:
    if item.get('input_tf'):
        return int(str(item['input_tf']).rstrip('m'))
    return default_tf


# ---------------------------------------------------------------------------
# Panel Loader for Optimization & Evaluation
# ---------------------------------------------------------------------------

def load_market_panel(
    market: str,
    *,
    decision_tf: int | None = None,
    include_featured: bool = True,
    end_date: str | None = None,
) -> dict:
    """Load cached market data and compute causal feature panels with bounded RAM.

    When `end_date` is supplied (`YYYY-MM-DD`), raw symbol and index bars/features
    strictly after `end_date` are dropped immediately upon reading from disk,
    avoiding unnecessary memory expansion before window slicing.
    """
    mkt = market.upper()
    prof = radar.get_profile(mkt)
    if mkt == 'US':
        base_dir = CACHE_ROOT / 'us'
        input_tf = '5m'
        dec_tf = decision_tf or 15
        src_subdir = 'bars_5m'
        idx_intra, _ = _read_bars_csv_gz(base_dir / 'index' / 'US.QQQ_5m.csv.gz')
        idx_daily, _ = _read_bars_csv_gz(base_dir / 'index' / 'US.QQQ_daily.csv.gz', daily=True)
        codes = [f'US.{s}' for s in US_70]
        aux_intra: list[Bar] = []
    elif mkt == 'HK':
        base_dir = CACHE_ROOT / 'hk'
        input_tf = '15m'
        dec_tf = decision_tf or 15
        src_subdir = 'bars_15m'
        idx_intra, _ = _read_bars_csv_gz(base_dir / 'index' / 'HK.800000_15m.csv.gz')
        idx_daily, _ = _read_bars_csv_gz(base_dir / 'index' / 'HK.800000_daily.csv.gz', daily=True)
        codes = list(HK_40)
        aux_intra = []
    elif mkt == 'CN':
        base_dir = CACHE_ROOT / 'cn'
        input_tf = '60m'
        dec_tf = decision_tf or 60
        src_subdir = 'bars_60m'
        idx_intra, _ = _read_bars_csv_gz(base_dir / 'index' / 'SH.000300_60m.csv.gz')
        idx_daily, _ = _read_bars_csv_gz(base_dir / 'index' / 'SH.000300_daily.csv.gz', daily=True)
        aux_intra, _ = _read_bars_csv_gz(base_dir / 'index' / 'SZ.399006_60m.csv.gz')
        codes = list(CN_40)
    else:
        raise ValueError(f'Unsupported market {market!r}')

    if end_date is not None:
        idx_intra = [b for b in idx_intra if b.day <= end_date]
        idx_daily = [b for b in idx_daily if b.day <= end_date]
        aux_intra = [b for b in aux_intra if b.day <= end_date]

    idx_bench = wev.IndexBenchmark(
        idx_intra, idx_daily, prof, int(input_tf.rstrip('m')),
        index_source_tf=int(input_tf.rstrip('m')),
    )

    # First pass: read raw bars per symbol & compute causal cross-sectional pool stats
    idx_dec = (
        idx_intra
        if int(input_tf.rstrip('m')) == dec_tf
        else radar.resample_bars(idx_intra, mkt, dec_tf, source_tf=int(input_tf.rstrip('m')))
    )
    raw_dec_by_code: dict[str, list[Bar]] = {}
    hkex_otm_all: dict[str, dict] = {}
    if mkt == 'HK':
        otm_p = base_dir / 'hkex_otm_daily.json'
        if otm_p.is_file():
            hkex_otm_all = json.loads(otm_p.read_text(encoding='utf-8'))
    items: list[dict] = []
    for code in codes:
        b_path = base_dir / src_subdir / f'{code}.csv.gz'
        if not b_path.is_file():
            continue
        src_bars, tpb_map = _read_bars_csv_gz(b_path, daily=False)
        d_path = base_dir / 'daily' / f'{code}.csv.gz'
        d_bars, _ = _read_bars_csv_gz(d_path, daily=True) if d_path.is_file() else ([], {})
        f_path = base_dir / 'features' / f'{code}_daily.json'
        dfeat = json.loads(f_path.read_text(encoding='utf-8')) if f_path.is_file() else {}
        if mkt == 'HK' and code in hkex_otm_all:
            for od, oval in hkex_otm_all[code].items():
                if od in dfeat:
                    dfeat[od] = {**dfeat[od], **oval}
                else:
                    dfeat[od] = dict(oval)
        op_path = base_dir / 'option_events' / f'{code}.json'
        opt_evs = json.loads(op_path.read_text(encoding='utf-8')) if op_path.is_file() else []

        if end_date is not None:
            src_bars = [b for b in src_bars if b.day <= end_date]
            d_bars = [b for b in d_bars if b.day <= end_date]
            dfeat = {d: v for d, v in dfeat.items() if d <= end_date}
            opt_evs = [ev for ev in opt_evs if str(ev.get('fill_time', ''))[:10] <= end_date]
            tpb_map = {k: v for k, v in tpb_map.items() if k[:10] <= end_date}

        src_int = int(input_tf.rstrip('m'))
        clean_src = wev._filter_continuous_path_bars(src_bars, prof, src_int)
        dec_bars = clean_src if src_int == dec_tf else radar.resample_bars(clean_src, mkt, dec_tf, source_tf=src_int)
        raw_dec_by_code[code] = dec_bars

        items.append({
            'code': code,
            'input_tf': input_tf,
            'raw_bars': clean_src,
            'daily_bars': d_bars,
            'daily_features': dfeat,
            'option_events': opt_evs,
            'tpb_map': tpb_map,
            'index_intraday_bars': idx_dec,
            'index_daily_bars': idx_daily,
            'aux_index_intraday_bars': aux_intra,
        })

    pool_stats = compute_pool_stats(raw_dec_by_code, lookback_bars=4)
    raw_dec_by_code.clear()

    # Attach pool_stats & compute causal feature vectors per symbol
    for it in items:
        it['pool_stats'] = pool_stats
        dec_bars, feat_rows, d_biases = compute_symbol_features(
            it, market=mkt, decision_tf=dec_tf, mid_tf=prof.mid_tf, include_featured=include_featured,
        )
        it['_dec_bars'] = dec_bars
        it['_feat_rows'] = feat_rows
        it['_d_biases'] = d_biases
        it['_feat_decision_tf'] = dec_tf

    return {
        'market': mkt,
        'profile': prof,
        'input_tf': input_tf,
        'decision_tf': dec_tf,
        'index_bench': idx_bench,
        'items': items,
        'pool_stats': pool_stats,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description='Build W37 multi-market causal feature caches (0 history K-line quota).')
    p.add_argument('--build', choices=('us', 'hk', 'cn', 'all'), required=True)
    p.add_argument('--no-remote', action='store_true', help='Skip OpenD/Tencent network fetches (offline cache only)')
    args = p.parse_args(argv)
    if args.build in ('us', 'all'):
        build_us_cache(fetch_opend=not args.no_remote)
    if args.build in ('hk', 'all'):
        build_hk_cache(fetch_opend=not args.no_remote)
    if args.build in ('cn', 'all'):
        build_cn_cache(fetch_tencent=not args.no_remote)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
