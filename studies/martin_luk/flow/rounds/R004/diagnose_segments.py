"""Evaluate missed selection-period segments against the independently rebuilt funnel."""
import json
import os
from pathlib import Path
import statistics

import numpy as np

from studies.martin_luk import rflow_adapter
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.trader_replication.rflow import profile, rounds, worker

ROOT = Path.cwd()
FLOW = ROOT/'studies/martin_luk/flow'
RUN = os.environ.get('R004_DIAGNOSTIC_RUN', 'R004_DIAGNOSE')
if not RUN.replace('_', '').isalnum():
    raise ValueError('invalid diagnostic run name')
BASE = FLOW/'rounds'/RUN
INPUTS, WORK = BASE/'inputs', BASE/'work'


def main():
    cfg = profile.load(FLOW, selection_only=True)
    denied = rflow_adapter.guarded_sources(cfg, {'candidates': {'diagnostic': {}}}, 'selection')
    worker.install_guard(cfg, WORK, 'selection', FLOW, denied,
                         [INPUTS/'selection-inputs.json', INPUTS/'selection-panel'])
    snapshot = profile.read(INPUTS/'selection-inputs.json')
    diagnosis = profile.read(WORK/'diagnosis.json')
    upstream = profile.read(WORK/'upstream-funnel.json')
    if not upstream['daily_sha_matches_r003']:
        raise ValueError('upstream does not reproduce R003')
    daily, days = upstream['daily'], snapshot['calendar']
    panel = Path(snapshot['panel'])
    codes = list(map(str, np.load(panel/'codes.npy', mmap_mode='r')))
    columns = {code: i for i, code in enumerate(codes)}
    opens = np.load(panel/'open.npy', mmap_mode='r')
    legs = {leg['key']: leg for leg in snapshot['legs']}
    for row in diagnosis['missing_segments']:
        leg, column = legs[row['key']], columns.get(row['key'].split(':')[0])
        eligible = []
        if column is not None:
            for t in range(max(0, leg['first']-4), min(leg['peak']-1, len(days)-1)):
                price = float(opens[t+1, column])
                share = (leg['top']/price-1)/leg['gain'] if np.isfinite(price) and price > 0 else None
                if share is not None and share >= .5-1e-12:
                    eligible.append(t)
        scope = [days[t] for t in eligible if leg['code'] in daily.get(days[t], {}).get('scope', [])]
        filtered = [days[t] for t in eligible if leg['code'] in daily.get(days[t], {}).get('filtered', [])]
        picked = [days[t] for t in eligible if leg['code'] in snapshot['picks'].get(str(t), [])]
        row.update(eligible_price_nights=len(eligible), scope_nights=len(scope), filtered_nights=len(filtered),
                   actual_pick_nights=len(picked), scope_first=scope[0] if scope else None,
                   filtered_first=filtered[0] if filtered else None, pick_first=picked[0] if picked else None)
    uncapped = profile.read(WORK/'uncapped-all.json')
    raw_days = {row['day']: row for row in uncapped.pop('daily')}
    for row in diagnosis['daily']:
        source = raw_days[row['day']]
        if source['long'] != row['long']:
            raise ValueError('long order count differs')
        row['short_before_daily_cap'] = source['short_before_daily_cap']
        row['total_before_daily_caps'] = row['long'] + source['short_before_daily_cap']
    totals = [row['total_before_daily_caps'] for row in diagnosis['daily']]
    uncapped.update(daily_mean=statistics.mean(totals), daily_median=statistics.median(totals),
                    daily_max=max(totals))
    replay = compare(profile.read(WORK/'original-account.json')['candidate'],
                     profile.read(WORK/'selection-account-BASELINE.json')['candidate'])
    if not replay['matched']:
        raise ValueError('v4 baseline replay differs')
    diagnosis['baseline_replay_fields'] = replay['leaves']
    diagnosis['baseline_replay_max_absolute_difference'] = replay['max_absolute_difference']
    diagnosis['all_daily_caps_removed'] = uncapped
    diagnosis['upstream_rebuilt_matches_r003'] = True
    diagnosis['upstream_funnel_sha256'] = rounds.digest(WORK/'upstream-funnel.json')
    profile.write(WORK/'diagnostic-evidence.json', diagnosis)
    print(json.dumps({'segments': len(diagnosis['missing_segments']),
                      'upstream_funnel_sha256': diagnosis['upstream_funnel_sha256']}))


if __name__ == '__main__':
    main()
