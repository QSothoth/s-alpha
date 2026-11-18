"""Rebuild account metrics and write the eight-case daily-bar audit."""
from collections import Counter, defaultdict
import csv
import gzip
import json
import math
import statistics

from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX2 import review as retry_audit

from .run import BASE, H, OUT, VARIANTS, dk2, dn, ex1, ex2, resources


def bars(x, j, d):
    A = x['A']
    values = {k: float(A[k][d, j]) for k in ('open', 'high', 'low', 'close', 'e9', 'e21')}
    return {k: v if math.isfinite(v) else None for k, v in values.items()}


def trade_marks(trade, x, settings):
    """Yield marked shares and cumulative net liquidation P&L at each close."""
    j = x['ci'][trade['code']]
    di, days = x['di'], x['days']
    entry, exit_ = di[trade['entry']], di[trade['exit']]
    buy, sell = settings['buy_cost'], settings['sell_cost']
    events = defaultdict(list)
    for e in trade['executions']:
        events[e['time']].append(e)
    shares, cash, mark = 0., 0., trade['fill']
    for d in range(entry, exit_ + 1):
        for e in events[days[d]]:
            if e['action'] == 'end':
                continue
            quantity, price = e['shares'], e['price']
            if e['action'] in ('entry', 'add'):
                cash -= quantity * price * (1 + buy)
                shares += quantity
            else:
                cash += quantity * price * (1 - sell)
                shares -= quantity
        close = float(x['A']['close'][d, j])
        if math.isfinite(close) and close > 0:
            mark = close
        value = max(shares, 0.) * mark
        yield d, value, cash + value * (1 - sell)
    accounting.near(cash + value * (1 - sell), trade['pnl'])


def giveback(trades, x, settings):
    ratio, risk, peak_value = [], [], []
    for t in trades:
        if t['side'] < 0 or t['why'] == 'end':
            continue
        peak = max(t['pnl'], max(mark for _, _, mark in trade_marks(t, x, settings)))
        if peak > 0:
            giveback = peak - t['pnl']
            initial_risk = (t['fill'] - t['stop']) * t['executions'][0]['shares']
            ratio.append(giveback / peak)
            risk.append(giveback / initial_risk)
            peak_value.append(peak)
    return dict(n=len(ratio), fraction=statistics.median(ratio), r=statistics.median(risk),
                total_fraction=math.fsum(p*g for p, g in zip(peak_value, ratio, strict=True))/math.fsum(peak_value))


def verify_exits(ledger, row, x):
    trades = [t for t in ledger['trades'] if t['side'] > 0]
    exits = [t for t in trades if t['why'] == 'close_stop']
    A, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    assert len(exits) == row['close_exits_checked']
    for t in exits:
        j = ci[t['code']]
        signal, fill = map(di.__getitem__, (t['trail_signal'], t['exit']))
        opening = A['open'][signal+1:fill+1, j]
        assert signal < fill and not any(o > 0 and math.isfinite(o) for o in opening[:-1])
        assert opening[-1] > 0 and math.isfinite(opening[-1])
        accounting.near(t['executions'][-1]['price'], float(opening[-1]))
    if row['arm'] == 'X1':
        assert not any(e['action'] == 'trim' for t in trades for e in t['executions'])
    if not ledger['stop_trace']:
        return len(exits), 0
    traces = defaultdict(list)
    for s in ledger['stop_trace']:
        traces[s['code'], s['entry']].append(s)
    options = row['exit_rule']
    for t in trades:
        j = ci[t['code']]
        armed, use_ema21, line = False, False, t['stop']
        width = t['fill'] - t['stop']
        for s in traces[t['code'], t['entry']]:
            d = di[s['day']]
            close = float(A['close'][d, j])
            trigger = options['ema21_after_r']
            use_ema21 |= trigger is not None and close >= t['fill'] + trigger * width
            active = float(A['e21'][d, j]) if use_ema21 else line
            if math.isfinite(active):
                accounting.near(s['active'], active)
            else:
                assert s['active'] is None
            assert s['signal'] == (close < active)
            if s['signal']:
                assert t['trail_signal'] == s['day'] or (t['why'] == 'end' and s['day'] == t['exit'])
            else:
                armed |= close >= t['fill'] + width
                if armed and not use_ema21:
                    atr = accounting.prior_atr(A, d, j)
                    ema = float(A['e9'][d, j])
                    if atr is not None and math.isfinite(ema):
                        line = max(line, ema - options['atr_buffer'] * atr)
            if use_ema21:
                assert s['next'] is None
            else:
                accounting.near(s['next'], line)
    return len(exits), len(ledger['stop_trace'])


def weight_no_half(captures, excluded):
    return {k for k, c in captures.items()
            if k not in excluded and (c['max_weight'] or 0.) >= .10 and (c['capture'] or 0.) < .5}


def case_positions(x, leg, row, ledger):
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    trades = [t for t in ledger['trades'] if t['code'] == leg['code'] and t['side'] > 0
              and t['entry'] <= leg['peak_date'] and t['exit'] >= leg['first_date']]
    positions = []
    for t in trades:
        weight = max((value / equity[x['days'][d]] for d, value, _ in trade_marks(t, x, row['settings'])
                      if leg['first'] <= d <= leg['peak']), default=0.)
        positions.append((t, weight))
    return sorted(positions, key=lambda p: (-p[1], p[0]['entry']))


def show_cases(x, selected, accounts, csv_out, markdown_out):
    lines = ['# EX4 · 八段离场自审', '',
             '样本为 EX2 R1、种子 0、L2.8 达到 10% 收盘权重仍未吃到半段的全部 8 段。每组先按段内收盘权重选出 R1 的主仓，然后对照同日入场；若该笔未成交，标明并展示候选中段内权重最高的一笔。',
             '日 K 表列出展示仓各臂的破线与成交日，以及 R1 破线前一日。逐日 CSV 覆盖四臂在这八段内所有重叠的多头持仓，从各自入场到离场，含三条均线保护口径、3R／5R 预挂价、判定及成交价。空格表示对应仓位当天没有收盘判定。', '',
             '[八段逐日与成交 CSV](/root/replication-jobs/ex4/segments.csv)', '']
    fields = ['segment', 'arm', 'entry', 'day', 'open', 'high', 'low', 'close', 'e9', 'e21',
              'atr14', 'ema9_minus_half_atr', 'ema9_minus_atr', 'active', 'next', 'signal',
              'initial_stop', 'resting_3r', 'resting_5r', 'executions', 'max_weight', 'capture']

    def fmt(value):
        return '—' if value is None else f'{value:.3f}'

    writer = csv.DictWriter(csv_out, fields)
    writer.writeheader()
    for leg in selected:
        code, key = leg['code'], leg['key']
        j = x['ci'][code]
        lines.extend([f"## {code} · {leg['first_date']} 至 {leg['peak_date']}", '',
            '| 诊断 | 段内最高权重 | 吃到 | 展示仓入场 | 仓内最高权重 | 破线收盘 | 实际离场、价及原因 |',
            '| --- | ---: | ---: | --- | ---: | --- | --- |'])
        shown = {}
        for arm, (row, ledger) in accounts.items():
            cap = row['captures'][key]
            positions = case_positions(x, leg, row, ledger)
            if arm == BASE:
                base, _ = positions[0]
            trace = {(s['entry'], s['day']): s for s in ledger['stop_trace'] if s['code'] == code}
            match = next((p for p in positions if p[0]['entry'] == base['entry']), None)
            if match or positions:
                trade, weight = match or positions[0]
                note = '' if match else '（替代仓）'
                final = trade['executions'][-1]
                lines.append(f"| {arm} | {cap['max_weight']:.1%} | {cap['capture']:.1%} | "
                             f"{trade['entry']}{note} | {weight:.1%} | {trade.get('trail_signal') or '—'} | "
                             f"{trade['exit']} {final['price']:.3f} {trade['why']} |")
                shown[arm] = trade, trace
            else:
                lines.append(f"| {arm} | {cap['max_weight']:.1%} | {cap['capture']:.1%} | — | — | — | — |")
            for t, weight in positions:
                width = t['fill'] - t['stop']
                events = defaultdict(list)
                for e in t['executions']:
                    events[e['time']].append(dict(action=e['action'], price=e['price'], shares=e['shares']))
                for d in range(x['di'][t['entry']], x['di'][t['exit']]+1):
                    day = x['days'][d]
                    market = bars(x, j, d)
                    atr = accounting.prior_atr(x['A'], d, j)
                    line = market['e9']
                    s = trace.get((t['entry'], day), {})
                    writer.writerow(dict(segment=key, arm=arm, entry=t['entry'], day=day, **market, atr14=atr,
                        ema9_minus_half_atr=line-.5*atr if line is not None and atr is not None else None,
                        ema9_minus_atr=line-atr if line is not None and atr is not None else None,
                        **{k: s.get(k) for k in ('active', 'next', 'signal')}, initial_stop=t['stop'],
                        resting_3r=t['fill']+3*width if row['exit_rule']['trim'] else None,
                        resting_5r=t['fill']+5*width if row['exit_rule']['trim'] else None,
                        executions=json.dumps(events[day]), max_weight=weight, capture=cap['capture']))
        lines.extend(['', '| 日 K | 开 | 高 | 低 | 收 | R1 保护 | X1 保护 | X2 保护 | X3 保护 |',
                      '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |'])
        prior = x['di'][base.get('trail_signal') or base['exit']] - 1
        dates = {x['days'][prior]}
        for t, _ in shown.values():
            dates.add(t['exit'])
            if t.get('trail_signal'):
                dates.add(t['trail_signal'])
        for d in sorted(x['di'][day] for day in dates):
            day = x['days'][d]
            market = bars(x, j, d)
            cols = [fmt(market[k]) for k in ('open', 'high', 'low', 'close')]
            for arm in accounts:
                trade, trace = shown.get(arm, ({}, {}))
                value = trace.get((trade.get('entry'), day), {})
                cols.append(fmt(value.get('active')) + ('＊' if value.get('signal') else ''))
            lines.append('| ' + ' | '.join([day, *cols]) + ' |')
        lines.append('')
    lines.extend(['＊表示该收盘确认破线。若当晚产生待成交离场单，下一可交易开盘的成交价见上表。', ''])
    markdown_out.write('\n'.join(lines))


def review(csv_out, markdown_out, json_out):
    q = H.J.Q
    final = ex1.read(OUT/'results.json')
    assert all(q.sha(path) == digest for path, digest in {**final['sources'], **final['inputs']}.items())
    prior = ex1.read(ex2.OUT/'review.json')
    excluded = set(prior['daily_cost'])
    old = {lev: prior['detail'][f'L0 R1 {lev}'] for lev in ex2.LEVERAGES}
    expected = weight_no_half(old['L2.8']['stages'], excluded)
    assert len(expected) == 8
    base_audit, metrics, nominal = {}, {}, {}
    checks, max_error = Counter(), 0.
    x = dk2.open_selection()
    local = H.J.level_zero(x)
    small = dict(local, ci={str(c): i for i, c in enumerate(local['A']['codes'])})
    with (ex2.OUT/'runs.jsonl').open() as rows, gzip.open(ex2.OUT/'ledgers.jsonl.gz', 'rt') as historical:
        for run_line, ledger_line in zip(rows, historical, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            if row['pool'] == 'L0' and row['arm'] == BASE and not row['seed']:
                actual = retry_audit.check_retries(ledger, row, small)
                assert len(actual) == old[row['leverage']]['new_retries']
                base_audit[row['leverage']] = dict(Counter(r['signal']['chain'] for r in actual))
    with (OUT/'runs.jsonl').open() as rows, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers:
        for run_line, ledger_line in zip(rows, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            key = tuple(row[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            assert key == tuple(ledger[k] for k in ('arm', 'pool', 'seed', 'leverage'))
            assert q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
            arm, pool, seed, leverage = key
            context = small if pool == 'L0' else x
            error, pnl = accounting.cash_audit(ledger, row, context)
            max_error = max(max_error, error)
            accounting.score_audit(ledger, row, context)
            assert row['periods'] == dn.period_results(ledger['curve'])
            exits, trace = verify_exits(ledger, row, context)
            checks.update(accounts=1, trades=len(ledger['trades']), close_exits=exits, stop_trace=trace)
            if pool == 'L0':
                checks['r1_retries'] += len(retry_audit.check_retries(ledger, row, small))
            if not seed:
                misses = weight_no_half(row['captures'], excluded)
                if arm == BASE and pool == 'L0' and leverage == 'L2.8':
                    assert misses == expected
                longs = [t for t in ledger['trades'] if t['side'] > 0]
                metrics[f'{pool} {arm} {leverage}'] = dict(pnl=pnl, misses=sorted(misses),
                    recovered=sorted(k for k in expected if (row['captures'][k]['capture'] or 0.) >= .5),
                    weight_lost=sorted(k for k in expected if (row['captures'][k]['max_weight'] or 0.) < .1),
                    giveback=giveback(longs, context, row['settings']),
                    trims=sum(e['action'] == 'trim' for t in longs for e in t['executions']))
                if pool == 'L0' and leverage == 'L2.8':
                    nominal[arm] = row, ledger
    assert checks['accounts'] == final['count'] and set(nominal) == {BASE, *VARIANTS}
    selected = [leg for leg in x['snap']['legs'] if leg['key'] in expected]
    assert len(selected) == 8 and len(base_audit) == 2
    show_cases(small, selected, nominal, csv_out, markdown_out)
    dn.write_row(json_out, dict(historical_retry_chains=base_audit, checks=dict(checks),
                               max_equity_error=max_error, detail=metrics))
    print(dict(checks), f'equity error {max_error:.2g}', f'peak RSS {resources():.1f} MiB', flush=True)


def main():
    resources()
    # The frozen panel loader installs the offline input/output guard.
    with ((OUT/'segments.csv').open('x', encoding='utf-8', newline='') as csv_out,
          (OUT/'SELF_REVIEW_CN.md').open('x', encoding='utf-8') as markdown_out,
          (OUT/'review.json').open('x', encoding='utf-8') as json_out):
        review(csv_out, markdown_out, json_out)


if __name__ == '__main__':
    main()
