"""R038 independent vector arithmetic and independently enumerated retry dates."""
from dataclasses import asdict
import argparse
import math
import resource
import warnings

import numpy as np

from studies.martin_luk.flow import r038_ladder as D, r035_values as V, r036_check as C

P, R, OUT = D.P, D.R, D.OUT


def amounts(A, account, rules, legs):
    """Event vectors per trade, rather than the primary daily-trade generator."""
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    di, ci = {v: i for i, v in enumerate(days)}, {v: i for i, v in enumerate(codes)}
    result = {g['key']: dict.fromkeys(P.YEARS, 0.) for g in legs}
    for trade in account['trades']:
        if trade['side'] < 0:
            continue
        lo, hi = di[trade['entry']], di[trade['exit']] + 1
        delta, cash = np.zeros(hi - lo), np.zeros(hi - lo)
        for e in trade['executions']:
            if e['action'] == 'end':
                continue
            buy = e['action'] in ('entry', 'add')
            k = di[e['time']] - lo
            delta[k] += e['shares'] * (1 if buy else -1)
            cash[k] += ((-1 if buy else 1) - rules['buy_cost' if buy else 'sell_cost']) * e['shares'] * e['price']
        shares = np.cumsum(delta)
        shares[np.abs(shares) < 1e-10] = 0.
        marked = np.cumsum(cash) + shares * A['close'][lo:hi, ci[trade['code']]]
        changes = np.diff(np.r_[0., marked])
        for g in legs:
            if g['code'] != trade['code']:
                continue
            for d in range(max(g['first'], lo), min(g['peak'] + 1, hi)):
                result[g['key']][days[d][:4]] += float(changes[d - lo])
    return result


def numbers():
    A, snap, cfg, pins = D.setup()
    B = P.with_etf(A)
    diagnosis = R.P.read(OUT / 'diagnosis.json')
    cases = [(key, row, OUT / f'work/ladder-{key}.json', B)
             for key, row in diagnosis['cases'].items() if key != '4']
    cases.append(('4', diagnosis['cases']['4'], D.BASE / 'work/D25-L2.8-level0.json', B))
    if (OUT / 'execution.json').exists():
        cases += [(f'{name}-{lev}-{level}', row, OUT / f'work/{name}-{lev}-level{level}.json', B if level == '0' else A)
                  for name, profiles in R.P.read(OUT / 'execution.json').items()
                  for lev, levels in profiles.items() for level, row in levels.items()]
    checked = {}
    for key, row, path, market in cases:
        saved = R.P.read(path)
        account, rules = saved['account'], saved['rules']
        with warnings.catch_warnings(), np.errstate(all='ignore'):
            warnings.simplefilter('ignore', RuntimeWarning)
            value = V.measure(market, account, rules, snap['legs'], cfg)
        value['score'], value['score_annual'] = C.score(account, value, snap['legs'], cfg)
        C.close(value['score'], row['score']['score'])
        for year in P.YEARS:
            C.close(value['score_annual'][year]['score'], row['score']['annual'][year]['score'])
            for part, score in value['score_annual'][year]['parts'].items():
                C.close(score, row['score']['annual'][year]['parts'][part]['score'])
            for part in ('inside', 'outside', 'return'):
                C.close(value['annual'][year][part], row['attribution'][year][part])
        for leg in row['layers']['segments']:
            C.close(value['captures'][leg['key']]['capture'], leg['capture'])
        checked[key] = dict(score=value['score'], annual=value['score_annual'], captures=value['captures'])
    pairs = [R.P.read(D.BASE / f'work/{name}.json') for name in ('complete-post9-L2.8', 'D25-L2.8-level0')]
    values = [amounts(B, q['account'], q['rules'], snap['legs']) for q in pairs]
    for gap in diagnosis['segment_gaps']:
        key = gap['key']
        for year in P.YEARS:
            C.close(values[0][key][year], gap['upper_amount'][year])
            C.close(values[1][key][year], gap['d25_amount'][year])
            C.close(values[0][key][year] - values[1][key][year], gap['amount_gap'][year])
        C.close(checked['0']['captures'][key]['capture'] - checked['4']['captures'][key]['capture'], gap['capture_gap'])
    P.write('independent_values.json', dict(cases=checked, segment_amounts=values, frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))
    print('independent values', len(checked), 'accounts; 28 segment differences passed', flush=True)


def retry_dates():
    from studies.martin_luk import rflow_likelihood as likelihood
    A, snap, cfg, pins = D.setup()
    diagnosis = R.P.read(OUT / 'diagnosis.json')
    ac = R.P.read(D.BASE / 'work/D25-L2.8-level0.json')['account']
    days = list(map(str, A['days']))
    picks = R.P.read(P.FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
    cube = np.load(P.FLOW / 'rounds/R028/work/likelihood-features.npy', mmap_mode='r')
    expected = []
    for g in snap['legs']:
        j = list(map(str, A['codes'])).index(g['code'])
        own = [t for t in ac['trades'] if t['side'] > 0 and t['code'] == g['code']]
        exits = sorted(t['exit'] for t in own if g['first_date'] <= t['exit'] < g['peak_date']
                       and t['why'] in ('stop', 'gap_stop', 'close_stop', 'trail'))
        pdh = A['close'][1:, j] > A['high'][:-1, j]
        e9 = (A['low'][:, j] <= A['e9'][:, j]) & (A['close'][:, j] > A['e9'][:, j])
        e21 = (A['low'][:, j] <= A['e21'][:, j]) & (A['close'][:, j] > A['e21'][:, j])
        for d in range(g['first'] + 1, g['peak'] + 1):
            prior = [day for day in exits if day < days[d]]
            points = [name for name, yes in (('pdh', pdh[d - 1]), ('e9', e9[d]), ('e21', e21[d])) if yes]
            if not prior or not points:
                continue
            nominated = g['code'] in picks.get(str(d), [])
            valid = math.isfinite(float(A['adr'][d - 1, j])) and A['adr'][d - 1, j] > 0
            expected.append(dict(key=g['key'], day=days[d], points=points,
                last_exit=prior[-1], holding=any(t['entry'] < days[d] < t['exit'] for t in own),
                h4_top5=nominated, h4_basic=bool(cube[d, j, likelihood.FI['basic']] == 1),
                offered=bool(nominated and valid), filled=any(t['entry'] == days[d] for t in own)))
    assert expected == diagnosis['retries']['signals']
    P.write('independent_retries.json', dict(signals=expected, signals_checked=len(expected), frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))
    print('independent retry dates', len(expected), 'passed', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('numbers', 'retry_dates'))
    globals()[parser.parse_args().action]()
