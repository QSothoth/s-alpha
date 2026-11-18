"""Render the six preregistered Q1 early-exit segments from actual executions."""
from collections import defaultdict

from studies.martin_luk.flow.rounds.EX4.review import bars
from studies.martin_luk.flow.rounds.EX12.self_review import detail, fmt

from .run import BASE, RULES, accounts


def render(x, books):
    _, _, early = books[BASE]
    cases = sorted((e for e in early if e['segment'].split(':')[1].startswith('2025')),
                   key=lambda e: (e['two_r_day'] is not None, e['add_weight'] is None,
                                  e['exit'], e['segment'], e['entry']))
    selected = {}
    for item in cases:
        selected.setdefault(item['segment'], item)
    chosen = list(selected.values())[:6]
    assert len(chosen) == 6, (len(chosen), cases)
    lines = [
        '# EX14 · 六个 2025 年提前清仓段', '',
        '样本来自 L0 L2.8 种子 0，不可比诊断。严格按预登记只有三个 2R 前、峰前清仓的不同公开段。'
        '另补同账户三个达到 2R 后、峰前被 X3 清仓的公开段，供核对共同的 EMA21 规则。'
        '两类均先取已实际加仓的事件，再按清仓日期及段键排序，每段只取一次。'
        '逐日账从段首和焦点首仓日中较早的一日起列至段峰。', '',
        '每组的线为当晚实际比较的保护价和下一根待用固定价。＊表示当晚跌破，'
        'EMA21 启动后的下一根用当日 EMA21。加仓事件里的保护价用于 Q1 定仓。'
        '收盘权重按各自账户日终权益计算。损益为本笔截至当晚的累计含费清算值，占两年期初权益。'
        '同日清仓和重开时，两笔分别列出。', '',
    ]
    for case in chosen:
        key = case['segment']
        code, start, end = key.split(':')
        j = x['ci'][code]
        lo, hi = x['di'][min(start, case['entry'])], x['di'][end]
        milestone = f"首次达到 2R 为 {case['two_r_day']}。" if case['two_r_day'] else '触发时尚未达到 2R。'
        lines.extend([f'## {code} · {start} 至 {end}', '',
                      f"Q1 焦点首仓 {case['entry']}，{case['signal']} 收盘触发，"
                      f"{case['exit']} 开盘清仓。加仓后权重 {fmt(case['add_weight'], '.2%')}，"
                      f"段内下一首仓 {case['reentry'] or '无'}。{milestone}", ''])
        sides = {}
        capture = {}
        for arm in RULES:
            row, ledger, _ = books[arm]
            capture[arm] = row['captures'][key]['capture']
            by_day = defaultdict(list)
            for trade in ledger['trades']:
                if trade['code'] != code or trade['side'] != 1:
                    continue
                if trade['exit'] < x['days'][lo] or trade['entry'] > end:
                    continue
                marks, events, stops = detail(row, ledger, x, trade)
                for day in sorted(marks.keys() | events.keys() | stops.keys()):
                    if not x['days'][lo] <= day <= end:
                        continue
                    weight, pnl = marks.get(day, (None, None))
                    stop = stops.get(day)
                    by_day[day].append((trade['entry'], stop, weight, pnl, events.get(day, [])))
            sides[arm] = by_day
        lines.extend(['半段捕获比例为 ' + '，'.join(f'{a} {fmt(capture[a], ".1%")}' for a in RULES) + '。', ''])
        case['capture'] = capture
        titles = ['日期', '开', '高', '低', '收', 'EMA9', 'ATR14', 'EMA21']
        for arm in RULES:
            titles.extend([f'{arm} 当晚线 → 下一根', f'{arm} 权重／损益及成交'])
        lines.extend(['| ' + ' | '.join(titles) + ' |', '| ' + ' | '.join(['---'] * len(titles)) + ' |'])
        for d in range(lo, hi + 1):
            day = str(x['days'][d])
            panel = bars(x, j, d)
            atr = accounts.accounting.prior_atr(x['A'], d, j)
            prices = [panel[k] for k in ('open', 'high', 'low', 'close', 'e9')] + [atr, panel['e21']]
            values = [day, *(fmt(p) for p in prices)]
            for arm in RULES:
                protection, positions = [], []
                for entry, stop, weight, pnl, events in sides[arm].get(day, []):
                    if stop:
                        tail = fmt(stop['next']) if stop['next'] is not None else 'EMA21'
                        protection.append(f"{fmt(stop['active'])}{'＊' if stop['signal'] else ''} → {tail}")
                    held = f"{entry[5:]} {fmt(weight, '.2%')}／{fmt(pnl, '+.2%')}"
                    positions.append('，'.join((held, *events)))
                values.extend(['<br>'.join(protection) or '—', '<br>'.join(positions) or '—'])
            lines.append('| ' + ' | '.join(values) + ' |')
        lines.append('')
    lines.extend(['[预登记](PREREG_CN.md) · [逐笔成交与保护线](/root/replication-jobs/ex14/ledgers.jsonl.gz)', ''])
    return '\n'.join(lines), chosen
