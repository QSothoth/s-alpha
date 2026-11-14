"""Causal preference-band selection; fitted constants are supplied by the plan."""
import hashlib
import json
import math
from pathlib import Path

import numpy as np

from studies.martin_luk import ie47_e1 as IE
from studies.trader_replication import standard_indicators as SI

SCORE_FIELDS = ('day_gain_adr', 'perf5_pct', 'perf21_pct', 'ema10_distance_adr',
                'ema21_distance_adr', 'from_high252_pct', 'drawdown20_adr', 'rvol20',
                'dollar_vol20_M', 'price', 'adr20_pct', 'weekly_rsi14', 'best_prior60_gain_pct')
GATE_FIELDS = ('h4_history', 'adr20_pct', 'option_volume', 'low20_lift')
FIELDS = tuple(dict.fromkeys(SCORE_FIELDS + IE.INDICATORS + GATE_FIELDS +
                            ('basic', 'ie_scope', 'lag_any', 'gain_today', 'high_today',
                             'adr_complete', 'money_complete')))
FI = {name: i for i, name in enumerate(FIELDS)}
LOG_FIELDS = {'dollar_vol20_M', 'price'}
MODES = ('cross_section', 'ie47_bands', 'roster_bands', 'pullback_pool')


def transform(values, names):
    values = np.asarray(values, float).copy()
    for i, name in enumerate(names):
        if name in LOG_FIELDS:
            with np.errstate(all='ignore'):
                values[..., i] = np.where(values[..., i] > 0, np.log(values[..., i]), np.nan)
    return values


def fit_rows(rows, years, names):
    values = transform([r['values'] for r in rows if r['year'] in years and r['precision'] != 'window'], names)
    model = dict(names=list(names), centre=[], scale=[], low=[], high=[], n=[])
    for column in values.T:
        valid = column[np.isfinite(column)]
        if not len(valid):
            raise ValueError('no observed training feature')
        p10, lo, med, hi, p90 = np.percentile(valid, [10, 25, 50, 75, 90])
        for key, value in [('centre', (lo+hi)/2), ('scale', hi-lo if hi > lo else max(p90-p10, abs(med)*.01, 1e-6)),
                           ('low', lo), ('high', hi), ('n', len(valid))]:
            model[key].append(float(value))
    return model


def training_years(test_year, fit):
    if fit == 'crossfit':
        return ['2025' if test_year == '2024' else '2024']
    if fit == 'full':
        return ['2024', '2025']
    raise ValueError('unknown fit mode')


def distance(values, model):
    x = transform(values, model['names'])
    return np.where(np.isfinite(x), abs(x-model['centre'])/model['scale'], 5.).mean(axis=-1)


def outside_distance(values, model):
    x = transform(values, model['names'])
    delta = np.maximum(np.asarray(model['low'])-x, np.maximum(x-model['high'], 0))
    return np.where(np.isfinite(x), delta/model['scale'], 5.).mean(axis=-1)


def stock_features(panel, j, qqq):
    arrays = {k: np.asarray(panel[name][:, j], float) for k, name in
              (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'), ('v', 'volume'), ('t', 'turnover'))}
    arrays['days'] = list(map(str, panel['days']))
    names = tuple(dict.fromkeys(IE.INDICATORS + ('perf1_pct', 'perf21_pct', 'from_high252_pct',
                                              'rvol20', 'dollar_vol20_M', 'adr20_pct')))
    values = SI.per_stock(arrays, qqq, names=names)
    close, high, low = (arrays[k] for k in ('c', 'h', 'l'))
    adr = SI.roll(SI.divide(high, low)-1, 20)*100
    prior_adr = SI.lag(adr)
    values['adr_complete'] = adr
    values['money_complete'] = SI.roll(arrays['t'], 20)/1e6
    values.update(price=np.asarray(panel['raw_close'][:, j], float),
                  day_gain_adr=SI.divide(values['perf1_pct'], prior_adr),
                  ema10_distance_adr=SI.divide((SI.divide(close, SI.ema(close, 10))-1)*100, prior_adr),
                  ema21_distance_adr=SI.divide((SI.divide(close, SI.ema(close, 21))-1)*100, prior_adr),
                  drawdown20_adr=SI.divide((SI.divide(SI.lag(SI.roll(high, 20, 'max')), close)-1)*100, prior_adr),
                  low20_lift=SI.divide(close, SI.roll(close, 20, 'min'))-1)
    returns = (SI.divide(close, SI.lag(close, 60))-1)*100
    best = np.full(len(close), np.nan)
    for d in range(10, len(close)):
        window = returns[max(0, d-250):d-9]
        if np.isfinite(window).any():
            best[d] = np.nanmax(window)
    values['best_prior60_gain_pct'] = best
    values['basic'] = ((values['price'] >= 2) & (values['money_complete'] >= 10)
                       & np.isfinite(close+high+low+arrays['o']+arrays['v']) & (low > 0) & (arrays['v'] > 0))
    values['gain_today'] = values['day_gain_adr'] >= 1
    values['high_today'] = close > SI.lag(SI.roll(close, 50, 'max'))
    return values


def event_ages(events):
    """At each completed night, age on the following entry day includes tonight's event."""
    last = np.full(events.shape[1], -1, int)
    ages = np.full(events.shape, np.nan, np.float32)
    for d, flags in enumerate(events):
        last[flags] = d
        ages[d] = np.where(last >= 0, d+1-last, np.nan)
    return ages


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def features(snapshot, work, option_path, option_sha):
    """One bounded feature cube per round, built from the frozen daily inputs only."""
    from studies import trader_data as TD
    work = Path(work)
    source = Path(snapshot['panel'])
    identity = dict(panel=str(source), end=snapshot['end'], code=sha(__file__), options=option_sha)
    path, pin = work/'band-features.npy', work/'band-features.json'
    if path.exists():
        saved = json.loads(pin.read_text())
        if saved['identity'] != identity or sha(path) != saved['sha256']:
            raise ValueError('band feature cache changed')
        return np.load(path, mmap_mode='r')
    if sha(option_path) != option_sha:
        raise ValueError('pinned selection-only option input changed')
    panel = {name: np.load(source/f'{name}.npy', mmap_mode='r') for name in
             ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover', 'raw_close')}
    stop = len(snapshot['calendar'])
    panel = {k: v if k == 'codes' else v[:stop] for k, v in panel.items()}
    if list(map(str, panel['days'])) != snapshot['calendar']:
        raise ValueError('band calendar differs')
    shape = panel['close'].shape
    cube = np.lib.format.open_memmap(path, mode='w+', dtype='float32', shape=(*shape, len(FIELDS)))
    cube[:] = np.nan
    qqq = np.asarray(snapshot['qqq'], float)
    import mmap
    for j in range(shape[1]):
        values = stock_features(panel, j, qqq)
        for name in FIELDS:
            if name in values:
                cube[:, j, FI[name]] = values[name]
        if j % 256 == 0:
            cube.flush()
            cube._mmap.madvise(mmap.MADV_DONTNEED)
            print(f'band features {j}/{shape[1]}', flush=True)
    cube.flush()
    cube._mmap.madvise(mmap.MADV_DONTNEED)
    h4 = IE.history_panel(panel, TD.FolderDataset(snapshot['daily_support'], 'us'))
    option = np.load(option_path, mmap_mode='r')
    if option.shape[0] < stop or option.shape[1] != shape[1]:
        raise ValueError('band option dimensions differ')
    last = np.full(shape[1], -1, int)
    for t in range(stop):
        row = cube[t]
        row[:, FI['h4_history']] = h4[t]
        row[:, FI['option_volume']] = option[t]
        a, b = IE.completed_week(snapshot['calendar'], t)
        scope = np.zeros(shape[1], bool)
        if b is not None and b >= 21:
            with np.errstate(all='ignore'):
                money = panel['close'][b].astype(float)*panel['volume'][a:b+1].astype(float).sum(0)
                gain = panel['close'][b].astype(float)/panel['close'][b-21].astype(float)-1
            scope = (money > 3e8) & np.isfinite(gain) & np.isfinite(panel['close'][t]) & (panel['close'][t] > 0)
        row[:, FI['ie_scope']] = scope
        basic = row[:, FI['basic']] == 1
        rs = row[:, FI['perf21_pct']]
        valid = np.sort(rs[basic & np.isfinite(rs)])
        rank = (np.searchsorted(valid, rs, 'left')+np.searchsorted(valid, rs, 'right')-1)/2/max(1, len(valid)-1)
        event = (row[:, FI['gain_today']] == 1) | (row[:, FI['high_today']] == 1) | (basic & (rank >= .9) & np.isfinite(rs))
        last[event] = t
        row[:, FI['lag_any']] = np.where(last >= 0, t+1-last, np.nan)
        if t % 32 == 0:
            cube.flush()
            cube._mmap.madvise(mmap.MADV_DONTNEED)
    cube.flush()
    del cube, h4, option
    pin.write_text(json.dumps(dict(identity=identity, sha256=sha(path)))+'\n')
    return np.load(path, mmap_mode='r')


def rank_night(row, codes, model, mode, pool, k=10, gate_model=None, profile=None, regime=0):
    mask = row[:, FI['basic']] == 1
    if mode == 'roster_bands':
        mask &= ((row[:, FI['best_prior60_gain_pct']] >= 150) & (row[:, FI['adr_complete']] >= 4)
                 & (row[:, FI['money_complete']] >= 50))
    if mode == 'pullback_pool':
        lag, depth = row[:, FI['lag_any']], row[:, FI['drawdown20_adr']]
        mask &= ((lag >= pool['lag'][0]) & (lag <= min(60, pool['lag'][1]))
                 & (depth >= pool['depth'][0]) & (depth <= pool['depth'][1]))
    indices = np.flatnonzero(mask)
    loss = distance(row[indices][:, [FI[n] for n in model['names']]], model)
    if mode == 'ie47_bands':
        indices = indices[row[indices, FI['ie_scope']] == 1]
        x = transform(row[indices][:, [FI[n] for n in model['names']]], model['names'])
        terms = np.where(np.isfinite(x), abs(x-model['centre'])/model['scale'], 5.)
        weights = np.zeros(len(model['names']))
        for part in ('shared', 'up' if regime == 0 else 'pullback' if regime == 1 else ''):
            for item in profile['tables'].get(part, []):
                weights[model['names'].index(item['name'])] += item['weight']
        loss = (terms*weights).sum(1)/weights.sum()
        penalty = outside_distance(row[indices][:, [FI[n] for n in GATE_FIELDS]], gate_model)
        order = sorted(range(len(indices)), key=lambda i: (penalty[i], loss[i], codes[indices[i]]))
    else:
        order = sorted(range(len(indices)), key=lambda i: (loss[i], codes[indices[i]]))
    return [int(indices[i]) for i in order[:k]]


def select(cube, days, codes, fitted, mode, fit, profile):
    picks, recent = {}, []
    regimes = fitted['regimes']
    for t in range(len(days)-1):
        entry_year = days[t+1][:4]
        if entry_year not in ('2024', '2025'):
            continue
        model = fitted[fit][entry_year]
        row = np.asarray(cube[t]).copy()
        if mode == 'ie47_bands':
            held = set().union(*recent) if recent else set()
            for j, code in enumerate(codes):
                if code in held:
                    row[j, FI['basic']] = 0
        chosen = rank_night(row, codes, model['ie' if mode == 'ie47_bands' else 'score'], mode,
                            model['pool'], gate_model=model['gates'], profile=profile, regime=regimes[t])
        picks[str(t)] = [codes[j] for j in chosen]
        if mode == 'ie47_bands':
            recent.append(set(picks[str(t)]))
            recent = recent[-profile['cooldown']:]
    return picks


def narrow_book(book, band):
    if band is None:
        return book
    lo, hi = band
    return [[e[:4] + (e[3]*(1-min(hi, max(lo, (e[3]-e[4])/e[3]))),) + e[5:]
             if e[2] > 0 else e for e in row] for row in book]


def entry_book(A, picks, base, mode, stop_band=None):
    from studies.martin_luk import e15_research as E15, wf02_joint
    if mode == 'ie47_bands':
        book, _, _, metadata = wf02_joint.build(A, picks, base)
    else:
        book = IE.entry_book(A, picks, **dict(IE.E6['E6c'], observe=1))[0]
        book, metadata = E15.P.retry_book(A, book, {}, E15.SPECS['C062'])
        book = [[tuple(e[:7])+(None, .30)+tuple(e[9:]) for e in row] for row in book]
    return narrow_book(book, stop_band), metadata
