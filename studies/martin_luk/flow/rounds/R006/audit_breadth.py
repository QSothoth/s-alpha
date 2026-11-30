"""Check D3's E8 input and describe the two turnover pools by year."""
import hashlib
import json
from pathlib import Path
from statistics import median

import numpy as np

from studies.martin_luk import ie47_e1 as IE


ROUND = Path(__file__).resolve().parent


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    paths = {'baseline': ROUND/'inputs/selection-inputs.json',
             'd1_picks': ROUND.parent/'R005/work/selection-picks-D1.json',
             'd2_picks': ROUND/'work/selection-picks-D2.json',
             'd3_picks': ROUND/'work/selection-picks-D3.json',
             'd3_e8': ROUND/'g1/D3/execution-2025-12-31/e8_scale.npy'}
    source = json.loads(paths['baseline'].read_text())
    picks = {name: json.loads(paths[name+'_picks'].read_text()) for name in ('d1', 'd2', 'd3')}
    base = IE.regime_scale(source['qqq'], source['counts'], IE.E8['E8c'])
    actual = np.load(paths['d3_e8'], allow_pickle=False)
    if picks['d1'] != picks['d3'] or not np.array_equal(base, actual):
        raise ValueError('D3 selection or original E8 input differs')
    years = {}
    for year in ('2024', '2025'):
        indices = [i for i, day in enumerate(source['calendar']) if day.startswith(year)]
        row = {'days': len(indices), 'v4_pool_median': median(source['counts'][i] for i in indices)}
        for name in ('d1', 'd2', 'd3'):
            counts = picks[name]['counts']
            alternative = IE.regime_scale(source['qqq'], counts, IE.E8['E8c'])
            row[name] = {'pool_median': median(counts[i] for i in indices),
                         'scale_days_changed_if_candidate_breadth_used':
                             sum(bool(base[i] != alternative[i]) for i in indices)}
        years[year] = row
    result = {'selection_end': '2025-12-31', 'd3_picks_match_d1': True,
              'd3_g1_e8_matches_v4': True, 'years': years,
              'source_sha256': {name: digest(path) for name, path in paths.items()}}
    with (ROUND/'breadth-audit.json').open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
