"""Derive historical promotion coverage from pinned accounts and frozen segments."""
import bisect
import json
from pathlib import Path

from studies.martin_luk.workflow import adapter as D, frozen_cache
from studies.trader_replication.rflow import profile, rounds


ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'
OLD = ROOT/'studies/martin_luk/workflow'


def build():
    cfg, state = profile.load(FLOW), rounds.state(FLOW)
    pinned = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    trades_path = ROOT/'studies/martin_luk/reports/p4_work/a1/master/trades.json'
    curve_path = trades_path.with_name('curve.json')
    legs_path = ROOT/cfg['legs']['path']
    for path in (trades_path, curve_path):
        if pinned.get(str(path.relative_to(ROOT))) != D.sha(path):
            raise ValueError('historical account is not pinned: '+str(path))
    if D.sha(legs_path) != cfg['legs']['sha256']:
        raise ValueError('frozen segment SHA mismatch')
    legs = D.read(legs_path)['legs']
    calendar = D.read(curve_path)['days']
    cutoff = max(map(str, cfg['selection_years']))+'-12-31'
    annual, complete = {}, {}
    for year in map(str, cfg['selection_years']):
        rows = [leg for leg in legs if leg['first_date'].startswith(year)]
        dated = []
        for leg in rows:
            index = bisect.bisect_left(calendar, leg['peak_date'])
            if index == 0 or index == len(calendar) or calendar[index] != leg['peak_date']:
                raise ValueError('account calendar does not cover segment peak: '+leg['key'])
            dated.append((leg, calendar[index-1]))
        complete[year] = [(leg, eve) for leg, eve in dated if eve <= cutoff]
        annual[year] = {'segment_ids': sorted(leg['key'] for leg, _ in complete[year]),
                        'peak_pending': sum(eve > cutoff for _, eve in dated)}
    trades = D.read(trades_path)
    v0 = {}
    for year, rows in complete.items():
        held = 0
        for leg, eve in rows:
            shares = sum(event['shares']*(1 if event['action'] in ('entry', 'add') else -1)
                         for trade in trades if trade['side'] > 0 and trade['code'] == leg['code']
                         for event in trade['executions'] if event['time'] <= eve and event['action'] != 'end')
            held += shares > 1e-10
        v0[year] = held
    versions, sources = {'v0': v0}, {str(p.relative_to(ROOT)): D.sha(p)
                                     for p in (legs_path, trades_path, curve_path)}
    saved = {row['version']: row for row in state['versions']}
    for version, cache in (('v1', 'C062'), ('v2', 'WF05_J3')):
        funnel = frozen_cache.load('merge', cache)['funnel.json']
        by_key = {row['key']: row for row in funnel['per_leg']}
        if len(by_key) != len(funnel['per_leg']):
            raise ValueError('duplicate segment in frozen funnel: '+cache)
        versions[version] = {}
        for year, rows in complete.items():
            for leg, eve in rows:
                if leg['key'] not in by_key or by_key[leg['key']]['coverage']['peak_eve'] != eve:
                    raise ValueError('frozen segment mismatch: '+leg['key'])
                if by_key[leg['key']]['coverage']['peak_held'] not in (True, False):
                    raise ValueError('completed segment holding is unknown: '+leg['key'])
            versions[version][year] = sum(by_key[leg['key']]['coverage']['peak_held'] is True
                                          for leg, _ in rows)
            full = saved[version]['scorecard'][cfg['capital']['acceptance_profile']][year]
            all_rows = [row for row in funnel['per_leg'] if row['year'] == year]
            if len(all_rows) == full['segments']:
                if sum(row['coverage']['peak_held'] is True for row in all_rows) != full['peak_held']:
                    raise ValueError('frozen funnel differs from the saved version: '+version+' '+year)
            elif {row['key'] for row in all_rows} != set(annual[year]['segment_ids']):
                raise ValueError('frozen funnel does not contain the completed segments: '+version+' '+year)
        for name in ('manifest.json', 'funnel.json'):
            path = OLD/'frozen/merge'/cache/name
            sources[str(path.relative_to(ROOT))] = D.sha(path)
    return {'cutoff': cutoff, 'legs_sha256': cfg['legs']['sha256'], 'annual': annual,
            'versions': versions, 'sources': sources}


if __name__ == '__main__':
    print(json.dumps(build(), ensure_ascii=False, indent=2))
