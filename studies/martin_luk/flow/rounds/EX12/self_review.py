"""Render the two fixed trades and six preregistered add cases from the saved books."""
from collections import defaultdict
import gzip
import json

from studies.martin_luk.flow.rounds.EX4.review import bars, trade_marks

from .run import OUT, Q, accounts, ex1, ex5

FIXED = (('US.RGTI', '2025-09-09'), ('US.QBTS', '2025-09-08'))
ACTIONS = {'entry': '首仓', 'add': '加仓', 'trim': '分批', 'close_stop': '次开清仓', 'end': '期末估值'}


def fmt(value, style='.4f'):
    return '—' if value is None else format(value, style)


def trade_key(trade):
    return trade['code'], trade['entry']


def detail(row, ledger, x, trade):
    dates = x['days']
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    marks = {str(dates[d]): (value / equity[str(dates[d])], pnl)
             for d, value, pnl in trade_marks(trade, x, row['settings'])}
    events = defaultdict(list)
    for e in trade['executions']:
        label = ACTIONS.get(e['action'], e['action'])
        weight = f"，至 {e['weight_after']:.2%}" if 'weight_after' in e else ''
        events[e['time']].append(f"{label} {e['shares']:.6f} 股 @ {e['price']:.4f}{weight}")
    for attempt in ledger['proof_attempts']:
        if trade_key(attempt) == trade_key(trade):
            stage = attempt['stage']
            events[attempt['proof_day']].append(f"收盘证实第 {stage} 级，保护 {attempt['stop']:.4f}")
            if attempt['status'] != 'filled':
                events[attempt['day']].append(f"次开 {attempt['status']}")
    stops = {t['day']: t for t in ledger['stop_trace'] if trade_key(t) == trade_key(trade)}
    return marks, events, stops


def daily_table(lines, x, code, sides, start, end):
    titles = ['日期', '开盘', '收盘', '9 EMA']
    for arm in sides:
        titles.extend([f'{arm} 收盘权重', f'{arm} 活跃离场线', f'{arm} 逐日损益', f'{arm} 确认与成交'])
    lines.extend(['| ' + ' | '.join(titles) + ' |', '| ' + ' | '.join(['---'] * len(titles)) + ' |'])
    j = x['ci'][code]
    for d in range(start, end + 1):
        day = str(x['days'][d])
        panel = bars(x, j, d)
        values = [day, *(fmt(panel[k]) for k in ('open', 'close', 'e9'))]
        for marks, events, stops in sides.values():
            weight, pnl = marks.get(day, (None, None))
            stop = stops.get(day, {})
            active = fmt(stop.get('active')) + ('＊' if stop.get('signal') else '')
            values.extend([fmt(weight, '.2%'), active, fmt(pnl, '+.2%'), '，'.join(events[day]) or '—'])
        lines.append('| ' + ' | '.join(values) + ' |')
    lines.append('')


def render(x, best, books):
    lines = [
        '# EX12 · 两笔逐日账与六次加仓抽查', '',
        f'样本取第 0 级 L2.8 种子 0，不可比诊断。固定两笔从首仓到实际退出逐日对照 C1 与 {best}。'
        '逐日损益按当天收盘假定全部清算的累计含费值，以账户期初权益为分母。表内＊表示收盘确认离场。'
        '成交权重按开盘加仓完成后计，收盘权重按日终权益计。', '',
    ]
    for code, entry in FIXED:
        sides, last = {}, []
        lines.extend([f'## {code} · {entry}', ''])
        for arm in ('C1', best):
            row, ledger = books[arm]
            trade = next(t for t in ledger['trades'] if trade_key(t) == (code, entry))
            parts = [f"{e['time']} @ {e['price']:.4f}，成交后 {e['weight_after']:.2%}"
                     for e in trade['executions'] if e['action'] == 'add']
            lines.append(f"{arm} 首仓 {trade['fill']:.4f}，初始保护 {trade['stop']:.4f}，"
                         f"加仓 {'、'.join(parts) or '无'}。{trade['exit']} {trade['why']}，"
                         f"净贡献 {trade['pnl']:+.2%}。")
            sides[arm] = detail(row, ledger, x, trade)
            last.append(trade['exit'])
        lines.append('')
        daily_table(lines, x, code, sides, x['di'][entry], x['di'][max(last)])

    lines.extend(['## 六次加仓抽查', '',
                  '每年按执行日、代码、入场日排序，取首笔、中位笔及末笔。偶数笔取中间两笔中靠后的一笔。', ''])
    row, ledger = books[best]
    fills = sorted((e['time'], t['code'], t['entry'], t, e)
                   for t in ledger['trades'] if trade_key(t) not in FIXED
                   for e in t['executions'] if e['action'] == 'add')
    orders = {(e['code'], e['entry'], e['proof_day']): e for e in ledger['proof_attempts']}
    for year in ('2024', '2025'):
        group = [item for item in fills if item[0].startswith(year)]
        assert len(group) >= 3
        for label, item in zip(('首笔', '中位笔', '末笔'), (group[0], group[len(group)//2], group[-1]), strict=True):
            day, code, entry, trade, fill = item
            signal = fill['proof_day']
            order = orders[code, entry, signal]
            held = order['held'] / order['equity']
            risk = fill['risk_at_stop'] / fill['equity_after']
            rooms = {k: v for k, v in order['rooms'].items() if v is not None}
            limiter = min(rooms, key=rooms.get)
            age = x['di'][trade['exit']] - x['di'][day]
            end = f"期末仍在仓（{age} 个交易日后估值）" if trade['why'] == 'end' else (
                f"{trade['exit']} {trade['why']}（{age} 个交易日后清仓）")
            lines.extend([
                f'### {year} {label} · {code} · {day}', '',
                f"首仓 {entry} @ {trade['fill']:.4f}。{signal} 收盘证实，{day} 开盘 "
                f"{fill['price']:.4f} 成交，仓位 {held:.2%} → {fill['weight_after']:.2%}，"
                f"保护 {fill['stop']:.4f}，整笔含费风险 {risk:.2%}，最先达到的额度为 {limiter}。{end}。", '',
            ])
            daily_table(lines, x, code, {best: detail(row, ledger, x, trade)},
                        x['di'][signal] - 1, min(x['di'][day] + 1, x['di'][ledger['curve']['days'][-1]]))
    lines.extend(['额度字段中 `add_risk` 是整笔风险上限，`single_cap` 与 `stage_target` 都是 30%，'
                  '`gross` 是账户敞口。逐笔成交及加仓尝试见 [回放账本](/root/replication-jobs/ex12/ledgers.jsonl.gz)。', ''])
    return '\n'.join(lines)


def main():
    best = ex1.read(OUT/'results.json')['best']
    books = {}
    with (OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers:
        for a, b in zip(runs, ledgers, strict=True):
            row = json.loads(a)
            if row['pool'] == 'L0' and row['leverage'] == 'L2.8' and row['seed'] == 0:
                if row['arm'] in ('C1', best):
                    books[row['arm']] = row, json.loads(b)
            if len(books) == 2:
                break
    context = accounts.Accounts()
    Q.OUT = OUT
    report = render(context.local, best, books)
    with (OUT/'SELF_REVIEW_CN.md').open('x') as out:
        out.write(report)
    print(f'2 fixed trades, 6 add cases, {ex5.resources(OUT):.1f} MiB')


if __name__ == '__main__':
    main()
