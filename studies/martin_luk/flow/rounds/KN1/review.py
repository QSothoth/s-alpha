"""Capture and render ten independently marked trades from the frozen audit account."""
from collections import defaultdict
import json

from studies.martin_luk.flow.rounds.EX4.review import bars, trade_marks
from studies.martin_luk.flow.rounds.PF1.fit import probability


def samples(context, row, ledger, watchlist, known, path):
    di, ci, days = (context[k] for k in ('di', 'ci', 'days'))
    curve = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    holdings, stops, proofs = defaultdict(dict), defaultdict(dict), defaultdict(dict)
    for order in ledger['entries']:
        holdings[order['code']][order['day']] = order
    for stop in ledger['stop_trace']:
        stops[stop['code'], stop['entry']][stop['day']] = stop
    for proof in ledger['proof_attempts']:
        proofs[proof['code'], proof['entry']][proof['proof_day']] = proof
    output = []
    for own in (True, False):
        eligible = sorted((t for t in ledger['trades'] if t['side'] > 0 and (t['code'] in known) == own),
                          key=lambda t: (t['pnl'], t['entry'], t['code']))
        assert len(eligible) >= 5
        for quantile in range(5):
            trade = eligible[(len(eligible)-1)*quantile//4]
            code, entry = trade['code'], trade['entry']
            execution = holdings[code][entry]
            signal = di[entry] - (execution['phase'] == 'open')
            events = defaultdict(list)
            for event in trade['executions']:
                events[event['time']].append(event)
            history = []
            for d, value, marked in trade_marks(trade, context, row['settings']):
                day = days[d]
                score = watchlist[d].get(code)
                history.append(dict(day=day, cutoff=days[d-1], price=bars(context, ci[code], d),
                                    probability=float(probability(score)) if score is not None else None,
                                    weight=value / curve[day], marked_pnl=marked, events=events[day],
                                    stop=stops[code, entry].get(day), proof=proofs[code, entry].get(day)))
            output.append(dict(known=own, code=code, entry=entry, exit=trade['exit'], why=trade['why'],
                               phase=execution['phase'], pnl=trade['pnl'], initial_stop=trade['stop'],
                               signal_cutoff=days[signal-1],
                               entry_probability=float(probability(watchlist[signal][code])), days=history))
    with path.open('x', encoding='utf-8') as stream:
        json.dump(output, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')


def table(columns, rows):
    return ['| ' + ' | '.join(columns) + ' |', '| ' + ' | '.join(['---'] * len(columns)) + ' |',
            *['| ' + ' | '.join(map(str, fields)) + ' |' for fields in rows]]


def show(value, fmt='.2f'):
    return '—' if value is None else format(value, fmt)


def render(cases, cutoff):
    lines = ['# KN1 · 十笔逐日自审', '',
             f'K10 合并拟合、L2.8、种子 0 的名单概率阈值为 {cutoff:.8f}。按净盈亏最小、'
             '25%、50%、75% 及最大位置，各取已知多头代码和其他代码五笔。每日概率读自表内前夜，'
             '概率列的 — 表示当日未进 K10 名单。权重按当日收盘净值计，逐笔盈亏按当日估值退出并扣费，'
             '单位为账户期初权益的百分比。期末 end 为估值。', '']
    assert sum(c['known'] for c in cases) == 5 and len(cases) == 10
    assert len({(c['code'], c['entry']) for c in cases}) == 10
    for i, case in enumerate(cases, 1):
        group = '已知多头代码' if case['known'] else '其他代码'
        phase = {'close': '收盘代理', 'open': '开盘'}[case['phase']]
        assert case['entry_probability'] > cutoff
        lines += [f"## {i} · {case['code']} · {case['entry']} · {group}", '',
                  f"首仓信号截点 {case['signal_cutoff']}，偏好概率 {case['entry_probability']:.8f}，"
                  f"{phase}建仓，首仓保护位 {case['initial_stop']:.4f}。{case['exit']} {case['why']}，"
                  f"该笔净盈亏 {case['pnl']:+.4%}。", '']
        rows = []
        for day in case['days']:
            px, stop, proof = day['price'], day['stop'] or {}, day['proof']
            orders = [f"{e['action']} {e['shares']:.6f} @ {e['price']:.4f}" for e in day['events']]
            if proof:
                orders.append(f"{proof['stage']} 阶确认 → {proof['day']} {proof['status']}")
            prices = [show(px[k], '.4f') for k in ('open', 'high', 'low', 'close', 'e9', 'e21')]
            rows.append([day['day'], day['cutoff'], show(day['probability'], '.8f'), *prices,
                         show(day['weight'], '.3%'), show(day['marked_pnl'], '+.4%'),
                         show(stop.get('active'), '.4f') + ('＊' if stop.get('signal') else ''),
                         '，'.join(orders) or '—'])
        lines += table(('日期', '名单截点', '偏好概率', '开', '高', '低', '收', 'EMA9', 'EMA21',
                        '收盘权重', '逐笔累积盈亏', '活跃离场线', '成交与证实'), rows) + ['']
    return '\n'.join(lines + ['＊为收盘破线，实际退出看成交流水。', ''])
