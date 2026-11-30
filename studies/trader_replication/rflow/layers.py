"""Selection-period timing layers; report evidence only, never a matching score."""
import math

from studies.trader_replication import funnel

LABELS = {'daily': '日 K 上限（他买入日收盘买）', 'signal': '我们出信号时还来得及',
          'fill': '我们实际成交时还来得及', 'weight': '且段内最大仓位 ≥10%',
          'capture': '实际吃到半段以上'}
TARGETS = ('点名', '触发', '名额', '仓位', '持有')
NOTE = ('按段首前收至峰值收盘的对数涨幅，剩余 ≥50% 算及时；成交层也按成交日收盘。'
        '各行独立计数，仓位行在及时成交上加条件。实际吃到调用 matching v4 有效覆盖算法。'
        '“点名”损失为日 K 上限到及时信号，合含点名与触发；此表不能拆开两者。'
        '仅报告，不计分。')


def measure(A, account, segments, years=('2024', '2025')):
    """Accept full accounts, never the abbreviated overview trade summaries."""
    record = account.get('candidate', account)
    days = list(map(str, A['days']))
    di, ci = {d: i for i, d in enumerate(days)}, {str(c): j for j, c in enumerate(A['codes'])}
    years = list(map(str, years))
    cutoff = max(years)+'-12-31'
    if days[-1] > cutoff:
        raise ValueError('timing layers require a selection-only panel')
    legs = []
    for item in segments:
        code, first, peak = item['key'].split(':')
        if first[:4] in years and peak <= cutoff:
            legs.append(dict(key=item['key'], code=code, first=di[first], peak=di[peak]))
    if len({g['key'] for g in legs}) != len(legs):
        raise ValueError('duplicate timing segment')
    coverage = funnel.effective_coverage(A, record, legs)
    attempts = record.get('attempts')
    if not isinstance(attempts, list):
        raise ValueError('timing layers need the complete account attempts')
    short_kinds = {t.get('kind') for t in record['trades'] if t.get('side') == -1}
    rows = []
    for leg, actual in zip(legs, coverage):
        if actual['capture'] is None:
            raise ValueError(leg['key']+': '+actual.get('missing', 'missing effective coverage'))
        code, start, peak = leg['code'], leg['first'], leg['peak']
        prices = A['close'][:, ci[code]]
        gain = actual['gain']

        def remaining(day):
            if day is None or day not in di or di[day] > peak:
                return None
            price = float(prices[di[day]])
            if not math.isfinite(price) or price <= 0:
                raise ValueError(leg['key']+': invalid timing price')
            return max(0., math.log(float(prices[peak])/price)/gain)

        signals = [a['day'] for a in attempts if a['code'] == code and
                   a.get('side', 1) > 0 and a.get('kind') not in short_kinds and
                   not str(a.get('kind', '')).startswith('short') and
                   days[start] <= a['day'] <= days[peak]]
        fills = [t['entry'] for t in record['trades'] if t['code'] == code and t['side'] == 1
                 and days[start] <= t['entry'] <= days[peak]]
        signal, fill = min(signals, default=None), min(fills, default=None)
        rem0, rems, remf = remaining(days[start]), remaining(signal), remaining(fill)
        passed = dict(daily=rem0 >= .5, signal=rems is not None and rems >= .5,
                      fill=remf is not None and remf >= .5,
                      weight=remf is not None and remf >= .5 and actual['max_weight'] >= .1,
                      capture=actual['capture'] >= .5)
        rows.append(dict(key=leg['key'], year=days[start][:4], signal_day=signal, first_fill=fill,
                         remaining_daily=rem0, remaining_signal=rems, remaining_fill=remf,
                         max_weight=actual['max_weight'], capture=actual['capture'], passed=passed))
    annual = {}
    for year in (*years, 'all'):
        part = [row for row in rows if year == 'all' or row['year'] == year]
        counts = {key: sum(row['passed'][key] for row in part) for key in LABELS}
        losses = {'点名': counts['daily']-counts['signal'], '触发': None,
                  '名额': counts['signal']-counts['fill'],
                  '仓位': counts['fill']-counts['weight'], '持有': counts['weight']-counts['capture']}
        annual[year] = dict(total=len(part), counts=counts, losses=losses,
                            missing={key: [row['key'] for row in part if not row['passed'][key]] for key in LABELS})
    losses = annual['all']['losses']
    largest = max((key for key in TARGETS if losses[key] is not None), key=lambda key: losses[key])
    return dict(years=years, annual=annual, segments=rows, largest_loss_layer=largest, note=NOTE)


def render(table, reference=None):
    years = table['years']+['all']
    labels = [y if y != 'all' else '合计' for y in years]
    lines = [NOTE, '', '| 层 | '+' | '.join(labels)+' |', '|---|'+'---:|'*len(years)]
    for key, label in LABELS.items():
        cells = []
        for year in years:
            row = table['annual'][year]
            cell = f"{row['counts'][key]}/{row['total']}"
            if reference:
                delta = row['counts'][key]-reference['annual'][year]['counts'][key]
                cell += f'（{delta:+d}）'
            cells.append(cell)
        lines.append('| '+label+' | '+' | '.join(cells)+' |')
    lines += ['', f"最大损失层：{table['largest_loss_layer']}。并列按点名、名额、仓位、持有顺序。",
              '各层未达段（以代码、首日、峰日区分同票多段）：', '']
    for key, label in LABELS.items():
        lines.append(f"- {label}："+('、'.join(table['annual']['all']['missing'][key]) or '无'))
    return lines


def validate_targets(plan, baseline):
    if plan.get('current_max_loss_layer') != baseline['largest_loss_layer']:
        raise ValueError('current_max_loss_layer must match the recomputed current layers')
    targets = plan.get('layer_targets')
    if not isinstance(targets, dict) or set(targets) != set(plan['candidates']):
        raise ValueError('every candidate requires layer_targets')
    for name, row in targets.items():
        if not isinstance(row, dict) or row.get('layer') not in TARGETS:
            raise ValueError(name+': invalid target layer')
        if row['layer'] != baseline['largest_loss_layer'] and not (
                isinstance(row.get('off_target_reason'), str) and row['off_target_reason'].strip()):
            raise ValueError(name+': off_target_reason is required')
    return {'current_max_loss_layer': baseline['largest_loss_layer'], 'layer_targets': targets}
