"""Render the checked FN1 measurement tables."""

import argparse
from collections import Counter
import csv
import gzip
from statistics import fmean

from .measure import OUT, REASONS, SCENARIOS
from .replay import ea

LABEL = dict(masked='种子掩码', price='报价／保护价', held='已持同票', daily='日首开上限',
             slots='同持上限', gross='毛敞口', capital='其他资金限制', filled='实际首开')
OPTIONS = {'daily+1': '每日额度 +1', 'slots+1': '同持 +1（≤15）', 'unmask': '解除种子掩码',
           'held': '已持同票', 'nominal': '毛敞口恢复名义上限', 'reserve5': '另预留 5 个百分点',
           'reserve10': '另预留 10 个百分点', 'capital': '其他资金限制', 'price': '报价／保护价'}


def table(head, rows):
    lines = [head, ['---']*len(head), *rows]
    return '\n'.join('| ' + ' | '.join(str(x) for x in r) + ' |' for r in lines) + '\n'


def pct(x, signed=False):
    return '—' if x is None else format(x, '+.2%' if signed else '.2%')


def rate(n, d):
    return pct(n/d if d else None)


def rank(counts, n=3):
    return [r for r, count in Counter({r: counts[r] for r in REASONS[:-1]}).most_common(n) if count]


def gross_counts(cohorts, scope):
    result = Counter()
    for group in cohorts.values():
        result.update(group['scopes'][scope]['counts'])
    return result


def funnel(cohorts):
    rows = []
    for key, group in cohorts.items():
        n = group['scopes']['all']['days']
        for sample, scope in (('实际路径', 'all'), ('PF1 K10 子组', 'all/pf1')):
            counts = group['scopes'][scope]['counts']
            total = sum(counts.values())
            rows.append([key, sample, '供单', f'{total/n:.2f}', '—'])
            for item in REASONS[:-1]:
                rejected = counts[item]
                share = rate(rejected, total)
                total -= rejected
                stage = '资金限制后／实际首开' if item == 'capital' else LABEL[item]+'后'
                rows.append([key, sample, stage, f'{total/n:.2f}', share])
            assert total == counts['filled']
    return table(['配置', '口径', '阶段', '通过日均', '占本层输入拒单'], rows)


def vacancies(cohorts):
    rows = []
    for key, group in cohorts.items():
        for scope, label in (('vacant', '留持仓空位'), ('both_vacant', '也有日首开额度')):
            sample = group['scopes'][scope]
            counts = sample['counts']
            rejects = sum(counts.values())-counts['filled']
            top = [f'{LABEL[r]} {counts[r]:,}（{rate(counts[r], rejects)}）' for r in rank(counts)]
            rows.append([key, label, f'{sample["days"]:,}', f'{counts["filled"]/sample["days"]:.2f}',
                         f'{rejects:,}', *top])
    for scope, label in (('vacant', '留持仓空位'), ('both_vacant', '也有日首开额度')):
        counts = gross_counts(cohorts, scope)
        days = sum(g['scopes'][scope]['days'] for g in cohorts.values())
        rejects = sum(counts.values())-counts['filled']
        top = [f'{LABEL[r]} {counts[r]:,}（{rate(counts[r], rejects)}）' for r in rank(counts)]
        rows.append(['合并', label, f'{days:,}', f'{counts["filled"]/days:.2f}', f'{rejects:,}', *top])
    return table(['配置', '空位定义', '种子交易日', '日均首开', '拒单数', '第一', '第二', '第三'], rows)


def forward_cell(values):
    if not values['n']:
        return '—'
    cuts = '／'.join(pct(values['p'][i], True) for i in (0, 2, 4))
    return f'{pct(values["mean"], True)} [{cuts}] ({values["n"]:,})'


def expectation(cohorts, scope):
    rows = []
    for key, group in cohorts.items():
        sample = group['scopes'][scope]
        for reason in (*rank(sample['counts'], len(REASONS)-1), 'filled'):
            total, inside = sample['counts'][reason], sample['public'][reason]
            if not total:
                continue
            for side, values in sample['returns'][reason].items():
                reach = values['reach1r']
                rows.append([key, LABEL[reason], '收盘' if side == 'close' else '次开', f'{total:,}',
                             f'{inside:,}（{rate(inside, total)}）',
                             *[forward_cell(values[k]) for k in ('r5', 'r10', 'r20')],
                             f'{pct(reach.get("mean"))}（{reach["n"]:,}）'])
    return table(['配置', '原因', '入场', '股日', '在 28 段内', '5 日', '10 日', '20 日', '20 日到过 1R'], rows)


def public_segments(cohorts):
    rows = []
    for key, group in cohorts.items():
        for scope in ('all', 'early', 'early_pf1'):
            counts = Counter()
            for account in group['accounts']:
                for segment in account['timeline'].values():
                    counts.update(segment[scope])
            rows.append([key, {'all': '全段', 'early': '首半段', 'early_pf1': '首半段 PF1 K10'}[scope],
                         sum(counts.values()), *[counts[r] for r in REASONS]])
    out = table(['配置', '区间', '股日', *LABEL.values()], rows)
    rows = []
    for key, group in cohorts.items():
        items = [seg for a in group['accounts'] for seg in a['timeline'].values()]
        counts = Counter()
        for seg in items:
            counts.update(seg['missed_legacy'])
        rows.append([key, sum(bool(seg['early']) for seg in items), sum(seg['overlap'] for seg in items),
                     sum(bool(seg['missed_legacy']) for seg in items), sum(counts.values()),
                     *[counts[r] for r in ('rank', 'slots', 'gross', 'daily', 'gate', 'other')],
                     sum(len(a['baseline_early']) for a in group['accounts'])])
    return out + '\n' + table(['配置', '有早信号', '全段有持仓', '有早信号全段无仓', '漏段股日',
                'E2E9 排序', '同持', '毛敞口', '日上限', '指数闸门', '其他', '首半段实际开仓'], rows)


def mean_forward(values):
    return '／'.join(pct(values[k].get('mean'), True) for k in ('r5', 'r10', 'r20'))


def gate(cohorts):
    rows = []
    combined_top = set(rank(gross_counts(cohorts, 'vacant')))
    for key, group in cohorts.items():
        top = set(rank(group['scopes']['vacant']['counts'])) | combined_top
        for name, reason, _ in SCENARIOS:
            if reason not in top and name != 'slots+1':
                continue
            for prefix in ('vacant_', ''):
                seeds = [a['potential'][name] for a in group['accounts']]
                total = sum(s['vacant' if prefix else 'n']
                            for s in seeds)
                outside = sum(s[prefix+'outside'] for s in seeds)
                public = sum(len(s[prefix+'new_segments']) for s in seeds)
                early = sum(len(s[prefix+'new_early']) for s in seeds)
                values = group['estimates'][name][prefix+'samples']
                rows.append([key, OPTIONS[name], '空位日' if prefix else '所有日', f'{total:,}',
                             f'{public}／{early}', f'{outside:,}（{outside/len(seeds):.1f}）',
                             mean_forward(values['close']), mean_forward(values['open'])])
    return table(['配置', '只放开一层', '范围', '新增尝试可成交', '新增段×种子 全段／首半',
                  '段外新增笔（每种子）', '段外收盘 5／10／20 日均值', '段外次开 5／10／20 日均值'], rows)


def benchmarks(cohorts):
    rows = []
    holdings = Counter()
    with gzip.open(OUT/'daily.csv.gz', 'rt', encoding='utf-8', newline='') as stream:
        for day in csv.DictReader(stream):
            group = f'{day["arm"]} {day["leverage"]}'
            cap = 15 if day['arm'] == 'E8-c' else 8
            holdings[group] += cap-int(day['end_slots'])
    for key, group in cohorts.items():
        accounts = group['accounts']
        def mean(scope, field):
            return fmean(x[scope][field] for x in accounts)
        v4 = mean('summary', 'v4')
        wins = mean('behavior', 'win_rate')
        winner = mean('realized', 'winner_peak')
        size = holdings[key]/group['scopes']['all']['days']
        opens = fmean(a['summary']['annual']['2025']['entries'] for a in accounts)
        rows.append([key, f'{v4:.2f}', f'{opens:.2f}', f'{size:.2f}', pct(wins),
                     pct(mean('behavior', 'mean_win'), True),
                     pct(mean('behavior', 'mean_loss'), True), f'{mean("behavior", "payoff"):.2f}',
                     pct(winner), pct(mean('summary', 'drawdown'), True),
                     pct(mean('summary', 'compound'), True), f'{mean("summary", "half"):.2f}'])
    return table(['原配置', 'v4', '2025 首开', '平均持仓', '胜率', '平均赢', '平均亏', '盈亏比', '赢家峰值仓位', '最大回撤',
                  '两年净收益', '吃到半段'], rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('section', choices=('funnel', 'vacancies', 'all', 'vacant', 'segments', 'gate', 'benchmarks'))
    section = parser.parse_args().section
    cohorts = ea.reading(OUT/'measurement.json')['cohorts']
    if section in ('all', 'vacant'):
        print(expectation(cohorts, section))
    else:
        render = dict(funnel=funnel, vacancies=vacancies, segments=public_segments, gate=gate, benchmarks=benchmarks)
        print(render[section](cohorts))


if __name__ == '__main__':
    main()
