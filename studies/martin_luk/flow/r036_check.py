"""Independent R036 numbers from event vectors, plus actual execution prefixes."""
import argparse
import math
import resource
import warnings

import numpy as np

from studies.martin_luk.flow import r036_benchmark as P, r035_values as V
from studies.martin_luk.flow.r029_verify import events

R, OUT = P.R, P.OUT


def close(a, b):
    if b is None:
        assert a is None or not math.isfinite(a), (a, b)
    else:
        assert math.isclose(a,b,rel_tol=1e-7,abs_tol=1e-7), (a,b)


def score(ac, value, legs, cfg):
    """Handle no-loss oracle samples explicitly, before ratios or min(NaN)."""
    result = {}
    weights = cfg['user']['matching']['weights']
    for y in P.YEARS:
        own = [t for t in ac['trades'] if t['entry'].startswith(y)]
        closed = [t for t in own if t['why']!='end']
        wins = [t for t in closed if t['ret']>0]
        losses = [t for t in closed if t['ret']<=0]
        invested = lambda t: t['pnl']/sum(e['shares']*e['price'] for e in t['executions'] if e['action'] in ('entry','add'))
        payoff = np.mean([invested(t) for t in wins])/-np.mean([invested(t) for t in losses]) if wins and losses else None
        win = len(wins)/len(closed) if closed else None
        card = cfg['behaviour_card'][y]
        parts = dict(return_=min(1.,(1+value['annual'][y]['return'])/(1+card['return']))*100,
            coverage=np.mean([value['captures'][g['key']]['score'] for g in legs if g['first_date'].startswith(y)])*100,
            payoff=min(1.,payoff/card['payoff'])*100 if payoff is not None else None,
            win=(1. if win<=.3 else .3/win)*100 if win is not None else None)
        parts['return'] = parts.pop('return_')
        side = card.get('side',{})
        if side.get('source') and side.get('sample_n',0)>=cfg['user']['matching']['min_side_sample']:
            target = side['value']['short']['fraction']
            actual = sum(t['side']<0 for t in own)/len(own)
            parts['short'] = (min(actual/target,target/actual) if actual and target else float(actual==target))*100
        total = None if any(v is None for v in parts.values()) else sum(v*weights[k] for k,v in parts.items())/sum(weights[k] for k in parts)
        result[y] = dict(score=total,parts=parts)
    return (None if any(r['score'] is None for r in result.values()) else sum(r['score'] for r in result.values())/2), result


def numbers():
    A, snap, cfg, pins = P.setup()
    B = P.with_etf(A)
    upper = R.P.read(OUT/'upper.json')
    execution = R.P.read(OUT/'execution.json')
    checked = {}
    cases = [(key, row, OUT/f'work/{key}.json', B) for key,row in upper.items()]
    cases += [(f'{name}-{lev}-level{level}', row, OUT/f'work/{name}-{lev}-level{level}.json',
               B if level=='0' else A)
              for name, profiles in execution.items() for lev, levels in profiles.items() for level,row in levels.items()]
    for key,row,path,market in cases:
        saved = R.P.read(path)
        ac, rules = saved['account'], saved['rules']
        with warnings.catch_warnings(), np.errstate(all='ignore'):
            warnings.simplefilter('ignore',RuntimeWarning)
            value = V.measure(market,ac,rules,snap['legs'],cfg)
        value['score'], value['score_annual'] = score(ac,value,snap['legs'],cfg)
        close(value['score'], row['score']['score'])
        close(value['peak_gross'],row['peak_gross'])
        for y in P.YEARS:
            for k in ('inside','outside','return','inside_return','outside_return'):
                close(value['annual'][y][k],row['attribution'][y][k])
            for k,v in value['score_annual'][y]['parts'].items():
                close(v,row['score']['annual'][y]['parts'][k]['score'])
        for leg in row['layers']['segments']:
            close(value['captures'][leg['key']]['capture'],leg['capture'])
        counts = sum(r['capture']>=.5 for r in value['captures'].values())
        assert counts == row['layers']['annual']['all']['counts']['capture']
        if '-level2' in key:
            # Entry attempts, independently of the primary book-count loop.
            offered = {(a['day'],a['code']) for a in ac['attempts'] if not a['kind'].startswith('s_')}
            for y in P.YEARS:
                assert sum(d.startswith(y) for d,c in offered)==row['trigger_counts'][y]
            daily = {d:sum(day==d for day,c in offered) for d in row['trigger_daily']}
            assert daily==row['trigger_daily']
        checked[key] = dict(score=row['score']['score'],capture=counts,
            annual={y:value['annual'][y] for y in P.YEARS})
        print('independent values',key,flush=True)
    P.write('independent_values.json',dict(cases=checked,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def prefixes():
    A, snap, cfg, pins = P.setup()
    del A
    checked = []
    for cut in ('2024-09-30','2025-09-30'):
        stop = snap['calendar'].index(cut)+1
        short = dict(snap, calendar=snap['calendar'][:stop], counts=snap['counts'][:stop],
            qqq=snap['qqq'][:stop], end=cut, picks={k:v for k,v in snap['picks'].items() if int(k)<stop})
        short['qqq_ohlcv'] = {k:v[:stop] if isinstance(v,list) else v for k,v in snap['qqq_ohlcv'].items()}
        market = R.E.market(short)
        rules = P.D.D.configuration(short,cfg,'H4','L2.8')
        selected = R.P.read(P.FLOW/'rounds/R029/work/selection-picks-H4.json')['picks']
        picks = {short['calendar'][int(k)]:v for k,v in selected.items() if int(k)<stop}
        native,metadata = P.D.D.D.L.entry_book(market,picks,rules)
        market['_focus_picks'] = picks
        native,rules = R.rflow_shorts.build(market,short['panel'],native,rules,short['short_mode'],
            max_daily=short.get('short_daily_limit',1))
        for name in P.CANDIDATES:
            policy = P.execution(rules,name)
            book = P.execution_book(market,native,policy,name)
            ac,_ = R.E.simulate(market,book,policy,metadata,cut)
            full = R.P.read(OUT/f'work/{name}-L2.8-level2.json')['account']
            assert not list(P.D.D.D.Q.differences(events(ac,cut),events(full,cut))), (name,cut)
            expected = [v for d,v in zip(full['curve']['days'],full['curve']['equity']) if d<=cut]
            np.testing.assert_allclose(ac['curve']['equity'],expected,atol=1e-9,rtol=1e-8)
            checked.append([name,cut])
            print('prefix',name,cut,flush=True)
        del market
    P.write('prefix_checks.json',dict(cases=checked,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def reconciliation():
    A, snap, cfg, pins = P.setup()
    A = P.with_etf(A)
    expected = R.P.read(OUT/'segment_reconciliation.json')
    di = {str(d):i for i,d in enumerate(A['days'])}
    ci = {str(c):j for j,c in enumerate(A['codes'])}
    checked = {}
    for name in ('H4','D25'):
        saved = R.P.read(OUT/f'work/{name}-L2.8-level0.json')
        ac, rules = saved['account'], saved['rules']
        totals = dict.fromkeys(expected[name], 0.)
        for t in ac['trades']:
            if t['side'] < 0:
                continue
            lo,hi = di[t['entry']],di[t['exit']]+1
            shares,cash = np.zeros(hi-lo),np.zeros(hi-lo)
            for x in t['executions']:
                if x['action']=='end':
                    continue
                buy = x['action'] in ('entry','add')
                k = di[x['time']]-lo
                shares[k] += x['shares']*(1 if buy else -1)
                cash[k] += x['shares']*x['price']*((-1 if buy else 1)-(rules['buy_cost'] if buy else rules['sell_cost']))
            held = np.cumsum(shares)
            marked = np.cumsum(cash)+held*A['close'][lo:hi,ci[t['code']]]
            changes = np.diff(np.r_[0.,marked])
            unit = t['executions'][0]['shares']*abs(t['fill']-t['stop'])
            for g in snap['legs']:
                if g['code']==t['code']:
                    totals[g['key']] += float(changes[max(0,g['first']-lo):max(0,min(hi-lo,g['peak']-lo+1))].sum())/unit
        for g in snap['legs']:
            row = expected[name][g['key']]
            close(totals[g['key']],row['segment_r'])
            stops = [t for t in ac['trades'] if t['side']>0 and t['code']==g['code'] and
                t['why'] in P.D.D.STOPS and g['first_date']<=t['exit']<=g['peak_date']]
            assert row['stop_count']==len(stops)
            assert row['pre_peak_stop_count']==sum(t['exit']<g['peak_date'] for t in stops)
        checked[name] = totals
    for name in P.CANDIDATES:
        for lev in ('L1','L2','L2.8'):
            baseline = R.P.read(OUT/f'work/H4-{lev}-level2.json')['rules']
            rules = R.P.read(OUT/f'work/{name}-{lev}-level2.json')['rules']
            assert rules['management_by_kind']==baseline['management_by_kind']
            for key in baseline:
                if key.startswith('short_') or key in ('borrow_rate','risk_scale','risk','winner_margin','winner_only_leverage'):
                    assert rules[key]==baseline[key],(name,key)
    P.write('reconciliation_checks.json',dict(segment_r=checked,include_peak_stops=True,
        short_rules_and_inputs_unchanged=True,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def costs():
    from studies.martin_luk.flow.r029_diagnose import inputs
    _,snap = inputs()
    main = R.P.read(OUT/'execution.json')
    independent = R.P.read(OUT/'independent_values.json')['cases']
    result = {}
    for name in P.CANDIDATES:
        for lev in ('L1','L2','L2.8'):
            key = f'{name}-{lev}-level2'
            ac = R.P.read(OUT/f'work/{key}.json')['account']
            offered = {(a['day'],a['code']) for a in ac['attempts'] if not a['kind'].startswith('s_')}
            result[key] = {}
            for y in P.YEARS:
                outside = [t for t in ac['trades'] if t['entry'].startswith(y) and (t['side']<0 or
                    not any(g['code']==t['code'] and g['first_date']<=t['entry']<=g['peak_date'] for g in snap['legs']))]
                values = [t['pnl']/(t['executions'][0]['shares']*abs(t['fill']-t['stop'])) for t in outside]
                for t,v in zip(outside,values):
                    close(v,t['r'])
                n = sum(d.startswith(y) for d,c in offered)
                assert n==main[name][lev]['2']['trigger_counts'][y]
                amount = independent[key]['annual'][y]['outside']
                close(amount,main[name][lev]['2']['attribution'][y]['outside'])
                result[key][y] = dict(trigger_stock_days=n,outside_entries=len(outside),
                    mean_r=sum(values)/len(values),outside_amount=amount)
    P.write('trigger_cost_checks.json',dict(cases=result,unit='initial_equity_1',
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('numbers','prefixes','reconciliation','costs'))
    globals()[parser.parse_args().action]()
