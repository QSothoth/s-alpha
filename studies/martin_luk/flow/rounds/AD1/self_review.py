"""Select five promptly closed and five surviving actual P2 fills."""
from collections import defaultdict

from studies.martin_luk.flow.rounds.EX4.review import bars, trade_marks

from .report import index, percent, read_accounts, table
from .run import ARMS, LEVELS, OUT, POOLED, Q, cy1, kn1

OUTCOMES = {'survived': '五日存活', 'cleared': '五日内清出'}


def priority(row, event):
    return (LEVELS.index(row['leverage']), row['seed'],
            event['fill_day'], event['code'], ARMS.index(row['arm']))


def select(accounts):
    selected, seen = defaultdict(dict), set()
    for ledger in kn1.jsonl(OUT / 'ledgers.jsonl.gz', compressed=True):
        key = index(ledger)
        row = accounts[key]
        assert key not in seen and row['curve'] == ledger['curve']
        assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        seen.add(key)
        if row['year'] != POOLED:
            continue
        assert len(ledger['fast_events']) == row['adds'].get('filled', 0)
        for e in ledger['fast_events']:
            if e['outcome'] not in OUTCOMES:
                continue
            unique = (e['code'], e['entry'], e['day'])
            if row['seed'] != 0 or row['leverage'] != 'L2.8':
                continue
            top = selected[e['outcome']]
            rank = priority(row, e)
            if unique not in top or rank < top[unique][0]:
                top[unique] = (rank, key, e)
                if len(top) > 10:
                    del top[max(top, key=lambda k: top[k][0])]
    assert seen == accounts.keys()
    cases, used = [], set()
    for outcome in OUTCOMES:
        count = 0
        for _, key, event in sorted(selected[outcome].values(), key=lambda case: case[0]):
            unique = tuple(event[k] for k in ('code', 'entry', 'day'))
            if unique in used:
                continue
            used.add(unique)
            cases.append((key, event))
            count += 1
            if count == 5:
                break
        assert count == 5, outcome
    return cases


def daily(context, row, ledger, event):
    code, entry = event['code'], event['entry']
    deal, = (t for t in ledger['trades'] if (t['code'], t['entry']) == (code, entry))
    opened, = (p for p in ledger['entries'] if (p['code'], p['day']) == (code, entry))
    add, = (e for e in deal['executions'] if e['action'] == 'add')
    assert add['time'] == event['fill_day'] and add['proof_day'] == event['day']
    assert add['target'] == .30 and deal['exit'] == event['exit']
    stop = {s['day']: s for s in ledger['stop_trace'] if (s['code'], s['entry']) == (code, entry)}
    fills = defaultdict(list)
    for e in deal['executions']:
        fills[e['time']].append(e)
    curve = dict(zip(row['curve']['days'], row['curve']['equity'], strict=True))
    days, ci = context['days'], context['ci']
    lines = [f"### {OUTCOMES[event['outcome']]} · {code} · {row['arm']} · {row['leverage']} · 种子 {row['seed']}",
             '',
             f"试仓 {entry} 成交 {deal['fill']:.4f}，首仓 {percent(opened['weight'])}，"
             f"初始保护 {deal['stop']:.4f}。{event['day']} 收盘首次确认盈利，前夜 {event['cutoff']}，"
             f"PF1 2024–25 合并拟合概率 {event['probability']:.6%}，切点 {event['threshold']:.6%}，"
             f"K10 {'在' if event['k10'] else '未在'}榜。", '',
             f"{add['time']} 次开 {add['price']:.4f} 加仓，成交后 {percent(add['weight_after'])}，"
             f"加仓保护 {add['stop']:.4f}，含费风险 {percent(add['risk_at_stop'] / add['equity_after'], True)}。"
             f"{deal['exit']} {'估值' if deal['why'] == 'end' else '全平'}（`{deal['why']}`），"
             f"整笔账户损益 {percent(deal['pnl'], True)}（两年期初权益口径）。", '']
    def entries():
        for d, value, net in trade_marks(deal, context, row['score_inputs']['settings']):
            day = days[d]
            market = bars(context, ci[code], d)
            trace = stop.get(day, {})
            actions = ', '.join(f"{e['action']} {e['shares']:.6f} @ {e['price']:.4f}" for e in fills[day])
            if day == event['day']:
                actions = f'{actions} P2 收盘证实'.strip()
            fmt = lambda v: f'{v:.4f}' if v is not None else '—'
            yield (day, *(fmt(market[k]) for k in ('open', 'high', 'low', 'close')),
                   fmt(trace.get('active')) + ('＊' if trace.get('signal') else ''),
                   percent(value / curve[day]), f'{curve[day]:.6f}', percent(net, True), actions or '—')
    lines += table(('交易日', '开', '高', '低', '收', '当日离场线', '收盘权重', '账户净值',
                    '净清算损益', '执行'), entries())
    return lines


def main():
    accounts, seal = read_accounts()
    cases = select(accounts)
    required = defaultdict(list)
    for rank, (key, event) in enumerate(cases):
        required[key].append((rank, event))
    context, _ = cy1.diagnose.frozen_context()
    Q.OUT = OUT
    assert context['pins'] == seal['pins']['data']
    reviews = {}
    for ledger in kn1.jsonl(OUT / 'ledgers.jsonl.gz', compressed=True):
        key = index(ledger)
        for rank, event in required.get(key, ()):
            reviews[rank] = daily(context, accounts[key], ledger, event)
        if len(reviews) == len(cases):
            break
    assert len(reviews) == 10
    lines = ['# AD1 · 十次快加仓逐日账', '',
             '全池实际成交中固定抽五笔在五个交易日后仍有仓位，五笔在加仓当天或随后五个交易日内全平。'
             '用主跑 L2.8、种子 0，按成交日期、股票和候选顺序取样，同一股票、首仓日及证实日只抽一次。'
             '逐日账从首仓列至全平或期末估值。＊表示收盘破离场线，次日开盘成交另列。', '']
    for rank in range(len(cases)):
        lines.extend([*reviews[rank], ''])
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n'.join(lines), encoding='utf-8')
    print('Verified 10 unique filled P2 events and their daily marks.', flush=True)


if __name__ == '__main__':
    main()
