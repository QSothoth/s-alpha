"""Independent R035 arithmetic from executions, without report/scoring helpers."""
from collections import defaultdict
import math

import numpy as np


def source_sets(native_account, likelihood_account):
    return tuple({(a['day'], a['code']) for a in ac['attempts'] if not a['kind'].startswith('s_')}
                 for ac in (native_account, likelihood_account))


def captures(A, ac, legs):
    days, codes = list(map(str,A['days'])), list(map(str,A['codes']))
    di, ci = {v:i for i,v in enumerate(days)}, {v:i for i,v in enumerate(codes)}
    equity = dict(zip(ac['curve']['days'],ac['curve']['equity']))
    result = {}
    for g in legs:
        buys, sells, buy_value, sell_value = (np.zeros(len(days)) for _ in range(4))
        for t in ac['trades']:
            if t['side'] < 0 or t['code'] != g['code']:
                continue
            for e in t['executions']:
                if e['action'] == 'end':
                    continue
                d = di[e['time']]
                if e['action'] in ('entry','add'):
                    buys[d] += e['shares']
                    buy_value[d] += e['shares'] * e['price']
                else:
                    sells[d] += e['shares']
                    sell_value[d] += e['shares'] * e['price']
        held = np.cumsum(buys-sells)
        start, peak, j = g['first'], g['peak'], ci[g['code']]
        captured = maximum = 0.
        for d in range(start,peak+1):
            p0, p1 = map(float,(A['close'][d-1,j],A['close'][d,j]))
            before = held[d-1]*p0/equity[days[d-1]]
            after = max(0.,held[d])*p1/equity[days[d]]
            maximum = max(maximum,after)
            if before >= .1:
                if held[d] > 1e-10:
                    captured += math.log(p1/p0)
                elif sells[d] > 0:
                    captured += math.log(sell_value[d]/sells[d]/p0)
            elif after >= .1 and buys[d] > 0:
                captured += math.log(p1/(buy_value[d]/buys[d]))
        gain = math.log(float(A['close'][peak,j])/float(A['close'][start-1,j]))
        cap = min(1.,max(0.,captured/gain))
        result[g['key']] = dict(capture=cap,score=min(1.,cap/.5),max_weight=maximum)
    return result


def measure(A, ac, rules, legs, cfg, maps=None, information=False):
    days, codes = list(map(str,A['days'])), list(map(str,A['codes']))
    di, ci = {v:i for i,v in enumerate(days)}, {v:i for i,v in enumerate(codes)}
    equity = dict(zip(ac['curve']['days'],ac['curve']['equity']))
    coverage = captures(A,ac,legs)
    gross = np.zeros(len(days))
    annual = {y:dict(inside=0.,outside=0.) for y in ('2024','2025')}
    groups, detail = {}, []
    for t in ac['trades']:
        lo, hi, j = di[t['entry']], di[t['exit']]+1, ci[t['code']]
        n = hi-lo
        delta, cash = np.zeros(n), np.zeros(n)
        for e in t['executions']:
            if e['action']=='end':
                continue
            buy = e['action'] in ('entry','add')
            delta[di[e['time']]-lo] += e['shares']*(1 if buy else -1)
            cost = rules['buy_cost'] if (t['side']>0)==buy else rules['sell_cost']
            cash[di[e['time']]-lo] += ((-t['side'] if buy else t['side'])-cost)*e['shares']*e['price']
        held = np.cumsum(delta)
        held[np.abs(held)<1e-10] = 0.
        prices = np.array(A['close'][lo:hi,j],float)
        for k in range(1,n):
            if not np.isfinite(prices[k]):
                prices[k] = prices[k-1]
        if t['side']<0:
            cash[1:] -= held[:-1]*prices[:-1]*rules.get('borrow_rate',0.)/252
        marked = np.cumsum(cash)+t['side']*held*prices
        changes = np.diff(np.r_[0.,marked])
        gross[lo:hi] += held*prices
        mask = np.zeros(n,bool)
        if t['side']>0:
            for g in legs:
                if g['code']==t['code']:
                    mask[max(0,g['first']-lo):max(0,min(n,g['peak']-lo+1))] = True
        arm = 'short'
        if t['side']>0 and maps is not None:
            key = t['entry'],t['code']
            arm = 'both' if key in maps[0] and key in maps[1] else 'native' if key in maps[0] else 'likelihood' if key in maps[1] else 'memory'
            if information and key not in maps[0]:
                arm = 'memory'
        unit = t['executions'][0]['shares']*abs(t['fill']-t['stop'])
        byyear = {}
        for y in ('2024','2025'):
            ym = np.array([d.startswith(y) for d in days[lo:hi]])
            inside, outside = float(changes[ym & mask].sum()), float(changes[ym & ~mask].sum())
            annual[y]['inside'] += inside
            annual[y]['outside'] += outside
            byyear[y] = dict(inside=inside,outside=outside)
            for label in (y,'all'):
                group = groups.setdefault(label,{}).setdefault(arm,dict(n=0,closed=0,wins=0,inside=0.,outside=0.,inside_r=0.,outside_r=0.,slot_days=0,capital_days=0.,equity_days=0.))
                if t['entry'].startswith(y):
                    group['n'] += 1
                    if t['why']!='end':
                        group['closed'] += 1
                        group['wins'] += t['pnl']>0
                group['inside'] += inside
                group['outside'] += outside
                group['inside_r'] += inside/unit
                group['outside_r'] += outside/unit
                group['slot_days'] += int(((held*prices>1e-10) & ym).sum())
                group['capital_days'] += float((held*prices)[ym].sum())
                group['equity_days'] += sum(held[k]*prices[k]/equity[days[lo+k]] for k in range(n) if ym[k])
        detail.append(dict(code=t['code'],entry=t['entry'],side=t['side'],source=arm,annual=byyear))
    yearly_score = {}
    weights = cfg['user']['matching']['weights']
    for y,row in annual.items():
        initial = 1. if y=='2024' else equity[max(d for d in equity if d.startswith('2024'))]
        row['return'] = equity[max(d for d in equity if d.startswith(y))]/initial-1
        row['inside_return'], row['outside_return'] = row['inside']/initial,row['outside']/initial
        own = [t for t in ac['trades'] if t['entry'].startswith(y)]
        closed = [t for t in own if t['why']!='end']
        wins = [t for t in closed if t['ret']>0]
        losses = [t for t in closed if t['ret']<=0]
        def invested(t):
            return t.get('ret_invested',t['pnl']/sum(e['price']*e['shares'] for e in t['executions'] if e['action'] in ('entry','add')))
        payoff = np.mean([invested(t) for t in wins])/-np.mean([invested(t) for t in losses])
        win = len(wins)/len(closed)
        ec = [coverage[g['key']]['score'] for g in legs if g['first_date'].startswith(y)]
        card = cfg['behaviour_card'][y]
        parts = dict(return_=min(1.,(1+row['return'])/(1+card['return']))*100,
            coverage=np.mean(ec)*100,payoff=min(1.,float(payoff)/card['payoff'])*100,
            win=(1. if win<=.3 else .3/win)*100)
        parts['return'] = parts.pop('return_')
        side = card.get('side',{})
        if side.get('source') and side.get('sample_n',0)>=cfg['user']['matching']['min_side_sample']:
            target = side['value']['short']['fraction']
            actual = sum(t['side']<0 for t in own)/len(own)
            parts['short'] = (min(actual/target,target/actual) if actual and target else float(actual==target))*100
        yearly_score[y] = dict(score=sum(v*weights[k] for k,v in parts.items())/sum(weights[k] for k in parts),parts=parts)
    return dict(score=sum(s['score'] for s in yearly_score.values())/2,score_annual=yearly_score,
                annual=annual,captures=coverage,sources=groups,trades=detail,
                peak_gross=max(gross[di[d]]/eq for d,eq in equity.items()))
