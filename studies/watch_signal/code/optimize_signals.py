#!/usr/bin/env python3
"""W37 Multi-Market Pure-Signal Optimization & Blind Holdout Pipeline.

Stages:
  --stage train-val  : Run Stage 0 (baseline), Stage 1 (single-factor audit),
                       Stage 2 (sparse Train coordinate+random search across
                       K-line-only vs K-line+Featured and 2L vs 3L), and
                       Stage 3 (full Validation audit + freeze configs).
  --stage blind-once : One-shot Blind Holdout evaluation (`is_oos=True`,
                       `run_causality_audit=True`) using frozen configs only.
                       Refuses to re-run once blind output already exists.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import replace
from datetime import date
import gc
import json
import math
import os
from pathlib import Path
import random
import sys
import time

for _blas_key in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ.setdefault(_blas_key, '1')

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'watch') not in sys.path:
    sys.path.insert(0, str(ROOT / 'watch'))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from scripts.heavy_compute_lock import heavy_compute_lock  # noqa: E402
import feature_panel as fp  # noqa: E402
import mtf_radar as radar  # noqa: E402
import signal_engine as se  # noqa: E402
import signal_eval as sev  # noqa: E402
import watch_eval as wev  # noqa: E402

NOTES_DIR = ROOT / 'studies' / 'watch_signal' / 'notes'
FACTOR_AUDIT_PATH = NOTES_DIR / 'W37_FACTOR_AUDIT_TRAIN.json'
FROZEN_CONFIGS_PATH = NOTES_DIR / 'W37_FROZEN_CONFIGS.json'
TRAIN_VAL_SUMMARY_PATH = NOTES_DIR / 'W37_TRAIN_VAL_SUMMARY.json'
BLIND_RESULTS_PATH = NOTES_DIR / 'W37_BLIND_RESULTS.json'

TRACK_SPECS = {
    'us_swing': {
        'label': '美股短波段 (15m->3d)',
        'market': 'US',
        'decision_tf': 15,
        'primary_horizon': 'ret_3d',
        'default_max_levels': 3,
    },
    'us_intraday': {
        'label': '美股日内 (5m->收盘)',
        'market': 'US',
        'decision_tf': 5,
        'primary_horizon': 'ret_close',
        'default_max_levels': 2,
    },
    'hk_swing': {
        'label': '港股短波段 (15m->3d)',
        'market': 'HK',
        'decision_tf': 15,
        'primary_horizon': 'ret_3d',
        'default_max_levels': 3,
    },
    'cn_swing': {
        'label': 'A股短波段 (60m->3d)',
        'market': 'CN',
        'decision_tf': 60,
        'primary_horizon': 'ret_3d',
        'default_max_levels': 3,
    },
}

THRESH_PRESETS_3L = (
    (12.0, 26.0, 44.0),
    (15.0, 32.0, 52.0),
    (18.0, 38.0, 58.0),
    (22.0, 42.0, 62.0),
    (25.0, 45.0, 65.0),
)
THRESH_PRESETS_2L = (
    (14.0, 34.0),
    (18.0, 42.0),
    (22.0, 48.0),
    (26.0, 54.0),
    (30.0, 60.0),
)
SHORT_MULTS = (0.85, 1.0, 1.15)
AGREE_CHOICES = (1, 2, 3)
D1_CHOICES = ('none', 'cap_l1', 'strict')
COOLDOWN_CHOICES = (2, 4, 6)
SKIP_OPEN_CHOICES = (0, 1)
SKIP_CLOSE_CHOICES = (0, 1)


def _write_json_atomic(path: Path, payload: object) -> None:
    """Atomically write JSON so an interrupted run never leaves a truncated file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _trim_items_for_window(items: list[dict], end_date: str) -> list[dict]:
    """Slice symbol items strictly <= end_date while sharing read-only market-wide containers."""
    shared_intra: dict[int, list] = {}
    shared_daily: dict[int, list] = {}
    shared_aux: dict[int, list] = {}
    shared_pool: dict[int, dict] = {}
    out: list[dict] = []
    for it in items:
        idx_i = it['index_intraday_bars']
        idx_i_id = id(idx_i)
        if idx_i_id not in shared_intra:
            shared_intra[idx_i_id] = [b for b in idx_i if b.day <= end_date]

        idx_d = it['index_daily_bars']
        idx_d_id = id(idx_d)
        if idx_d_id not in shared_daily:
            shared_daily[idx_d_id] = [b for b in idx_d if b.day <= end_date]

        aux_i = it['aux_index_intraday_bars']
        aux_i_id = id(aux_i)
        if aux_i_id not in shared_aux:
            shared_aux[aux_i_id] = [b for b in aux_i if b.day <= end_date]

        p_stats = it['pool_stats']
        p_id = id(p_stats)
        if p_id not in shared_pool:
            shared_pool[p_id] = {k: v for k, v in p_stats.items() if k[:10] <= end_date}

        d_item = {
            'code': it['code'],
            'input_tf': it['input_tf'],
            'raw_bars': [b for b in it['raw_bars'] if b.day <= end_date],
            'daily_bars': [b for b in it['daily_bars'] if b.day <= end_date],
            'daily_features': {d: v for d, v in it['daily_features'].items() if d <= end_date},
            'option_events': [ev for ev in it['option_events'] if str(ev.get('fill_time', ''))[:10] <= end_date],
            'tpb_map': {k: v for k, v in it['tpb_map'].items() if k[:10] <= end_date},
            'index_intraday_bars': shared_intra[idx_i_id],
            'index_daily_bars': shared_daily[idx_d_id],
            'aux_index_intraday_bars': shared_aux[aux_i_id],
            'pool_stats': shared_pool[p_id],
        }
        if '_dec_bars' in it and '_feat_rows' in it and '_d_biases' in it:
            keep_n = 0
            dec_b = it['_dec_bars']
            while keep_n < len(dec_b) and dec_b[keep_n].day <= end_date:
                keep_n += 1
            d_item['_dec_bars'] = dec_b[:keep_n]
            d_item['_feat_rows'] = it['_feat_rows'][:keep_n]
            d_item['_d_biases'] = it['_d_biases'][:keep_n]
            d_item['_feat_decision_tf'] = it.get('_feat_decision_tf')
        out.append(d_item)
    return out


def _trim_index_bench(bench: wev.IndexBenchmark, end_date: str) -> wev.IndexBenchmark:
    return bench.truncate_to(f'{end_date} 23:59:59')


class FastTrainEvaluator:
    """Exact precomputed vectorized Train evaluator matching `signal_eval.evaluate_signal_streams`."""

    def __init__(
        self,
        *,
        items: list[dict],
        profile: radar.MarketProfile,
        input_tf: str,
        decision_tf: int,
        primary_horizon: str,
        start_date: str,
        end_date: str,
        index_bench: wev.IndexBenchmark,
    ) -> None:
        self.profile = profile
        self.market = profile.market
        self.input_tf = input_tf
        self.decision_tf = decision_tf
        self.primary_horizon = primary_horizon
        self.start_date = start_date
        self.end_date = end_date
        self.lag = sev.NW_LAGS_BY_HORIZON[primary_horizon]
        self.last_close_min = se.regular_close_minute_for_tf(self.market, decision_tf)

        base_cost = sev.MARKET_COST_BP.get(self.market, profile.cost_bp)
        coarse_slip = sev.COARSE_OPEN_SLIPPAGE_BP if (input_tf != '1m' and base_cost > 0.0) else 0.0
        self.total_cost_bp = base_cost + coarse_slip

        # Mirror evaluate_signal_streams session calendar & universe accumulator exactly
        src_tf_int = sev._tf_to_int(input_tf)
        eff_index = index_bench
        if eff_index.path_tf != src_tf_int:
            eff_index = wev.IndexBenchmark(
                eff_index._raw_intraday,
                eff_index._raw_daily,
                profile,
                src_tf_int,
                index_source_tf=eff_index._explicit_source_tf,
                explicit_days=eff_index._explicit_days,
                explicit_half_days=eff_index._explicit_half_days,
                allow_infer_half_days=eff_index._allow_infer,
            )

        all_cal_dates: set[str] = set(eff_index.days)
        all_half_days: set[str] = set(eff_index.inferred_half_days)
        first_post_hd_ts: dict[str, str] = {}
        hd_close_1m = wev._half_day_close_minute(profile)
        for item in items:
            for b in item.get('daily_bars', []):
                nb = wev._normalize_valid_bar(b, daily=True)
                if nb is not None and date.fromisoformat(nb.day).weekday() < 5:
                    all_cal_dates.add(nb.day)
            intra = item.get('raw_bars') or item.get('path_bars') or ()
            for b in intra:
                nb = wev._normalize_valid_bar(b, daily=False)
                if nb is None or not wev._is_valid_continuous_bar(nb, profile, src_tf_int):
                    continue
                if date.fromisoformat(nb.day).weekday() >= 5:
                    continue
                all_cal_dates.add(nb.day)
                if hd_close_1m is not None:
                    m = radar._parse_intraday_minute(nb.time_key)
                    if m is not None and m > hd_close_1m:
                        prev_tk = first_post_hd_ts.get(nb.day)
                        if prev_tk is None or nb.time_key < prev_tk:
                            first_post_hd_ts[nb.day] = nb.time_key

        if first_post_hd_ts:
            all_half_days.difference_update(first_post_hd_ts)
            if eff_index.inferred_half_days & set(first_post_hd_ts):
                eff_index = eff_index.with_schedule(
                    explicit_days=eff_index._explicit_days,
                    explicit_half_days=all_half_days,
                    allow_infer_half_days=False,
                )

        idx_days = set(eff_index.days)
        session_cal = wev.SessionCalendar(
            profile.market,
            sorted(all_cal_dates),
            half_days=all_half_days,
            is_authoritative=bool(idx_days),
            explicit_schedule=False,
            authoritative_days=idx_days,
            authoritative_since=eff_index.authoritative_since_map,
            first_post_hd_ts=first_post_hd_ts,
        )

        accum = wev.UniverseAccumulators()
        per_sym_dummy: list[tuple[dict, list[sev.ScoredSignal]]] = []
        eval_days_set: set[str] = set()
        stock_days = 0

        for item in items:
            dec_bars = item['_dec_bars']
            dummy_sigs = [
                sev.SignalEvent(item['code'], b.time_key, b.day, 1, 1, 50.0, 'DUMMY')
                for b in dec_bars
            ]
            res = sev._score_symbol_signals(
                item=item,
                signals=dummy_sigs,
                profile=profile,
                input_tf=input_tf,
                decision_tf=decision_tf,
                max_levels=3,
                cooldown_bars=1,
                start_date=start_date,
                end_date=end_date,
                index_bench=eff_index,
                session_cal=session_cal,
                universe_accum=accum,
            )
            stock_days += res['stock_days']
            eval_days_set.update(res['eval_days'])
            per_sym_dummy.append((item, res['scored']))

        self.stock_days = max(1, stock_days)
        eval_days = sorted(eval_days_set)
        mid = len(eval_days) // 2
        self.h1_days = set(eval_days[:mid])
        self.h2_days = set(eval_days[mid:])

        cal_all = sorted(
            set(session_cal.days)
            | eval_days_set
            | {s.entry_day or s.sig_day for _, sc_l in per_sym_dummy for s in sc_l}
        )
        self.cal_to_idx = {d: i for i, d in enumerate(cal_all)}
        self.cal_days = cal_all

        self.factor_names = fp.factors_for_market(self.market, include_featured=True)
        self.factor_to_col = {f: i for i, f in enumerate(self.factor_names)}

        total_n = sum(len(item['_dec_bars']) for item, _ in per_sym_dummy)
        n_factors = len(self.factor_names)
        self.F_all = np.zeros((total_n, n_factors), dtype=np.float64)
        self.d1_all = np.zeros(total_n, dtype=np.int8)
        self.day_bar_idx_all = np.zeros(total_n, dtype=np.int32)
        self.bar_min_all = np.zeros(total_n, dtype=np.int32)
        self.valid_all = np.zeros(total_n, dtype=np.bool_)
        self.excess_bp_all = np.zeros(total_n, dtype=np.float64)
        self.day_idx_all = np.zeros(total_n, dtype=np.int32)
        self.half_all = np.zeros(total_n, dtype=np.int8)
        self.sym_slices: list[tuple[int, int]] = []

        cursor = 0
        bias_map = {'BULL': 1, 'BEAR': -1, 'NEUTRAL': 0}
        for item, scored_list in per_sym_dummy:
            dec_bars = item['_dec_bars']
            feat_rows = item['_feat_rows']
            d_biases = item['_d_biases']
            n = len(dec_bars)
            if n == 0:
                continue

            scored_by_tk = {s.sig_time_key: s for s in scored_list}
            cur_d = None
            db_i = 0
            for i, (b, frow, dbias) in enumerate(zip(dec_bars, feat_rows, d_biases)):
                row_idx = cursor + i
                if b.day != cur_d:
                    cur_d = b.day
                    db_i = 0
                else:
                    db_i += 1
                self.day_bar_idx_all[row_idx] = db_i
                self.bar_min_all[row_idx] = radar._parse_intraday_minute(b.time_key) or 0
                self.d1_all[row_idx] = bias_map.get(dbias, 0)
                for col_i, fn in enumerate(self.factor_names):
                    self.F_all[row_idx, col_i] = frow.get(fn, 0.0)

                sc = scored_by_tk.get(b.time_key)
                if sc is not None:
                    raw_r = getattr(sc, primary_horizon)
                    if raw_r is not None:
                        b_ret, b_src = sev._signal_benchmark_return(sc, primary_horizon, accum)
                        if b_ret is not None and b_src is not None:
                            self.valid_all[row_idx] = True
                            self.excess_bp_all[row_idx] = (raw_r - b_ret) * 1e4
                            self.day_idx_all[row_idx] = self.cal_to_idx[sc.entry_day or sc.sig_day]
                            self.half_all[row_idx] = 1 if sc.sig_day in self.h1_days else (2 if sc.sig_day in self.h2_days else 0)

            self.sym_slices.append((cursor, cursor + n))
            cursor += n

    def _nw_summary(
        self,
        day_idxs: list[int],
        weights: list[float],
        hits: list[float],
        net_bps: list[float],
    ) -> dict:
        if not day_idxs:
            return {'n': 0, 'days': 0, 'acc_raw': None, 'acc_w': None, 'acc_t': None, 'lift': None, 'net_bp_w': None, 'net_t': None}
        acc_r_map: dict[int, list[tuple[float, float]]] = defaultdict(list)
        acc_w_map: dict[int, list[tuple[float, float]]] = defaultdict(list)
        bp_w_map: dict[int, list[tuple[float, float]]] = defaultdict(list)
        for di, w, ht, bp in zip(day_idxs, weights, hits, net_bps):
            acc_r_map[di].append((1.0, ht))
            acc_w_map[di].append((w, ht))
            bp_w_map[di].append((w, bp))

        # Use string day lookup matching signal_eval.weighted_newey_west_clustered exactly
        # Wait: pass day_idx ints by mapping str keys or calling direct calendar-index NW!
        acc_raw_v, _, _, _ = _fast_weighted_nw(acc_r_map, self.lag, null_mean=0.5, zero_eps=sev.ZERO_EPS_ACC)
        acc_w_v, _, acc_t_v, acc_sz = _fast_weighted_nw(acc_w_map, self.lag, null_mean=0.5, zero_eps=sev.ZERO_EPS_ACC)
        bp_w_v, _, bp_t_v, bp_sz = _fast_weighted_nw(bp_w_map, self.lag, null_mean=0.0, zero_eps=sev.ZERO_EPS_BP)
        lift = (acc_w_v - acc_raw_v) if (acc_w_v is not None and acc_raw_v is not None) else None
        return {
            'n': len(day_idxs),
            'days': len(acc_w_map),
            'acc_raw': acc_raw_v,
            'acc_w': acc_w_v,
            'acc_t': None if acc_sz else acc_t_v,
            'lift': lift,
            'net_bp_w': bp_w_v,
            'net_t': None if bp_sz else bp_t_v,
        }

    def evaluate(self, config: se.SignalConfig) -> dict:
        cols = [self.factor_to_col[k] for k in config.weights]
        w_arr = np.array([config.weights[k] for k in config.weights], dtype=np.float64)
        denom = float(np.sum(np.abs(w_arr)))
        raw = self.F_all[:, cols] @ w_arr
        scores = np.clip(raw * (100.0 / denom), -100.0, 100.0)

        sides = np.zeros(len(scores), dtype=np.int8)
        if config.allow_long:
            sides[scores > 0.0] = 1
        if config.allow_short:
            sides[scores < 0.0] = -1

        mag = np.abs(scores)
        th = config.thresholds
        th0 = np.where(sides < 0, th[0] * config.short_thresh_mult, th[0])

        active_mask = (sides != 0) & (mag >= th0)
        if config.skip_open_bars > 0:
            active_mask &= (self.day_bar_idx_all >= config.skip_open_bars)
        if config.skip_close_bars > 0:
            skip_after = self.last_close_min - config.skip_close_bars * self.decision_tf
            active_mask &= (self.bar_min_all <= skip_after)
        if config.d1_filter == 'strict':
            active_mask &= ((sides * self.d1_all) != -1)

        levels = np.zeros(len(scores), dtype=np.int8)
        nz = np.flatnonzero(active_mask)
        if nz.size == 0:
            return {'n': 0, 'train_score': -1e9}

        nz_sides = sides[nz]
        nz_mag = mag[nz]
        nz_lvls = np.ones(nz.size, dtype=np.int8)
        for li in range(1, config.max_levels):
            th_li = np.where(nz_sides < 0, th[li] * config.short_thresh_mult, th[li])
            nz_lvls[nz_mag >= th_li] = li + 1

        if config.min_agree_factors > 1:
            sub_f = self.F_all[nz][:, cols]
            contrib = sub_f * (w_arr[None, :] * nz_sides[:, None].astype(np.float64))
            agree = np.sum(contrib > 0.15, axis=1)
            nz_lvls[(nz_lvls >= 2) & (agree < config.min_agree_factors)] = 1

        if config.d1_filter == 'cap_l1':
            nz_d1 = self.d1_all[nz]
            nz_lvls[(nz_sides * nz_d1) == -1] = 1

        levels[nz] = nz_lvls

        # Causal per-symbol cooldown deduplication + extract valid scored observations
        cd = config.cooldown_bars
        day_idxs: list[int] = []
        weights: list[float] = []
        hits: list[float] = []
        net_bps: list[float] = []
        lvls_kept: list[int] = []
        sides_kept: list[int] = []
        halves_kept: list[int] = []

        valid_all = self.valid_all
        ex_all = self.excess_bp_all
        di_all = self.day_idx_all
        hf_all = self.half_all
        cost_bp = self.total_cost_bp

        for s_lo, s_hi in self.sym_slices:
            prev_side = 0
            prev_pos = -10**9
            prev_lvl = 0
            # O(log N) slice bounds over sorted triggered indices
            i0 = int(np.searchsorted(nz, s_lo, side='left'))
            i1 = int(np.searchsorted(nz, s_hi, side='left'))
            sym_nz = nz[i0:i1]
            for idx_np in sym_nz:
                idx = int(idx_np)
                s_val = int(sides[idx])
                l_val = int(levels[idx])
                if prev_side == s_val and (idx - prev_pos) < cd:
                    if l_val > prev_lvl:
                        prev_pos = idx
                        prev_lvl = l_val
                    else:
                        continue
                else:
                    prev_side = s_val
                    prev_pos = idx
                    prev_lvl = l_val

                if valid_all[idx]:
                    s_ex = float(s_val * ex_all[idx])
                    s_net = s_ex - cost_bp
                    ht = 1.0 if s_ex > sev.ZERO_EPS_BP else (0.0 if s_ex < -sev.ZERO_EPS_BP else 0.5)
                    day_idxs.append(int(di_all[idx]))
                    weights.append(float(l_val))
                    hits.append(ht)
                    net_bps.append(s_net)
                    lvls_kept.append(l_val)
                    sides_kept.append(s_val)
                    halves_kept.append(int(hf_all[idx]))

        n = len(day_idxs)
        if n < 20:
            return {'n': n, 'train_score': -1e9}

        overall = self._nw_summary(day_idxs, weights, hits, net_bps)
        by_lvl = {}
        for lv in range(1, config.max_levels + 1):
            sel = [i for i, l in enumerate(lvls_kept) if l == lv]
            by_lvl[lv] = self._nw_summary(
                [day_idxs[i] for i in sel],
                [weights[i] for i in sel],
                [hits[i] for i in sel],
                [net_bps[i] for i in sel],
            )
        n_long = sum(1 for s in sides_kept if s == 1)
        n_short = sum(1 for s in sides_kept if s == -1)

        sel_h1 = [i for i, h in enumerate(halves_kept) if h == 1]
        sel_h2 = [i for i, h in enumerate(halves_kept) if h == 2]
        h1_sum = self._nw_summary([day_idxs[i] for i in sel_h1], [weights[i] for i in sel_h1], [hits[i] for i in sel_h1], [net_bps[i] for i in sel_h1])
        h2_sum = self._nw_summary([day_idxs[i] for i in sel_h2], [weights[i] for i in sel_h2], [hits[i] for i in sel_h2], [net_bps[i] for i in sel_h2])

        rate = n / self.stock_days
        top_blk = by_lvl[config.max_levels]
        acc_w = overall['acc_w'] or 0.5
        acc_r = overall['acc_raw'] or 0.5
        lift = overall['lift'] or 0.0
        net_bp_w = overall['net_bp_w'] or -100.0
        acc_t = overall['acc_t'] or 0.0
        net_t = overall['net_t'] or 0.0

        # Penalty & composite objective favoring real accuracy, monotonicity, positive cost-adjusted excess, H1/H2 stability, sparsity
        penalty = 0.0
        if n < sev.MIN_VALID_SIGNALS:
            penalty += 25.0 + (sev.MIN_VALID_SIGNALS - n) * 0.5
        if top_blk['n'] < sev.MIN_TOP_LEVEL_SIGNALS:
            penalty += 25.0 + (sev.MIN_TOP_LEVEL_SIGNALS - top_blk['n']) * 0.8
        for lv in range(1, config.max_levels + 1):
            if by_lvl[lv]['n'] < 10:
                penalty += 20.0 + (10 - by_lvl[lv]['n']) * 1.5
        if rate < 0.07 or rate > 2.6:
            penalty += 30.0
        if n_long < 15 or n_short < 15:
            penalty += 20.0
        if acc_w <= 0.50 or acc_r <= 0.50 or lift <= 0.0:
            penalty += 25.0
        if net_bp_w <= 0.0:
            penalty += 30.0
        if (top_blk['acc_raw'] or 0.0) <= 0.51:
            penalty += 15.0

        # Check adjacent level monotonicity (accuracy + net bp)
        for lv in range(1, config.max_levels):
            a_lo = by_lvl[lv]['acc_raw']
            a_hi = by_lvl[lv + 1]['acc_raw']
            if a_lo is None or a_hi is None or (a_lo - a_hi) > 0.005:
                penalty += 12.0 + (max(0.0, (a_lo or 0.0) - (a_hi or 0.0)) * 200.0)

        h1_acc = h1_sum['acc_w'] or 0.0
        h2_acc = h2_sum['acc_w'] or 0.0
        h1_bp = h1_sum['net_bp_w'] or -100.0
        h2_bp = h2_sum['net_bp_w'] or -100.0
        if min(h1_acc, h2_acc) <= 0.50:
            penalty += 18.0 + max(0.0, 0.505 - min(h1_acc, h2_acc)) * 200.0
        if min(h1_bp, h2_bp) <= 0.0:
            penalty += 18.0

        train_score = (
            (acc_w - 0.50) * 100.0
            + (min(h1_acc, h2_acc) - 0.50) * 60.0
            + lift * 50.0
            + math.tanh(net_bp_w / 35.0) * 4.5
            + min(3.5, max(-3.5, acc_t)) * 0.75
            + min(2.5, max(-2.5, net_t)) * 0.45
            - 0.15 * len(config.weights)
            - penalty
        )

        return {
            'n': n,
            'rate': round(rate, 4),
            'n_long': n_long,
            'n_short': n_short,
            'acc_raw': acc_r,
            'acc_w': acc_w,
            'acc_t': acc_t,
            'lift': lift,
            'net_bp_w': net_bp_w,
            'net_t': net_t,
            'h1_acc_w': h1_acc,
            'h2_acc_w': h2_acc,
            'h1_net_bp': h1_bp,
            'h2_net_bp': h2_bp,
            'by_level': {lv: {'n': d['n'], 'acc': d['acc_raw'], 'net_bp': d['net_bp_w']} for lv, d in by_lvl.items()},
            'train_score': train_score,
            'feasible': penalty == 0.0,
        }


def _fast_weighted_nw(
    day_obs: dict[int, list[tuple[float, float]]],
    max_lag: int,
    *,
    null_mean: float,
    zero_eps: float,
) -> tuple[float | None, float | None, float | None, bool]:
    """Exact index-keyed mirror of `signal_eval.weighted_newey_west_clustered`."""
    active_keys = sorted(day_obs)
    day_sums: list[float] = []
    day_ws: list[float] = []
    positions: list[int] = []
    max_abs_v = 0.0
    for pos in active_keys:
        pairs = day_obs[pos]
        sw = 0.0
        wt = 0.0
        for w, v in pairs:
            if w > 0.0 and math.isfinite(w) and math.isfinite(v):
                sw += w * v
                wt += w
                av = abs(v)
                if av > max_abs_v:
                    max_abs_v = av
        if wt > 0.0:
            positions.append(pos)
            day_sums.append(sw)
            day_ws.append(wt)

    k = len(positions)
    if k == 0:
        return None, None, None, False
    total_w = sum(day_ws)
    if total_w <= 0.0:
        return None, None, None, False
    mu = sum(day_sums) / total_w
    if k < 2:
        return mu, None, None, False

    scores = [(sw - wt * mu) / total_w for sw, wt in zip(day_sums, day_ws)]
    lag = max(0, int(max_lag))
    quad = sum(u * u for u in scores)
    if lag > 0:
        for i in range(k):
            pi = positions[i]
            ui = scores[i]
            for j in range(i + 1, k):
                gap = positions[j] - pi
                if gap > lag:
                    break
                kern = 1.0 - (gap / (lag + 1.0))
                quad += 2.0 * kern * ui * scores[j]

    scale_ref = max(1.0, abs(mu), max_abs_v)
    if quad <= 1e-30:
        return mu, 0.0, None, True
    se = math.sqrt((k / (k - 1.0)) * quad)
    if se <= 0.0 or not math.isfinite(se) or se <= 1e-11 * scale_ref:
        return mu, 0.0, None, True
    if abs(mu - null_mean) <= zero_eps:
        return mu, se, 0.0, False
    t_stat = (mu - null_mean) / se
    if not math.isfinite(t_stat):
        return mu, se, None, False
    return mu, se, t_stat, False


def _verify_fast_eval_parity(
    fast_eval: FastTrainEvaluator,
    items: list[dict],
    profile: radar.MarketProfile,
    spec: dict,
    splits: dict,
    idx_bench: wev.IndexBenchmark,
) -> None:
    """Assert `FastTrainEvaluator` matches full `signal_eval.evaluate_signal_streams` strictly."""
    mkt = spec['market']
    dtf = spec['decision_tf']
    horiz = spec['primary_horizon']
    tr_s, tr_e = splits['train']
    f_list = fp.factors_for_market(mkt, include_featured=False)
    sample_cfg = se.SignalConfig(
        market=mkt,
        decision_tf=dtf,
        max_levels=3,
        weights={f_list[0]: 2, f_list[3]: 1, f_list[8]: -1},
        thresholds=(12.0, 26.0, 44.0),
        short_thresh_mult=1.0,
        min_agree_factors=1,
        d1_filter='cap_l1',
        skip_open_bars=1,
        skip_close_bars=1,
        cooldown_bars=4,
    )
    fast_res = fast_eval.evaluate(sample_cfg)
    full_rep = sev.evaluate_signal_streams(
        symbol_items=items,
        profile=profile,
        input_tf='5m' if mkt == 'US' else ('15m' if mkt == 'HK' else '60m'),
        decision_tf=dtf,
        primary_horizon=horiz,
        max_levels=3,
        cooldown_bars=sample_cfg.cooldown_bars,
        signal_fn=lambda it: se.score_symbol_config(it, sample_cfg),
        start_date=tr_s,
        end_date=tr_e,
        index_bench=idx_bench,
        is_oos=False,
        run_causality_audit=False,
    )
    sc = full_rep['scorecard']
    if sc['n'] != fast_res['n']:
        raise AssertionError(f"Parity n mismatch on {mkt}_{dtf}m: fast={fast_res['n']} vs full={sc['n']}")
    if abs(fast_res['acc_w'] - sc['acc_weighted']) > 6e-5:
        raise AssertionError(
            f"Parity acc_w mismatch on {mkt}_{dtf}m: fast={fast_res['acc_w']} vs full={sc['acc_weighted']}"
        )
    if abs(fast_res['net_bp_w'] - sc['net_excess_bp_weighted']) > 0.006:
        raise AssertionError(
            f"Parity net_bp_w mismatch on {mkt}_{dtf}m: fast={fast_res['net_bp_w']} vs full={sc['net_excess_bp_weighted']}"
        )


def _single_factor_audit(
    fast_eval: FastTrainEvaluator,
    market: str,
    decision_tf: int,
    primary_horizon: str,
) -> list[dict]:
    """Audit every common + featured factor individually (+1 and -1) on Train."""
    all_factors = fp.factors_for_market(market, include_featured=True)
    common_set = set(fp.COMMON_KLINE_FACTORS)
    max_lv = 2 if primary_horizon == 'ret_close' else 3
    th_p = (18.0, 42.0) if max_lv == 2 else (15.0, 32.0, 52.0)
    rows: list[dict] = []
    for fn in all_factors:
        best_dir = None
        for sign in (1, -1):
            cfg = se.SignalConfig(
                market=market,
                decision_tf=decision_tf,
                max_levels=max_lv,
                weights={fn: sign},
                thresholds=th_p,
                cooldown_bars=4,
                include_featured=(fn not in common_set),
                name=f'SINGLE_{fn}_{sign:+d}',
            )
            res = fast_eval.evaluate(cfg)
            n = res['n']
            if n < 20:
                continue
            row = {
                'factor': fn,
                'label_cn': fp.FACTOR_LABELS_CN.get(fn, fn),
                'is_featured': fn not in common_set,
                'sign': sign,
                'n': n,
                'acc_raw': round(res['acc_raw'], 4),
                'acc_w': round(res['acc_w'], 4),
                'acc_nw_t': round(res['acc_t'], 3) if res['acc_t'] is not None else None,
                'lift': round(res['lift'], 4),
                'net_bp_w': round(res['net_bp_w'], 2),
                'h1_acc_w': round(res['h1_acc_w'], 4),
                'h2_acc_w': round(res['h2_acc_w'], 4),
            }
            if best_dir is None or (row['acc_w'] > best_dir['acc_w']):
                best_dir = row
        if best_dir is not None:
            rows.append(best_dir)
    rows.sort(key=lambda r: (r['acc_w'], r['net_bp_w']), reverse=True)
    return rows


def _polish_config(
    fast_eval: FastTrainEvaluator,
    init_cfg: se.SignalConfig,
    candidate_factors: tuple[str, ...],
) -> tuple[se.SignalConfig, dict]:
    """Coordinate ascent over sparse factor weights (<=6) and discrete thresholds/filters."""
    best_cfg = init_cfg
    best_res = fast_eval.evaluate(best_cfg)

    def _try_cfg(cand_cfg: se.SignalConfig) -> bool:
        nonlocal best_cfg, best_res
        r = fast_eval.evaluate(cand_cfg)
        if r['train_score'] > best_res['train_score'] + 1e-6:
            best_cfg = cand_cfg
            best_res = r
            return True
        return False

    thresh_pool = THRESH_PRESETS_3L if best_cfg.max_levels == 3 else THRESH_PRESETS_2L
    for _pass in range(2):
        improved = False
        # 1. Discrete structural & filter knobs
        for th in thresh_pool:
            if th != best_cfg.thresholds:
                improved |= _try_cfg(replace(best_cfg, thresholds=th))
        for sm in SHORT_MULTS:
            if sm != best_cfg.short_thresh_mult:
                improved |= _try_cfg(replace(best_cfg, short_thresh_mult=sm))
        for ag in AGREE_CHOICES:
            if ag != best_cfg.min_agree_factors and ag <= max(1, len(best_cfg.weights)):
                improved |= _try_cfg(replace(best_cfg, min_agree_factors=ag))
        for df in D1_CHOICES:
            if df != best_cfg.d1_filter:
                improved |= _try_cfg(replace(best_cfg, d1_filter=df))
        for cd in COOLDOWN_CHOICES:
            if cd != best_cfg.cooldown_bars:
                improved |= _try_cfg(replace(best_cfg, cooldown_bars=cd))
        for so in SKIP_OPEN_CHOICES:
            if so != best_cfg.skip_open_bars:
                improved |= _try_cfg(replace(best_cfg, skip_open_bars=so))
        for sc in SKIP_CLOSE_CHOICES:
            if sc != best_cfg.skip_close_bars:
                improved |= _try_cfg(replace(best_cfg, skip_close_bars=sc))

        # 2. Coordinate tweaks on factor weights (respecting sparsity <= 6)
        cur_w = dict(best_cfg.weights)
        for fk in candidate_factors:
            old_v = cur_w.get(fk, 0)
            choices = (0, -2, -1, 1, 2)
            for nv in choices:
                if nv == old_v:
                    continue
                if nv == 0 and len(cur_w) <= 1:
                    continue
                if old_v == 0 and nv != 0 and len(cur_w) >= se.MAX_ACTIVE_FACTORS:
                    continue
                nw = dict(best_cfg.weights)
                if nv == 0:
                    nw.pop(fk, None)
                else:
                    nw[fk] = nv
                if len(nw) < best_cfg.min_agree_factors:
                    continue
                try_c = replace(best_cfg, weights=nw)
                if _try_cfg(try_c):
                    cur_w = dict(best_cfg.weights)
                    improved = True
                    break

        if not improved:
            break

    return best_cfg, best_res


def _search_bucket(
    fast_eval: FastTrainEvaluator,
    *,
    market: str,
    decision_tf: int,
    max_levels: int,
    include_featured: bool,
    single_audit: list[dict],
    rng: random.Random,
) -> list[tuple[se.SignalConfig, dict]]:
    """Run multi-start + randomized sparse search for one `(include_featured, max_levels)` bucket."""
    allowed = list(fp.factors_for_market(market, include_featured=include_featured))
    allowed_set = set(allowed)
    ranked_single = [r for r in single_audit if r['factor'] in allowed_set]
    top_factors = [r['factor'] for r in ranked_single[:10]]
    feat_only = [r['factor'] for r in ranked_single if r['is_featured']]
    sign_hint = {r['factor']: r['sign'] for r in ranked_single}

    th_default = (15.0, 32.0, 52.0) if max_levels == 3 else (18.0, 42.0)
    th_pool = THRESH_PRESETS_3L if max_levels == 3 else THRESH_PRESETS_2L
    tag = f"{'FEAT' if include_featured else 'KLINE'}_L{max_levels}"

    seed_weights: list[dict[str, int]] = []
    if len(top_factors) >= 3:
        seed_weights.append({f: sign_hint[f] for f in top_factors[:3]})
    if len(top_factors) >= 5:
        seed_weights.append({f: sign_hint[f] for f in top_factors[:5]})
    if include_featured and feat_only:
        combo = []
        for f in top_factors:
            if f not in combo:
                combo.append(f)
            if len(combo) >= 2:
                break
        for ff in feat_only[:2]:
            if ff not in combo:
                combo.append(ff)
        if combo:
            seed_weights.append({f: sign_hint[f] * (2 if f in feat_only[:1] else 1) for f in combo[:5]})
    # Structured prior seed (trend + breakout + flow)
    prior_base = [f for f in ('bos_breakout', 'd1_trend', 'pullback_reclaim', 'rvol_tod', 'cmf_mfi_flow') if f in allowed_set]
    if include_featured and feat_only:
        prior_base = (prior_base[:3] + feat_only[:2])[:5]
    if prior_base:
        seed_weights.append({f: sign_hint.get(f, 1) for f in prior_base})

    polished: list[tuple[se.SignalConfig, dict]] = []
    for s_i, sw in enumerate(seed_weights):
        c0 = se.SignalConfig(
            market=market,
            decision_tf=decision_tf,
            max_levels=max_levels,
            weights=sw,
            thresholds=th_default,
            include_featured=include_featured,
            cooldown_bars=4,
            name=f'{market}_{decision_tf}M_{tag}_S{s_i}',
        )
        cfg_p, res_p = _polish_config(fast_eval, c0, tuple(allowed))
        polished.append((cfg_p, res_p))

    # Deterministic random probe over sparse multi-factor configs (prefers top Stage 1 factors)
    probe_pool = list(dict.fromkeys(top_factors + feat_only[:3] + allowed))[:16]
    random_best: list[tuple[se.SignalConfig, dict]] = []
    for _ in range(140):
        k_n = rng.randint(2, 5)
        chosen = rng.sample(probe_pool, min(k_n, len(probe_pool)))
        if include_featured and feat_only and not any(f in feat_only for f in chosen):
            chosen[-1] = rng.choice(feat_only[:min(3, len(feat_only))])
        rw: dict[str, int] = {}
        for f in chosen:
            base_sgn = sign_hint.get(f, 1)
            # 80% aligned with Stage 1 direction, 20% contrarian exploration
            s_choice = base_sgn if rng.random() < 0.80 else -base_sgn
            mag = 2 if rng.random() < 0.30 else 1
            rw[f] = s_choice * mag
        cfg_r = se.SignalConfig(
            market=market,
            decision_tf=decision_tf,
            max_levels=max_levels,
            weights=rw,
            thresholds=rng.choice(th_pool),
            short_thresh_mult=rng.choice(SHORT_MULTS),
            min_agree_factors=min(len(rw), rng.choice((1, 2))),
            d1_filter=rng.choice(D1_CHOICES),
            skip_open_bars=rng.choice(SKIP_OPEN_CHOICES),
            skip_close_bars=rng.choice(SKIP_CLOSE_CHOICES),
            cooldown_bars=rng.choice(COOLDOWN_CHOICES),
            include_featured=include_featured,
            name=f'{market}_{decision_tf}M_{tag}_R',
        )
        rr = fast_eval.evaluate(cfg_r)
        random_best.append((cfg_r, rr))

    random_best.sort(key=lambda pair: pair[1]['train_score'], reverse=True)
    for r_i, (cfg_r, _) in enumerate(random_best[:2]):
        cfg_rp, res_rp = _polish_config(fast_eval, replace(cfg_r, name=f'{market}_{decision_tf}M_{tag}_RP{r_i}'), tuple(allowed))
        polished.append((cfg_rp, res_rp))

    # Deduplicate and keep up to top 3 diverse candidates (Jaccard < 0.75 on factor sets when possible)
    polished.sort(key=lambda pair: pair[1]['train_score'], reverse=True)
    finalists: list[tuple[se.SignalConfig, dict]] = []
    seen_sigs: set[str] = set()
    for cfg, res in polished:
        sig = json.dumps(cfg.to_dict(), sort_keys=True)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        fset = set(cfg.weights)
        too_close = False
        for ecfg, _ in finalists:
            eset = set(ecfg.weights)
            jacc = len(fset & eset) / max(1, len(fset | eset))
            if jacc >= 0.80 and len(polished) > 3:
                too_close = True
                break
        if not too_close or len(finalists) == 0:
            finalists.append((cfg, res))
        if len(finalists) >= 3:
            break
    return finalists


def _validation_rank_key(report: dict) -> tuple:
    """Pre-registered Validation ranking key (Section 3 of W37_SIGNAL_PREREG.md)."""
    gates = report['gates']
    meta = report['meta']
    sc = report['scorecard']
    g1_ok = 1 if gates['S-G1_causality']['status'] == 'PASS' else 0
    g2_ok = 1 if gates['S-G2_weighted_accuracy']['status'] == 'PASS' else 0
    g3_ok = 1 if gates['S-G3_level_monotonicity']['status'] == 'PASS' else 0
    g4_ok = 1 if gates['S-G4_net_excess']['status'] == 'PASS' else 0
    g5_st = gates['S-G5_sufficiency']['status']
    g5_not_fail = 1 if g5_st != 'FAIL' else 0
    g5_ok = 1 if g5_st == 'PASS' else 0
    g6_st = gates['S-G6_robustness']['status']
    g6_score = 2 if g6_st == 'PASS' else (1 if g6_st == 'INSUFFICIENT' else 0)
    max_lv = int(meta.get('max_levels', 3))
    non_degen = 1 if (
        sc['n'] >= 20
        and all(sc['by_level'][f'L{lv}']['n'] >= 3 for lv in range(1, max_lv + 1))
        and sc['by_side']['LONG']['n'] >= 5
        and sc['by_side']['SHORT']['n'] >= 5
    ) else 0
    acc_w = sc['acc_weighted'] if sc['acc_weighted'] is not None else -1.0
    net_bp = sc['net_excess_bp_weighted'] if sc['net_excess_bp_weighted'] is not None else -1e6
    acc_r = sc['acc_raw'] if sc['acc_raw'] is not None else -1.0
    pass_cnt = g2_ok + g3_ok + g4_ok
    return (
        g1_ok,
        non_degen,
        g5_not_fail,
        g2_ok & g3_ok & g4_ok,
        pass_cnt,
        g6_score,
        g5_ok,
        round(acc_w, 4),
        1 if net_bp > 0 else 0,
        round(net_bp, 2),
        round(acc_r, 4),
    )


def _compact_report(report: dict, *, name: str = '', cfg_dict: dict | None = None) -> dict:
    sc = report['scorecard']
    return {
        'name': name,
        'verdict': report['verdict'],
        'meta': report['meta'],
        'gates': {k: {'status': v['status'], 'detail': v['detail']} for k, v in report['gates'].items()},
        'scorecard': {
            'n': sc['n'],
            'days': sc['days'],
            'events_per_stock_day': report['meta']['events_per_stock_day'],
            'acc_raw': sc['acc_raw'],
            'acc_weighted': sc['acc_weighted'],
            'acc_nw_t': sc['acc_nw_t'],
            'weight_lift': sc['weight_lift'],
            'net_excess_bp_raw': sc['net_excess_bp_raw'],
            'net_excess_bp_weighted': sc['net_excess_bp_weighted'],
            'net_excess_nw_t': sc['net_excess_nw_t'],
            'raw_dir_acc': sc['raw_dir_acc'],
            'net_cost_acc': sc['net_cost_acc'],
            'rank_ic_directional': sc['rank_ic_directional'],
            'rank_ic_strength': sc['rank_ic_strength'],
            'primary_benchmark': sc['primary_benchmark'],
            'by_side': {
                sk: {
                    'n': sv['n'],
                    'acc_raw': sv['acc_raw'],
                    'acc_weighted': sv['acc_weighted'],
                    'net_excess_bp_weighted': sv['net_excess_bp_weighted'],
                }
                for sk, sv in sc['by_side'].items()
            },
            'by_level': {
                lk: {
                    'n': lv['n'],
                    'acc_raw': lv['acc_raw'],
                    'net_excess_bp_raw': lv['net_excess_bp_raw'],
                }
                for lk, lv in sc['by_level'].items()
            },
        },
        'horizons': {
            hk: {
                'n': hv['n'],
                'acc_raw': hv['acc_raw'],
                'acc_weighted': hv['acc_weighted'],
                'net_excess_bp_weighted': hv['net_excess_bp_weighted'],
            }
            for hk, hv in report['horizons'].items()
        },
        'robustness': report.get('robustness'),
        'config': cfg_dict,
    }


def _evaluate_track_stage0_and_search(track_key: str, *, rng: random.Random) -> dict:
    spec = TRACK_SPECS[track_key]
    mkt = spec['market']
    dtf = spec['decision_tf']
    horiz = spec['primary_horizon']
    splits = fp.MARKET_SPLITS[mkt]
    tr_s, tr_e = splits['train']
    va_s, va_e = splits['val']

    t0 = time.perf_counter()
    load_cutoff = max(tr_e, va_e)
    print(f"\n=== [{track_key}] Loading panel ({mkt}, decision_tf={dtf}m, <= {load_cutoff}) ===", flush=True)
    panel = fp.load_market_panel(mkt, decision_tf=dtf, include_featured=True, end_date=load_cutoff)
    prof = panel['profile']
    input_tf = panel['input_tf']
    items_full = panel['items']
    idx_bench_full = panel['index_bench']

    # Strict time isolation: Train sees ONLY <= tr_e; Val sees ONLY <= va_e.
    # Because panel was loaded with `end_date=max(tr_e, va_e)`, when `tr_e <= va_e`
    # `items_full` IS ALREADY the exact <= va_e window — avoiding an entire extra copy.
    if tr_e <= va_e:
        items_val = items_full
        idx_val = _trim_index_bench(idx_bench_full, va_e)
        del panel, items_full, idx_bench_full
        gc.collect()
        items_train = _trim_items_for_window(items_val, tr_e)
        idx_train = _trim_index_bench(idx_val, tr_e)
    else:
        items_val = _trim_items_for_window(items_full, va_e)
        idx_val = _trim_index_bench(idx_bench_full, va_e)
        items_train = _trim_items_for_window(items_full, tr_e)
        idx_train = _trim_index_bench(idx_bench_full, tr_e)
        del panel, items_full, idx_bench_full
        gc.collect()

    # Stage 0: Current mtf_radar baseline on Train & Val
    print(f"  [Stage 0] Baseline mtf_radar on {track_key} Train & Val...", flush=True)
    base_max_lv = spec['default_max_levels']
    base_train = sev.evaluate_signal_streams(
        symbol_items=items_train,
        profile=prof,
        input_tf=input_tf,
        decision_tf=dtf,
        primary_horizon=horiz,
        max_levels=base_max_lv,
        cooldown_bars=sev.COOLDOWN_BARS_BY_TF[dtf],
        signal_fn=lambda it: sev.mtf_radar_to_signals(it, prof, max_levels=base_max_lv, end_date=tr_e),
        start_date=tr_s,
        end_date=tr_e,
        index_bench=idx_train,
        is_oos=False,
        run_causality_audit=True,
        max_audit_symbols=3,
    )
    base_val = sev.evaluate_signal_streams(
        symbol_items=items_val,
        profile=prof,
        input_tf=input_tf,
        decision_tf=dtf,
        primary_horizon=horiz,
        max_levels=base_max_lv,
        cooldown_bars=sev.COOLDOWN_BARS_BY_TF[dtf],
        signal_fn=lambda it: sev.mtf_radar_to_signals(it, prof, max_levels=base_max_lv, end_date=va_e),
        start_date=va_s,
        end_date=va_e,
        index_bench=idx_val,
        is_oos=False,
        run_causality_audit=True,
        max_audit_symbols=3,
    )

    # Build exact FastTrainEvaluator + assert mathematical parity
    fast_eval = FastTrainEvaluator(
        items=items_train,
        profile=prof,
        input_tf=input_tf,
        decision_tf=dtf,
        primary_horizon=horiz,
        start_date=tr_s,
        end_date=tr_e,
        index_bench=idx_train,
    )
    _verify_fast_eval_parity(fast_eval, items_train, prof, spec, splits, idx_train)
    print(f"  [Parity OK] FastTrainEvaluator matches signal_eval exactly ({fast_eval.F_all.shape[0]} bars).", flush=True)

    # Stage 1: Single-factor Train audit
    single_audit = _single_factor_audit(fast_eval, mkt, dtf, horiz)
    print(f"  [Stage 1] Top 3 factors: {[(r['factor'], r['sign'], r['acc_w']) for r in single_audit[:3]]}", flush=True)

    # Stage 2: Sparse Train search across 4 buckets (Feat/Kline x 3L/2L)
    finalist_pairs: list[tuple[se.SignalConfig, dict]] = []
    for inc_feat in (True, False):
        for lv in (3, 2):
            b_res = _search_bucket(
                fast_eval,
                market=mkt,
                decision_tf=dtf,
                max_levels=lv,
                include_featured=inc_feat,
                single_audit=single_audit,
                rng=rng,
            )
            finalist_pairs.extend(b_res)

    # Deduplicate Train finalists across buckets
    uniq_finalists: list[tuple[se.SignalConfig, dict]] = []
    seen_json: set[str] = set()
    for cfg, tr_res in finalist_pairs:
        js = json.dumps(cfg.to_dict(), sort_keys=True)
        if js not in seen_json:
            seen_json.add(js)
            uniq_finalists.append((cfg, tr_res))

    # Release vectorized Train arrays before Stage 3 Validation audit
    del fast_eval
    gc.collect()

    print(f"  [Stage 3] Auditing {len(uniq_finalists)} Train finalists on Validation ({va_s}..{va_e})...", flush=True)
    val_evals: list[tuple[se.SignalConfig, dict, dict]] = []
    for idx_f, (cfg, tr_res) in enumerate(uniq_finalists):
        rep_val = sev.evaluate_signal_streams(
            symbol_items=items_val,
            profile=prof,
            input_tf=input_tf,
            decision_tf=dtf,
            primary_horizon=horiz,
            max_levels=cfg.max_levels,
            cooldown_bars=cfg.cooldown_bars,
            signal_fn=lambda it, _c=cfg: se.score_symbol_config(it, _c),
            start_date=va_s,
            end_date=va_e,
            index_bench=idx_val,
            is_oos=False,
            run_causality_audit=True,
            max_audit_symbols=3,
        )
        val_evals.append((cfg, tr_res, rep_val))

    val_evals.sort(key=lambda tri: _validation_rank_key(tri[2]), reverse=True)
    win_cfg, win_tr, win_val = val_evals[0]

    kline_cands = [tri for tri in val_evals if not tri[0].include_featured]
    kline_cfg, kline_tr, kline_val = kline_cands[0]

    alt_lv = 2 if win_cfg.max_levels == 3 else 3
    alt_cands = [tri for tri in val_evals if tri[0].max_levels == alt_lv]
    alt_cfg, alt_tr, alt_val = alt_cands[0]

    # Free Validation window before running final Train winner audit
    del items_val, idx_val
    gc.collect()

    # Full signal_eval report for Train winner as well
    win_train_full = sev.evaluate_signal_streams(
        symbol_items=items_train,
        profile=prof,
        input_tf=input_tf,
        decision_tf=dtf,
        primary_horizon=horiz,
        max_levels=win_cfg.max_levels,
        cooldown_bars=win_cfg.cooldown_bars,
        signal_fn=lambda it: se.score_symbol_config(it, win_cfg),
        start_date=tr_s,
        end_date=tr_e,
        index_bench=idx_train,
        is_oos=False,
        run_causality_audit=True,
        max_audit_symbols=2,
    )

    elapsed = time.perf_counter() - t0
    w_sc = win_val['scorecard']
    print(
        f"  [Selected {track_key} in {elapsed:.1f}s] {win_cfg.name} (feat={win_cfg.include_featured}, L{win_cfg.max_levels}): "
        f"Val n={w_sc['n']}, acc_w={w_sc['acc_weighted']}, acc_raw={w_sc['acc_raw']}, "
        f"net_bp={w_sc['net_excess_bp_weighted']}, verdict={win_val['verdict']}",
        flush=True,
    )

    return {
        'track': track_key,
        'spec': spec,
        'single_audit': single_audit,
        'baseline_train': _compact_report(base_train, name='MTF_RADAR_BASELINE'),
        'baseline_val': _compact_report(base_val, name='MTF_RADAR_BASELINE'),
        'winner': {
            'config': replace(win_cfg, name=f'{track_key.upper()}_WINNER').to_dict(),
            'train_fast': win_tr,
            'train_full': _compact_report(win_train_full, name=f'{track_key.upper()}_WINNER', cfg_dict=win_cfg.to_dict()),
            'val': _compact_report(win_val, name=f'{track_key.upper()}_WINNER', cfg_dict=win_cfg.to_dict()),
        },
        'kline_ablation': {
            'config': replace(kline_cfg, name=f'{track_key.upper()}_KLINE_ABL').to_dict(),
            'train_fast': kline_tr,
            'val': _compact_report(kline_val, name=f'{track_key.upper()}_KLINE_ABL', cfg_dict=kline_cfg.to_dict()),
        },
        'alt_level_ablation': {
            'config': replace(alt_cfg, name=f'{track_key.upper()}_L{alt_cfg.max_levels}_ABL').to_dict(),
            'train_fast': alt_tr,
            'val': _compact_report(alt_val, name=f'{track_key.upper()}_L{alt_cfg.max_levels}_ABL', cfg_dict=alt_cfg.to_dict()),
        },
        'all_val_candidates': [
            {
                'name': c.name,
                'train_fast_acc_w': round(tr['acc_w'], 4),
                'val': _compact_report(rv, name=c.name, cfg_dict=c.to_dict()),
            }
            for c, tr, rv in val_evals
        ],
    }


def run_train_val(tracks: tuple[str, ...]) -> None:
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    rng = random.Random(sev.DEFAULT_SEED)
    factor_audits: dict[str, list[dict]] = {}
    frozen: dict[str, dict] = {}
    summaries: dict[str, dict] = {}

    for tk in tracks:
        res = _evaluate_track_stage0_and_search(tk, rng=rng)
        factor_audits[tk] = res['single_audit']
        frozen[tk] = {
            'spec': res['spec'],
            'splits': fp.MARKET_SPLITS[res['spec']['market']],
            'winner': res['winner']['config'],
            'kline_ablation': res['kline_ablation']['config'],
            'alt_level_ablation': res['alt_level_ablation']['config'],
        }
        summaries[tk] = {k: v for k, v in res.items() if k != 'single_audit'}
        gc.collect()

    _write_json_atomic(FACTOR_AUDIT_PATH, factor_audits)
    _write_json_atomic(FROZEN_CONFIGS_PATH, frozen)
    _write_json_atomic(TRAIN_VAL_SUMMARY_PATH, summaries)
    print(f'\n[Train+Val Complete]\n  Frozen: {FROZEN_CONFIGS_PATH}\n  Summary: {TRAIN_VAL_SUMMARY_PATH}')


def run_blind_once(*, force: bool = False) -> None:
    if not FROZEN_CONFIGS_PATH.is_file():
        raise FileNotFoundError(f'Missing frozen configs: {FROZEN_CONFIGS_PATH}; run --stage train-val first.')
    if BLIND_RESULTS_PATH.is_file() and not force:
        raise FileExistsError(
            f'Blind Holdout results already exist at {BLIND_RESULTS_PATH}; '
            'refusing second run to prevent reverse-tuning / multiple testing.'
        )

    frozen = json.loads(FROZEN_CONFIGS_PATH.read_text(encoding='utf-8'))
    blind_out: dict[str, dict] = {}

    for tk, entry in frozen.items():
        spec = entry['spec']
        mkt = spec['market']
        dtf = spec['decision_tf']
        horiz = spec['primary_horizon']
        bl_s, bl_e = entry['splits']['blind']

        print(f"\n=== [BLIND HOLDOUT (One-Shot)] {tk} ({bl_s} .. {bl_e}) ===", flush=True)
        panel = fp.load_market_panel(mkt, decision_tf=dtf, include_featured=True)
        prof = panel['profile']
        input_tf = panel['input_tf']
        items = panel['items']
        idx_bench = panel['index_bench']
        del panel
        gc.collect()

        # 1. Baseline mtf_radar on Blind
        base_lv = spec['default_max_levels']
        rep_base = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=prof,
            input_tf=input_tf,
            decision_tf=dtf,
            primary_horizon=horiz,
            max_levels=base_lv,
            cooldown_bars=sev.COOLDOWN_BARS_BY_TF[dtf],
            signal_fn=lambda it: sev.mtf_radar_to_signals(it, prof, max_levels=base_lv, end_date=bl_e),
            start_date=bl_s,
            end_date=bl_e,
            index_bench=idx_bench,
            is_oos=True,
            run_causality_audit=True,
            max_audit_symbols=4,
        )

        # 2. Frozen winner, K-line ablation, alt-level ablation
        roles = {}
        sample_cards: list[str] = []
        for role_name in ('winner', 'kline_ablation', 'alt_level_ablation'):
            cfg = se.SignalConfig.from_dict(entry[role_name])
            rep = sev.evaluate_signal_streams(
                symbol_items=items,
                profile=prof,
                input_tf=input_tf,
                decision_tf=dtf,
                primary_horizon=horiz,
                max_levels=cfg.max_levels,
                cooldown_bars=cfg.cooldown_bars,
                signal_fn=lambda it, _c=cfg: se.score_symbol_config(it, _c),
                start_date=bl_s,
                end_date=bl_e,
                index_bench=idx_bench,
                is_oos=True,
                run_causality_audit=True,
                max_audit_symbols=4,
            )
            roles[role_name] = _compact_report(rep, name=cfg.name, cfg_dict=cfg.to_dict())

            if role_name == 'winner':
                # Extract 4 real Blind Holdout sample Chinese signal cards (high-level Long & Short)
                all_ev = []
                px_map = {}
                for it in items:
                    px_map.update({(it['code'], b.time_key): b.close for b in it['_dec_bars']})
                    all_ev.extend(se.score_symbol_config(it, cfg, start_date=bl_s, end_date=bl_e))
                longs = sorted((e for e in all_ev if e.side > 0), key=lambda e: (e.level, e.score), reverse=True)
                shorts = sorted((e for e in all_ev if e.side < 0), key=lambda e: (e.level, -e.score), reverse=True)
                for ev_sample in longs[:2] + shorts[:2]:
                    sample_cards.append(se.render_signal_card_preview(ev_sample, price=px_map.get((ev_sample.code, ev_sample.time_key))))

        blind_out[tk] = {
            'spec': spec,
            'blind_window': [bl_s, bl_e],
            'baseline': _compact_report(rep_base, name='MTF_RADAR_BASELINE'),
            'winner': roles['winner'],
            'kline_ablation': roles['kline_ablation'],
            'alt_level_ablation': roles['alt_level_ablation'],
            'sample_cards': sample_cards,
        }
        del items, idx_bench
        gc.collect()

    _write_json_atomic(BLIND_RESULTS_PATH, blind_out)
    print(f'\n[Blind Holdout Complete] Saved -> {BLIND_RESULTS_PATH}')


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description='W37 Pure-Signal Multi-Market Optimizer')
    p.add_argument('--stage', choices=('train-val', 'blind-once'), required=True)
    p.add_argument('--tracks', nargs='+', default=list(TRACK_SPECS), choices=list(TRACK_SPECS))
    args = p.parse_args(argv)
    with heavy_compute_lock(label=f'optimize_signals:{args.stage}'):
        if args.stage == 'train-val':
            run_train_val(tuple(args.tracks))
        else:
            run_blind_once(force=False)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
