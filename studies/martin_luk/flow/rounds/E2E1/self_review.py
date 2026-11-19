"""Render actual E-a entry, proof, trim and exit paths around four public examples."""
from collections import defaultdict
from hashlib import sha256


from studies.martin_luk.flow.rounds.LK1.likeness import read_rows

from .diagnose import OUT, load
from .report import show, table
from .run import reading
from .signals import Features

CASES = ('US.SMCI:2024-01-05', 'US.SOFI:2024-11-05', 'US.IONQ:2025-05-08', 'US.HOOD:2025-05-07')


def events(trades, code):
    days = defaultdict(list)
    for trade in trades:
        if trade['code'] != code:
            continue
        for e in trade['executions']:
            action = e['action']
            if action == 'entry':
                category = f'B {trade["channel"]}'
            elif action == 'add':
                category = '加'
                days[e['proof_day']].append('1R 证实→次开加')
            elif action == 'end':
                category = '期末标记'
            else:
                category = f'S {action}'
                if 'signal_day' in e:
                    days[e['signal_day']].append(f'{action}→次开')
            days[e['time']].append(f'{category} {e["price"]:.3f}')
    return days


def review(context, panel, features, stages, ledger, local, g, limits):
    days, code = context['days'], g['code']
    j, first, peak = context['ci'][code], g['first'], g['peak']
    n = len(days)
    full_e, local_e = (events(l['trades'], code) for l in (ledger, local))
    own = [t for t in ledger['trades'] if t['code'] == code and t['entry'] <= days[min(n-1, peak+5)]
           and t['exit'] >= days[first-5]]
    stop_map = defaultdict(list)
    for item in ledger['stops']:
        if item['j'] == j:
            stop_map[item['d']].append(item)
    attempt_map = defaultdict(list)
    for item in ledger['attempts']:
        if item['code'] == code:
            attempt_map[item['day']].append(item['reason'])
    rows = []
    stop = max((context['di'][t['exit']] for t in own), default=peak)
    end = min(n-1, max(peak+3, stop))
    for d in range(first-5, end+1):
        flags = features.eligible(panel, context['regime_cache'], stages.market, d, limits)
        clock = days[d]
        in_pool = flags['watch'][j]
        shape = 'B' if flags['ep'][j] else 'A' if flags['a'][j] else '—'
        ema = [show(float(panel[k][d, j]), '.3f') for k in ('open', 'close', 'e9', 'e21')]
        protection = ', '.join(f'{s["r"]:+.2f}R / {21 if s["ema21"] else 9}EMA' for s in stop_map[d])
        notes = '段首 B' if d == first else '公开段峰' if d == peak else '—'
        rows.append([clock, notes, *ema, show(float(flags['extension'][j]), '+.2f'),
                     ('主' if flags['main'][j] else '副') if in_pool else '—', shape,
                     ', '.join(attempt_map[clock]) or '—', protection or '—',
                     '，'.join(full_e[clock]) or '—', '，'.join(local_e[clock]) or '—'])
    detail = table(['交易日', '公开锚', '开', '收', 'EMA9', 'EMA21', '前夜距9/ADR', '全池资格', '形态',
                    '全池订单', '全池浮盈/跟踪', '全池 E-a B/S', 'L0 E-a B/S'], rows)
    setup = features.eligible(panel, context['regime_cache'], stages.market, first, limits)
    p0 = '、'.join(f"{t['entry']}→{t['exit']} {t['channel']} {t['why']} {t['ret_invested']:+.2%}"
                   for t in own) or '无'
    return f"""## {g['key'].removeprefix('US.')}

公开段首日期精度为 `{g['precision']}`。段首全池资格为 {bool(setup['watch'][j])}，前夜距 EMA9 为 {setup['extension'][j]:+.2f} ADR，CLoc 为 {features.cloc[first, j]:.2f}。
全池重叠成交为 {p0}。

{detail}
"""


def outside(context, ledger):
    spans = defaultdict(list)
    for g in context['snap']['legs']:
        spans[g['code']].append((g['first_date'], g['peak_date']))
    trades = [t for t in ledger['trades'] if t['why'] != 'end' and
              all(t['entry'] > hi or t['exit'] < lo for lo, hi in spans[t['code']])]

    def sample_key(t):
        return sha256(f'{t["code"]}/{t["entry"]}'.encode()).hexdigest()

    selected = [t for year in ('2024', '2025') for t in sorted(
        (t for t in trades if t['entry'].startswith(year)), key=sample_key)[:3]]
    assert len(selected) == 6
    return selected


def outside_detail(context, panel, ledger, case):
    code, start = case['code'], case['entry']
    j = context['ci'][code]
    first, last = (context['di'][day] for day in (start, case['exit']))
    day_events = events([case], code)
    data = {r['d']: r for r in ledger['stops'] if (r['j'], r['entry']) == (j, first)}
    rows = []
    for d in range(first, last+1):
        day = context['days'][d]
        status = data.get(d)
        bars = [show(float(panel[k][d, j]), '.3f') for k in ('open', 'low', 'close', 'e9', 'e21')]
        rows.append([day, *bars, show(status['r'], '+.2f') if status else '—',
                     status['exit'] or '—' if status else '—', '，'.join(day_events[day]) or '—'])
    entry = next(e for e in ledger['entries'] if (e['code'], e['day']) == (code, start))
    return '\n'.join([
        f'### {code.removeprefix("US.")} {start}',
        '',
        f"{case['channel']} 通道，首仓 {entry['weight']:.2%}，初始保护 {case['stop']:.3f}，"
        f"宽度 {case['risk_pct']:.2%}，{case['days']} 日，含费投入回报 {case['ret_invested']:+.2%}。",
        '',
        table(['交易日', '开', '低', '收', 'EMA9', 'EMA21', '相对首仓 R', '收盘指令', '实际 B/S'], rows),
    ])


def main():
    context, stages, panel = load()
    features = Features(panel)
    manifest = reading(OUT/'manifest.json')
    cases = {}
    for ledger in read_rows(OUT/'ledgers.jsonl.gz'):
        if (ledger['arm'], ledger['leverage'], ledger['seed'], ledger['fold'], ledger['delayed']) != (
                'E-a', 'L2.8', 0, 'pooled', False):
            continue
        cases[ledger['pool']] = ledger
        if {'full', 'L0'} <= cases.keys():
            break
    full, local = cases['full'], cases['L0']
    picked = [next(g for g in context['snap']['legs'] if g['key'].startswith(case + ':')) for case in CASES]
    text = [
        '# E2E1 · E-a 逐日 B/S 自审',
        '使用合并拟合 L2.8 种子 0 的实际全池账本，同列 L0 提示供单诊断。'
        '所有公开段以冻结锚和峰为准，表中公开 B 是已知锚。完全公开的逐日 S 成交台账缺失，'
        '段峰日为股票走势标签。B/S 栏价格来自 E-a 实际成交。',
        '- SMCI 提前一日成交，段首 CLoc 0.40。SOFI 段首有合格触发，订单被 15 仓上限挡下。',
        '- IONQ 段首沿用 4 月 22 日建的仓。HOOD 段首成交，次日收盘证实后再下一开盘加仓。']
    text.extend(review(context, panel, features, stages, full, local, g, manifest['limits']['pooled']) for g in picked)
    text.extend(['## 六笔全池段外交易',
                 '限制交易区间与受评公开段完全不重合，已平仓。每年按完整代码及首开日的 SHA256 顺序抽前 3 笔。'])
    text.extend(outside_detail(context, panel, full, t) for t in outside(context, full))
    (OUT/'SELF_REVIEW_CN.md').write_text('\n\n'.join(text)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
