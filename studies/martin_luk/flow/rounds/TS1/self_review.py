"""Select and reconstruct ten actual trial trades from the seed-zero ledgers."""

import argparse
from collections import defaultdict
from pathlib import Path

from studies.martin_luk.flow.rounds.EX4.review import bars, trade_marks
from studies.martin_luk.flow.rounds.KN1.review import show, table
from studies.martin_luk.flow.rounds.LK1.likeness import read_rows

from .engine import ADR_STAGES, NARROW
from .report import publish
from .run import OUT, Q, ex1, kn4

SAMPLE = (
    ('TS-a', 'narrow', '2024'), ('TS-a', 'narrow', '2025'), ('TS-b', 'narrow', '2025'),
    ('TS-a', 'time', '2024'), ('TS-c', 'time', '2025'),
    ('TS-a', 'confirmed', '2024'), ('TS-a', 'confirmed', '2025'),
    ('TS-b', 'confirmed', '2024'), ('TS-b', 'confirmed', '2025'), ('TS-c', 'confirmed', '2025'),
)


def samples(out, accounts, x):
    selected, used = {}, set()
    for ledger in read_rows(out / 'ledgers.jsonl.gz'):
        arm = ledger['arm']
        if arm == 'G1' or (ledger['pool'], ledger['seed'], ledger['leverage']) != ('full', 0, 'L2.8'):
            continue
        row = accounts[arm]
        assert Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256']
        trials = {(r['code'], r['entry']): r for r in ledger['trials']}
        exits = {(r['code'], r['entry']): r for r in ledger['trial_exits']}
        trades = sorted((t for t in ledger['trades'] if t['side'] > 0), key=lambda t: (t['entry'], t['code']))
        for version, reason, year in SAMPLE:
            if version != arm:
                continue
            for trade in trades:
                if not trade['entry'].startswith(year):
                    continue
                key = trade['code'], trade['entry']
                if key in used:
                    continue
                trial = trials[key]
                event = exits.get(key)
                if reason == 'confirmed':
                    adds = [e for e in trade['executions'] if e['action'] == 'add']
                    if (trial['proof'] is None or not adds or trade['why'] == 'end' or trade['pnl'] <= 0
                            or x['di'][trade['exit']] - x['di'][adds[0]['time']] < 5):
                        continue
                elif not event or event['reason'] != reason:
                    continue
                selected[arm, reason, year] = (row, ledger, trade, trial, event)
                used.add(key)
                break
    assert selected.keys() == set(SAMPLE), set(SAMPLE) - selected.keys()
    return [selected[key] for key in SAMPLE]


def daily(x, row, ledger, trade, trial, exit_event):
    code, entry = trade['code'], trade['entry']
    arm, j = row['arm'], x['ci'][code]
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    events = defaultdict(list)
    traces = {r['day']: r for r in ledger['stop_trace'] if (r['code'], r['entry']) == (code, entry)}
    attempts = {r['proof_day']: r for r in ledger['proof_attempts'] if (r['code'], r['entry']) == (code, entry)}
    for e in trade['executions']:
        events[e['time']].append(e)
    entry_record, = [e for e in ledger['entries'] if (e['code'], e['day']) == (code, entry)]
    history = []
    stage = 0
    for d, value, profit in trade_marks(trade, x, row['settings']):
        day = str(x['days'][d])
        stage += sum(e['action'] == 'add' for e in events[day])
        trade_events = []
        for e in events[day]:
            message = f"{e['action']} {e['price']:.3f} × {e['shares']:.6f}"
            if e['action'] == 'entry':
                message = f"{entry_record['phase']} {message}（{entry_record['weight']:.2%}）"
            if e['action'] == 'add':
                message += f"（{e['weight_after']:.2%}）"
            trade_events.append(message)
        tags = [label for key, label in (('progress', '首个 >0.5 ADR'), ('proof', '证实'),
                                         ('narrow', '低点证伪'), ('timeout', '五日证伪'))
                if trial[key] == day]
        observed = traces.get(day)
        if observed and observed['signal'] and trial['narrow'] != day:
            tags.append('X3 破线')
        order = attempts.get(day)
        if order:
            tags.append(f"第 {order['stage']} 级次开 {order['day']} {order['status']}")
        floor = observed['active'] if observed else None
        if day == entry and not observed and arm in NARROW:
            floor = trial['low']
        threshold = None
        if observed and stage < 2:
            if arm == 'TS-b':
                if trial['adr'] is not None:
                    threshold = trade['fill'] + trial['adr'] * ADR_STAGES[stage]
            else:
                threshold = trade['fill'] + (trade['fill'] - trade['stop']) * (stage+1)
        history.append(dict(day=day, **bars(x, j, d), floor=floor, threshold=threshold, signals=tags,
                            actions=trade_events, weight=value/equity[day], profit=profit))
    return dict(arm=arm, code=code, entry=entry, exit=trade['exit'], close_reason=trade['why'],
                ret=trade['ret_invested'], pnl=trade['pnl'], trial=trial, trial_exit=exit_event,
                entry_phase=entry_record['phase'], days=history)


def render(cases):
    lines = ['# TS1 · 十笔试仓逐日自审', '',
             '全池 L2.8 种子 0。逐年、逐方案按入场日和代码抽取首个合格样本。'
             '五笔证伪覆盖低点和时间两类，五笔证实样本均实际加仓、加仓后至少持有五日、闭合净赢。', '',
             '仓位按当日收盘净值记，净损益按交易内累计现金及按收盘估价出售余股计算。'
             '价格保留三位用于阅读，判断按未舍入日 K。保护取当日收盘检查线，证实价取当日下一档门槛，交易动作为实际成交。', '']
    for index, case in enumerate(cases, 1):
        trial, event = case['trial'], case['trial_exit']
        disposition = ('低点证伪' if event['reason'] == 'narrow' else '时间证伪') if event else '证实后持有'
        lines.extend([f"## {index}. {case['arm']} {case['code']} · {disposition}", '',
                      f"{case['entry']} 至 {case['exit']}，离场为 {case['close_reason']}，"
                      f"整笔含费收益 {case['ret']:+.2%}，固定一 ADR 金额 {show(trial['adr'], '.3f')}。", '',
                      *table(('日期', '开', '高', '低', '收', '9EMA', '21EMA', '保护', '证实价',
                              '收盘判定', '实际成交（价 × 股）', '收盘仓位', '净损益 / 期初权益'),
                             ((r['day'], *(show(r[k], '.3f') for k in
                               ('open', 'high', 'low', 'close', 'e9', 'e21', 'floor', 'threshold')),
                               '、'.join(r['signals']) or '—', '、'.join(r['actions']) or '—',
                               show(r['weight'], '.2%'), show(r['profit'], '+.3%')) for r in case['days'])), ''])
    return lines[:-1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUT)
    out = parser.parse_args().output
    seal = ex1.read(out / 'manifest.json')
    assert seal['count'] == 104
    x, _ = kn4.frozen_context()
    Q.OUT = out
    assert x['pins'] == seal['pins']
    accounts = {r['arm']: r for r in read_rows(out / 'accounts.jsonl')
                if (r['pool'], r['seed'], r['leverage']) == ('full', 0, 'L2.8')}
    cases = [daily(x, *sample) for sample in samples(out, accounts, x)]
    assert len(cases) == 10 and sum(c['trial_exit'] is not None for c in cases) == 5
    assert len({(c['arm'], c['code'], c['entry']) for c in cases}) == 10
    with (out / 'self_review.json').open('x', encoding='utf-8') as stream:
        kn4.kn3.dn.write_row(stream, cases)
    publish(out, 'SELF_REVIEW_CN.md', render(cases))


if __name__ == '__main__':
    main()
