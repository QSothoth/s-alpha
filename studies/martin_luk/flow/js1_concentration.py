"""Reporting-only concentration and largest-winner arithmetic for sealed JS1 accounts."""
import hashlib
import math
import os
from collections import defaultdict
from pathlib import Path


def concentration(values):
    positive = sorted((v for v in values if v > 0), reverse=True)
    total = math.fsum(positive)
    return dict(positive_profit=total,
                top_share={str(n): math.fsum(positive[:n])/total if total else None
                           for n in (1, 3, 5, 10)},
                hhi=math.fsum((v/total)**2 for v in positive) if total else None)


def account_costs(A, account, rules):
    """Reconstruct unallocated margin and synthetic end-sale fees from events."""
    ci = {str(code): j for j, code in enumerate(A['codes'])}
    di = {str(day): d for d, day in enumerate(A['days'])}
    events = defaultdict(list)
    end_fees = [0.]*len(account['trades'])
    for i, trade in enumerate(account['trades']):
        for event in trade['executions']:
            if event['action'] == 'end':
                rate = rules.sell_cost if trade['side'] > 0 else rules.buy_cost
                end_fees[i] += event['shares']*event['price']*rate
            elif trade['side'] > 0:
                events[event['time']].append((i, event))
    held, marked = {}, {}
    previous, longs, margin = None, 0., 0.
    for day, equity in zip(account['curve']['days'], account['curve']['equity']):
        if previous is not None:
            margin += max(0., longs-previous)*rules.margin_rate/252
        for i, event in events[day]:
            buy = event['action'] in ('entry', 'add')
            size = held.get(i, 0.)+event['shares']*(1 if buy else -1)
            if abs(size) < 1e-10:
                held.pop(i, None)
            else:
                held[i] = size
                marked.setdefault(i, event['price'])
        for i in held:
            price = float(A['close'][di[day]][ci[account['trades'][i]['code']]])
            if math.isfinite(price):
                marked[i] = price
        longs = math.fsum(size*marked[i] for i, size in held.items())
        previous = equity
    return dict(margin_paid=margin, trade_end_fees=end_fees)


def measure(account, margin_paid=0., trade_end_fees=None):
    trades = account['trades']
    end_fees = trade_end_fees if trade_end_fees is not None else [0.]*len(trades)
    assert len(end_fees) == len(trades)
    pnl = [float(t['pnl'])+fee for t, fee in zip(trades, end_fees)]
    equity = float(account['curve']['equity'][-1])
    reconstructed = 1 + math.fsum(pnl)-margin_paid
    assert math.isclose(equity, reconstructed, rel_tol=1e-9, abs_tol=1e-9), (equity, reconstructed)
    best = max(range(len(pnl)), key=pnl.__getitem__) if pnl else None
    if best is not None and pnl[best] <= 0:
        best = None
    removed = pnl[best] if best is not None else 0.
    reduced = equity - removed
    independent = 1 + math.fsum(v for i, v in enumerate(pnl) if i != best)-margin_paid
    assert math.isclose(reduced, independent, rel_tol=1e-9, abs_tol=1e-9)
    symbols = defaultdict(float)
    for t, value in zip(trades, pnl):
        symbols[t['code']] += value
    winner = None if best is None else dict(index=best, marked_pnl=pnl[best], synthetic_end_fee=end_fees[best], **{
        key: trades[best][key] for key in ('code', 'entry', 'exit', 'side', 'pnl')})
    return dict(trades=len(trades), ending_equity=equity, net_return=equity-1,
                trade_profit=concentration(pnl), symbol_net_profit=concentration(symbols.values()),
                largest_winner=winner,
                without_top1=dict(removed_profit=removed, ending_equity=reduced, net_return=reduced-1,
                                  independent_equity=independent, error=abs(reduced-independent)),
                pnl_equity_error=abs(equity-reconstructed),
                account_costs=dict(margin_paid=margin_paid, synthetic_end_fees=math.fsum(end_fees)),
                method='Subtract the largest positive marked trade PnL (excluding unpaid synthetic end-sale fees); retain original financing, with no reallocation or counterfactual strategy replay.')


def run():
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1':
        raise RuntimeError('RFLOW_SELECTION_ONLY=1 required')
    from . import js1_system as J, js1_search as S, js_harness as H
    Q = J.Q
    source = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    plan = Q.read(J.OUT/S.PLAN)
    assert S.source_pins() == plan['source_sha256']
    assert S.input_pins() == plan['input_sha256']
    result = Q.read(J.OUT/'results-regime.json')
    assert result['complete']
    result_sha = Q.sha(J.OUT/'results-regime.json')
    path = J.OUT/'concentration-regime.json'
    rows = {}
    if path.exists():
        prior = Q.read(path)
        assert prior['results_sha256'] == result_sha and prior['source_sha256'] == source
        rows = prior['rows']
    H.ensure_cache()
    x = H.load_context()
    for name, case in result['cases'].items():
        for lev, levels in case['profiles'].items():
            for level, profile in levels.items():
                own = rows.setdefault(name, {}).setdefault(lev, {})
                if level in own:
                    continue
                J.resources()
                account, rules, _, _, A = J.run(x, case['theta'], lev, int(level), case['selection']['fold'])
                digest = Q.digest(account)
                assert digest == profile['account_sha256'], (name, lev, level, 'Account drift')
                own[level] = dict(measure(account, **account_costs(A, account, rules)), account_sha256=digest)
                del account
                Q.write(path.name, dict(rows=rows, complete=False, results_sha256=result_sha,
                                        source_sha256=source, selection_changed=False))
                print('concentration', name, lev, level, flush=True)
    count = sum(len(levels) for profiles in rows.values() for levels in profiles.values())
    assert count == result['counts']['ladder_accounts']
    Q.write(path.name, dict(rows=rows, complete=True, results_sha256=result_sha,
                            source_sha256=source, selection_changed=False, account_hashes_match=count,
                            resources=J.resources()))


if __name__ == '__main__':
    run()
