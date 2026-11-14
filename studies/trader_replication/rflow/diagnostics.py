"""Whole-ledger mechanism rates with explicit denominators and missing inputs."""
from bisect import bisect_right
from collections import defaultdict
import math

LABELS = {'unpicked': '过滤池当晚非冷却且未点名', 'late_break': '5日观察期后才首次突破',
          'top3_cooldown': '原始前三名处于冷却', 'max_open': '尝试被持仓数挡',
          'daily_limit': '尝试被每日笔数挡', 'small_entry': '首笔仓位 <10%',
          'double_stop': '首笔由两倍止损距离定仓决定',
          'retry_in_cooldown': '止损后剩余冷却期内再出信号', 'profitable_rotate': '盈利仓被换出'}


def rate(n, denominator, definition, missing=None):
    return dict(n=n, denominator=denominator, rate=n/denominator if denominator and n is not None and not missing else None,
                definition=definition, missing=missing)


def measure(account, *, A=None, picks=None, rules=None, nights=None, cooldown=10, observation=5):
    """Optional nights contain actual pool, raw top3, cooldown and picked code lists.

    Sizing uses the saved filled-trade risk budget and requested-risk trace.
    No strategy is run and no account fields are added or changed.
    """
    saved = account
    record = saved.get('candidate', saved)
    trades = record.get('trades', [])
    longs = [t for t in trades if t.get('side') == 1]
    unknown_side = any(t.get('side') not in (-1, 1) for t in trades)
    attempts = record.get('attempts')
    ie = [a for a in attempts or [] if a.get('kind', '').startswith('ie47')]
    rows = {}
    for key, reasons in (('max_open', {'max_open'}),
                         ('daily_limit', {'daily_long', 'daily_all', 'daily_kind'})):
        missing = '缺 attempts 或实际拒绝原因' if attempts is None or any('reason' not in a for a in ie) else None
        rows[key] = rate(sum(a.get('reason') in reasons for a in ie) if not missing else None, len(ie),
                         '全部 IE47 尝试，按实际拒绝原因计；同票、年限额不并入每日限额',
                         missing)
    missing_rotate = unknown_side or any('why' not in t or 'r' not in t for t in longs)
    rows['profitable_rotate'] = rate(sum(t['why'] == 'rotate' and t['r'] > 0 for t in longs)
        if not missing_rotate else None, len(longs),
        '全部多头新开交易，含期末 end；整笔净 R >0 且终止原因为 rotate',
        '缺交易方向、终止原因或净 R' if missing_rotate else None)

    if nights is None:
        for key in ('unpicked', 'top3_cooldown'):
            rows[key] = rate(None, None, '实际点名夜按代码与夜计',
                             '缺逐夜过滤池、未排冷却的原始前三名及冷却快照')
    else:
        n, d, top, top_d = 0, 0, 0, 0
        for night in nights:
            pool, blocked, picked = map(set, (night['pool'], night['cooldown'], night['picked']))
            n += len(pool-blocked-picked)
            d += len(pool)
            top += sum(code in blocked for code in night['top3'])
            top_d += len(night['top3'])
        rows['unpicked'] = rate(n, d, '实际点名夜的全部过滤池名夜；分子为非冷却且未点名')
        rows['top3_cooldown'] = rate(top, top_d, '实际点名夜未排冷却的原始前三名逐项计数')

    calendar = list(map(str, A['days'])) if A is not None else None
    di = {d: i for i, d in enumerate(calendar)} if calendar else {}
    if A is None or picks is None:
        rows['late_break'] = rate(None, None, '完整观察窗点名为分母', '缺选择期日 K 或实际逐夜点名')
    else:
        ci = {str(c): j for j, c in enumerate(A['codes'])}
        nominations = defaultdict(list)
        for day, codes in sorted(picks.items()):
            for code in codes:
                nominations[code].append(di[day])
        late, completed = 0, 0
        for code, indices in nominations.items():
            j = ci[code]
            for k, born in enumerate(indices):
                if born+observation >= len(calendar):
                    continue
                completed += 1
                end = indices[k+1] if k+1 < len(indices) else len(calendar)-1
                first = next((d for d in range(born+1, end+1)
                              if A['close'][d, j] > A['high'][d-1, j]), None)
                late += first is not None and first > born+observation
        rows['late_break'] = rate(late, completed,
            '全部观察窗完整的点名；第6日起、下次点名前首次收盘越前高，末次截至样本末')

    stops = [t for t in longs if t.get('kind', '').startswith('ie47')
             and t.get('why') in ('stop', 'gap_stop', 'close_stop')]
    missing_stop = (unknown_side or any('why' not in t for t in longs) or
                    any(t.get('observed') not in di or t.get('exit') not in di for t in stops))
    if calendar is None or attempts is None or missing_stop:
        rows['retry_in_cooldown'] = rate(None, None, '完整剩余冷却窗的多头止损为分母',
                                        '缺交易日历、止损 observed/exit 或 attempts')
    else:
        by_code = defaultdict(list)
        for a in attempts:
            if not (a.get('kind', '').startswith('ie47') or
                    a.get('kind') in ('persistent_close_pdh', 'roster_close_pdh')):
                continue
            by_code[a['code']].append(a['day'])
        for days in by_code.values():
            days.sort()
        n, total, signals = 0, 0, 0
        for trade in stops:
            end = di[trade['observed']]+cooldown
            if di[trade['exit']] < end < len(calendar):
                total += 1
                days = by_code[trade['code']]
                count = bisect_right(days, calendar[end])-bisect_right(days, trade['exit'])
                n += count > 0
                signals += count
        rows['retry_in_cooldown'] = dict(rate(n, total,
            '原生IE47止损在点名后第10日前且余窗完整；退出当日不计，后续信号含生命周期与名册'),
            signals=signals)

    risks = {(r.get('code'), r['day']): r for r in saved.get('risk_track', {}).get('long_risks', [])}
    entries = [t for t in longs if t.get('kind', '').startswith('ie47')]
    small, doubled, available = 0, 0, 0
    for trade in entries:
        risk = risks.get((trade['code'], trade['entry']), {}).get('requested_risk')
        fills = [e for e in trade.get('executions', []) if e['action'] == 'entry']
        budget, width = trade.get('risk_budget'), trade.get('risk_pct')
        if not (rules and risk and budget and width and len(fills) == 1 and
                (rules.get('probe_hard_mult') or rules.get('proof_risk'))):
            continue
        # wf05_engine stores risk_budget = 2 * requested_fraction * batch_equity.
        equity = budget/(2*risk)
        fraction = fills[0]['price']*fills[0]['shares']/equity
        risk_fraction = risk/(width*max(1., rules.get('probe_hard_mult', 0.)))
        available += 1
        small += fraction < .1
        doubled += not rules.get('stop_sizing_1r') and rules.get('probe_hard_mult') == 2 and math.isclose(
            fraction, risk_fraction, rel_tol=1e-7, abs_tol=1e-10)
    missing = None if available == len(entries) else '缺原始定仓规则、requested_risk、risk_budget 或首笔成交；不缩小分母'
    rows['small_entry'] = rate(small if not missing else None, len(entries),
        '全部 IE47 实际新开多头；首笔成交额除以该批次定仓权益', missing)
    rows['double_stop'] = rate(doubled if not missing else None, len(entries),
        '全部 IE47 实际新开多头；2R 风险额等于实际首笔额，恰好同额约束并列归风险', missing)
    return {key: rows[key] for key in LABELS}


def render(rows):
    lines = ['全部为选择期台账报告项，不进入匹配度。缺输入或零分母不写成 0%。', '',
             '| 机制 | 分子 / 分母 | 发生率 | 定义或缺失 |', '|---|---:|---:|---|']
    for key, label in LABELS.items():
        row = rows[key]
        value = '不可算' if row['missing'] or row['rate'] is None else f"{row['rate']:.2%}"
        count = '—' if row['n'] is None else f"{row['n']}/{row['denominator']}"
        lines.append(f"| {label} | {count} | {value} | {row['missing'] or row['definition']} |")
    return lines
