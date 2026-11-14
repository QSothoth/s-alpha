"""R031 preference additions to the frozen H4 cross-section, without a watch pool."""
import numpy as np

from studies.martin_luk import rflow_likelihood as L

MODES = {'D1': (('depth',), ()), 'D2': ((), ('depth',)),
         'C1': (('close',), ()), 'DC': (('depth', 'close'), ())}


def select(cube, days, codes, fitted, mode, fit_mode='crossfit', preferences=None):
    if mode not in MODES:
        return L.select(cube, days, codes, fitted, mode, fit_mode)
    additions, filters = MODES[mode]
    picks = {}
    for d in range(1, len(days)):
        year = str(days[d])[:4]
        if year not in ('2024', '2025'):
            continue
        today, prior = cube[d], cube[d - 1]
        mask = today[:, L.FI['basic']] == 1
        score = L.score_rows(today, prior, fitted[fit_mode][year]['10'])
        for key in additions + filters:
            curve = preferences[year][key]
            values = (today if curve['offset'] == 0 else prior)[:, L.FI[curve['name']]]
            ratio = np.asarray(curve['ratio'])[np.searchsorted(curve['edges'], values, side='left')]
            if key in additions:
                score += np.where(np.isfinite(values), np.log(ratio), 0.)
            else:
                mask &= np.isfinite(values) & (ratio >= 1.)
        ids = np.flatnonzero(mask)
        picks[str(d)] = [codes[j] for j in sorted(ids, key=lambda j: (-score[j], codes[j]))[:5]]
    return picks
