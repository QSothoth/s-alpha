"""Reconcile every EX2 account and select ten chronologically spaced retries."""
from collections import Counter, defaultdict
import csv
import gzip
import json
import math

from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX1 import review as prior
from studies.martin_luk.flow.rounds.EX1.diagnose import bar
from studies.trader_data.symbols import match

from . import orders
from .run import BASE, H, OLD, OUT, dk2, dn, ex1


def shapes(x, d, j, t):
    A = x['A']
    c, low, high, opening = (float(A[k][d, j]) for k in ('close', 'low', 'high', 'open'))
    p_high, p_low, p_close = (float(A[k][d-1, j]) for k in ('high', 'low', 'close'))
    e9, e21 = (float(A[k][d, j]) for k in ('e9', 'e21'))
    vol = float(A['_stage_panel']['volume'][d, j])
    v20, adr = float(x['v20'][d, j]), float(A['adr'][d-1, j])
    return [name for name, flag in (
        ('前高突破', t['P'] and c > p_high),
        ('收回 EMA9', t['E'] and low <= e9 < c),
        ('收回 EMA21', t['E'] and low <= e21 < c),
        ('内包突破', t['I'] and p_high <= A['high'][d-2, j] and p_low >= A['low'][d-2, j] and c > p_high),
        ('N 日新高', t['N'] and c > x['highs'][t['n_days']][d, j]),
        ('跳空放量', t['EP'] and p_close > 0 and opening/p_close-1 >= t['ep_adr']*adr/100 and c >= opening
         and vol >= t['ep_volume']*v20),
        ('原生形态', t['V'] and j in x['native'][d]),
        ('预置突破', t['pending'] and p_close > 0 and p_low > 0 and adr > 0 and p_high > 0
         and opening > 0 and low > 0 and high >= p_high*(1+t['pending_epsilon'])
         and opening <= p_high*(1+t['pending_epsilon'])+t['pending_gap_adr']*p_close*adr/100
         and 0 < max(p_low, max(opening, p_high*(1+t['pending_epsilon']))*(1-t['stop_pct']))
         < max(opening, p_high*(1+t['pending_epsilon']))),
    ) if flag]


def check_retries(ledger, row, x):
    A, di, ci = (x[key] for key in ('A', 'di', 'ci'))
    tries = {(r['day'], r['code']): r for r in ledger['signals']}
    opens = {(r['day'], r['code']): r for r in ledger['openings']}
    assert len(tries) == len(ledger['signals']) and len(opens) == len(ledger['openings'])
    t = row['config']
    targets = {(g['first_date'], g['code']) for g in x['snap']['legs']}
    targets.update((r['entry_date'], code) for r in x['rows']
                   if r['entry_date'] and r['side'] == 'long' and (code := match(r['ticker'], ci)))
    prior_by_code, chain, result = {}, Counter(), []
    for tr in sorted(ledger['trades'], key=lambda t: (t['entry'], t['code'])):
        if tr['side'] < 0:
            continue
        code = tr['code']
        old, prior_by_code[code] = prior_by_code.get(code), tr
        if old:
            assert old['exit'] < tr['entry']
        if tr['kind'] != 'daily_signal_open_retry':
            chain[code] = 0
            assert (tr['entry'], code) in targets
            continue
        assert old and old['why'] in prior.STOPS | {'stop_day0'}
        chain[code] += 1
        d, j = di[tr['entry']], ci[code]
        opened = opens[tr['entry'], code]
        sig = tries[opened['signal'], code]
        stopped, s = di[old['exit']], di[sig['day']]
        assert stopped+t['cooldown'] <= s == d-1 and d-stopped <= t['retry_days']
        assert opened['reason'] == 'submitted' and sig['stopped'] == old['exit']
        assert sig['chain'] == chain[code] and (not t['retry_max'] or chain[code] <= t['retry_max'])
        if t['retry_trend']:
            assert A['e9'][s, j] > A['e21'][s, j]
        labels = shapes(x, s, j, t)
        assert labels and ('pending_breakout' in sig['sources']) == ('预置突破' in labels)
        assert ('close_shape' in sig['sources']) == any(v != '预置突破' for v in labels)
        stop = min(float(A['low'][s, j]), float(A['low'][s-1, j]))
        accounting.near(tr['stop'], stop)
        accounting.near(tr['fill'], float(A['open'][d, j]))
        if float(A['low'][d, j]) <= stop:
            assert tr['why'] == 'stop_day0' and tr['exit'] == tr['entry']
            accounting.near(tr['executions'][-1]['price'], stop)
        buy, sell = (row['settings'][key] for key in ('buy_cost', 'sell_cost'))
        before = tr['risk_budget']/.005
        shares = tr['executions'][0]['shares']
        notional = shares*tr['fill']
        assert notional/(before-buy*notional) <= .30 + 1e-10
        assert shares*(tr['fill']*(1+buy)-stop*(1-sell)) <= tr['risk_budget'] + 1e-10
        result.append(dict(trade=tr, prior=old, signal=sig, labels=labels, wait=d-stopped))
    return result


def retry_totals(retries):
    return dict(n=len(retries), wins=sum(r['pnl'] > 0 for r in retries),
                pnl=math.fsum(r['pnl'] for r in retries), same_day=sum(r['days_after'] == 0 for r in retries),
                in_segment=sum(bool(r['legs']) for r in retries),
                in_segment_pnl=math.fsum(r['pnl'] for r in retries if r['legs']))


def c2_days(trades, missing_c2):
    by_code = defaultdict(list)
    for t in sorted(trades, key=lambda t: t['entry']):
        if t['side'] > 0:
            by_code[t['code']].append(t)
    counts = Counter()
    for day, code in missing_c2:
        own = by_code[code]
        old = next((t for t in reversed(own) if t['entry'] < day), None)
        if any(t['entry'] == day for t in own):
            counts['opened'] += 1
        elif old is None:
            counts['no_previous_long'] += 1
        elif old['exit'] >= day:
            counts['held' if old['exit'] > day else 'exit_today'] += 1
        else:
            counts['flat_after_exit'] += 1
    return dict(counts)


def market_pnl(trades, market):
    values = defaultdict(list)
    for t in trades:
        for when in ('entry', 'exit'):
            values[when, market[t[when]], 'long' if t['side'] > 0 else 'short'].append(t['pnl'])
    return [dict(when=k[0], regime=k[1], side=k[2], n=len(v), wins=sum(p > 0 for p in v),
                 gains=math.fsum(p for p in v if p > 0), losses=math.fsum(p for p in v if p < 0),
                 net=math.fsum(v)) for k, v in sorted(values.items())]


def samples(retries, x):
    assert len(retries) >= 10
    A, ci, di = (x[k] for k in ('A', 'ci', 'di'))
    picks = (retries[i*(len(retries)-1)//9] for i in range(10))
    result = []
    for r in picks:
        t = r['trade']
        j, signal = ci[t['code']], di[r['signal']['day']]
        days = {signal-1, signal, di[t['entry']], di[t['exit']], di[r['prior']['exit']]}
        bars = [dict(day=x['days'][d], **bar(A, d, j), e21=float(A['e21'][d, j])) for d in sorted(days)]
        result.append(dict(r, bars=bars))
    return result


def main():
    dn.resources(OUT)
    q = H.J.Q
    final = ex1.read(OUT/'results.json')
    diagnosis = ex1.read(ex1.OUT/'diagnosis.json')
    with (ex1.OUT/'c2-only.csv').open() as source:
        missing_c2 = {(r['day'], r['code']) for r in csv.DictReader(source) if r['reason'] == 'retry_path_absent'}
    assert len(missing_c2) == 88
    excluded = {r['leg']['key'] for r in diagnosis['cases'] if r['leg'] and r['leg']['daily_cost']}
    assert all(q.sha(path) == sha for path, sha in final['sources'].items())
    checks, detail, draw = Counter(), {}, []
    max_error = 0.
    with ((OUT/'review.json').open('w') as out, (OUT/'runs.jsonl').open() as rows,
          gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers):
        context = dk2.open_selection()
        local = H.J.level_zero(context)
        small = dict(local, ci={str(c): i for i, c in enumerate(local['A']['codes'])})
        for run_line, ledger_line in zip(rows, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, pool, seed, lev = key = tuple(row[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            assert key == tuple(ledger[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            assert q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
            x = small if pool == 'L0' else context
            error, pnl = accounting.cash_audit(ledger, row, x)
            max_error = max(max_error, error)
            accounting.score_audit(ledger, row, x)
            assert dn.period_results(ledger['curve']) == row['periods']
            checks['accounts'] += 1
            checks['trades'] += len(ledger['trades'])
            checks['days'] += len(ledger['curve']['days'])
            actual = check_retries(ledger, row, small) if arm in orders.VARIANTS else []
            checks['new_retries'] += len(actual)
            if not seed:
                trades = ledger['trades']
                history = prior.retries(trades, x) if pool == 'L0' else []
                checks['nominal_short_attempts'] += len(row.get('short_attempts', []))
                if pool == 'L0' and arm == final['best'] and lev == 'L2.8':
                    draw = samples(actual, x)
                actual_keys = {(r['trade']['entry'], r['trade']['code']) for r in actual}
                detail[' '.join((pool, arm, lev))] = dict(pnl=pnl,
                    stages=prior.segment_stages(ledger, row, x, excluded),
                    market=market_pnl(trades, diagnosis['market']),
                    retries=retry_totals(history) if pool == 'L0' else None,
                    new_retries=len(actual), c2_overlap=sorted(actual_keys & missing_c2),
                    c2_days=c2_days(trades, missing_c2) if pool == 'L0' else {},
                    new_retry_attempts=dict(Counter(a['reason'] for a in ledger['attempts']
                        if a['kind'] == 'daily_signal_open_retry')),
                    short_trades=[t for t in trades if t['kind'] == 's_r036_close'],
                    new_stop_day0=sum(r['trade']['why'] == 'stop_day0' for r in actual),
                    openings=dict(Counter(r['reason'] for r in ledger.get('openings', []))))
        assert checks['accounts'] == final['count'] and len(draw) == 10
        dn.write_row(out, dict(checks=dict(checks), max_equity_error=max_error, detail=detail,
                               samples=draw, daily_cost=sorted(excluded)))
    print(dict(checks), max_error, flush=True)


if __name__ == '__main__':
    main()
