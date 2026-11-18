"""Render the frozen audit sample from completed C1 trade paths."""

REASONS = {
    'add_risk': '整笔含费风险', 'gross': '总敞口', 'single_cap': '单票上限',
    'minimum': '最小成交额', 'protection': '次开跌破原保护', 'average_cost': '次开未站上均价',
    'trim': '分批', 'ema21': '21 EMA 清仓', 'cost_protection': '成本保护清仓',
    'ema9_atr_protection': 'EMA9−0.5 ATR 保护清仓', 'initial_protection': '初始保护清仓',
    'end_mark': '期末仍持有', 'stop': '盘中止损', 'gap_stop': '跳空止损',
}
STATUS = {
    'filled': '成交', 'target_full': '当前权重已达目标或余量过小',
    'gross_full': '敞口不足', 'open_below_protection': '次开未过保护或均价',
    'risk_full': '整笔风险无额度',
}


def sample(events):
    def has(event, reason):
        return any(e['reason'] == reason for e in event['disposals'])

    predicates = (
        lambda e: e['status'] == 'open_below_protection',
        lambda e: e['status'] == 'gross_full',
        lambda e: e['status'] == 'target_full',
        lambda e: e['leverage'] == 'L2.8' and e['code'] == 'US.RGTI' and 'add_risk' in e['losses'],
        lambda e: e['leverage'] == 'L2.8' and e['code'] == 'US.QBTS' and 'add_risk' in e['losses'],
        lambda e: has(e, 'cost_protection'),
        lambda e: has(e, 'ema9_atr_protection'),
        lambda e: has(e, 'trim') and has(e, 'ema21') and not e['losses'],
        lambda e: has(e, 'trim') and 'add_risk' in e['losses'] and e['leverage'] == 'L1',
        lambda e: e['remaining_shares'] > 0.,
    )
    selected = []
    used = set()
    for predicate in predicates:
        match = next((e for e in events if (e['leverage'], e['code'], e['entry']) not in used
                      and predicate(e)), None)
        if match:
            selected.append(match)
            used.add((match['leverage'], match['code'], match['entry']))
    for event in events:
        key = event['leverage'], event['code'], event['entry']
        if len(selected) == 10:
            break
        if key not in used:
            selected.append(event)
            used.add(key)
    assert len(selected) == 10
    return selected


def write(audit, path):
    all_events = sorted((e for events, _ in audit.values() for e in events),
                        key=lambda e: (e['proof_day'], e['code'], e['leverage']))
    chosen = sample(all_events)
    lines = [
        '# EX9 · 十次证实逐日自审', '',
        '样本来自 C1 两档杠杆的 L0 种子 0。每类取最早证实，依次覆盖次开取消、敞口拒单、目标已满、'
        'EX8 两个重点标的、成本保护、EMA9−0.5 ATR 保护、分批后 EMA21、L1 风险截量和期末持仓。缺类时按日期补足。'
        '同一档杠杆同一笔持仓只抽一次。', '',
        '股数以初始权益 1 为单位。该级余股与分批卖出按成交时各批股数同比例分配。'
        '持有天数按有该级余股的收盘数计。期末估值仍计入当日持仓。逐日表从证实收盘起列至原仓离场或期末。', '',
        '[全部证实事件](/root/replication-jobs/ex9/events.jsonl) · [原始 C1 明细](/root/replication-jobs/ex6/baseline.json)', '',
    ]
    for n, event in enumerate(chosen, 1):
        lev, code, entry, proof_day, day = (event[k] for k in
                                            ('leverage', 'code', 'entry', 'proof_day', 'day'))
        detail = '、'.join(f'{REASONS[k]} {v:.6f}' for k, v in event['losses'].items()) or '—'
        disposal = '，'.join(f'{s["day"]} {REASONS.get(s["reason"], s["reason"])} {s["shares"]:.6f} 股'
                            for s in event['disposals']) or '—'
        lines.extend([
            f'## {n}. {code} · {lev} · {proof_day} 第 {event["stage"]} 级', '',
            f'原仓 {entry}，{day} 次开 {event["price"]:.4f}。'
            f'目标 {event["target"]:.2%}，实际从 {event["weight_before"]:.2%} 到 {event["weight_after"]:.2%}。'
            f'{STATUS[event["status"]]}。扣减成交额 {detail}。'
            f'原保护 {event["pre_cost_floor"]:.4f}，均价 {event["basis"]:.4f}，冻结保护 {event["stop"]:.4f}。', '',
            f'该级实际增加 {event["filled_shares"]:.6f} 股，有 {event["close_sessions"]} 个持仓收盘，'
            f'按期初股数折合 {event["share_weighted_sessions"]:.2f} 个满额收盘。'
            f'卖出归因 {disposal}。期末未退出 {event["remaining_shares"]:.6f} 股。', '',
            '| 日期 | 开盘 | 收盘 | 收盘总股数 | 该级余股 | 收盘权重 | 活跃离场线 | 执行 |',
            '| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |',
        ])
        for row in audit[lev][1][code, entry]:
            if row['day'] < proof_day:
                continue
            trace = row['line']
            line = '—'
            if trace and trace['active'] is not None:
                line = f'{trace["active"]:.4f}' + (' 21 EMA' if trace['next'] is None else '')
                if trace['signal']:
                    line += ' 触发'
            actions = [f'{REASONS.get(a["action"], a["action"])} {a["shares"]:.6f} @ {a["price"]:.4f}'
                       for a in row['actions']]
            if row['day'] == proof_day:
                actions.append(f'收盘确认第 {event["stage"]} 级')
            if row['day'] == day and event['status'] != 'filled':
                actions.append(STATUS[event['status']])
            lines.append(f'| {row["day"]} | {row["open"]:.4f} | {row["close"]:.4f} | {row["shares"]:.6f} '
                         f'| {row["added_left"].get(proof_day, 0.):.6f} | {row["weight"]:.2%} '
                         f'| {line} | {"，".join(actions) or "—"} |')
        lines.append('')
    with path.open('x') as stream:
        stream.write('\n'.join(lines))
