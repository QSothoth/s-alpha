#!/usr/bin/env python3
"""Unit and causality tests for `feature_panel.py` + `signal_engine.py`."""
from __future__ import annotations

import copy
from datetime import date, timedelta
from pathlib import Path
import random
import sys
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'watch'))
sys.path.insert(0, str(ROOT / 'studies' / 'watch_signal' / 'code'))

import feature_panel as fp  # noqa: E402
import mtf_radar as radar  # noqa: E402
import signal_engine as se  # noqa: E402
import signal_eval as sev  # noqa: E402
import watch_eval as wev  # noqa: E402


def _make_synthetic_market_item(
    *,
    market: str = 'US',
    code: str = 'US.SYNTH',
    days: int = 35,
    seed: int = 123,
    planted_breakout_day_idx: int = 24,
) -> tuple[dict, list[radar.Bar], list[radar.Bar]]:
    rng = random.Random(seed)
    prof = radar.get_profile(market)
    use_days: list[str] = []
    cur = date(2026, 1, 5)
    while len(use_days) < days:
        if cur.weekday() < 5:
            use_days.append(cur.isoformat())
        cur += timedelta(days=1)
    raw_bars: list[radar.Bar] = []
    daily_bars: list[radar.Bar] = []
    idx_intra: list[radar.Bar] = []
    idx_daily: list[radar.Bar] = []
    opt_events: list[dict] = []
    dfeat: dict[str, dict] = {}

    px = 100.0
    idx_px = 400.0
    for d_i, d in enumerate(use_days):
        d_open = px
        d_hi = px
        d_lo = px
        d_vol = 0.0
        idx_d_open = idx_px
        idx_d_hi = idx_px
        idx_d_lo = idx_px
        # Generate 5m bars for US regular session (09:35..16:00)
        for s_start, s_end in prof.sessions_for(5):
            for m in range(s_start + 4, s_end + 1, 5):
                tk = f'{d} {m // 60:02d}:{m % 60:02d}:00'
                drift = 0.004 if (d_i == planted_breakout_day_idx and m in (630, 645, 660)) else 0.0001
                shock = rng.gauss(drift, 0.0025)
                o = px
                c = round(max(5.0, px * (1.0 + shock)), 4)
                h = round(max(o, c) * (1.0 + abs(rng.gauss(0.0005, 0.0004))), 4)
                l = round(min(o, c) * (1.0 - abs(rng.gauss(0.0005, 0.0004))), 4)
                vol = float(rng.randint(20000, 60000)) * (3.5 if d_i == planted_breakout_day_idx and m in (630, 645, 660) else 1.0)
                raw_bars.append(radar.Bar(tk, o, h, l, c, vol))
                px = c
                d_hi = max(d_hi, h)
                d_lo = min(d_lo, l)
                d_vol += vol

                io = idx_px
                ic = round(max(10.0, idx_px * (1.0 + rng.gauss(0.0, 0.001))), 4)
                idx_intra.append(radar.Bar(tk, io, max(io, ic), min(io, ic), ic, 100000.0))
                idx_px = ic
                idx_d_hi = max(idx_d_hi, ic)
                idx_d_lo = min(idx_d_lo, ic)

                if m in (615, 645) and d_i >= 5:
                    opt_events.append({
                        'fill_time': tk,
                        'option_type': 'CALL' if d_i == planted_breakout_day_idx else ('CALL' if rng.random() > 0.45 else 'PUT'),
                        'ticker_type': 'BUY',
                        'turnover': 3000000.0 if d_i == planted_breakout_day_idx else float(rng.randint(50000, 250000)),
                        'dte': 14,
                    })

        daily_bars.append(radar.Bar(d, d_open, d_hi, d_lo, px, d_vol))
        idx_daily.append(radar.Bar(d, idx_d_open, idx_d_hi, idx_d_lo, idx_px, 1e6))
        dfeat[d] = {
            'call_volume': 5000.0 + (2000.0 if d_i % 3 == 0 else 0.0),
            'put_volume': 3000.0,
            'call_oi': 20000.0 + d_i * 150.0,
            'put_oi': 15000.0,
            'iv': 32.0 + (1.0 if d_i % 2 == 0 else -0.5),
            'hv': 26.0,
            'main_in_flow': 1.5e7 if d_i % 2 == 0 else -5e6,
        }

    idx_15m = radar.resample_bars(idx_intra, market, 15, source_tf=5)
    pool_raw = {code: radar.resample_bars(raw_bars, market, 15, source_tf=5)}
    pool_raw['US.PEER'] = [
        radar.Bar(b.time_key, b.open * 0.99, b.high * 0.99, b.low * 0.99, b.close * 0.99, b.volume)
        for b in pool_raw[code]
    ]
    pool_stats = fp.compute_pool_stats(pool_raw, lookback_bars=4)

    item = {
        'code': code,
        'input_tf': '5m',
        'raw_bars': raw_bars,
        'daily_bars': daily_bars,
        'daily_features': dfeat,
        'option_events': sorted(opt_events, key=lambda x: x['fill_time']),
        'index_intraday_bars': idx_15m,
        'index_daily_bars': idx_daily,
        'pool_stats': pool_stats,
    }
    return item, idx_intra, idx_daily


class TestSignalEngineAndCausality(unittest.TestCase):
    def test_config_validation_and_roundtrip(self) -> None:
        cfg = se.SignalConfig(
            market='US',
            decision_tf=15,
            max_levels=3,
            weights={'bos_breakout': 2, 'd1_trend': 1, 'us_opt_sweep_flow': 2, 'vwap_zscore': -1},
            thresholds=(18.0, 36.0, 56.0),
            short_thresh_mult=1.15,
            min_agree_factors=2,
            d1_filter='cap_l1',
            skip_open_bars=1,
            skip_close_bars=1,
            cooldown_bars=4,
            name='US_15M_TEST',
        )
        rt = se.SignalConfig.from_dict(cfg.to_dict())
        self.assertEqual(rt, cfg)

        # Reject > 6 active factors (prereg sparsity guard)
        with self.assertRaises(ValueError):
            se.SignalConfig(
                market='US',
                decision_tf=15,
                max_levels=2,
                weights={k: 1 for k in fp.COMMON_KLINE_FACTORS[:7]},
                thresholds=(20.0, 45.0),
            )

        # Reject US featured factor when include_featured=False
        with self.assertRaises(ValueError):
            se.SignalConfig(
                market='US',
                decision_tf=15,
                max_levels=2,
                weights={'us_opt_sweep_flow': 1},
                thresholds=(20.0, 45.0),
                include_featured=False,
            )

    def test_strict_causality_under_future_mutation(self) -> None:
        item, _, _ = _make_synthetic_market_item(days=30, seed=7)
        dec_full, feats_full, biases_full = fp.compute_symbol_features(
            item, market='US', decision_tf=15, mid_tf=65, include_featured=True,
        )
        self.assertGreater(len(dec_full), 100)
        cut_idx = len(dec_full) // 2
        cut_ts = dec_full[cut_idx].time_key
        cut_day = dec_full[cut_idx].day

        mutated = copy.deepcopy(item)
        # Mutate ALL future bars, daily bars, daily features, option events, index bars after cut_ts
        mutated['raw_bars'] = [
            radar.Bar(b.time_key, b.open * 3.0, b.high * 3.0, b.low * 3.0, b.close * 3.0, b.volume * 99.0)
            if b.time_key > cut_ts else b
            for b in mutated['raw_bars']
        ]
        mutated['daily_bars'] = [
            radar.Bar(b.day, b.open * 5.0, b.high * 5.0, b.low * 5.0, b.close * 5.0, b.volume * 100.0)
            if b.day >= cut_day else b
            for b in mutated['daily_bars']
        ]
        for d in list(mutated['daily_features']):
            if d >= cut_day:
                mutated['daily_features'][d] = {
                    'call_volume': 999999.0, 'put_volume': 1.0,
                    'call_oi': 999999.0, 'put_oi': 1.0,
                    'iv': 99.0, 'hv': 10.0, 'main_in_flow': 1e9,
                }
        mutated['option_events'] = [
            {**ev, 'turnover': 9.9e8, 'option_type': 'PUT', 'ticker_type': 'BUY'}
            if ev['fill_time'] > cut_ts else ev
            for ev in mutated['option_events']
        ]
        mutated['index_intraday_bars'] = [
            radar.Bar(b.time_key, b.open * 2.0, b.high * 2.0, b.low * 2.0, b.close * 2.0, b.volume)
            if b.time_key > cut_ts else b
            for b in mutated['index_intraday_bars']
        ]
        mutated['pool_stats'] = {
            k: ((0.5, 0.01) if k > cut_ts else v)
            for k, v in mutated['pool_stats'].items()
        }

        dec_mut, feats_mut, biases_mut = fp.compute_symbol_features(
            mutated, market='US', decision_tf=15, mid_tf=65, include_featured=True,
        )
        prefix_full = [(b.time_key, f, d) for b, f, d in zip(dec_full, feats_full, biases_full) if b.time_key <= cut_ts]
        prefix_mut = [(b.time_key, f, d) for b, f, d in zip(dec_mut, feats_mut, biases_mut) if b.time_key <= cut_ts]
        self.assertEqual(len(prefix_full), len(prefix_mut))
        for (tk1, f1, b1), (tk2, f2, b2) in zip(prefix_full, prefix_mut):
            self.assertEqual(tk1, tk2)
            self.assertEqual(b1, b2)
            for fk in f1:
                self.assertAlmostEqual(f1[fk], f2[fk], places=12, msg=f'Leakage in {fk} at {tk1}')

        cfg = se.SignalConfig(
            market='US',
            decision_tf=15,
            max_levels=3,
            weights={'bos_breakout': 2, 'rvol_tod': 1, 'us_opt_sweep_flow': 2, 'd1_trend': 1},
            thresholds=(15.0, 32.0, 50.0),
            cooldown_bars=3,
        )
        evs_full = [e for e in se.score_symbol_config(item, cfg) if e.time_key <= cut_ts]
        evs_mut = [e for e in se.score_symbol_config(mutated, cfg) if e.time_key <= cut_ts]
        self.assertEqual(evs_full, evs_mut)

    def test_d1_filter_min_agree_skip_open_close_and_preview(self) -> None:
        cfg_cap = se.SignalConfig(
            market='US', decision_tf=15, max_levels=3,
            weights={'bos_breakout': 2, 'rvol_tod': 2},
            thresholds=(15.0, 35.0, 55.0),
            min_agree_factors=2,
            d1_filter='cap_l1',
        )
        row_mixed = {'bos_breakout': 0.9, 'rvol_tod': 0.05}
        side, lvl, _sc, agree = se.evaluate_bar_decision(row_mixed, 'BULL', cfg_cap)
        self.assertEqual((side, lvl, agree), (1, 1, 1))  # capped at L1 by min_agree_factors=2

        row_strong = {'bos_breakout': 0.9, 'rvol_tod': 0.9}
        self.assertEqual(se.evaluate_bar_decision(row_strong, 'BULL', cfg_cap)[:2], (1, 3))
        self.assertEqual(se.evaluate_bar_decision(row_strong, 'BEAR', cfg_cap)[:2], (1, 1))  # cap_l1 vs BEAR

        cfg_strict = se.SignalConfig(
            market='US', decision_tf=15, max_levels=3,
            weights={'bos_breakout': 2, 'rvol_tod': 2},
            thresholds=(15.0, 35.0, 55.0),
            d1_filter='strict',
        )
        self.assertEqual(se.evaluate_bar_decision(row_strong, 'BEAR', cfg_strict)[:2], (0, 0))

        # Check regular close boundary helper across markets
        self.assertEqual(se.regular_close_minute_for_tf('US', 15), 960)
        self.assertEqual(se.regular_close_minute_for_tf('HK', 15), 945)
        self.assertEqual(se.regular_close_minute_for_tf('CN', 60), 900)

        ev = sev.SignalEvent('US.TEST', '2026-02-01 10:30:00', '2026-02-01', 1, 3, 72.5, '放量突破前高结构 + 美股期权大单看涨净流')
        preview = se.render_signal_card_preview(ev, price=105.25)
        self.assertIn('多 L3', preview)
        self.assertIn('放量突破前高结构', preview)
        self.assertIn('观望', se.render_signal_card_preview(None, code='US.TEST', score_idle=8.4))

    def test_end_to_end_signal_eval_sg1_causality_pass(self) -> None:
        item_a, idx_5m, idx_d = _make_synthetic_market_item(code='US.SYNA', days=32, seed=11, planted_breakout_day_idx=22)
        items = [item_a]
        for s_i in range(4):
            it, _, _ = _make_synthetic_market_item(code=f'US.SYN{s_i}', days=32, seed=20 + s_i, planted_breakout_day_idx=25 + s_i)
            items.append(it)
        prof = radar.get_profile('US')
        idx_bench = wev.IndexBenchmark(idx_5m, idx_d, prof, 5, index_source_tf=5)
        cfg = se.SignalConfig(
            market='US', decision_tf=15, max_levels=3,
            weights={'bos_breakout': 2, 'rvol_tod': 1, 'us_opt_sweep_flow': 1, 'clv_absorption': 1},
            thresholds=(10.0, 22.0, 38.0),
            skip_open_bars=1,
            skip_close_bars=1,
            cooldown_bars=4,
        )
        rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=prof,
            input_tf='5m',
            decision_tf=15,
            primary_horizon='ret_3d',
            max_levels=3,
            cooldown_bars=cfg.cooldown_bars,
            signal_fn=lambda it: se.score_symbol_config(it, cfg),
            index_bench=idx_bench,
            is_oos=False,
            run_causality_audit=True,
            max_audit_symbols=2,
        )
        self.assertEqual(rep['gates']['S-G1_causality']['status'], 'PASS', rep['gates']['S-G1_causality'])
        # Also confirm cached vs uncached scoring produces identical events
        it_cached = copy.deepcopy(item_a)
        db, fr, dbi = fp.compute_symbol_features(it_cached, market='US', decision_tf=15, mid_tf=prof.mid_tf)
        it_cached['_dec_bars'] = db
        it_cached['_feat_rows'] = fr
        it_cached['_d_biases'] = dbi
        it_cached['_feat_decision_tf'] = 15
        self.assertEqual(se.score_symbol_config(it_cached, cfg), se.score_symbol_config(item_a, cfg))

    def test_fast_train_evaluator_exact_parity_with_signal_eval(self) -> None:
        import optimize_signals as opt

        items = []
        idx_5m = idx_d = None
        for s_i in range(6):
            it, i5, idb = _make_synthetic_market_item(code=f'US.PAR{s_i}', days=28, seed=100 + s_i, planted_breakout_day_idx=15)
            prof = radar.get_profile('US')
            db, fr, dbi = fp.compute_symbol_features(it, market='US', decision_tf=15, mid_tf=prof.mid_tf, include_featured=True)
            it['_dec_bars'] = db
            it['_feat_rows'] = fr
            it['_d_biases'] = dbi
            it['_feat_decision_tf'] = 15
            items.append(it)
            idx_5m, idx_d = i5, idb

        idx_bench = wev.IndexBenchmark(idx_5m, idx_d, prof, 5, index_source_tf=5)
        days = sorted({b.day for b in items[0]['_dec_bars']})
        tr_s, tr_e = days[5], days[-5]
        fe = opt.FastTrainEvaluator(
            items=items,
            profile=prof,
            input_tf='5m',
            decision_tf=15,
            primary_horizon='ret_3d',
            start_date=tr_s,
            end_date=tr_e,
            index_bench=idx_bench,
        )
        cfg = se.SignalConfig(
            market='US',
            decision_tf=15,
            max_levels=3,
            weights={'bos_breakout': 2, 'rvol_tod': 1, 'us_opt_sweep_flow': 1, 'vwap_zscore': -1},
            thresholds=(10.0, 22.0, 38.0),
            short_thresh_mult=1.05,
            min_agree_factors=2,
            d1_filter='cap_l1',
            skip_open_bars=1,
            skip_close_bars=1,
            cooldown_bars=4,
        )
        fast_res = fe.evaluate(cfg)
        full_rep = sev.evaluate_signal_streams(
            symbol_items=items,
            profile=prof,
            input_tf='5m',
            decision_tf=15,
            primary_horizon='ret_3d',
            max_levels=3,
            cooldown_bars=cfg.cooldown_bars,
            signal_fn=lambda it: se.score_symbol_config(it, cfg),
            start_date=tr_s,
            end_date=tr_e,
            index_bench=idx_bench,
            is_oos=False,
            run_causality_audit=False,
        )
        sc = full_rep['scorecard']
        self.assertEqual(fast_res['n'], sc['n'])
        self.assertEqual(fast_res['n_long'], sc['by_side']['LONG']['n'])
        self.assertEqual(fast_res['n_short'], sc['by_side']['SHORT']['n'])
        self.assertEqual(round(fast_res['acc_raw'], 4), sc['acc_raw'])
        self.assertEqual(round(fast_res['acc_w'], 4), sc['acc_weighted'])
        self.assertEqual(round(fast_res['acc_t'], 3), sc['acc_nw_t'])
        self.assertEqual(round(fast_res['net_bp_w'], 2), sc['net_excess_bp_weighted'])
        self.assertEqual(round(fast_res['net_t'], 3), sc['net_excess_nw_t'])

    def test_tencent_parse_column_order_guard(self) -> None:
        # Regression guard: Tencent mkline/fqkline rows are [time, open, close, high, low, volume]
        payload60 = {
            'data': {
                'sh600176': {
                    'm60': [
                        ['202607271030', '37.20', '39.75', '40.19', '37.10', '1195016.68'],
                        ['202607271130', '39.75', '39.20', '39.90', '38.60', '292365.57'],
                    ]
                }
            }
        }
        payloadd = {
            'data': {
                'sh600176': {
                    'day': [
                        ['2026-07-27', '37.20', '39.50', '41.07', '37.10', '2306546.00'],
                    ]
                }
            }
        }
        b60, bd = fp.parse_tencent_m60_and_day(payload60, payloadd, 'sh600176')
        self.assertEqual(len(b60), 2)
        self.assertEqual(len(bd), 1)
        for b in b60 + bd:
            self.assertGreaterEqual(b.high, max(b.open, b.close))
            self.assertLessEqual(b.low, min(b.open, b.close))
        self.assertEqual(b60[0].close, 39.75)
        self.assertEqual(b60[0].high, 40.19)
        self.assertEqual(b60[0].low, 37.10)
        clean60 = wev._filter_continuous_path_bars(b60, radar.get_profile('CN'), 60)
        self.assertEqual(len(clean60), 2)

    def test_trim_items_deduplicates_shared_market_containers_and_atomic_write(self) -> None:
        import json
        import tempfile
        import optimize_signals as opt

        item_a, idx_intra, idx_daily = _make_synthetic_market_item(code='US.SYNA', days=20, seed=11)
        item_b, _, _ = _make_synthetic_market_item(code='US.SYNB', days=20, seed=22)
        shared_pool = {b.time_key: (0.001, 0.01) for b in idx_intra[:40]}
        shared_aux = list(idx_intra[:10])
        for it in (item_a, item_b):
            it['index_intraday_bars'] = idx_intra
            it['index_daily_bars'] = idx_daily
            it['aux_index_intraday_bars'] = shared_aux
            it['pool_stats'] = shared_pool
            it.setdefault('tpb_map', {})

        cutoff = idx_daily[10].day
        trimmed = opt._trim_items_for_window([item_a, item_b], cutoff)
        self.assertEqual(len(trimmed), 2)
        self.assertIs(trimmed[0]['index_intraday_bars'], trimmed[1]['index_intraday_bars'])
        self.assertIs(trimmed[0]['index_daily_bars'], trimmed[1]['index_daily_bars'])
        self.assertIs(trimmed[0]['aux_index_intraday_bars'], trimmed[1]['aux_index_intraday_bars'])
        self.assertIs(trimmed[0]['pool_stats'], trimmed[1]['pool_stats'])
        self.assertTrue(all(b.day <= cutoff for b in trimmed[0]['index_intraday_bars']))
        self.assertTrue(all(k[:10] <= cutoff for k in trimmed[0]['pool_stats']))

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / 'out.json'
            opt._write_json_atomic(out_path, {'ok': True, 'n': 2})
            self.assertEqual(json.loads(out_path.read_text(encoding='utf-8')), {'ok': True, 'n': 2})
            self.assertEqual(list(Path(td).glob('*.tmp')), [])


if __name__ == '__main__':
    unittest.main()
