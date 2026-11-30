"""Rebuild final market cash ledgers and behavior without trusting engine P&L."""
from collections import defaultdict
import math
import statistics

from studies.martin_luk.flow import r040_fit as F

Q, OUT = F.Q, F.OUT


def cash_ledger(A,ac,rules):
    ci = {str(c):j for j,c in enumerate(A['codes'])}
    di = {str(d):i for i,d in enumerate(A['days'])}
    events = defaultdict(list)
    for i,t in enumerate(ac['trades']):
        for e in t['executions']:
            if e['action']!='end':
                events[e['time']].append((i,e))
    held,marked = {},{}
    cash,previous,maximum = 1.,None,0.
    own_cash = [0.]*len(ac['trades'])
    for day,expected in zip(ac['curve']['days'],ac['curve']['equity']):
        if previous is not None:
            long_value = sum(size*marked[i] for i,size in held.items() if ac['trades'][i]['side']>0)
            cash -= max(0.,long_value-previous)*rules.margin_rate/252
            for i,size in held.items():
                if ac['trades'][i]['side']<0:
                    fee = size*marked[i]*rules.borrow_rate/252
                    cash -= fee
                    own_cash[i] -= fee
        for i,e in events[day]:
            t = ac['trades'][i]
            buy = e['action'] in ('entry','add')
            fee = rules.buy_cost if (t['side']>0)==buy else rules.sell_cost
            flow = ((-t['side'] if buy else t['side'])-fee)*e['price']*e['shares']
            cash += flow
            own_cash[i] += flow
            size = held.get(i,0.)+e['shares']*(1 if buy else -1)
            if abs(size)<1e-10:
                held.pop(i,None)
            else:
                held[i] = size
                marked.setdefault(i,e['price'])
        for i in held:
            price = float(A['close'][di[day],ci[ac['trades'][i]['code']]])
            if math.isfinite(price):
                marked[i] = price
        previous = cash+sum(ac['trades'][i]['side']*size*marked[i] for i,size in held.items())
        maximum = max(maximum,abs(previous-expected))
    assert maximum<1e-9,maximum
    pnl_error = 0.
    for i,t in enumerate(ac['trades']):
        for e in t['executions']:
            if e['action']=='end':
                fee = rules.sell_cost if t['side']>0 else rules.buy_cost
                own_cash[i] += (t['side']-fee)*e['price']*e['shares']
        pnl_error = max(pnl_error,abs(own_cash[i]-t['pnl']))
    assert pnl_error<1e-9,pnl_error
    annual = {}
    for y in Q.YEARS:
        returns = [own_cash[i]/sum(e['price']*e['shares'] for e in t['executions'] if e['action'] in ('entry','add'))
                   for i,t in enumerate(ac['trades']) if t['entry'].startswith(y) and t['why']!='end']
        wins,losses = [v for v in returns if v>0],[v for v in returns if v<=0]
        annual[y] = dict(win_rate=len(wins)/len(returns),mean_win=statistics.fmean(wins),mean_loss=statistics.fmean(losses))
    return dict(curve_max_error=maximum,trade_pnl_max_error=pnl_error,annual=annual,trades=len(ac['trades']))


def main():
    cases = {**Q.read(OUT/'results.json')['cases'],**Q.read(OUT/'diagnostic_results.json')['cases']}
    context = F.prepare(Q.setup())
    checked = {}
    for name,case in cases.items():
        for lev in ('L1','L2','L2.8'):
            ac,rules,_,_ = F.run_account(context,case['theta'],lev)
            expected = case['profiles'][lev]['2']
            assert Q.digest(ac)==expected['account_sha256']
            row = cash_ledger(context['A'],ac,rules)
            for y,b in row['annual'].items():
                for k,value in b.items():
                    assert math.isclose(value,expected['behavior'][y][k],rel_tol=1e-9,abs_tol=1e-9),(name,lev,y,k)
            checked[name+'/'+lev] = row
            print('cash reconstruction',name,lev,row['curve_max_error'],row['trade_pnl_max_error'],flush=True)
            del ac
    Q.write('cash_checks.json',dict(cases=checked,engine_replays=len(checked),
            own_cash_implementation='cash_ledger; no main scoring/attribution/P&L helpers'))


if __name__=='__main__':
    main()
