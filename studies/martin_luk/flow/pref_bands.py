"""Offline preference audit of saved selection-year inputs; no portfolio replay.

Run with the project Python, -B and OPENBLAS_NUM_THREADS=1. See PREF_BANDS/PLAN_CN.md.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import resource
import shutil
import sys

for variable in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ[variable] = '1'
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
import numpy as np

from studies.martin_luk import ie47_e1 as IE
from studies.trader_replication import standard_indicators as SI

FLOW = Path(__file__).resolve().parent
OUT = FLOW/'rounds/PREF_BANDS'
WORK = OUT/'audit_work'
INPUTS = FLOW/'cache/inputs/e7ecfd4a03c84cadfc363ecf6cff6fe68d495319412bc243a91de890d1530515'
ACCOUNT = FLOW/'rounds/R020/work/selection-account-M2.json'
LEDGER = FLOW.parent/'notes/trades.csv'
ETF = ROOT/'data/martin-luk-etf-v1/US.TQQQ.csv'
WINDOWS = (5, 10, 20, 60)
QUANTILES = (10, 25, 50, 75, 90)
INDICATORS = IE.INDICATORS + (
    'perf1_pct', 'perf21_pct', 'perf63_pct', 'ext_ema9_adr', 'ext_ema21_adr',
    'ext_ema50_adr', 'from_high252_pct', 'from_high20_pct', 'rvol20', 'close_pos',
    'dollar_vol20_M', 'adr20_pct', 'gap_today_adr', 'over_prior_high_adr',
    'contract3_adr', 'range_today_adr', 'lod_stop_pct', 'new_high252')
DERIVED = ('price', 'adr_prior_pct', 'adr_full_pct', 'money_prior_M', 'rvol_prior20',
           'day_gain_adr', 'ema10_distance_adr', 'ema21_distance_adr',
           'return60_pct', 'best_prior60_gain_pct', 'h4_history', 'option_volume',
           'low20_lift', 'ie47_score', 'ie47_percentile', 'ie47_kept_percentile',
           'day_gain_percentile', 'ema21_priority_percentile', 'o1_score', 'o1_percentile',
           'basic', 'ie_scope', 'ie_kept', 'gate_h4_pct', 'gate_adr_pct',
           'gate_option_pct', 'gate_low20_pct', 'watch5', 'watch_age', 'nomination_age',
           'roster', 'roster_age', 'lag_gain', 'lag_high', 'lag_rs', 'lag_any',
           'gain_today', 'high_today', 'rs_today', 'rs21_percentile')
FIELDS = tuple(dict.fromkeys(INDICATORS + DERIVED + tuple(f'drawdown{n}_adr' for n in WINDOWS)))
FI = {name: i for i, name in enumerate(FIELDS)}
SCORE_FIELDS = ('day_gain_adr', 'perf5_pct', 'perf21_pct', 'ema10_distance_adr',
                'ema21_distance_adr', 'from_high252_pct', 'drawdown20_adr', 'rvol20',
                'dollar_vol20_M', 'price', 'adr20_pct', 'weekly_rsi14')
LOG_FIELDS = {'dollar_vol20_M', 'price'}
RANK_FIELDS = ('ie47_percentile', 'ie47_kept_percentile', 'day_gain_percentile',
               'ema21_priority_percentile', 'o1_percentile', 'gate_h4_pct',
               'gate_adr_pct', 'gate_option_pct', 'gate_low20_pct')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write(name, value):
    (OUT/name).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf-8')


def guard():
    def check(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen',
                     'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('Offline single-process audit')
        if event == 'import' and any(n in args[0] for n in ('wf05_engine', 'rflow_evaluator')):
            raise PermissionError('Portfolio engines cannot be imported')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(OUT):
            raise PermissionError('Writes outside PREF_BANDS: '+str(path))
        if not writing and path.suffix in ('.npy', '.npz') and not (
                path.is_relative_to(INPUTS) or path.is_relative_to(WORK)
                or path == FLOW/'selection_support/options.npy'):
            raise PermissionError('Only physically truncated selection arrays may be read')
    sys.addaudithook(check)


def release(*arrays):
    for array in arrays:
        if isinstance(array, np.memmap):
            array.flush()
            array._mmap.madvise(mmap.MADV_DONTNEED)


def distribution(values):
    x = np.asarray(values, float)
    valid = x[np.isfinite(x)]
    q = np.percentile(valid, QUANTILES) if len(valid) else [None]*5
    return dict(n=len(valid), total=len(x), **{f'p{k}': float(v) if v is not None else None
                                            for k, v in zip(QUANTILES, q)})


def percentiles(reference, values):
    ref = np.sort(np.asarray(reference)[np.isfinite(reference)])
    values = np.asarray(values)
    if not len(ref):
        return np.full(values.shape, np.nan)
    left, right = np.searchsorted(ref, values, 'left'), np.searchsorted(ref, values, 'right')
    rank = np.clip((left+right-1)/2/max(1, len(ref)-1), 0, 1)*100
    return np.where(np.isfinite(values), rank, np.nan)


def prior_lag(flags):
    out, last = np.full(len(flags), np.nan), None
    for d, flag in enumerate(flags):
        if last is not None:
            out[d] = d-last
        if flag:
            last = d
    return out


def stock_features(arrays, qqq):
    values = SI.per_stock(arrays, qqq, names=INDICATORS)
    c, h, l, v = (arrays[k] for k in ('c', 'h', 'l', 'v'))
    adr = SI.roll(SI.divide(h, l)-1, 20)*100
    prior_adr = SI.lag(adr)
    money = SI.roll(arrays['t'], 20)/1e6
    values.update(price=arrays['raw_c'], adr_prior_pct=prior_adr, adr_full_pct=adr, money_prior_M=SI.lag(money),
        rvol_prior20=SI.divide(v, SI.lag(SI.roll(v, 20))),
        day_gain_adr=SI.divide(values['perf1_pct'], prior_adr),
        ema10_distance_adr=SI.divide((SI.divide(c, SI.ema(c, 10))-1)*100, prior_adr),
        ema21_distance_adr=SI.divide((SI.divide(c, SI.ema(c, 21))-1)*100, prior_adr),
        return60_pct=(SI.divide(c, SI.lag(c, 60))-1)*100,
        low20_lift=SI.divide(c, SI.roll(c, 20, 'min'))-1)
    gain = values['day_gain_adr'] >= 1
    old_high = SI.lag(SI.roll(c, 50, 'max'))
    high = c > old_high
    values['gain_today'] = np.where(np.isfinite(values['day_gain_adr']),gain.astype(float),np.nan)
    values['high_today'] = np.where(np.isfinite(c+old_high),high.astype(float),np.nan)
    values['lag_gain'], values['lag_high'] = prior_lag(gain), prior_lag(high)
    for n in WINDOWS:
        values[f'drawdown{n}_adr'] = SI.divide((SI.divide(SI.lag(SI.roll(h, n, 'max')), c)-1)*100, prior_adr)
    best = np.full(len(c), np.nan)
    roster = np.zeros(len(c), bool)
    for d in range(10, len(c)):
        # Exactly the R023 endpoint interval [d-250,d-10], not OBSERVE's 400-day example.
        window = values['return60_pct'][max(0, d-250):d-9]
        if np.isfinite(window).any():
            best[d] = np.nanmax(window)
        roster[d] = best[d] >= 150 and prior_adr[d] >= 4 and values['money_prior_M'][d] >= 50
    values['best_prior60_gain_pct'] = best
    values['roster'], values['roster_age'] = roster.astype(float), np.full(len(c), np.nan)
    first = None
    for d, flag in enumerate(roster):
        first = d if flag and first is None else first if flag else None
        if flag:
            values['roster_age'][d] = d-first
    values['basic'] = ((SI.lag(arrays['raw_c']) >= 2) & (values['money_prior_M'] >= 10)
        & np.isfinite(c+h+l+arrays['o']+v) & (l > 0) & (v > 0)).astype(float)
    values['o1_score'] = SI.divide(values['perf1_pct'], adr) - SI.lag(values['ext_ema21_adr'])
    return values


def ledger_rows():
    with LEDGER.open(newline='', encoding='utf-8') as stream:
        rows = [dict(r, code='US.'+r['ticker'], day=r['entry_date']) for r in csv.DictReader(stream)
                if r['entry_date'][:4] in ('2024', '2025') and r['side'] == 'long']
    if not rows:
        raise RuntimeError('No registered selection-year buys')
    return rows


def generate(snapshot, panel, reuse=False):
    from studies import trader_data as TD

    days, codes = list(map(str, panel['days'])), list(map(str, panel['codes']))
    D, J = panel['close'].shape
    features = (np.load(WORK/'features.npy',mmap_mode='r+') if reuse else
                np.lib.format.open_memmap(WORK/'features.npy', mode='w+', dtype='float32', shape=(D, J, len(FIELDS))))
    assert features.shape == (D,J,len(FIELDS))
    if not reuse:
        features[:] = np.nan
    release(features)
    qqq = np.asarray(snapshot['qqq'], float)
    for j in ([] if reuse else range(J)):
        arrays = {k: np.asarray(panel[f][:, j], float) for k, f in
                  (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'),
                   ('v', 'volume'), ('t', 'turnover'), ('raw_c', 'raw_close'))}
        arrays['days'] = days
        for name, x in stock_features(arrays, qqq).items():
            features[:, j, FI[name]] = x
        if j % 128 == 0:
            print(f'features {j}/{J}', flush=True)
            release(features, *panel.values())
    release(features, *panel.values())
    print('rebuilding frozen H4 gate from selection-only support', flush=True)
    h4 = IE.history_panel(panel, TD.FolderDataset(snapshot['daily_support'], 'us'))
    option = np.load(FLOW/'selection_support/options.npy', mmap_mode='r')
    assert option.shape == (D, J)
    regimes = IE.regimes(qqq)
    kept_rows, nightly_scores, raw_picks = [], [], []
    verified = {'gate_scope_days': 0, 'pick_mismatches': [], 'max_scope': 0,
                'reused_per_stock_features':reuse,'terminal_night':[]}
    for d in range(D):
        row = features[d]
        row[:,FI['gain_today']]=np.where(np.isfinite(row[:,FI['day_gain_adr']]),row[:,FI['day_gain_adr']]>=1,np.nan)
        old_high=np.max(np.asarray(panel['close'][d-50:d]),axis=0) if d>=50 else np.full(J,np.nan)
        row[:,FI['high_today']]=np.where(np.isfinite(panel['close'][d]+old_high),panel['close'][d]>old_high,np.nan)
        row[:, FI['h4_history']], row[:, FI['option_volume']] = h4[d], option[d]
        values = {n: row[:, FI[n]] for n in IE.INDICATORS}
        row[:, FI['ie47_score']] = IE.profile_scores(values, np.full(J, regimes[d]), snapshot['selection_profile'])
        a, b = IE.completed_week(days, d)
        scope = np.array([], int)
        if b is not None and b >= 21:
            with np.errstate(all='ignore'):
                money = panel['close'][b].astype(float)*panel['volume'][a:b+1].astype(float).sum(0)
                gain = panel['close'][b].astype(float)/panel['close'][b-21].astype(float)-1
            scope = np.flatnonzero((money > 3e8) & np.isfinite(gain)
                                  & np.isfinite(panel['close'][d]) & (panel['close'][d] > 0))
        raw = np.column_stack((h4[d, scope], row[scope, FI['adr_full_pct']]/100,
                               option[d, scope], row[scope, FI['low20_lift']]))
        passed, ranks = IE.filter_night(raw)
        kept = scope[passed]
        row[:, FI['ie_scope']], row[:, FI['ie_kept']] = 0, 0
        row[scope, FI['ie_scope']], row[kept, FI['ie_kept']] = 1, 1
        for k, name in enumerate(('gate_h4_pct', 'gate_adr_pct', 'gate_option_pct', 'gate_low20_pct')):
            row[scope, FI[name]] = ranks[:, k]*100
        basic = row[:, FI['basic']] == 1
        for name, source, reverse in (('ie47_percentile', 'ie47_score', False),
                                     ('day_gain_percentile', 'day_gain_adr', False),
                                     ('o1_percentile', 'o1_score', False)):
            row[:, FI[name]] = percentiles(row[basic, FI[source]], row[:, FI[source]])
        # Smaller extension is preferred when entry capacity is limited.
        source = features[d-1, :, FI['ext_ema21_adr']] if d else np.full(J, np.nan)
        row[:, FI['ema21_priority_percentile']] = 100-percentiles(source[basic], source)
        row[kept, FI['ie47_kept_percentile']] = percentiles(row[kept, FI['ie47_score']], row[kept, FI['ie47_score']])
        if days[d] >= snapshot['selection_profile']['first_signal']:
            kept_rows.append(kept if regimes[d] >= 0 else np.array([], int))
            nightly_scores.append(row[kept_rows[-1], FI['ie47_score']].copy())
            raw_picks.append(d)
            verified['max_scope'] = max(verified['max_scope'], len(scope))
        # RS has the same cross-section for all methods; only preceding events enter a pool.
        rs = row[:, FI['perf21_pct']] - (qqq[d]/qqq[d-21]-1)*100 if d >= 21 else np.full(J, np.nan)
        row[:, FI['rs21_percentile']] = percentiles(rs[basic], rs)
        row[:, FI['rs_today']] = np.where(np.isfinite(rs),((row[:, FI['rs21_percentile']] >= 90) & basic).astype(float),np.nan)
        if d % 32 == 0:
            release(features, *panel.values())
    regenerated = IE.select_nights(kept_rows, nightly_scores, codes, snapshot['selection_profile']['cooldown'])
    for d, nominations in zip(raw_picks, regenerated):
        actual = [codes[j] for j in nominations]
        if actual != snapshot['picks'].get(str(d), []):
            evidence=dict(day=days[d],rebuilt=actual,saved=snapshot['picks'].get(str(d),[]))
            if d == D-1 and not evidence['saved']:
                verified['terminal_night'].append(evidence)
            else:
                verified['pick_mismatches'].append(evidence)
    del h4, option
    release(features, *panel.values())
    # Reconstruct observation state, without fills or account feedback.
    ci = {code: j for j, code in enumerate(codes)}
    watching, nominated = {}, {}
    for d in range(D):
        row = features[d]
        row[:, FI['watch5']], row[:, FI['watch_age']] = 0, np.nan
        row[:, FI['nomination_age']] = np.nan
        if d:
            for code in snapshot['picks'].get(str(d-1), []):
                j = ci[code]
                watching[j], nominated[j] = d-1, d-1
        for j, born in nominated.items():
            row[j, FI['nomination_age']] = d-born
        for j, born in list(watching.items()):
            if d-born > 5:
                del watching[j]
                continue
            row[j, FI['watch5']], row[j, FI['watch_age']] = 1, d-born
            inputs = [panel[k][t, j] for k, t in (('open', d), ('high', d), ('low', d), ('close', d),
                       ('high', d-1), ('low', d-1))] + [row[j, FI['adr_prior_pct']]]
            if d and np.isfinite(inputs).all() and min(inputs) > 0 and panel['close'][d, j] > panel['high'][d-1, j]:
                del watching[j]
    for j in range(J):
        for name, flag in (('lag_rs', features[:, j, FI['rs_today']] == 1),
                           ('lag_any', np.any(features[:, j, [FI[n] for n in ('gain_today', 'high_today', 'rs_today')]] == 1, axis=1))):
            features[:, j, FI[name]] = prior_lag(flag)
        if j % 256 == 0:
            release(features)
    release(features)
    assert not verified['pick_mismatches'], str(verified['pick_mismatches'][:3])
    verified['gate_scope_days'] = len(raw_picks)
    return features, verified


def transform(x, names):
    out = np.asarray(x, float).copy()
    for k, name in enumerate(names):
        if name in LOG_FIELDS:
            with np.errstate(all='ignore'):
                out[..., k] = np.where(out[..., k] > 0, np.log(out[..., k]), np.nan)
    return out


def fit_centres(values):
    values = transform(values, SCORE_FIELDS)
    centre, scale, bands = [], [], []
    for col in values.T:
        summary = distribution(col)
        if not summary['n']:
            raise ValueError('Training feature has no observed values')
        med = summary['p50']
        width = summary['p75']-summary['p25']
        centre.append((summary['p25']+summary['p75'])/2)
        scale.append(width if width > 0 else max(summary['p90']-summary['p10'], abs(med)*.01, 1e-6))
        bands.append(summary)
    return np.array(centre), np.array(scale), bands


def distances(values, centre, scale):
    x = transform(values, SCORE_FIELDS)
    return np.where(np.isfinite(x), abs(x-centre)/scale, 5.).mean(axis=-1)


def measure_recognition(features, his, legs, days, codes, getter, panel):
    result = {}
    score_indices = [FI[n] for n in SCORE_FIELDS]
    for train, test in (('2024', '2025'), ('2025', '2024')):
        train_rows = [r for r in his if r['day'].startswith(train)]
        train_values = np.array([[getter(r, n, 0) for n in SCORE_FIELDS] for r in train_rows])
        centre, scale, bands = fit_centres(train_values)
        lag_band = distribution([getter(r, 'lag_any', 0) if getter(r, 'lag_any', 0) <= 60 else np.nan for r in train_rows])
        depth_band = distribution([getter(r, 'drawdown20_adr', 0) for r in train_rows])
        lag_lo, lag_hi = max(1, math.floor(lag_band['p25'])), math.ceil(lag_band['p75'])
        targets = [r for r in his if r['day'].startswith(test)]
        target_days = {r['day'] for r in targets}
        firsts = [r for r in legs if r['day'].startswith(test)]
        known = {(r['day'], r['code']) for r in targets}
        methods = {n: {'days': [], 'selected': {}, 'hits': {}, 'leg_hits': {}} for n in
                   ('A', 'B0_watch5', 'B1_roster', 'B2_preference_pool', 'B0_native_trigger', 'B1_native_trigger')}
        eligibility = {'buys': 0, 'legs': 0}
        for d, day in enumerate(days):
            if not day.startswith(test):
                continue
            row = features[d]
            basic = row[:, FI['basic']] == 1
            loss = distances(row[:, score_indices], centre, scale)
            lag, depth = row[:, FI['lag_any']], row[:, FI['drawdown20_adr']]
            preference = (lag >= lag_lo) & (lag <= min(60, lag_hi)) & (depth >= depth_band['p25']) & (depth <= depth_band['p75'])
            trigger = np.asarray(panel['close'][d]) > np.asarray(panel['high'][d-1])
            stack = row[:, FI['ext_ema9_adr']] < row[:, FI['ext_ema21_adr']]
            masks = {'A': basic, 'B0_watch5': basic & (row[:, FI['watch5']] == 1),
                     'B1_roster': basic & (row[:, FI['roster']] == 1),
                     'B2_preference_pool': basic & preference}
            masks['B0_native_trigger'] = masks['B0_watch5'] & trigger
            masks['B1_native_trigger'] = masks['B1_roster'] & trigger & stack
            eligible_codes = {codes[j] for j in np.flatnonzero(basic)}
            eligibility['buys'] += sum(r['day'] == day and r['code'] in eligible_codes for r in targets)
            eligibility['legs'] += sum(r['day'] == day and r['code'] in eligible_codes for r in firsts)
            for name, mask in masks.items():
                indices = np.flatnonzero(mask)
                # Codes are in frozen ascending order. Stable sorting preserves that tie break.
                order = indices[np.argsort(loss[indices], kind='stable')][:10]
                selected = [codes[j] for j in order]
                methods[name]['days'].append(dict(day=day, candidates=int(mask.sum()), top10=selected,
                                                  distances=[float(loss[j]) for j in order]))
                methods[name]['selected'][day] = selected
        for name, item in methods.items():
            summary = {}
            for k in (3, 5, 10):
                selected = item['selected']
                hits = [r['id'] for r in targets if r['code'] in selected[r['day']][:k]]
                leg_hits = [r['id'] for r in firsts if r['code'] in selected[r['day']][:k]]
                slots = sum(min(k, len(s)) for s in selected.values())
                active_slots = sum(min(k, len(s)) for d, s in selected.items() if d in target_days)
                known_hits = sum((d, c) in known for d, s in selected.items() for c in s[:k])
                summary[str(k)] = dict(hits=len(hits), total=len(targets), hit_ids=hits,
                    leg_hits=len(leg_hits), leg_total=len(firsts), leg_hit_ids=leg_hits,
                    slots=slots, known_hits=known_hits, purity=known_hits/slots if slots else None,
                    active_slots=active_slots, active_purity=known_hits/active_slots if active_slots else None,
                    list_length=distribution([min(k, len(s)) for s in selected.values()]))
            del item['selected'], item['hits'], item['leg_hits']
            item['summary'] = summary
            item['candidate_length'] = distribution([r['candidates'] for r in item['days']])
        result[f'{train}->{test}'] = dict(train_n=len(train_rows), test_n=len(targets),
            centre=centre.tolist(), scale=scale.tolist(), bands=bands,
            pool_bands=dict(lag=lag_band, lag_integer=[lag_lo, lag_hi], depth=depth_band),
            eligibility=eligibility, methods=methods)
    return result


def execution_measures(rows, account, risk_track, getter, days):
    di = {d: i for i, d in enumerate(days)}
    # Only explicit dated or same-day statements in these original ledger notes.
    exits = {'I03': '2024-05-14', 'I10': '2024-12-16', 'I26': '2025-12-01',
             'I28': '2025-04-07', 'I41': '2025-10-10', 'I42': '2025-10-10',
             'O01': '2025-10-09', 'S01': '2025-12-11', 'S02': '2025-12-12', 'S04': '2025-12-01'}
    risks = {(r['day'], r['code']): r for r in risk_track['long_risks']}
    admissions={(r['day'],r['code'],r['kind']):r for r in account['attempts'] if r['reason']=='filled'}
    his, ours = defaultdict(list), defaultdict(list)
    evidence = []
    for row in rows:
        stop = float(row['stop_pct']) if row['stop_pct'] else np.nan
        his['stop_pct'].append(stop)
        adr = getter(row, 'adr_prior_pct', 0)
        his['stop_adr'].append(stop/adr if adr > 0 else np.nan)
        if row['id'] in exits:
            his['holding_days'].append(di[exits[row['id']]]-di[row['day']])
            evidence.append(dict(id=row['id'], day=row['day'], exit=exits[row['id']], note=row['note']))
    for t in account['trades']:
        if t['side'] <= 0:
            continue
        row = {'day': t['entry'], 'code': t['code']}
        adr = getter(row, 'adr_prior_pct', 0)
        ours['stop_pct'].append(t['risk_pct']*100)
        ours['stop_adr'].append(t['risk_pct']*100/adr if adr > 0 else np.nan)
        ours['holding_days'].append(t['days'])
        risk = risks[t['entry'], t['code']]
        ours['entry_position_pct'].append(100*risk['risk']/t['risk_pct'])
        ours['requested_risk_pct'].append(100*risk['requested_risk'])
        ours['actual_risk_pct'].append(100*risk['risk'])
        actions = [e for e in t['executions'] if e['action'] not in ('entry', 'add')]
        ours['sell_batches'].append(len(actions))
        ours['add_batches'].append(sum(e['action'] == 'add' for e in t['executions']))
        admission=admissions[t['entry'],t['code'],t['kind']]
        ours['held_names_after_entry'].append(admission['positions']+1)
        if t.get('observed'):
            ours['nomination_wait_days'].append(di[t['entry']]-di[t['observed']])
        if t['why']=='rotate':
            ours['rotation_holding_days'].append(t['days'])
            ours['rotation_exit_price_r'].append((t['executions'][-1]['price']-t['fill'])/(t['fill']-t['stop']))
    ours['daily_gross_multiple']=list(risk_track['gross'])
    for label, entries in ((his, rows), (ours, [dict(day=t['entry'], code=t['code'], id=f'v{i}')
             for i, t in enumerate(account['trades']) if t['side'] > 0])):
        previous, counts = {}, Counter()
        for row in sorted(entries, key=lambda r: (r['day'], r['id'])):
            code, d = row['code'], di[row['day']]
            if code in previous:
                label['rebuy_interval_days'].append(d-previous[code])
            previous[code] = d
            counts[code] += 1
        label['buys_per_code'] = list(counts.values())
    names = sorted(set(his) | set(ours))
    return dict(table={n: dict(his=distribution(his[n]), v5=distribution(ours[n]),
                candidate=None, missing='台账无此字段' if not his[n] else None) for n in names},
                holding_evidence=evidence,
                missing=['逐笔账户仓位%', '逐笔账户风险%', '完整分批卖记录', '完整加仓记录',
                         '止损后再试标志（公开重复买入不等于止损后再试）'])


def observations(features, groups, getter, days, codes, panel):
    di = {d: i for i, d in enumerate(days)}
    ci = {c: j for j, c in enumerate(codes)}
    result = {}
    for name, rows in groups.items():
        dates = sorted({r['day'] for r in rows})
        collected = {family: {n: [] for n in WINDOWS} for family in ('gain', 'high', 'rs', 'any')}
        for family in collected:
            for n in WINDOWS:
                values = []
                for row in rows:
                    lag = getter(row, 'lag_'+family, 0)
                    yes = np.isfinite(lag) and lag <= n
                    source_names=('gain_today','high_today','rs_today') if family=='any' else (family+'_today',)
                    mature = all(all(np.isfinite(getter(row,key,-i)) for key in source_names) for i in range(1,n+1))
                    values.append(float(yes) if yes or mature else np.nan)
                candidates = []
                for day in dates:
                    block = features[di[day]]
                    mask=block[:,FI['basic']] == 1
                    lag = block[mask, FI['lag_'+family]]
                    yes=np.isfinite(lag) & (lag <= n)
                    d=di[day]
                    indices=[FI[key] for key in source_names]
                    mature=np.isfinite(features[max(0,d-n):d][:,mask][:,:,indices]).all(axis=(0,2)) if d>=n else np.zeros(len(lag),bool)
                    candidates.extend(np.where(yes | mature,yes.astype(float),np.nan).tolist())
                lags = [getter(r, 'lag_'+family, 0) for r in rows if getter(r, 'lag_'+family, 0) <= n]
                collected[family][n] = dict(his=distribution(values), his_yes=int(np.nansum(values)),
                    candidate=distribution(candidates), candidate_yes=int(np.nansum(candidates)),
                    conditional_lag=distribution(lags))
        result[name] = collected
    return result


def pool_audit(rows, features, getter, days, codes, snapshot, panel):
    ci, di = {c: j for j, c in enumerate(codes)}, {d: i for i, d in enumerate(days)}
    out = []
    for r in rows:
        d, j = di[r['day']], ci.get(r['code'])
        record = dict(id=r['id'], code=r['code'], day=r['day'], precision=r['precision'],
            basic=bool(getter(r, 'basic', 0) == 1) if j is not None else False,
            prior_basic=bool(getter(r, 'basic', -1) == 1) if j is not None else False,
            prior_ie_kept=bool(getter(r, 'ie_kept', -1) == 1),
            watch5=bool(getter(r, 'watch5', 0) == 1), watch_age=clean(getter(r, 'watch_age', 0)),
            nomination_age=clean(getter(r, 'nomination_age', 0)),
            roster=bool(getter(r, 'roster', 0) == 1), roster_age=clean(getter(r, 'roster_age', 0)),
            reasons=[], roster_gaps={}, day_ie47_percentile=clean(getter(r, 'ie47_percentile', 0)))
        if j is None:
            record['reasons'].append(dict(condition='股票池外（ETF）', value=None, cutoff=None, gap=None))
        else:
            if getter(r, 'ie_scope', -1) != 1:
                a,b = IE.completed_week(days,d-1)
                money = (float(panel['close'][b,j])*float(np.asarray(panel['volume'][a:b+1,j],float).sum())/1e6
                         if b is not None and b >= 21 else np.nan)
                record['reasons'].append(dict(condition='前夜不在已完成周成交额>3亿美元范围（百万美元）',
                    value=clean(money), cutoff=300, gap=clean(max(0,300-money))))
            for name, cutoff, missing_pass in (('gate_h4_pct', 60, True), ('gate_adr_pct', 70, False),
                                                ('gate_option_pct', 80, False), ('gate_low20_pct', 50, False)):
                value = getter(r, name, -1)
                if (np.isfinite(value) and value < cutoff) or (not np.isfinite(value) and not missing_pass):
                    record['reasons'].append(dict(condition=name, value=clean(value), cutoff=cutoff,
                                                 gap=clean(cutoff-value)))
            if not record['watch5']:
                age = getter(r, 'nomination_age', 0)
                if not np.isfinite(age):
                    reason = '此前未被IE47点名'
                elif age > 5:
                    reason = '上次点名超过5日'
                else:
                    reason = '本次观察已被首次过前高消耗'
                record['reasons'].append(dict(condition=reason, value=clean(age), cutoff=5,
                                             gap=clean(age-5) if age > 5 else None))
        # Causal, measured distances to each R023 roster gate, including multiple simultaneous failures.
        for field, cutoff in (('best_prior60_gain_pct', 150), ('adr_prior_pct', 4), ('money_prior_M', 50)):
            v = getter(r, field, 0)
            record['roster_gaps'][field] = dict(value=clean(v), cutoff=cutoff, shortfall=clean(max(0, cutoff-v)))
        if record['watch5'] and j is not None:
            mask = features[d, :, FI['watch5']] == 1
            ref = features[d, mask, FI['ie47_score']]
            score = getter(r, 'ie47_score', 0)
            record['watch_score_rank'] = 1+int(np.sum(ref > score))
            record['watch_size'] = int(mask.sum())
        else:
            record['watch_score_rank'], record['watch_size'] = None, int((features[d, :, FI['watch5']] == 1).sum())
        mask = features[d, :, FI['roster']] == 1
        record['roster_size'] = int(mask.sum())
        record['roster_score_rank'] = (1+int(np.sum(features[d,mask,FI['ie47_score']] > getter(r,'ie47_score',0)))
                                       if record['roster'] and j is not None else None)
        out.append(record)
    return out


def clean(value):
    return float(value) if value is not None and math.isfinite(value) else None


def analyse(snapshot, panel, features):
    days, codes = list(map(str, panel['days'])), list(map(str, panel['codes']))
    di, ci = {d: i for i, d in enumerate(days)}, {c: i for i, c in enumerate(codes)}
    ledger = ledger_rows()
    his = [r for r in ledger if r['precision'] != 'window']
    legs = [dict(id=g['key'], day=g['first_date'], code=g['code'], precision=g['precision']) for g in snapshot['legs']]
    assert len(ledger) == 34 and len(his) == 33 and len(legs) == 28
    saved = read(ACCOUNT)
    account = saved['candidate']
    ours = [dict(id=f'v5:{i}', code=t['code'], day=t['entry'], precision='simulated')
            for i, t in enumerate(account['trades']) if t['side'] > 0]
    assert len(ours) == 765
    # Existing registered ETF bars add descriptive values only; ETF stays outside all lists.
    etf_rows = {}
    with ETF.open(newline='', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            day = row['time_key'][:10]
            if day <= '2025-12-31':
                etf_rows[day] = row
    arrays = {k: np.array([float(etf_rows[d][f]) if d in etf_rows else np.nan for d in days])
              for k, f in (('o','open'), ('h','high'), ('l','low'), ('c','close'), ('v','volume'), ('t','turnover'))}
    arrays['raw_c'], arrays['days'] = np.full(len(days), np.nan), days
    etf = stock_features(arrays, np.asarray(snapshot['qqq'], float))

    def getter(row, name, offset=0):
        d = di[row['day']]+offset
        if d < 0:
            return np.nan
        if row['code'] in ci:
            return float(features[d, ci[row['code']], FI[name]])
        return float(etf.get(name, np.full(len(days), np.nan))[d]) if row['code'] == 'US.TQQQ' else np.nan

    metric_names = [n for n in FIELDS if n not in ('basic', 'ie_scope', 'ie_kept', 'watch5', 'roster',
        'lag_gain', 'lag_high', 'lag_rs', 'lag_any')]
    dates = sorted({r['day'] for r in his})
    leg_dates = sorted({r['day'] for r in legs})
    stats = []
    for offset in (0, -1):
        for name in metric_names:
            candidates, leg_candidates = [], []
            for selected_dates, dest in ((dates, candidates), (leg_dates, leg_candidates)):
                for day in selected_dates:
                    d = di[day]
                    mask = features[d, :, FI['basic']] == 1
                    dest.extend(features[d+offset, mask, FI[name]].tolist())
            trader = np.array([getter(r, name, offset) for r in his])
            system = np.array([getter(r, name, offset) for r in ours])
            a, b, c = distribution(trader), distribution(candidates), distribution(system)
            iqr = b['p75']-b['p25'] if b['n'] else 0
            mismatch = (c['p50']-a['p50'])/iqr if iqr > 0 and a['n'] and c['n'] else None
            finite_his, finite_ours = np.isfinite(trader), np.isfinite(system)
            his_inside = finite_his & (trader >= a['p25']) & (trader <= a['p75']) if a['n'] else np.zeros(len(his), bool)
            ours_inside = finite_ours & (system >= a['p25']) & (system <= a['p75']) if a['n'] else np.zeros(len(ours), bool)
            stats.append(dict(id=f'D{len(stats)+1:03d}', name=name, offset=offset, his=a, candidate=b, v5=c,
                legs=distribution([getter(r, name, offset) for r in legs]), leg_candidate=distribution(leg_candidates),
                mismatch=mismatch, overlap=dict(his=int(his_inside.sum()), his_n=int(finite_his.sum()),
                    v5=int(ours_inside.sum()), v5_n=int(finite_ours.sum()), his_total=len(his), v5_total=len(ours))))
    # State ages have no market cross-section IQR; rankings and duplicate time views remain explicitly identified.
    ordered = sorted([r for r in stats if r['mismatch'] is not None], key=lambda r: (-abs(r['mismatch']), r['id']))
    top = ordered[:10]
    top5 = ordered[:5]
    joint = {}
    for label, entries in (('his', his), ('v5', ours)):
        values = np.array([[getter(e, r['name'], r['offset']) for r in top5] for e in entries])
        complete = np.isfinite(values).all(axis=1)
        lower = np.array([r['his']['p25'] for r in top5])
        upper = np.array([r['his']['p75'] for r in top5])
        inside = complete & ((values >= lower) & (values <= upper)).all(axis=1)
        joint[label] = dict(inside=int(inside.sum()), complete=int(complete.sum()), total=len(entries))
    thresholds = []
    for name, offset, low, high, description in (
        ('gate_h4_pct',-1,60,None,'IE47历史分位≥60（缺失放行）'),
        ('gate_adr_pct',-1,70,None,'IE47 ADR分位≥70'),
        ('gate_option_pct',-1,80,None,'IE47期权成交量分位≥80'),
        ('gate_low20_pct',-1,50,None,'IE47离20日低点分位≥50'),
        ('adr_prior_pct',0,4,None,'R023花名册ADR≥4%（v5关闭）'),
        ('money_prior_M',0,50,None,'R023花名册成交额≥5000万（v5关闭）'),
        ('best_prior60_gain_pct',0,150,None,'R023历史60日涨幅≥150%（v5关闭）'),
        ('over_prior_high_adr',0,0,None,'原生收盘越前高：严格>0')):
        vals = np.array([getter(r,name,offset) for r in his])
        stat = next(r for r in stats if r['name'] == name and r['offset'] == offset)
        middle = np.isfinite(vals) & (vals >= stat['his']['p25']) & (vals <= stat['his']['p75'])
        excluded = (vals < low if low is not None else np.zeros(len(vals),bool)) | (vals > high if high is not None else False)
        if name == 'over_prior_high_adr':
            excluded |= vals == 0
        thresholds.append(dict(name=name, offset=offset, description=description, source=stat['id'],
            observed=int(np.isfinite(vals).sum()), total=len(vals), missing=int((~np.isfinite(vals)).sum()),
            excluded=int((np.isfinite(vals) & excluded).sum()), middle_n=int(middle.sum()),
            middle_excluded=int((middle & excluded).sum())))
    event_stats = observations(features, {'buys': his, 'legs': legs}, getter, days, codes,panel)
    recognition = measure_recognition(features, his, legs, days, codes, getter, panel)
    events = [{k: r[k] for k in ('id','day','code','precision')} | {
        n: clean(getter(r,n,0)) for n in ('lag_gain','lag_high','lag_rs','lag_any','drawdown20_adr',
            'day_gain_adr','ema10_distance_adr','ema21_distance_adr','gain_today','high_today','rs_today')}
              for r in his]
    def shape_counts(values):
        lag, depth, gain, high, rs = (values[n] for n in ('lag_any','drawdown20_adr','gain_today','high_today','rs_today'))
        prior = np.isfinite(lag) & (lag <= 60)
        today = (gain == 1) | (high == 1) | (rs == 1)
        today_known = np.isfinite(gain+high+rs)
        pullback = np.isfinite(depth) & (depth > 0)
        deep = np.isfinite(depth) & (depth >= 1)
        return dict(n=len(lag), prior_strong=int(prior.sum()), today_ignition=int(today.sum()),
            neither_today=int((~today & today_known).sum()), unknown_today=int((~today & ~today_known).sum()),
            strong_then_pullback=int((prior & pullback).sum()),
            strong_then_deep=int((prior & deep).sum()), strong_pullback_today=int((prior & pullback & today).sum()))
    shape_summary={}
    for label,rows in (('buys',his),('legs',legs)):
        keys=('lag_any','drawdown20_adr','gain_today','high_today','rs_today')
        own={n:np.array([getter(r,n,0) for r in rows]) for n in keys}
        base={n:[] for n in keys}
        for day in sorted({r['day'] for r in rows}):
            block=features[di[day]]
            mask=block[:,FI['basic']] == 1
            for n in keys:
                base[n].extend(block[mask,FI[n]].tolist())
        shape_summary[label]=dict(his=shape_counts(own),candidate=shape_counts({n:np.array(x) for n,x in base.items()}))
    window_rows = []
    for r in ledger:
        if r['precision'] != 'window':
            continue
        possible_days=[d for d in days if r['window_lo'] <= d <= r['window_hi']]
        window_hits={}
        for name,item in recognition['2025->2024']['methods'].items():
            selected={x['day']:x['top10'] for x in item['days']}
            window_hits[name]={}
            for k in (3,5,10):
                flags=[r['code'] in selected[d][:k] for d in possible_days]
                window_hits[name][str(k)]=dict(lower=int(all(flags)),upper=int(any(flags)),
                    hit_dates=[d for d,flag in zip(possible_days,flags) if flag],possible_dates=len(possible_days))
        feature_ranges={}
        for n in SCORE_FIELDS:
            x=[getter(dict(r,day=d),n) for d in possible_days]
            valid=[v for v in x if np.isfinite(v)]
            feature_ranges[n]=dict(**distribution(x),minimum=min(valid) if valid else None,maximum=max(valid) if valid else None)
        window_rows.append(dict(id=r['id'], code=r['code'], lo=r['window_lo'], hi=r['window_hi'],
                                features=feature_ranges,recognition_bounds=window_hits))
    # Renewed persistent pool uses already saved L4 executions, never a counterfactual account.
    l4 = read(FLOW/'rounds/R023/work/selection-account-L4.json')['candidate']
    persistent = []
    for r in his:
        d = di[r['day']]
        clocks = [di[days[int(k)]] for k, names in snapshot['picks'].items()
                  if r['code'] in names and int(k) < d]
        clocks += [di[e['time']] for t in l4['trades'] if t['code'] == r['code'] and t['side'] > 0
                   for e in t['executions'] if e['time'] < r['day']]
        age = d-max(clocks) if clocks else None
        persistent.append(dict(id=r['id'], day=r['day'], code=r['code'], active=age is not None and age <= 60, age=age))
    return dict(sample=dict(ledger_buys=len(ledger), dated_buys=len(his), by_year=dict(Counter(r['day'][:4] for r in his)),
                precision=dict(Counter(r['precision'] for r in his)), legs=len(legs), v5=len(ours),
                stock_codes=len(codes), outside_universe=['I28:US.TQQQ']),
        distributions=stats, mismatch_top10=[r['id'] for r in top], joint_top5=[r['id'] for r in top5], joint_overlap=joint,
        thresholds=thresholds, events=event_stats, buy_events=events, shape_summary=shape_summary,
        pool_buys=pool_audit(his,features,getter,days,codes,snapshot,panel),
        pool_legs=pool_audit(legs,features,getter,days,codes,snapshot,panel), persistent_l4=persistent,
        execution=execution_measures(his,account,saved['risk_track'],getter,days),
        recognition=recognition, window_sensitivity=window_rows,
        target_buys=[{k:r[k] for k in ('id','code','day','precision','source')} for r in his], targets_legs=legs)


def source_manifest():
    paths = [LEDGER, ETF, ACCOUNT, FLOW/'profile.json', FLOW/'frozen/merge/R020_M2.json',
             FLOW/'rounds/R023/work/selection-account-L4.json', FLOW/'selection_support/manifest.json',
             FLOW/'selection_support/options.npy', ROOT/'studies/martin_luk/reports/ie47_profile.json',
             INPUTS/'selection-inputs.json', INPUTS/'daily/us/bars_raw.csv.gz', INPUTS/'daily/us/actions.csv.gz']
    paths += sorted((INPUTS/'selection-panel').glob('*.npy'))
    paths += sorted((INPUTS/'selection-bench').glob('*.npy'))
    return {str(p.relative_to(ROOT)): sha(p) for p in paths}


def load_inputs():
    snapshot = read(INPUTS/'selection-inputs.json')
    panel = {n: np.load(INPUTS/'selection-panel'/f'{n}.npy', mmap_mode='r', allow_pickle=False)
             for n in ('days','codes','close','open','high','low','volume','turnover','raw_close')}
    assert snapshot['end'] == str(panel['days'][-1]) == '2025-12-31'
    assert list(map(str,panel['days'])) == snapshot['calendar']
    assert snapshot['selection_profile'] == read(FLOW.parent/'reports/ie47_profile.json')
    assert list(map(str,panel['codes'])) == sorted(map(str,panel['codes']))
    return snapshot, panel


def parameter_inventory(snapshot):
    source = ROOT/'studies/martin_luk/wf05_engine.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    rules_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Rules')
    saved = read(FLOW/'frozen/merge/R020_M2.json')['rules']
    direct = {
        'risk': '初始止损风险/账户权益', 'max_position': '单票市值/账户权益', 'max_gross': '多空绝对市值合计/权益',
        'trims': '分批卖出的初始风险R倍数', 'trim_frac': '每档卖出/原始股数', 'trail': '跟踪均线周期',
        'progressive_feedback': '最近5笔新多成熟反馈：≥2个赢家×2；≥4个早停×0.5；其余×1',
        'stage_accelerator': '个股/同伴阶段符合时风险×2，反馈×阶段总乘数上限3',
        'climax_exit': '当日成交额超过前252日最大且10日涨幅≥50%全卖',
        'climax_min_days': '高潮离场前最少持仓交易日', 'climax_min_r': '高潮离场前最少浮盈R',
        'drawdown_aggressive': 'QQQ连续强势60日与账户回撤≥10%时加速',
        'max_open': '同时持仓只数', 'max_new_long': '每日成功新开多头笔数',
        'risk_low': '反馈负值时初始风险/权益', 'risk_high': '反馈正值时初始风险/权益',
        'risk_scale': '前夜QQQ相对EMA21与过滤池宽相对20日均宽，每项弱×0.5',
        'breakeven_r': '最高价达到指定初始R倍数后止损移至买价',
        'unit_adr': '把分批与保本的计量单位由初始R改为前夜ADR对应的价格幅度',
        'hard_stop_mult': '日内硬止损宽度/初始R', 'probe_hard_mult': '试仓硬止损和定仓宽度/初始R',
        'stop_sizing_1r': '改用1R而非2R宽度定仓', 'probe_stop_1r': '未确认仓日内硬止损宽度改1R',
        'stop_ema_buffer': '均线跟踪价下方的价格比例缓冲', 'stop_ema_only': '用均线止损价代替单独收盘穿均线离场',
        'proof_risk': '确认及加仓后整笔现金风险上限/初始风险额', 'proof_target_mult': '确认后目标股数/初始K2股数',
        'proof_stop': '确认时保护价：原价/成本/日低/风险预算', 'proof_add_max': '确认后再加仓最多次数',
        'proof_add_signal': '后续加仓的收盘过前高且站上EMA9条件',
        'proof_trail': '确认赢家转用的均线周期', 'proof_trail_adds': '转赢家均线所需成功后续加仓数',
        'proof_trail_r': '转赢家均线的浮盈R门槛（与加仓次数择一）',
        'add_signal': '首次盈利收盘是否允许确认加仓（proof路径覆盖普通加仓）',
        'add_signal_stop': '普通信号加仓后的保护价：不变/原价/当日低',
        'add_signal_profit': '普通信号加仓需收盘高于原买价',
        'rotate_min_days': '可被换出仓位的最少持有交易日', 'rotate_below': '可被换出仓位当前涨幅上限',
        'rotate_rmax_r': '可被换出仓位历史最好收盘浮盈R上限',
        'rotate_losers_only': '只换出当前收盘亏损仓', 'rotate_score': '新单分数须高于未确认亏损仓分数',
        'rotate_actual_adds': '保护成功加仓，而非已消耗的加仓档位',
        'persistent_watch': '点名/实际执行后延续观察60个交易日',
        'historical_roster': '历史60日涨≥150%，端点距今10–250日，前夜ADR≥4%、成交额≥5000万',
        'reserve_native_slot': '池来源不能占max_open的最后一位；historical_roster也隐含此约束',
        'yield_mature_winner': '当日队首新多可换持有≥10日且浮盈≥10R赢家，每日最多1次',
        'fresh_ignition_order': '当日涨幅/当日ADR减前夜EMA21延伸/前夜ADR，越大越先',
        'pool_breadth_min': '同日去重的持续观察/花名册触发只数下限',
        'focus_pullback': '真实成交后20日内、EMA9>21>50、三日内触EMA9后过前高',
        'nominated_pullback': '点名后20日内同一回调触发',
        'reentry_days': '真实止损后可再试的最长交易日，最多1次',
        'reentry_adr': '再试止损宽度：min(5%,前夜ADR/2)，最小1%',
        'reentry_filter': '再试时必须满足的收盘许可',
        'no_rebuy_day': '卖出或止损当天禁止同票再买', 'max_days': '多头持仓交易日上限（0关闭）',
        'nft_days': '持有指定交易日仍未盈利则退出', 'max_new_all': '每日多空新开总笔数',
        'max_new_year': '每年多空新开总笔数', 'max_new_risk': '每日新开初始止损风险/当批权益上限',
        'entry_episode_max': '同票同点名周期成功买入次数上限',
        'entry_episode': '同票点名周期编号，用于限制周期内买入次数',
        'entry_familiar': '前夜是否熟悉该代码，实际成交也更新熟悉状态',
        'entry_exception': '当天允许陌生代码入场的事件条件',
        'entry_group_risk': '同组最多3笔新多共享一份风险预算',
        'maintenance': '收盘权益/总绝对市值最低比例', 'deleverage': '保证金不足时减仓排序（最弱优先）',
        'buy_cost': '每次买入金额成本比例', 'sell_cost': '每次卖出金额成本比例',
        'margin_rate': '超过权益的多头融资年利率', 'borrow_rate': '隔夜空头市值年借券费率',
        'gross_close': '每日收盘总敞口强制压回上限', 'gross_cost': '敞口余量是否包含买入成本',
        'management_by_kind': '各信号来源独立的止损/持有/加减仓参数',
        'max_open_by_kind': '各信号来源同时持仓数上限', 'max_new_by_kind': '各信号来源每日新多笔数上限',
        'make_room_kind': '新信号来源允许换出的旧信号来源；按确认/点名日/夜间名次排序',
        'make_room_confirmed': '来源换仓是否允许卖出已确认仓',
        'feedback': '最近交易R加总的反馈笔数', 'feedback_opened': '按最近开仓而非平仓计算反馈',
        'feedback_prior_close': '盘前订单反馈冻结到前收盘', 'trial_feedback': '最近5笔≥4个两日内止损时减风险/限额',
        'position_trim': '单票权重超上限时减仓比例', 'short_trims': '空头分批退出的R档位',
        'short_max_days': '空头持有交易日上限', 'short_targets': '空头触及哪些前收均线时回补',
        'short_target_frac': '每个空头目标回补/原始股数',
        'pdh_entry': '盘中前高买入后当收跌回买价时退出',
        'exit_signal': '多头收盘退出条件', 'short_exit_signal': '空头收盘回补条件',
        'exit_signal_cancel_add': '已知收盘退出时取消当收加仓',
        'entry_day_exit_signal': '买入当天收盘也检查退出条件', 'intraday_kinds': '按盘中而非收盘权益与顺序执行的信号来源',
        'block_double_weak': 'QQQ与池宽同时弱时停止新多', 'block_market_stage': '市场阶段挡新多',
        'block_peer_stage': '同伴阶段挡新多', 'tailwind_cap': '顺风时单票上限提升到50%',
        'drawdown_throttle': '账户回撤≥10%/20%时风险×0.5/0.25',
        'equity_ma_days': '账户权益均线长度，低于时新仓风险减半',
        'equity_state_days': '按权益均线与回撤绝对定风险的观察日数',
        'equity_state_drawdown': '绝对定风险的账户回撤阈值',
    }
    def quantity(name):
        if name in direct:
            return direct[name]
        if name.endswith('next_open'):
            return '相应收盘确认动作延至下个有效交易日开盘执行'
        if name.startswith('trail') or name.startswith('winner_ema') or name.startswith('confirm_trail'):
            return '收盘跟踪均线周期、确认次数或切换所需浮盈/回撤条件'
        if name.startswith('stop_ema') or name.startswith('arm_trail'):
            return '跟踪均线的启用时点及价差缓冲'
        if name.startswith('dd_'):
            return '账户前收相对峰值的回撤门槛与对应新仓风险乘数'
        if name.startswith('month_'):
            return '当月权益/开仓账亏损门槛与连续亏损月份档位'
        if name.startswith('trim') or name.startswith('short_trim'):
            return '分批卖的触发交易日/布尔信号、浮盈条件、卖出股数比例或次数上限'
        if name.startswith('add') or name.startswith('cap_adds'):
            return '加仓触发的浮盈R/信号、原始股数倍数、次数或权益比例上限'
        if name.startswith('proof') or name.startswith('confirm'):
            return '确认加仓所需收盘信号/浮盈R、确认后保护价或风险预算'
        if name.startswith('probe') or name.startswith('close_stop'):
            return '试仓按收盘止损的最长交易日与硬止损R倍数'
        if name == 'stop_slip_r':
            return '非跳空日内止损滑点/初始R'
        if name == 'climax_next_open':
            return '高潮离场延迟到次日开盘'
        if name == 'trail_strict':
            return '均线相等是否计为收盘穿越'
        raise ValueError('Unmapped rule quantity: '+name)
    rows = []
    for field in rules_class.body:
        if not isinstance(field, ast.AnnAssign):
            continue
        name = field.target.id
        default = {} if isinstance(field.value, ast.Call) else ast.literal_eval(field.value)
        value = saved.get(name, default)
        kind = '开关' if isinstance(value,bool) or value in ('',None) else '阈值/档位'
        if name in ('rotate_score','fresh_ignition_order','deleverage','make_room_kind'):
            kind = '排序取头部/开关'
        if name in ('risk','risk_low','risk_high','trim_frac','add_frac','dd_risk_mult'):
            kind = '权重/定额'
        rows.append(dict(name=name, value=value, type=kind, quantity=quantity(name),
                         source=f'wf05_engine.py:{field.lineno}', frozen_field=name in saved))
    return rows


def fmt(value):
    if value is None:
        return '—'
    if isinstance(value,float):
        return f'{value:.3f}'
    return str(value)


def cell(stat):
    return f"{stat['n']}/{stat['total']}："+' / '.join(fmt(stat['p'+str(q)]) for q in QUANTILES)


def fraction(a,b):
    return f'{a}/{b}（{a/b:.1%}）' if b else f'{a}/{b}（不可算）'


def render(result):
    snapshot = read(INPUTS/'selection-inputs.json')
    inventory = parameter_inventory(snapshot)
    write('parameters.json',inventory)
    by_id = {r['id']:r for r in result['distributions']}
    top = [by_id[k] for k in result['mismatch_top10']]
    overlap = result['joint_overlap']
    recognition = result['recognition']
    no_worse = all(data['methods']['A']['summary'][k]['hits'] >= data['methods'][name]['summary'][k]['hits']
                   and data['methods']['A']['summary'][k]['leg_hits'] >= data['methods'][name]['summary'][k]['leg_hits']
                   for data in recognition.values() for k in ('3','5','10')
                   for name in ('B0_watch5','B1_roster','B2_preference_pool'))
    pool_verdicts=[]
    for name in ('B0_watch5','B1_roster','B2_preference_pool'):
        pairs=[(data['methods']['A']['summary'][k],data['methods'][name]['summary'][k])
               for data in recognition.values() for k in ('3','5','10')]
        a_dominates=all(a['hits']>=b['hits'] and a['leg_hits']>=b['leg_hits'] for a,b in pairs)
        b_wins=sum(b['hits']>a['hits'] or b['leg_hits']>a['leg_hits'] for a,b in pairs)
        a_wins=sum(a['hits']>b['hits'] or a['leg_hits']>b['leg_hits'] for a,b in pairs)
        pool_verdicts.append(dict(name=name,a_dominates=a_dominates,b_win_cells=b_wins,a_win_cells=a_wins))
    remove=[r['name'] for r in pool_verdicts if r['a_dominates']]
    conclusion = ('观察池未带来总体认票增益；本口径下 A 两折各 K 在买入及首买召回上均不差于 B，建议去掉观察池。'
                  if no_worse else '观察池有当前横截面遗漏的新增命中，但优势须按池、年份和名额区分；纯横截面尚未证明足够。'+
                  ('A两折各K均不差的 '+', '.join(remove)+' 建议去掉。' if remove else '三种池均不能被A在全部两折名额对照中压过。'))
    if next(r for r in pool_verdicts if r['name']=='B1_roster')['b_win_cells'] == 6:
        conclusion = ('本次未证明“先强势入池、再等待回调”的状态环节有必要。历史花名册B1在两折各K的认票都优于固定12维A，'+
            '但B1是当天可无状态重算的历史爆发/ADR/成交额条件，增益不能归给跨日成员状态。'+
            '本人区间回调池B2两折各K均不优于A，建议去掉B2硬筛；下一版采用无状态横截面、保留历史爆发偏好，草案未跑。')
    score_row = next(r for r in result['distributions'] if r['name']=='ie47_percentile' and r['offset']==0)
    prior_score = next(r for r in result['distributions'] if r['name']=='ie47_percentile' and r['offset']==-1)
    prior_kept = next(r for r in result['distributions'] if r['name']=='ie47_kept_percentile' and r['offset']==-1)
    lines = ['# Martin 偏好区间审计（只读诊断）','',
        f"本人选择期真实多头 **34 笔**：2024 年13、2025 年21；其中 **33 笔日级样本**（2024 年12、2025 年21），CLSK 1 笔只有日期窗口，单列不拟合；另组为冻结计分登记的 **28 段首买**，v5 对照 **765 笔多头成交**。公开样本偏赢单，远非全年423/940笔的完整账本。",'',
        '**结论：'+conclusion+'**','',
        '最大错位前三项：'+'；'.join(f"{r['id']} {r['name']}（{'当收' if r['offset']==0 else '前收'}）：本人中位 {fmt(r['his']['p50'])}，v5 {fmt(r['v5']['p50'])}，差 {fmt(r['mismatch'])} 个候选IQR" for r in top[:3])+'。','',
        f"**排序错位发生在前夜原过滤池**：本人 IE47 分数中位在 **{fmt(prior_kept['his']['p50'])}分位**（n={prior_kept['his']['n']}），属于中段；前夜基本横截面为{fmt(prior_score['his']['p50'])}分位（n={prior_score['his']['n']}）。到买入当收已升至基本横截面的{fmt(score_row['his']['p50'])}分位；不能用当收的高排名解释前夜为何没点到。100分位为最高。",'',
        f"v5 同时落在前五错位维度本人 P25–P75 内为 **{fraction(overlap['v5']['inside'],overlap['v5']['total'])}**，本人同口径 **{fraction(overlap['his']['inside'],overlap['his']['total'])}**。前五包含两个量的前/当收视图，实际只涉及期权量、5日涨幅、历史爆发三类量，联合数须连同有效数和本人参照看。",'',
        '| 拟合→检验 | 每日K | 固定12维横截面A（买入/首买） | 历史花名册B1（买入/首买） | 本人区间回调池B2（买入/首买） |',
        '|---|---:|---|---|---|']
    for fold,data in recognition.items():
        for k in ('5','10'):
            cells=[]
            for name in ('A','B1_roster','B2_preference_pool'):
                s=data['methods'][name]['summary'][k]
                cells.append(f"{s['hits']}/{s['total']}；{s['leg_hits']}/{s['leg_total']}")
            lines.append(f"| {fold} | {k} | "+' | '.join(cells)+' |')
    lines += ['', 'K=10两折合计，A为6/33笔买入、4/28段首买，B1为11/33笔、8/28段；即使加历史爆发条件仍认不出多数公开买入，不能称“当天参数已经足够解释他”。', '',
        '这些区间是事后偏好描述；两折只是选择期内部迁移检验，2024/2025已有大量历史研究，均非新的独立样本外。未运行账户、独立G1或2026；没有利润或可交易性结论。','',
        '## 1. 数据、时点与分母','',
        '- 真实台账：`notes/trades.csv`，同 profile / 计分v4登记。33笔中exact17、chart16；chart沿用登记锚点，不在其窗口内择最有利日期，部分窗口宽于一两天。重复的 AMC、QUBT 同日两笔按买入笔数计；名单纯度按唯一日期×代码计。CLSK 不用6月20日占位日期冒充精确日期。',
        '- 28段从冻结 `selection-inputs.json.legs` 取首日、代码；不以峰值或段后收益作为评分特征，不从34笔台账补齐/替换。28段来自26个代码；部分首日属于原登记的图表锚点而非这34笔中的独立成交，详见结果JSON的 targets_legs。',
        '- 冻结面板只有2023暖机至2025-12-31，752日×3433代码；底层代码名单是2026年筛出的静态名单，存在幸存/事后成分偏差，不能称无偏历史全市场。',
        '- 基本可交易：前夜真实未复权价≥$2、前夜完整20日均成交额≥$1000万、当日OHLCV有效。基准只汇集本人买入日的唯一日期×代码，不加ADR/强势/期权门槛。段首买另给自己的同日全集。',
        '- 日级台账不能还原盘中入场价。所有行情对照是当收或前收的状态代理，当收不能用于盘前下单。价格用真实未复权收盘，其余价格结构用冻结复权价；TQQQ只由已登记ETF数据补量，缺真实价/门控不补猜，不进入任何股票名单。',
        '- 标准库量沿用 v1.1（ADR允许20窗内15个有效值）；执行/新分数的前夜ADR及成交额用完整20日。EMA10/21距离及回撤/ADR明确用前夜完整ADR；IE47自己的延伸量保留原口径。',
        '- 分位表格式为“有效n/总数：P10 / P25 / P50 / P75 / P90”。空值不当0。IQR=0的量不给标准化错位分；重合度分母同时给有效数及全样本。','',
        '## 2. 全部可调参数与 v5 值','',
        f'源码AST枚举 Rules **{len(inventory)} 项**，冻结快照没有的新字段取当前默认值，全部为关闭。此表不把“可以调”误写成“当前启用”。M2有两种称呼：现版本号R020/M2，与R023的池来源留一位机制不是同一开关；v5的后者关闭。','',
        '| 参数 | v5值 | 机制 | 控制的可量对象 | 源码行 |','|---|---|---|---|---|']
    for r in inventory:
        value = json.dumps(r['value'],ensure_ascii=False,separators=(',',':'))
        lines.append(f"| `{r['name']}` | `{value}` | {r['type']} | {r['quantity']} | {r['source']} |")
    lines += ['', '### Rules之外的冻结前端、常数与排序','',
        '| 环节 | 当前值/机制 | 控制的量 |','|---|---|---|',
        '| IE47扫描范围 | 已完成周成交额>$3亿，至少21日价格 | 周成交额、可计算21日收益 |',
        '| 历史H4代理 | 真实价≥2、20日额≥1000万；每日活动前300；ADR≥3%、额≥5000万的活动前100；250日历史 | 强势历史分数及当夜分位 |',
        '| IE47四门 | H4≥60分位（缺失过）、ADR≥70、期权量≥80、离20日低点≥50；后二者缺失拒绝 | h4_history、ADR、option_volume、low20_lift |',
        '| IE47点名 | 分数从大到小，每晚3只，10个既往夜晚不重点；并列代码升序 | 综合分、当夜名次、距前次点名日数 |',
        '| IE47市场分档 | QQQ<EMA50为弱；否则≤1.01×EMA21为回调；其余上涨 | QQQ相对EMA50/21距离 |',
        '| IE47分数 | 下表冻结分档、权重；缺失档为0 | 7个因子、分档边界、综合分 |',
        '| v5观察/触发 | 点名次日起1–5日，首次有效收盘越前高即消耗；不要求先回调；无单独涨幅门槛 | 观察年龄、过前高/ADR |',
        '| 初始止损 | max(1%,当收至日低)，超过min(5%,前夜ADR/2)则封顶；ADR/2<1%且需封顶时拒绝 | 初始止损%、止损/ADR |',
        '| 试仓与确认 | v5按2R定仓；首次盈利收盘确认，目标4×K2基准股数；风险预算、30%单票及2.8倍总敞口均可截断 | 首仓%、确认目标/实际仓位、整笔预算 |',
        '| 成熟反馈 | 最近5笔，持有>2日或已平仓为成熟；≥2赢家风险×2，≥4早停×0.5 | 最近5笔赢单/两日内止损数 |',
        '| 后续加仓 | 最多1次，收盘越前高且站上EMA9；止损依预算/当低；成功1次或浮盈≥5R后转EMA21 | 加仓次数、R、均线周期 |',
        '| 高潮卖出 | 持有≥10日，成交额创此前252日最高且10日涨≥50% | 持有日、成交额历史名次、10日涨幅 |',
        '| v5再买 | C062的T0：每次点名最多1次尝试；实际止损后无无冷却再试模块 | 同票次数、再买间隔 |',
        '| R023持续观察 | v5关闭；点名或实际执行续期60日，收盘越前高且EMA9>21 | 名单年龄、前高距离、均线差 |',
        '| R023花名册 | v5关闭；精确60日涨≥150%，端点距今10–250日，前夜ADR≥4%、额≥5000万 | 历史涨幅、事件间隔、当前波幅与成交额 |',
        '| OBSERVE示例 | ≥150% / 400日 / ADR≥5% / 额≥1亿，且历史涨幅是60日内低点到端点；与R023实现不同 | 不能用其覆盖率替代R023花名册覆盖率 |',
        '| 同日优先级 | v5先点名rank、后born、代码；本快照没有entry_priority覆盖 | 原点名序号、点名日 |',
        '| O1 / Y1 / B1 | v5全关；O1取分数头部；Y1取最延伸的成熟赢家；B1要求池触发≥6 | O1分位、EMA21/ADR延伸、触发宽度 |','',
        '参数核对以本机源码和冻结快照为准；本次把所有开关列全，不等于每个关闭功能都有本人可观测对应字段。', '',
        '| IE47部分/因子 | 分档数 | 权重 | 边界 | 各档分（末档为缺失） |','|---|---:|---:|---|---|']
    for part, tables in snapshot['selection_profile']['tables'].items():
        for item in tables:
            lines.append(f"| {part}/{item['name']} | {item['bins']} | {item['weight']} | "+
                         ', '.join(fmt(x) for x in item['edges'])+' | '+', '.join(fmt(x) for x in item['scores'])+' |')
    lines += ['', '## 3. 三组分布及28段首买','',
        '候选全集列是本人33笔日级买入所在日期的基本可交易全集；28段列的同日全集在result.json的leg_candidate逐行保留。前收表仍用买入当天的同一批基本候选，改变的是测量时点，不重复筛池。', '',
        '单位索引：`*_pct`为百分点，`*_adr`为ADR倍数，`*_M`为百万美元，price为真实美元价；rvol为相对均量倍数，option_volume为缓存的期权成交量，low20_lift为距20日收盘低点比例（0.1=10%）。`*_percentile`和gate_*为0–100分位（100为最高/最优先）；ie47_score为冻结分档加权分。best_prior60_gain_pct是距今10–250日端点中最大的精确60日涨幅；watch/roster/nomination_age为交易日数，仅有相应记录时可量。gain/high/rs_today为0/1代理。', '',
        '| 行号 | 量 | 时点 | 本人买入 | 同日候选全集 | v5实际成交 | 28段首买 |','|---|---|---|---|---|---|---|']
    for r in result['distributions']:
        lines.append(f"| {r['id']} | `{r['name']}` | {'当收' if r['offset']==0 else '前收'} | "+
                     ' | '.join(cell(r[k]) for k in ('his','candidate','v5','legs'))+' |')
    lines += ['', '### 执行层：只量台账确实记录的字段','',
        '| 量 | 本人 | v5 | 同日候选 | 说明 |','|---|---|---|---|---|']
    for name, r in result['execution']['table'].items():
        note = r['missing'] or ('仅明确记载日期/当日出场的文字子样本，见下表；其余未知' if name=='holding_days' else
                               '公开台账可见子样本；重复买入不代表完整再试链' if 'rebuy' in name or name=='buys_per_code' else '结构化字段')
        if name=='stop_adr':
            note='台账stop_pct/登记代码前夜ADR代理；部分TSLA/AMD通过杠杆ETF交易，缺实际产品ADR，不视为真实止损/ADR'
        if name=='daily_gross_multiple':
            note='逐日账户总绝对市值/权益，含空头；n为交易日，不是笔数'
        if name=='rotation_exit_price_r':
            note='被换出多头最后成交价相对原买价/初始止损距离；不含分批损益及费用'
        lines.append(f"| {name} | {cell(r['his'])} | {cell(r['v5'])} | 不适用（无执行） | {note} |")
    lines += ['', '仓位、实际风险、完整加仓、完整分批卖和止损后再试次数：**台账无此字段**。没有拿年度423/940笔或原话风险0.5%反推逐笔值；buy_per_code只是公开样本里的可见买入数，不是他的全年次数。', '',
              '| 本人记录 | 买入 | 明确最终退出日 | 原台账文字依据 |','|---|---|---|---|']
    for r in result['execution']['holding_evidence']:
        lines.append(f"| {r['id']} | {r['day']} | {r['exit']} | {r['note'].replace('|','/')} |")
    lines += ['', '### 日期窗口交易I13（不纳入点估计）','',
        'CLSK只有2024-06-01至06-28窗口。下表是窗口内行情状态的范围，不是多笔本人交易，也不参与区间拟合；其名单命中上下界在第8节。','',
        '| 量 | 有效交易日 | 窗口最小 | 窗口最大 |','|---|---:|---:|---:|']
    for n,s in result['window_sensitivity'][0]['features'].items():
        lines.append(f"| {n} | {s['n']}/{s['total']} | {fmt(s['minimum'])} | {fmt(s['maximum'])} |")
    lines += ['', '## 4. 错位最大的10项与阈值裁切','',
        '排序按 |v5中位−本人中位| / 同日候选IQR；正号表示v5偏高。下表包括相关量和前/当收的不同视图，不宣称10个独立因素。前五联合也严格按此原始排序，不能事后去相关换一组更好看的维度。', '',
        '期权量的标准化差很大，部分因为基本全集的期权量IQR很小；这不是收益差、因果重要性或应该提高该因子权重的证据。', '',
        '| 顺位 | 分布行 | 量/时点 | 本人中位 | v5中位 | 候选IQR | 有符号错位 |','|---|---|---|---:|---:|---:|---:|']
    for i,r in enumerate(top,1):
        lines.append(f"| {i} | {r['id']} | {r['name']}/{'当收' if r['offset']==0 else '前收'} | {fmt(r['his']['p50'])} | {fmt(r['v5']['p50'])} | {fmt(r['candidate']['p75']-r['candidate']['p25'])} | {fmt(r['mismatch'])} |")
    lines += ['', '| 阈值 | 分布行 | 本人可量 | 全样本被切 | 本人中央区间被切 | 缺失 |','|---|---|---|---|---|---|']
    for r in result['thresholds']:
        cut=fraction(r['middle_excluded'],r['middle_n'])
        if r['middle_n'] and r['middle_excluded']/r['middle_n']>=.25:
            cut='**'+cut+'：切掉至少四分之一**'
        lines.append(f"| {r['description']} | {r['source']} | {r['observed']}/{r['total']} | {fraction(r['excluded'],r['observed'])} | {cut} | {r['missing']} |")
    lines += ['', '“中央区间被切”指本人实际样本中位于本人P25–P75内、却不通过该条件的占比。门控分位只在IE47原扫描范围内可量，不在范围的票另计范围拒绝；不将缺失分位当0。ADR4%等是R023池规则，在v5关闭；不把它们的裁切归罪给v5。', '',
        '### 排序取头部，他在什么位置','',
        '100分位=最被排序偏好；IE47、O1、当日涨幅是越高越先，EMA21容量排序已反转为越低延伸越优先。IE47_kept只统计确实过原四门的本人样本，其余不伪造“在池名次”；全市场分位允许观察池外股票作特征参照。O1和EMA21容量排序在本v5快照未启用，不能当当前成交的原因。','',
        '| 分布行 | 排序量 | 时点 | 本人分位分布 | v5分位分布 | 是否中段 |','|---|---|---|---|---|---|']
    for r in result['distributions']:
        if r['name'] not in RANK_FIELDS:
            continue
        med = r['his']['p50']
        flag = '中位处中段（25–75）' if med is not None and 25<=med<=75 else '中位在上四分位' if med is not None and med>75 else '中位在下四分位' if med is not None else '不可量'
        lines.append(f"| {r['id']} | {r['name']} | {'当收' if r['offset']==0 else '前收'} | {cell(r['his'])} | {cell(r['v5'])} | {flag} |")
    lines += ['', '## 5. v5在本人中央偏好区间内的比例','',
        '| 行号 | 量/时点 | v5落入/有效 | v5落入/全部765 | 本人落入/有效 |','|---|---|---|---|---|']
    for r in result['distributions']:
        o = r['overlap']
        lines.append(f"| {r['id']} | {r['name']}/{'当收' if r['offset']==0 else '前收'} | {fraction(o['v5'],o['v5_n'])} | {fraction(o['v5'],o['v5_total'])} | {fraction(o['his'],o['his_n'])} |")
    lines += ['', f"前五维度：{', '.join(result['joint_top5'])}。联合重合：v5 {fraction(overlap['v5']['inside'],overlap['v5']['complete'])}，全部口径 {fraction(overlap['v5']['inside'],overlap['v5']['total'])}；本人 {fraction(overlap['his']['inside'],overlap['his']['complete'])}，全部口径 {fraction(overlap['his']['inside'],overlap['his']['total'])}。中央区间的联合概率本来就会低，须与本人同口径比较，不能期待每笔同时满足所有单维中间50%。", '',
        '## 6. 先强后回调，还是当天点火','',
        '33笔日级买入前夜5日涨幅中位−1.38%，v5为+8.87%；本人距此前20日高点的回撤从前夜中位1.44ADR缩至买入当收0.20ADR。它支持“前夜回调、当天再点火”的组合，不能概括为所有买入都是安静的深回调。当天三类点火代理至少一个成立24/33，同日全集11786/51072；28段首买的已知点火与未知数见下表，不把IPO暖机不足归成安静日，与OBSERVE的安静组并不矛盾。', '',
        '仅问“前60日是否强过”几乎没有筛选力：本人32/33，基本全集50835/51072。强过且当前回撤≥1ADR为本人12/33，全集34419/51072；当前仍深回调并不是相对基本池更突出的偏好。上述是固定事件代理和当收位置，不还原盘中先跌后拉的路径。','',
        '强势事件三类固定定义：涨幅≥1倍前夜ADR；收盘创此前完整50日收盘新高；21日相对QQQ收益进入当日基本池前10%。前N日严格排除买入当天。距离最近一次事件是交易日数；回撤为(此前N日最高价/当收−1)/前夜ADR，负值意味着已突破旧高。EMA10/21也用当收及前收两视图。', '',
        '| 组 | 事件 | 前N日 | 本人有事件/有效（全部） | 同日全集有事件/有效（全部） | 本人最近间隔分布（条件有事件） |','|---|---|---:|---|---|---|']
    for group, families in result['events'].items():
        for family, windows in families.items():
            for n,r in windows.items():
                lines.append(f"| {group} | {family} | {n} | {fraction(r['his_yes'],r['his']['n'])}（全部{r['his']['total']}） | {fraction(r['candidate_yes'],r['candidate']['n'])}（全部{r['candidate']['total']}） | {cell(r['conditional_lag'])} |")
    lines += ['', '新IPO或面板起点之前的历史不可见；已看到事件算有，完整前N日都可见且无事件才算没有，其余未知，尤其CRCL不足60日不能解释成历史从未强过。当天点火与先强后回调可以同时发生，不设互斥叙事；下表保留每笔，不能由28段赢家观察外推全部真实交易。','',
        '| 组 | 定义 | 本人 | 同日全集 |', '|---|---|---|---|']
    for label,groups in result['shape_summary'].items():
        for key,title in (('prior_strong','前60日见过强势'),('today_ignition','当日三类点火至少一项'),
                          ('neither_today','当日三类点火都没有'),('strong_then_pullback','前60日强势且当收仍低于前20日高'),
                          ('unknown_today','当日未见点火且指标暖机不全'),('strong_then_deep','前60日强势且当前回撤≥1ADR'),
                          ('strong_pullback_today','强势后回调与当天点火同时成立')):
            lines.append(f"| {label} | {title} | {fraction(groups['his'][key],groups['his']['n'])} | {fraction(groups['candidate'][key],groups['candidate']['n'])} |")
    lines += ['', '这里形态比例按全部样本给下界描述；前60日历史不足且没见过事件仍未算强势。它测的是“当前仍在旧高下方”，不是还原买入前盘中低点，爆发日当收超过旧高可能掩盖当天先回调再买。','',
        '| 记录 | 代码/日 | 最近强势间隔 | 20日回撤/ADR | 当日涨幅/ADR | 距EMA10/ADR | 距EMA21/ADR | 当天大涨/新高/RS前列 |','|---|---|---:|---:|---:|---:|---:|---|']
    for r in result['buy_events']:
        lines.append(f"| {r['id']} | {r['code']} {r['day']} | {fmt(r['lag_any'])} | {fmt(r['drawdown20_adr'])} | {fmt(r['day_gain_adr'])} | {fmt(r['ema10_distance_adr'])} | {fmt(r['ema21_distance_adr'])} | {fmt(r['gain_today'])}/{fmt(r['high_today'])}/{fmt(r['rs_today'])} |")
    lines += ['', '## 7. 我们的池有没有挡住他','',
        'v5没有“强势入池等回调”的持久花名册，只有IE47每夜点名后的5日观察，触发是过前高而非回调。以下按当天收盘处理之前的可用观察状态计：触发日仍在池，此后首次过前高消耗。花名册列是R023候选实现的独立对照，入池年龄为本次连续满足其条件的交易日数。池内排名按同日IE47分数诊断，不能冒充v5跨日订单的实际优先级。', '',
        '| 组/记录 | 代码/日 | 基本资格 | 前夜过IE四门 | v5观察/年龄/池内名次/池长 | R023花名册/年龄/名次/池长 | 可见的拒绝/差额（可多条） |','|---|---|---|---|---|---|---|']
    for group,key in (('买入','pool_buys'),('段首','pool_legs')):
        for r in result[key]:
            reasons = '；'.join(f"{x['condition']}"+(f"（值{fmt(x['value'])}，门槛{fmt(x['cutoff'])}，差{fmt(x['gap'])}）" if x['value'] is not None else '') for x in r['reasons'])
            gaps = '；'.join(f"{n}差{fmt(x['shortfall'])}" for n,x in r['roster_gaps'].items() if x['shortfall'] is not None and x['shortfall']>0)
            lines.append(f"| {group}/{r['id']} | {r['code']} {r['day']} | {r['basic']} | {r['prior_ie_kept']} | {r['watch5']}/{fmt(r['watch_age'])}/{fmt(r['watch_score_rank'])}/{r['watch_size']} | {r['roster']}/{fmt(r['roster_age'])}/{fmt(r['roster_score_rank'])}/{r['roster_size']} | {reasons}；花名册：{gaps or '无数值短缺'} |")
    persistent = result['persistent_l4']
    lines += ['', f"持续观察60日按已保存L4账户的点名及实际执行续期回读，33笔买入当日有 {sum(r['active'] for r in persistent)}/33 在其观察寿命内；这是依赖既有账户路径的描述，不作为下面跨年新名单的候选条件。逐笔年龄在result.json的persistent_l4。", '',
        '## 8. 横截面与观察池：两折、同分数、同名额','',
        '分数在计算前固定：12维等权平均标准化绝对中心距离，越低越先。中心取拟合年本人(P25+P75)/2，尺度取其IQR；价格、成交额取log，缺维距离固定5；IQR=0用预登记回退。12维及各折中心/尺度见PLAN与JSON。没有使用冻结IE47综合分、票名、日期、收益、段表训练新评分。B0的既有IE47池本身是两年拟合的历史系统，因此其结果只作现行系统对照，不能把它称为无泄漏新模型。', '',
        '| 方法 | 候选限制（基础资格都相同） |','|---|---|',
        '| A | 当天基本横截面，所有量当天可算；没有跨日成员状态 |',
        '| B0_watch5 | v5的5日观察状态，先池内再按同一中心距离排序 |',
        '| B1_roster | R023精确实现的历史花名册，再按同一中心距离排序 |',
        '| B2_preference_pool | 前60日有强势事件；最近间隔落在拟合年P25/P75向外取整内；当前20日回撤/ADR落在拟合年P25–P75内 |',
        '| B0/B1_native_trigger | 上述池再加其实际原生触发，作为敏感度，不替换主比较 |', '',
        'A也允许用当日可算的均线、近高与收益等历史汇总量；“横截面”不是只准看今日一根K线。B2增加的是事先强势事件和成员资格筛除，不能将其过滤结果当账户获利证明。', '',
        '**结构辨析（本任务第7条的核心）**：B1的源码是逐日滚动布尔条件：过去10–250日端点中存在精确60日涨幅≥150%，且前夜ADR≥4%、20日成交额≥5000万。它没有入池后成员记忆、冷却、持仓或账户续期输入。因此“当天横截面直接算这三个条件＋同分数”的名单，与B1逐日完全等价，无须再拟合/再检验。第8节B1的全部数字也就是这张无状态名单的数字，不能据此证明持久观察流程不可删除。', '',
        '固定12维A没有历史爆发这一维；B1胜过A同时改变了可用条件，不能把这次差异归因给“池状态”。B0才有真正点名/消耗的跨日状态，但它的两折优势不稳定。本次可确认的是历史爆发条件补上了这版A的缺项；“把所有可调量的本人区间纳入纯横截面”尚未检验，不能声称已经做完或已经失败。候选C1据此只写下一版草案，不复用这两年结果再选参数。','',
        '| 拟合→检验 | 拟合本人n | 基本资格上限（买入/首买） | B2间隔界 | B2回撤/ADR界 |','|---|---:|---|---|---|']
    for fold,data in recognition.items():
        p=data['pool_bands']
        lines.append(f"| {fold} | {data['train_n']} | {data['eligibility']['buys']}/{data['test_n']}；{data['eligibility']['legs']}/"+
                     str(data['methods']['A']['summary']['3']['leg_total'])+f" | {p['lag_integer']}，拟合n={p['lag']['n']} | {fmt(p['depth']['p25'])}–{fmt(p['depth']['p75'])}，n={p['depth']['n']} |")
    lines += ['', '| 折 | 方法 | K | 买入命中 | 28段首买命中 | 全部日公开纯度 | 本人买入日公开纯度 | 实际名单长度分布 |','|---|---|---:|---|---|---|---|---|']
    for fold,data in recognition.items():
        for name,item in data['methods'].items():
            for k,s in item['summary'].items():
                lines.append(f"| {fold} | {name} | {k} | {fraction(s['hits'],s['total'])} | {fraction(s['leg_hits'],s['leg_total'])} | {fraction(s['known_hits'],s['slots'])} | {fraction(s['known_hits'],s['active_slots'])} | {cell(s['list_length'])} |")
    lines += ['', '### 唯一窗口交易与全部34笔的上下界','',
        'CLSK（I13）可能在2024-06-01至06-28的任一交易日买入。下界要求所有可能日期都入选，上界只需其中一天入选；不挑最有利日期参加训练，不和33笔精确/图表日样本混报一个精确数。以下合并两折对各自检验年的命中，只是内部交叉描述。', '',
        '| 方法 | K | 33笔日级命中合计 | CLSK可能命中日/窗口交易日 | 全部34笔命中下界–上界 |', '|---|---:|---|---|---|']
    for name in recognition['2025->2024']['methods']:
        for k in ('3','5','10'):
            count=sum(d['methods'][name]['summary'][k]['hits'] for d in recognition.values())
            bound=result['window_sensitivity'][0]['recognition_bounds'][name][k]
            lines.append(f"| {name} | {k} | {count}/33 | {len(bound['hit_dates'])}/{bound['possible_dates']} | {count+bound['lower']}/34–{count+bound['upper']}/34 |")
    lines += ['', '全部交易日都出名单（没有本人买入的日子也计纯度分母），因此低纯度不等于假信号比例；公开台账没有记录的真实交易不能识别。每日原始候选长度与前10名单、距离在JSON，下面给长度分布。','',
        '| 折 | 方法 | 每日候选长度分布 |','|---|---|---|']
    for fold,data in recognition.items():
        for name,item in data['methods'].items():
            lines.append(f"| {fold} | {name} | {cell(item['candidate_length'])} |")
    lines += ['', '| 折/K | 池 | A独有买入 | 池独有买入 | A独有首买 | 池独有首买 |','|---|---|---|---|---|---|']
    for fold,data in recognition.items():
        for k in ('3','5','10'):
            a=data['methods']['A']['summary'][k]
            for name in ('B0_watch5','B1_roster','B2_preference_pool'):
                b=data['methods'][name]['summary'][k]
                diffs=[sorted(set(a[key])-set(b[key])) for key in ('hit_ids','leg_hit_ids')]
                reverse=[sorted(set(b[key])-set(a[key])) for key in ('hit_ids','leg_hit_ids')]
                lines.append(f"| {fold}/{k} | {name} | {', '.join(diffs[0]) or '—'} | {', '.join(reverse[0]) or '—'} | {', '.join(diffs[1]) or '—'} | {', '.join(reverse[1]) or '—'} |")
    lines += ['', '**明确判断：'+conclusion+'**', '',
        '| 池 | 6组折×K中池至少一项召回领先 | A至少一项召回领先 | A是否所有组两项均不差 |',
        '|---|---:|---:|---|']
    for r in pool_verdicts:
        lines.append(f"| {r['name']} | {r['b_win_cells']} | {r['a_win_cells']} | {r['a_dominates']} |")
    lines += ['',
        '即使某个池领先，若认票绝对水平仍低，也不能推出“池已经足够”；若A不差于某个池，就建议删除该池的硬筛除，保留历史强势作为可测特征。两折和K的全部结果照报，不选最好一格作结论。','',
        '## 9. 候选草案（只写，不跑）','',
        '| 候选 | 改哪些项 | 本人分布出处 | 预计影响 |','|---|---|---|---|']
    def ref(name,offset=0):
        return next(r['id'] for r in result['distributions'] if r['name']==name and r['offset']==offset)
    stop_band=result['execution']['table']['stop_pct']['his']
    stop_lo=math.floor(stop_band['p25']*2)/2
    stop_hi=math.ceil(stop_band['p75']*2)/2
    history_band=by_id[ref('best_prior60_gain_pct')]['his']
    lines += [f"| C1 纯横截面＋本人区间 | 删除跨日成员硬筛；在固定12维之外补历史60日爆发幅度的中心距离，描述P25–P75={fmt(history_band['p25'])}%–{fmt(history_band['p75'])}%（n={history_band['n']}）；未来检验仍只能从训练段取界，不直接用全样本界。此13维草案未跑 | {', '.join(ref(n) for n in SCORE_FIELDS)}；{ref('best_prior60_gain_pct')}及前夜{ref('best_prior60_gain_pct',-1)} | 点名、同日名额竞争 |",
        f"| C2 强势观察池回调＋本人区间 | 只按第8节B2训练年事件间隔与回撤区间入选，再用原12维同分数；阈值来自P25/P75，不收益择优；本次无增益，不推荐该硬筛 | {ref('drawdown20_adr')}；第6节lag_any；第8节两折界值 | 点名、观察寿命与回调触发 |",
        f"| C3 区间化IE47前端 | 保留冻结因子供审计，未来候选改各原值距本人中心越近越先；硬门改为本人中央区间外才降优先级，绝不在本次改冻结IE47 | {', '.join(ref(n,-1) for n in IE.INDICATORS)}；第4节门控裁切 | 点名，不承诺执行覆盖 |",
        f"| C4 窄止损与定仓草案 | stop_pct的P25–P75={fmt(stop_band['p25'])}%–{fmt(stop_band['p75'])}%，向外取0.5pp得{stop_lo}%–{stop_hi}%；关闭两倍宽度定仓需另预登记；不从原话补仓位分布 | 第3节执行stop_pct（n={stop_band['n']}）/stop_adr；{ref('adr_prior_pct')} | 仓位/止损；台账不够，不能据此定持有参数 |", '',
        'C3对应原值区间直接如下，不再从本次认票数挑门槛；它只是今后预登记的素材，未改写IE47导出表。', '',
        '| 因子（前收） | 分布行 | 本人P25–P75 | n |', '|---|---|---|---:|']
    for n in IE.INDICATORS:
        r=by_id[ref(n,-1)]
        lines.append(f"| {n} | {r['id']} | {fmt(r['his']['p25'])}–{fmt(r['his']['p75'])} | {r['his']['n']} |")
    lines += ['', '四项都是未验证策略草案。原12维A及C2的无账户认票测量已列出；补历史维度的C1没有运行。本人持有/仓位缺完整字段，暂不草拟“最匹配”持有天数、换仓及分批卖参数。采用哪种结构必须结合第8节完整两折，不能拿C3作继续调IE47收益的授权。', '',
        '## 10. 复算、验证与边界','',
        '输入SHA256、冻结点名逐日重建核对在manifest.json：502个有下一交易日的夜晚全部一致，唯一差异是末日2025-12-31冻结名单按边界清空，不影响选择期内买入。逐行分布、命中身份、每日名单在result.json，所有Rules参数在parameters.json。首次计算在此末夜核对断言停止，复用已完整生成的逐股中间数组后重建门控/状态并核对；重新抽取7个代码全序列及21个截断前缀验证均值与因果性。派生数组只在audit_work（不提交）；源缓存与原始台账只读。', '',
        '```bash',
        'systemd-run --scope -p MemoryMax=850M -q env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.pref_bands build',
        'systemd-run --scope -p MemoryMax=850M -q env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.pref_bands analyse',
        'env OPENBLAS_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.pref_bands render',
        'env OPENBLAS_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.pref_bands check',
        '```','',
        f"峰值RSS：特征生成 {fmt(read(OUT/'manifest.json')['peak_rss_mib'])} MiB；统计/两折 {fmt(result['peak_rss_mib'])} MiB。systemd scope限定850 MiB；单进程，BLAS单线程；没有构造股票N×N矩阵。",'',
        '验证结果见VERIFICATION.json；仓库测试见TESTS_CN.md。未修改rflow账本、v5、计分v4、IE47、原报告或任何冻结输入。','',
        '## 收尾日志','',
        '他的样本为34笔选择期多头，33笔有日级锚点，另列28段首买；最大的三项错位为'+ '、'.join(r['id']+' '+r['name'] for r in top[:3])+'。',
        f"IE47前夜分数在原四门过滤池中的本人中位分位为{fmt(prior_kept['his']['p50'])}%（n={prior_kept['his']['n']}），当收基本横截面为{fmt(score_row['his']['p50'])}%（n={score_row['his']['n']}）。",
        '观察池对照：'+conclusion.replace('。','；').rstrip('；')+'。',
        f"v5前五维联合重合为{fraction(overlap['v5']['inside'],overlap['v5']['total'])}，本人为{fraction(overlap['his']['inside'],overlap['his']['total'])}。",
        '候选只写纯横截面、强势后回调池、区间化前端及窄止损定仓四份草案，没有运行策略。']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')


def verify():
    result, manifest = read(OUT/'result.json'), read(OUT/'manifest.json')
    assert manifest['inputs'] == source_manifest(), 'Frozen input mutation'
    assert not manifest['selection_replay']['pick_mismatches']
    # Behaviour checks: middle preference wins, last event excludes today, ties have midranks.
    x=np.ones((3,len(SCORE_FIELDS)))
    x[:,0]=[1,5,9]
    centre=np.ones(len(SCORE_FIELDS)); centre[0]=5
    centre=transform(centre,SCORE_FIELDS)
    scores=distances(x,centre,np.ones(len(SCORE_FIELDS)))
    assert scores[1] < scores[0] and scores[1] < scores[2]
    assert np.allclose(prior_lag([False,True,False,True])[2:], [1,2])
    assert math.isnan(prior_lag([False,True])[1])
    assert np.allclose(percentiles(np.array([1,2,2,3]),np.array([1,2,3])),[0,50,100])
    snapshot,panel=load_inputs()
    features=np.load(WORK/'features.npy',mmap_mode='r')
    days=list(map(str,panel['days']))
    codes=list(map(str,panel['codes']))
    ipo_day,ipo_column=days.index('2025-07-01'),codes.index('US.CRCL')
    assert np.isnan(features[ipo_day,ipo_column,[FI[n] for n in ('gain_today','high_today','rs_today')]]).all()
    causal_checks=[]
    for code in ('US.COIN','US.AMC','US.CRCL','US.IONQ','US.SMCI','US.AMD','US.TSLA'):
        j=codes.index(code)
        arrays={k:np.asarray(panel[f][:,j],float) for k,f in
                (('o','open'),('h','high'),('l','low'),('c','close'),('v','volume'),('t','turnover'),('raw_c','raw_close'))}
        arrays['days']=days
        full=stock_features(arrays,np.asarray(snapshot['qqq'],float))
        for name,expected in full.items():
            assert np.allclose(features[:,j,FI[name]],expected,atol=2e-4,rtol=2e-6,equal_nan=True),(code,name)
        for cut in (275,500,650):
            prefix={k:v[:cut+1] for k,v in arrays.items()}
            truncated=stock_features(prefix,np.asarray(snapshot['qqq'][:cut+1],float))
            for name in full:
                assert np.allclose(full[name][:cut+1],truncated[name],atol=1e-9,rtol=1e-9,equal_nan=True),(code,name,cut)
            causal_checks.append(dict(code=code,cut=days[cut]))
        release(features,*panel.values())
    # This existing "roster" is a rolling cross-section, with no member state or account input.
    # Rebuild it through the real R023 implementation in bounded blocks.
    from studies.martin_luk import rflow_lifecycle
    roster_checked=0
    for start in range(0,len(codes),64):
        sl=slice(start,start+64)
        h,l=(np.asarray(panel[n][:,sl],float) for n in ('high','low'))
        adr=np.column_stack([SI.roll(h[:,j]/l[:,j]-1,20)*100 for j in range(h.shape[1])])
        block=dict(close=panel['close'][:,sl],adr=adr,_stage_panel={'turnover':panel['turnover'][:,sl]})
        rebuilt=rflow_lifecycle.roster(block)
        assert np.array_equal(rebuilt,features[:,sl,FI['roster']]==1),start
        roster_checked+=rebuilt.size
        release(features,*panel.values())
    for row in result['distributions']:
        for group in ('his','candidate','v5','legs','leg_candidate'):
            s=row[group]
            assert s['n'] <= s['total']
            if s['n']:
                assert [s[f'p{n}'] for n in QUANTILES] == sorted(s[f'p{n}'] for n in QUANTILES)
        o=row['overlap']
        assert 0 <= o['his'] <= o['his_n'] <= o['his_total']
        assert 0 <= o['v5'] <= o['v5_n'] <= o['v5_total']
    for fold,data in result['recognition'].items():
        train,test=fold.split('->')
        targets=[r for r in result['target_buys'] if r['day'].startswith(test)]
        legs=[r for r in result['targets_legs'] if r['day'].startswith(test)]
        for name,item in data['methods'].items():
            selected={r['day']:r['top10'] for r in item['days']}
            assert all(d.startswith(test) for d in selected)
            for k,s in item['summary'].items():
                k=int(k)
                hits=[r['id'] for r in targets if r['code'] in selected[r['day']][:k]]
                firsts=[r['id'] for r in legs if r['code'] in selected[r['day']][:k]]
                assert hits == s['hit_ids'] and firsts == s['leg_hit_ids']
                assert len(hits) == s['hits'] and len(firsts) == s['leg_hits']
                assert s['total']==len(targets) and s['leg_total']==len(legs)
                assert s['slots']==sum(min(k,len(v)) for v in selected.values())
                assert 'I28' not in hits
    previous_path=WORK/'result-before-validity.json'
    recognition_unchanged=None
    if previous_path.exists():
        previous=read(previous_path)
        assert previous['recognition']==result['recognition'],'Missingness fix changed recognition'
        recognition_unchanged=True
    write('VERIFICATION.json',dict(passed=True, checks=[
        'source hashes unchanged', 'all frozen nightly IE47 picks reproduced',
        'centre preference selects middle rather than maximum', 'events strictly before buy day',
        'tie midranks', 'all quantile/overlap denominators', 'all two-fold hits rejoined from daily lists',
        'out-of-universe ETF remains a miss', 'no portfolio replay and selection-only input guard'],
        stock_prefix_checks=causal_checks,
        stateless_roster_cells_checked=roster_checked,
        ipo_missing_events_stay_unknown=True, recognition_unchanged_after_missingness_fix=recognition_unchanged,
        script_sha256=sha(Path(__file__)), report_sha256=sha(OUT/'REPORT_CN.md'),
        result_sha256=sha(OUT/'result.json')))
    print('Preference audit checks passed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('build','analyse','render','check'))
    parser.add_argument('--reuse-features',action='store_true',help='Reuse only the completed per-stock scratch stage')
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(OUT).free < 2*1024**3:
        raise RuntimeError('Disk free space below 2 GiB')
    guard()
    if args.command in ('build','analyse'):
        WORK.mkdir(exist_ok=True)
        ledger_rows()
        snapshot, panel = load_inputs()
        if args.command == 'build':
            before = source_manifest()
            if args.reuse_features:
                cached=read(OUT/'manifest.json')
                assert cached['inputs']==before and cached['fields']==list(FIELDS),'Scratch inputs changed; run a full build'
            features, checks = generate(snapshot,panel,reuse=args.reuse_features)
            assert before == source_manifest(), 'Source files changed'
            write('manifest.json', dict(inputs=before, fields=FIELDS, selection_replay=checks,
                  shape=list(features.shape), selection_end='2025-12-31', peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
        else:
            manifest = read(OUT/'manifest.json')
            assert manifest['inputs'] == source_manifest()
            assert manifest['fields'] == list(FIELDS)
            features = np.load(WORK/'features.npy', mmap_mode='r')
            result = analyse(snapshot,panel,features)
            assert manifest['inputs'] == source_manifest()
            result['peak_rss_mib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
            write('result.json',result)
    elif args.command == 'render':
        render(read(OUT/'result.json'))
    else:
        verify()


if __name__ == '__main__':
    main()
