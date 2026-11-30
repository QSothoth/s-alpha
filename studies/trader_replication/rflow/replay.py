"""Read-only replays of the preregistered WF03 and WF05 candidates."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import resource
import subprocess

from .adopt import ROOT

END = '2025-12-31'


def pinned():
    def git_file(path):
        return subprocess.check_output(['git', 'show', f'9112fc3:{path}'], cwd=ROOT)
    config = json.loads(git_file('studies/martin_luk/workflow/config.json'))
    code = git_file('studies/trader_replication/pipeline.py')
    namespace = {'__name__': 'studies.trader_replication._historical_replay',
                 '__package__': 'studies.trader_replication'}
    exec(compile(code, 'git:9112fc3/pipeline.py', 'exec'), namespace)
    return config, namespace['accept']


def simulate(engine, A, book, rules, ema):
    from studies.martin_luk import p3_research as P3
    from studies.trader_replication import funnel
    from studies.martin_luk.workflow import adapter as D

    track = {'entry_attempts': []}
    token = funnel._EXECUTING.set(True)
    try:
        curve, days, trades = engine.simulate(P3.px(A), ema, rules, book,
                                               '2024-01-02', END, audit=True, track=track)
    finally:
        funnel._EXECUTING.reset(token)
    return D.clean(dict(curve=dict(days=days, equity=curve), trades=trades,
                        attempts=track['entry_attempts']))


def bench_score(record, rules, inputs, prices, states):
    import numpy as np
    from studies.martin_luk.workflow import adapter as D, frozen_cache as F
    from studies.trader_replication import funnel, mainleg

    calendar = inputs['calendar']
    legs = [g for g in inputs['legs'] if calendar[g['first']][:4] in ('2024', '2025')]
    A = F.array_inputs(calendar, legs, prices)
    coverage = funnel.holding_coverage(A, record, rules, legs)
    index = {day: i for i, day in enumerate(calendar)}
    assigned = []
    for trade in record['trades']:
        leg = mainleg.leg_at(trade['code'], index[trade['entry']], legs, trade['fill']) if trade['side'] > 0 else None
        assigned.append(dict(trade, leg=leg['key'] if leg else None,
                             anchor_year=calendar[leg['first']][:4] if leg else None,
                             state=states['label'][index[trade['entry']]]))
    annual = {}
    for year in ('2024', '2025'):
        part = [row for row in coverage if row['year'] == year]
        by_state = {}
        for state in ('up', 'pullback', 'weak'):
            rows = [row for leg, row in zip(legs, coverage)
                    if row['year'] == year and states['label'][leg['first']] == state]
            by_state[state] = {'n': len(rows),
                'peak_held': sum(row['peak_held'] is True and row['peak_eve'] <= END for row in rows),
                'peak_unknown': sum(row['peak_eve'] > END for row in rows)}
        annual[year] = {'peak_held': sum(row['peak_held'] is True for row in part if row['peak_eve'] <= END),
                        'peak_unknown': sum(row['peak_eve'] > END for row in part), 'by_state': by_state}
    his = [trade for trade in assigned if trade['anchor_year'] in ('2024', '2025') and trade['why'] != 'end']
    controls = [trade for trade in assigned if trade['leg'] is None]
    selection = {'his_mean_r': float(np.mean([trade['r'] for trade in his])) if his else None,
                 'control_pnl': sum(trade['pnl'] for trade in controls),
                 'behaviour_within': sum(funnel.behaviour_gap(
                     funnel.trade_stats([trade for trade in assigned if trade['entry'].startswith(year)]),
                     inputs['behaviour_card'][year], inputs['tolerance'])['within'] for year in ('2024', '2025'))}
    return D.clean({'annual': annual, 'selection': selection})


def wf03(cfg, accept):
    import numpy as np
    from studies.martin_luk import wf03_engine, wf03_trading
    from studies.martin_luk.workflow import adapter as D, capital, frozen_cache as F

    frozen = F.load('trading', 'C062')
    states = F.load('regime', 'B4_PCT2')['states.json']
    inputs = frozen['inputs.json']
    market = D.market()
    D.execution_inputs(market)
    stop = int(np.searchsorted(market['days'], END, side='right'))
    A = {key: value[:stop] if isinstance(value, np.ndarray) and key != 'codes' and
         value.ndim and len(value) == len(market['days']) else value for key, value in market.items()}
    offered = {int(t): picks for t, picks in inputs['combined'].items() if int(t) < stop-1}
    book = wf03_trading.entry_book(A, offered)
    base = capital.candidate_rules(replace(D.rules_for('C062'), risk=.005), cfg['capital'], 'L2.8')
    ema = {k: A[k] for k in ('e9', 'e21', 'idx_pb16', 'e8_scale') if k in A}
    ema['always'] = np.broadcast_to(True, A['close'].shape)
    reference = D.read(D.FLOW/'rounds/WF03/accept_inputs.json')
    rows = []
    for name, options in (('T1', {'q1': True}), ('T2', {'q2': True}), ('T3', {'q1': True, 'q2': True})):
        rules = wf03_trading.trading_rules(base, **options)
        record = simulate(wf03_engine, A, book, rules, ema)
        actual = bench_score(record, rules, inputs, frozen['prices.json'], states)
        expected = reference['candidates'][name]
        verdict = accept('trading', actual, reference['compare'], cfg)
        rows.append({'candidate': name, 'inputs_exact': actual == expected['record'],
                     'decision_exact': verdict == expected['accept'], 'decision': verdict['status']})
        print(json.dumps(rows[-1]), flush=True)
    return rows


def wf05(cfg, accept):
    import numpy as np
    from studies.martin_luk import ie47_e1 as IE, p3_research as P3, wf02_joint, wf05_engine, wf05_joint
    from studies.martin_luk.workflow import adapter as D, capital, frozen_cache as F
    from studies.trader_data import supplemental
    from studies.trader_replication import funnel
    from studies.trader_screens import screens

    panel = D.REPORTS/'u1_work/panel'
    days_all = np.load(panel/'days.npy', mmap_mode='r')
    stop = int(np.searchsorted(days_all, END, side='right'))
    A = P3.market(stop=stop)
    for key in ('open', 'high', 'low', 'close'):
        A[key] = np.load(panel/f'{key}.npy', mmap_mode='r')[:stop]
    A['adr'] = np.full(A['close'].shape, np.nan)
    for start in range(0, A['close'].shape[1], 64):
        sl = slice(start, start+64)
        with np.errstate(all='ignore'):
            A['adr'][:, sl] = screens.rolling(
                A['high'][:, sl].astype(float)/A['low'][:, sl].astype(float)-1, 20, 'mean')*100
    A['e9'], A['e21'] = (screens.ema(A['close'], n) for n in (9, 21))
    qqq, _ = supplemental.benchmark('US.QQQ', A['days'], 'frozen')
    with np.load(D.REPORTS/'e1_work/selection.npz') as z:
        counts = np.bincount(z['row_t'], minlength=stop)[:stop]
        possible = {}
        for t, j in zip(z['row_t'], z['row_j']):
            if t < stop:
                possible.setdefault(int(t), []).append(str(A['codes'][j]))
    A['e8_scale'] = IE.regime_scale(qqq, counts, IE.E8['E8c'])
    F.load('selection', 'IE47')
    calendar = F.load('regime', 'B4_PCT2')['states.json']
    days = list(map(str, A['days']))
    if days != calendar['calendar'][:len(days)]:
        raise ValueError('market and frozen calendar differ')
    picks_source = D.read(D.ROOT/cfg['systems']['C062']['picks'])
    picks = {day: picks_source.get(day, []) for day in days[:-1]}
    base = capital.candidate_rules(D.rules_for('C062'), cfg['capital'], 'L2.8', 'weakest_first')
    book, _, base, metadata = wf02_joint.build(A, picks, base)
    legs = [g for g in D.labels() if calendar['calendar'][g['first']][:4] in cfg['selection_years']
            and calendar['calendar'][g['peak']-1] <= END]
    pool = D.CandidatePool(A['codes'], possible)
    indexed = {t: picks.get(day, []) for t, day in enumerate(days[:-1])}
    ema = {k: A[k] for k in ('e9', 'e21', 'e8_scale')}
    ema['always'] = np.broadcast_to(True, A['close'].shape)
    reference = D.read(D.FLOW/'rounds/WF05/accept_inputs.json')
    v2 = next(row for row in D.read(D.FLOW/'versions.json') if row['version'] == 'v2')
    rows = []
    options = {'J1': {'q2': True, 'c2': True}, 'J2': {'q2': True, 'm3': True},
               'J3': {'q2': True, 'm3': True, 'p30': True},
               'A4': {'m3': True, 'p30': True}, 'A5': {'q2': True, 'p30': True}}
    for name, change in options.items():
        rules = wf05_joint.rules(base, **change)
        record = simulate(wf05_engine, A, book, rules, ema)
        for trade in record['trades']:
            trade.update(metadata.get((trade['code'], trade['entry']),
                                      {'attempt': 1, 'origin': trade['entry']}))
        measured = funnel.measure(A, record, rules, indexed, legs, pool=pool, raw=book, filtered=book,
            offered=book, states=np.array(calendar['label'][:len(days)]), cards=cfg['behaviour_card'],
            tolerance=cfg['hard_lines']['behaviour_tolerance'], entry_delay=1)
        weights = [row['coverage']['peak_weight'] for row in measured['per_leg']
                   if row['coverage']['peak_held'] is True]
        actual = {'annual': {year: {'peak_held': sum(row['year'] == year and row['coverage']['peak_held'] is True
                                                    for row in measured['per_leg']),
                                   'return': measured['annual'][year]['account']['return']}
                             for year in cfg['selection_years']},
                  'selection': {'behaviour_within': sum(measured['annual'][y]['behaviour_gap']['within']
                                                        for y in cfg['selection_years']),
                                'peak_weight_median': float(np.median(weights)) if weights else None},
                  'uses_bar_turnover_selection': False}
        expected = reference['candidates' if name.startswith('J') else 'ablations'][name]
        verdict = accept('merge', actual, reference['v1'], cfg)
        row = {'candidate': name, 'inputs_exact': actual == expected['accept_record'],
               'decision_exact': verdict == expected['decision'], 'decision': verdict['status']}
        if name == 'J3':
            scorecard = v2['scorecard']['L2.8']
            row['version_returns_exact'] = all(actual['annual'][year]['return'] == scorecard[year]['return']
                                               for year in cfg['selection_years'])
            row['cutoff_peak_held'] = {year: actual['annual'][year]['peak_held'] for year in cfg['selection_years']}
            row['full_period_peak_held'] = {year: scorecard[year]['peak_held'] for year in cfg['selection_years']}
        rows.append(row)
        print(json.dumps(rows[-1]), flush=True)
    return rows


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('round', choices=('WF03', 'WF05'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    cfg, accept = pinned()
    rows = (wf03 if args.round == 'WF03' else wf05)(cfg, accept)
    result = {'round': args.round, 'candidates': rows,
              'peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    if not all(r['decision_exact'] and r.get('version_returns_exact', True) for r in rows):
        raise SystemExit('historical decision or version number mismatch')


if __name__ == '__main__':
    main()
