"""R039 independent event-vector arithmetic and actual truncated execution."""
import argparse
import math
import resource

import numpy as np

from studies.martin_luk.flow import r039_execute as X, r035_values as V, r036_check as C

P, R, OUT = X.P, X.R, X.OUT


def numbers():
    A, snap, cfg, pins = X.setup()
    B = P.with_etf(A)
    cases = []
    for name, profiles in R.P.read(OUT / 'stage_a.json').items():
        cases += [(f'{name}-{lev}-level0', row, B) for lev, row in profiles.items()]
    for filename, prefix in (('diagnosis.json', 'diag-'), ('execution.json', '')):
        if (OUT / filename).exists():
            for name, profiles in R.P.read(OUT / filename).items():
                cases += [(f'{prefix}{name}-{lev}-level{level}', row, A)
                    for lev, levels in profiles.items() for level, row in levels.items() if level != '0']
    result = {}
    for key, row, market in cases:
        saved = R.P.read(OUT / f'work/{key}.json')
        ac, rules = saved['account'], saved['rules']
        value = V.measure(market, ac, rules, snap['legs'], cfg)
        value['score'], value['score_annual'] = C.score(ac, value, snap['legs'], cfg)
        C.close(value['score'], row['score']['score'])
        C.close(value['peak_gross'], row['peak_gross'])
        for y in P.YEARS:
            C.close(value['score_annual'][y]['score'], row['score']['annual'][y]['score'])
            for part, score in value['score_annual'][y]['parts'].items():
                C.close(score, row['score']['annual'][y]['parts'][part]['score'])
            for k in ('inside', 'outside', 'inside_return', 'outside_return', 'return'):
                C.close(value['annual'][y][k], row['attribution'][y][k])
        for leg in row['layers']['segments']:
            for field in ('capture', 'max_weight'):
                C.close(value['captures'][leg['key']][field], leg[field])
        result[key] = dict(score=value['score'], annual=value['score_annual'], captures=value['captures'])
        print('independent', key, flush=True)
    P.write('independent_values.json', dict(cases=result, frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('numbers',))
    globals()[parser.parse_args().action]()
