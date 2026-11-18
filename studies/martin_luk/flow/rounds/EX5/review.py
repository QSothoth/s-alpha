"""Reconcile saved EX5 accounts and render the eight frozen EX4 segments."""
from collections import Counter, defaultdict
import csv
import gzip
import json

from studies.martin_luk.flow.rounds.DK5.review import opening_audit
from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX2 import review as retries
from studies.martin_luk.flow.rounds.EX3 import review as ex3_review
from studies.martin_luk.flow.rounds.EX4 import review as exits

from .run import ADD, BASE, BEST_EXIT, H, OUT, dk2, dn, ex1, ex2, key, resources

near = accounting.near


def verify_proofs(ledger, row, x, proof):
    """Rebuild both the add-risk floor and the live exit line from daily bars."""
    traces, pending = defaultdict(dict), defaultdict(dict)
    for s in ledger['stop_trace']:
        traces[s['code'], s['entry']][s['day']] = s
    for e in ledger['proof_attempts']:
        orders = pending[e['code'], e['entry']]
        assert e['proof_day'] not in orders
        orders[e['proof_day']] = e
    A, di, ci = (x[k] for k in ('A', 'di', 'ci'))
    buy, sell = (row['settings'][name] for name in ('buy_cost', 'sell_cost'))
    buffer, trigger = (row['exit_rule'][name] for name in ('atr_buffer', 'ema21_after_r'))
    counts = Counter()
    proof_multiples = proof.get('r_multiples', ()) if proof else ()
    for t in ledger['trades']:
        if t['side'] < 0:
            assert not any(e['action'] == 'add' for e in t['executions'])
            continue
        ident = t['code'], t['entry']
        j = ci[t['code']]
        events = defaultdict(list)
        for e in t['executions']:
            events[e['time']].append(e)
        stop, fill = t['stop'], t['fill']
        width, basis = fill - stop, fill
        shares = cash = 0.
        stage, armed, use_ema21 = 0, False, False
        exit_line = previous = None
        daily = traces.pop(ident, {})
        orders = pending.pop(ident, {})
        for day in sorted(daily.keys() | events.keys()):
            d = di[day]
            for e in events[day]:
                qty, price, action = e['shares'], e['price'], e['action']
                if action == 'add':
                    assert previous and previous['status'] == 'filled' and previous['day'] == day
                    assert e['proof_day'] == previous['proof_day'] and e['stage'] == stage + 1
                    near(e['stop_before'], stop)
                    near(e['stop'], previous['stop'])
                    near(e['basis_before'], basis)
                    near(e['held_before'], shares)
                    near(e['trade_cash_before'], cash)
                    near(price, float(A['open'][d, j]))
                    near(e['ema_floor'], float(A['e9'][d-1, j]) - .5 * accounting.prior_atr(A, d-1, j))
                    near(e['target'], proof['targets'][stage])
                    assert price > max(basis, e['stop']) and qty > 0
                    stop = e['stop']
                    stage += 1
                    counts[f'stage_{stage}_fills'] += 1
                if action in ('entry', 'add'):
                    basis = (shares * basis + qty * price) / (shares + qty)
                    shares += qty
                    cash -= qty * price * (1 + buy)
                else:
                    shares -= qty
                    cash += qty * price * (1 - sell)
                if action == 'add':
                    risk = -(cash + shares * stop * (1 - sell))
                    near(risk, e['risk_at_stop'])
                    if proof['risk_fraction'] is None:
                        assert e['risk_budget'] is None
                    else:
                        near(e['risk_budget'], proof['risk_fraction'] * e['equity_after'])
                        assert risk <= e['risk_budget'] + 1e-10
                    assert e['weight_after'] <= e['target'] + 1e-10
            trace = daily.get(day)
            if not trace:
                continue
            market = exits.bars(x, j, d)
            close, ema9, ema21 = (market[k] for k in ('close', 'e9', 'e21'))
            use_ema21 |= trigger is not None and close >= fill + trigger * width
            active = ema21 if use_ema21 else exit_line if exit_line is not None else stop
            if active is None:
                assert trace['active'] is None
            else:
                near(trace['active'], active)
            breach = active is not None and close < active
            assert trace['signal'] == breach
            if breach:
                assert t['trail_signal'] == day or (t['why'] == 'end' and t['exit'] == day)
            else:
                armed |= close >= fill + width
                atr = accounting.prior_atr(A, d, j) if armed else None
                if ema9 is not None and atr is not None:
                    if buffer != .5:
                        exit_line = max(active, ema9 - buffer * atr)
                    stop = max(stop, ema9 - .5 * atr)
            if use_ema21:
                assert trace['next'] is None
            else:
                near(trace['next'], exit_line if exit_line is not None else stop)
            attempt = orders.pop(day, None)
            if attempt:
                assert not breach and di[attempt['day']] == d + 1
                assert attempt['stage'] == stage + 1 <= len(proof['targets'])
                selected = ema21 if stage == 1 and proof['second_stage_ema'] == 'e21' else ema9
                multiple = proof_multiples[stage] if proof_multiples else stage + 1
                assert close >= fill + multiple * width and close > selected
                floor = max(stop, basis, ema9 - .5 * accounting.prior_atr(A, d, j))
                near(attempt['stop'], floor)
                if attempt['status'] == 'open_below_protection':
                    assert A['open'][d+1, j] <= floor
                if stage == 1 and (ema9 is None or close <= ema9):
                    counts['stage_2_below_or_at_ema9'] += 1
                counts['attempts'] += 1
            previous = attempt
        assert not orders
    assert not pending and not traces
    assert counts['attempts'] == len(ledger['proof_attempts'])
    assert row['proof'] == dict(Counter(e['status'] for e in ledger['proof_attempts']))
    assert counts['stage_1_fills'] + counts['stage_2_fills'] == row['proof'].get('filled', 0)
    return dict(counts)


def fmt(value):
    return '—' if value is None else f'{value:.3f}'


def second_half_weight_days(x, row, ledger):
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    by_code = defaultdict(set)
    for leg in x['snap']['legs']:
        middle = (leg['first'] + leg['peak']) // 2
        by_code[leg['code']].update(range(middle + 1, leg['peak'] + 1))
    return sum(value / equity[str(x['days'][d])]
               for trade in ledger['trades'] if trade['side'] > 0 and trade['code'] in by_code
               for d, value, _ in exits.trade_marks(trade, x, row['settings'])
               if d in by_code[trade['code']])


def show_cases(x, selected, accounts, csv_out, markdown):
    lines = ['# EX5 · 八段日 K 自审', '',
             '样本沿用 EX4 的八段。R1 在种子 0、L2.8 的这些段均曾到 10% 收盘权重，捕获低于半段。'
             '每臂展示段内最高权重仓。逐日 CSV 保留该臂所有重叠仓和真实成交。', '',
             '表中按对应账户的日 K 记录破线与实际离场。成交动作 end 表示期末估值。', '',
             '[八段逐日行情、保护线和执行记录](/root/replication-jobs/ex5/segments.csv)', '']
    columns = ['segment', 'arm', 'entry', 'day', 'open', 'high', 'low', 'close', 'e9', 'e21',
               'active', 'next', 'signal', 'executions', 'proof_attempt', 'weight', 'capture']
    summaries = []
    writer = csv.DictWriter(csv_out, columns)
    writer.writeheader()
    for leg in selected:
        code, segment = leg['code'], leg['key']
        j = x['ci'][code]
        lines.extend([f"## {code} · {leg['first_date']} 至 {leg['peak_date']}", '',
                      '| 诊断 | 段捕获 | 段最高权重 | 展示仓入场 | 加仓次数 | 确认离场 | 实际离场与原因 |',
                      '| --- | ---: | ---: | --- | ---: | --- | --- |'])
        details = []
        for arm, (row, ledger) in accounts.items():
            cap = row['captures'][segment]
            positions = exits.case_positions(x, leg, row, ledger)
            summary = [arm, f'{cap["capture"] or 0.:.1%}', f'{cap["max_weight"] or 0.:.1%}']
            if not positions:
                lines.append('| ' + ' | '.join(summary + ['—']*4) + ' |')
                continue
            lead = positions[0][0]
            count = sum(e['action'] == 'add' for e in lead['executions'])
            end = lead['executions'][-1]
            lines.append('| ' + ' | '.join(summary + [lead['entry'], str(count),
                         lead.get('trail_signal') or '—',
                         f'{end["time"]} {end["price"]:.3f} {end["action"]}']) + ' |')
            summaries.append(dict(segment=segment, arm=arm, capture=cap['capture'], entry=lead['entry'],
                                  exit=lead['exit'], why=lead['why'], additions=count,
                                  pnl=lead['pnl'], weight=cap['max_weight']))
            stop = {(s['entry'], s['day']): s for s in ledger['stop_trace'] if s['code'] == code}
            proof = {(p['entry'], p['proof_day']): p for p in ledger['proof_attempts'] if p['code'] == code}
            for t, weight in positions:
                events = defaultdict(list)
                for e in t['executions']:
                    events[e['time']].append(e)
                highlighted = {t['entry'], t['exit'], t.get('trail_signal')}
                highlighted.update(e['time'] for e in t['executions'] if e['action'] == 'add')
                highlighted.update(e['proof_day'] for e in t['executions'] if e.get('proof_day'))
                for d in range(x['di'][t['entry']], x['di'][t['exit']]+1):
                    day = str(x['days'][d])
                    trail = stop.get((t['entry'], day), {})
                    order = proof.get((t['entry'], day))
                    market = exits.bars(x, j, d)
                    actions = events.get(day, [])
                    writer.writerow(dict(segment=segment, arm=arm, entry=t['entry'], day=day,
                        **market, active=trail.get('active'), next=trail.get('next'), signal=trail.get('signal'),
                        executions=json.dumps(actions), proof_attempt=json.dumps(order),
                        weight=weight, capture=cap['capture']))
                    if t is not lead or day not in highlighted:
                        continue
                    note = [f'{e["action"]} {e["price"]:.3f}' +
                            (f'（第 {e["stage"]} 阶，成交后 {e["weight_after"]:.1%}，'
                             f'加仓保护 {e["stop"]:.3f}）' if e.get('stage') else '') for e in actions]
                    if order:
                        note.append(f'第 {order["stage"]} 阶收盘确认')
                    details.append('| ' + ' | '.join([arm, day, *(fmt(v) for v in market.values()),
                        fmt(trail.get('active')) + ('＊' if trail.get('signal') else ''),
                        '，'.join(note) or '—']) + ' |')
        lines.extend(['', '| 诊断 | 日期 | 开 | 高 | 低 | 收 | 9 EMA | 21 EMA | 离场线 | 执行 |',
                      '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |',
                      *details, ''])
    lines.append('＊表示收盘低于当日活跃离场线。次开已离场的仓位没有当天收盘判定。')
    markdown.write('\n'.join(lines) + '\n')
    return summaries


def review(out, csv_out, markdown, summary):
    resources(out)
    q = H.J.Q
    result = ex1.read(out/'results.json')
    assert all(q.sha(path) == digest for path, digest in {**result['sources'], **result['inputs']}.items())
    diagnosis = ex1.read(ex1.OUT/'diagnosis.json')
    ex2_review = ex1.read(ex2.OUT/'review.json')
    excluded = set(ex2_review['daily_cost'])
    expected = exits.weight_no_half(ex2_review['detail']['L0 R1 L2.8']['stages'], excluded)
    assert len(expected) == 8
    x = dk2.open_selection()
    assert x['pins'] == result['pins']
    local = H.J.level_zero(x)
    small = dict(local, ci={str(c): i for i, c in enumerate(local['A']['codes'])})
    detail, accounts, checks = {}, {}, Counter()
    max_close, max_open = 0., 0.
    with (out/'runs.jsonl').open() as runs, gzip.open(out/'ledgers.jsonl.gz', 'rt') as ledgers:
        for run_line, ledger_line in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(run_line), json.loads(ledger_line)
            arm, pool, seed, lev = key(row)
            assert key(ledger) == key(row)
            assert q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            context = small if pool == 'L0' else x
            cash_error, pnl = accounting.cash_audit(ledger, row, context)
            max_close = max(max_close, cash_error)
            accounting.score_audit(ledger, row, context)
            assert dn.period_results(ledger['curve']) == row['periods']
            if proof := row['proof_policy']:
                checked = verify_proofs(ledger, row, context, proof)
                max_open = max(max_open, opening_audit(ledger, row, context))
                close_exits, _ = exits.verify_exits(dict(ledger, stop_trace=[]), row, context)
                checks.update(checked)
            else:
                checked = {}
                close_exits, _ = exits.verify_exits(ledger, row, context)
            if pool == 'L0':
                checks['retry_fills'] += len(retries.check_retries(ledger, row, small))
            trades = ledger['trades']
            checks.update(accounts=1, trades=len(trades), exits=close_exits, stop_traces=len(ledger['stop_trace']))
            if seed == 0:
                added = [t for t in trades if any(e['action'] == 'add' for e in t['executions'])]
                closed = [t for t in added if t['why'] != 'end']
                detail[f'{pool} {arm} {lev}'] = dict(pnl=pnl, proofs=checked, add_trades=len(added),
                    closed_adds=len(closed), winners_after_add=sum(t['pnl'] > 0 for t in closed),
                    market=retries.market_pnl(trades, diagnosis['market']),
                    second_half_weight_days=second_half_weight_days(context, row, ledger),
                    stages=ex3_review.segment_review(ledger, row, context, excluded,
                                                    ex3_review.nominal_days(ledger, context, pool)),
                    concentration=ex3_review.annual_concentration(ledger),
                    retries=retries.retry_totals(ex3_review.prior.retries(trades, context)) if pool == 'L0' else None,
                    giveback=exits.giveback(trades, context, row['settings']))
                if pool == 'L0' and lev == 'L2.8' and arm in (BASE, BEST_EXIT, ADD, 'C1', result['best']):
                    accounts[arm] = row, ledger
    assert checks['accounts'] == result['count']
    selected = [leg for leg in small['snap']['legs'] if leg['key'] in expected]
    assert len(selected) == 8
    cases = show_cases(small, selected, accounts, csv_out, markdown)
    dn.write_row(summary, dict(checks=dict(checks), max_close_error=max_close, max_open_error=max_open,
                              detail=detail, cases=cases, rss_mib=resources(out)))
    print(dict(checks), f'equity errors {max_close:.3g} close, {max_open:.3g} open', flush=True)


def main(out=OUT):
    with ((out/'segments.csv').open('w', newline='') as csv_out,
          (out/'SELF_REVIEW_CN.md').open('w', encoding='utf-8') as markdown,
          (out/'review.json').open('w') as summary):
        review(out, csv_out, markdown, summary)


if __name__ == '__main__':
    main()
