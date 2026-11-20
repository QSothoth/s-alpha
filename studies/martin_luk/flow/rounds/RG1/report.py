"""Reconcile the RG1 artifacts and render the LK1 and gate reports."""
from collections import Counter, defaultdict
import csv
from itertools import product
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import show, table
from studies.martin_luk.flow.rounds.E2E19.report import SPIRIT, metrics
from studies.martin_luk.flow.rounds.LK1 import likeness

from .run import ACCOUNTS, LEDGERS, LEVELS, METRICS, OUT, PAIRS, SEEDS, archive, ea, eligible_arms, lights, qo, vr


def csv_rows(name):
    with (OUT/name).open(newline='', encoding='utf-8') as stream:
        yield from csv.DictReader(stream)


def key(row):
    return row['variant'], row['leverage'], row['seed'], row['sort']


def pair_lines(groups, arm):
    for level in LEVELS:
        base = metrics(groups[lights.BASE, level])
        if (arm, level) not in groups:
            yield f'{level} 门禁停跑，底座 v4 {base["v4"]:.2f}、2025 收益 {base["annual"][1]:+.2%}'
            continue
        candidate = metrics(groups[arm, level])
        yield (f'{level} 的 11 组原值均值为 v4 {base["v4"]:.2f}→{candidate["v4"]:.2f}、'
               f'2025 收益 {base["annual"][1]:+.2%}→{candidate["annual"][1]:+.2%}')


def likeness_lines(groups, arms):
    for arm in arms:
        arms_groups = {level: {r['seed']: r['likeness'] for r in groups[arm, level]} for level in LEVELS}
        for line in likeness.render(arms_groups).splitlines()[2:]:
            yield [arm, *line.strip('|').strip().split(' | ')]
        stats = [metrics(groups[arm, level]) for level in LEVELS]
        for i, (name, target, fmt, _, _) in enumerate(SPIRIT):
            cells = [arm, f'神似 · {name}', target]
            for row in stats:
                value = show(row['spirit'][i], fmt) if i < 7 else '／'.join(show(v, fmt) for v in row['annual'])
                cells.extend([value, '达标' if row['passes'][i] else '未达'])
            yield cells
        yield [arm, '神似合计', '8 项', f'{stats[0]["fit"]}/8', '—', f'{stats[1]["fit"]}/8', '—']


def gate_lines(preflight):
    for arm, tiers in preflight['totals'].items():
        for level in LEVELS:
            for year, row in tiers[level].items():
                by_light = Counter()
                for case in preflight['accounts']:
                    if case['leverage'] != level:
                        continue
                    for segment in row['lost'].keys() - case['signals'][arm].keys():
                        baseline = case['signals'][lights.BASE].get(segment, [])
                        by_light.update({s['light'] for s in baseline})
                colors = '／'.join(str(by_light[c]) for c in lights.COLORS)
                yield [arm, level, year, row['base'], row['kept'], len(row['lost']), colors, row.get('n', 0),
                       *[show(row.get(name, 0.) / len(SEEDS), '+.2%') for name in ('gains', 'losses', 'pnl')]]


def gate_losses(preflight, days):
    for arm, tiers in preflight['totals'].items():
        for level in LEVELS:
            for year, row in tiers[level].items():
                cases = [r for r in preflight['accounts'] if r['leverage'] == level]
                for segment, count in sorted(row['lost'].items()):
                    lights_seen = set()
                    for case in cases:
                        baseline = case['signals'][lights.BASE].get(segment, [])
                        if baseline and segment not in case['signals'][arm]:
                            lights_seen.update(days[r['day']]['light'] for r in baseline)
                    g = preflight['segments'][segment]
                    yield [arm, level, year, g['code'], g['first'], g['midpoint'], count,
                           '／'.join(COLOR_CN[c] for c in lights.COLORS if c in lights_seen)]


def score_lines(groups):
    for (arm, level), rows in groups.items():
        m = metrics(rows)
        annual = [fmean(r['summary']['annual'][year]['v4'] for r in rows) for year in ea.YEARS]
        yield [arm, level, show(m['v4']), *map(show, annual), *map(show, m['coverage']),
               show(m['half']), show(fmean(METRICS['half_2025'](r) for r in rows)), show(m['money_share'], '.2%'),
               *[show(v, '+.2%') for v in m['annual']], show(m['compound'], '+.2%'), show(m['drawdown'], '.2%'),
               *[show(fmean(r['attribution'][v] for r in rows), '+.2%') for v in ('inside', 'outside')],
               show(fmean(r['top3_share'] for r in rows), '.2%'), f'{sum(all(r["hard"].values()) for r in rows)}/{len(rows)}']


def paired_seed_lines(pairs):
    for row in pairs:
        if row['sort'] != 'PF1':
            continue
        values = row['metrics']
        yield [row['variant'], row['leverage'], row['seed'],
               *['／'.join(show(values[name][side], fmt) for side in ('reference', 'candidate'))
                 for name, fmt in (('v4', '.2f'), ('2025', '+.2%'), ('coverage_2025', '.2f'),
                                   ('half_2025', '.0f'), ('drawdown', '.2%'))]]


def code_lines(pairs):
    for row in pairs:
        if row['sort'] != 'code':
            continue
        values = row['metrics']
        yield [row['variant'], row['leverage'],
               *['／'.join(show(values[name][side], fmt) for side in ('reference', 'candidate'))
                 for name, fmt in (('v4', '.2f'), ('2025', '+.2%'), ('coverage_2025', '.2f'), ('half_2025', '.0f'),
                                   ('compound', '+.2%'), ('drawdown', '.2%'))]]


def month_lines():
    months = defaultdict(list)
    for row in csv_rows('monthly.csv'):
        if row['sort'] == 'PF1':
            months[row['variant'], row['leverage'], row['month']].append(row)
    for (variant, level, month), rows in sorted(months.items(), key=lambda item: (item[0][2], item[0][0], -float(item[0][1][1:]))):
        assert len(rows) == len(SEEDS)
        yield [month, variant, level, ' / '.join(str(int(float(rows[0][c]))) for c in lights.COLORS),
               *[show(fmean(float(r[k]) for r in rows), '+.2%')
                 for k in ('return_', *(f'{c}_pnl' for c in lights.COLORS))]]


COLOR_CN = dict(red='红', yellow='黄', green='绿')


def render(groups, pairs, preflight, days):
    chosen = preflight['chosen']
    a, b = (metrics(groups[lights.BASE, level]) for level in LEVELS)
    count = f'{a["fit"]}/8（L2.8）和 {b["fit"]}/8（L1）'
    if chosen:
        opening = '。'.join(f'{arm} ' + '，'.join(pair_lines(groups, arm)) for arm in lights.ARMS) + '。'
        spirit = '底座神似标尺为 ' + count + '，入场候选见首表。'
    else:
        opening = ('G-2、G-3、G-3s 均停在账本门禁，三组的 11 种子配对 v4、2025 收益、覆盖分项和回撤均缺候选读数。')
        spirit = f'底座神似标尺为 {count}，候选达标变化未测。'
    return '\n'.join([
        '# RG1 · 多层行情红绿灯', '', opening, spirit,
        '继续用 QO1 作底座。', '', '## 像不像他', '',
        table(['方案', '指标', 'Martin Luk／神似目标', 'L2.8（11 种子）', '相对差／达标',
               'L1（11 种子）', '相对差／达标'], likeness_lines(groups, (lights.BASE, *chosen))), '',
        'LK1 相对差沿公开汇总，2025 持有期参照 7 笔公开样本。神似标尺沿八项固定目标。', '',
        '## 双向门禁', '',
        table(['方案', '杠杆', '年', '底座命中', '存留命中', '受影响公开段数', '丢失命中 红／黄／绿', '挡段外笔数',
               '原正贡献', '原负贡献', '原净贡献'], gate_lines(preflight)), '',
        f'预检用时 {preflight["seconds"]:.2f} 秒。命中以「公开段 × 种子」计，一段在同种子有一张及以上早期挂单触价即计一次。'
        '底座信号含触价后拒单。丢失命中按该段该种子原有信号的灯色计，同一命中可涉及多个灯色。'
        '挡段外笔数为 11 种子合计，贡献为各账户年初权益归一后等权，按首开年归属整笔原净额。'
        '这些原交易归因包含期末账本记账费。替补单、变化后的持仓和再配置收益不进入预检。', '',
        'L2.8 的 2025 年三组都挡到原净亏的段外成交，也失去至少四个公开段的早期触价机会。'
        'L1 这三组挡掉的段外成交合计原净赚。2024 年两档的被挡成交净贡献均为正。'
        'G-3 的同伴过滤多丢了绿灯下的 TSLA 段，G-3s 放宽黄灯笔数后仍丢掉同样的首半段命中。', '',
        table(['方案', '杠杆', '段首年', '标的', '段首', '中点', '丢失命中的种子数', '原信号灯色'],
              gate_losses(preflight, days)), '',
        '## 账户、覆盖与回撤', '',
        table(['方案', '档位', '合并 v4', '2024 v4', '2025 v4', '2024 覆盖', '2025 覆盖', '半段/28',
               '2025 半段/19', '段内资金', '2024 收益', '2025 收益', '两年累计', '最大回撤', '2025 段内',
               '2025 段外', '前三笔占正利润', '硬线'], score_lines(groups)), '',
        '段内外贡献按年初权益和每日盯市归属。两者合计扣融资费得到年度收益。最大回撤按两年连续净值。'
        '固定 v4 的胜率分对低于上限的账户可以满分，纯多底座的多空项为零。', '',
        *([table(['候选', '档位', '种子', 'v4', '2025 收益', '2025 覆盖', '2025 半段', '最大回撤'],
                 paired_seed_lines(pairs)), ''] if chosen else []),
        '## 撤掉 PF1 排序', '',
        table(['方案', '档位', 'v4', '2025 收益', '2025 覆盖', '2025 半段', '两年累计', '最大回撤'], code_lines(pairs)), '',
        '每格为同种子 0 的底座 PF1／代码序原值。保留观察池和触发条件，只有争夺名额时的顺序改为股票代码。'
        '`contract.compare` 核对股票池、区间、时点、费用和种子。股票池含事后成分，正式配对分差为空。', '',
        '## 2025 年逐月灯色与盈亏', '',
        table(['月份', '账户', '档位', '红／黄／绿日', '月收益', '红灯贡献', '黄灯贡献', '绿灯贡献'], month_lines()), '',
        '每色贡献为该灯日净值变动之和除以当月期初权益，三色加总等于月收益。灯色为前夜分类，经济结果为当日归属。', '',
        '[预登记](PREREG_CN.md) · [逐段信号](preflight.json) · [被挡原成交](blocked.csv) · [每日灯色](lights.csv) · '
        '[逐月净值归因](monthly.csv) · [配对凭据](comparisons.jsonl) · [自审](SELF_REVIEW_CN.md)', '',
    ])


def main():
    manifest = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(OUT/name) == sha for name, sha in manifest['outputs'].items())
    preflight = ea.reading(OUT/'preflight.json')
    chosen, totals = eligible_arms(preflight['accounts'], preflight['segments'])
    assert chosen == preflight['chosen'] == manifest['decision'] and totals == preflight['totals']
    refs, _ = archive(ea.reading(qo.OUT/'manifest.json'))
    groups = defaultdict(list)
    for (level, _), row in refs.items():
        groups[lights.BASE, level].append(row)
    replays = {key(row): row for row in ea.read_rows(OUT/ACCOUNTS)}
    expected = set(product(chosen, LEVELS, SEEDS, ('PF1',))) | set(product((lights.BASE, *chosen), LEVELS, (0,), ('code',)))
    pairs = list(ea.read_rows(OUT/PAIRS))
    assert replays.keys() == {key(row) for row in pairs} == expected
    remaining = set(expected)
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        remaining.remove(k)
        row = replays[k]
        assert likeness.measure(ledger, row) == row['likeness']
        if row['sort'] == 'PF1':
            groups[row['variant'], row['leverage']].append(row)
    assert not remaining
    for row in pairs:
        candidate = replays[key(row)]
        ref = refs[row['leverage'], row['seed']]
        assert vr.e21.compare_rows(candidate, ref, METRICS) == row['metrics']
    days = {row['day']: row for row in csv_rows('lights.csv')}
    (OUT/'REPORT_CN.md').write_text(render(groups, pairs, preflight, days), encoding='utf-8')
    print(f'Reconciled {len(refs)} base accounts, {len(replays)} replay ledgers, {len(days)} sessions.')


if __name__ == '__main__':
    main()
