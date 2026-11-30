"""Render the KN2 report tables from the audited summary."""
import json

from .run import OUT, TARGETS, dn, r05

POOLS = {'L0': 'L0', 'N1': 'N1', 'full': '全池'}


def table(columns, rows):
    def line(cells):
        return '| ' + ' | '.join(map(str, cells)) + ' |'
    print(line(columns))
    print(line(['---'] * len(columns)))
    for row in rows:
        print(line(row))
    print()


def percent(value, signed=False):
    return format(value, '+.2%' if signed else '.2%')


def pair_fields(pair):
    if pair is None:
        return '—', '—'
    note = '（噪声内）' if abs(pair['delta']) < 3. else ''
    return f"{pair['delta']:+.2f} ± {pair['se']:.2f}{note}", f"{pair['positive']}/11"


def number_pair(values):
    return ' / '.join('—' if value is None else f'{value:.2f}' for value in values)


def main():
    with (OUT / 'summary.json').open() as stream:
        groups = json.load(stream)['groups']
    rows = [(POOLS[pool], levy, arm, groups[f'{pool}/{levy}/{arm}'])
            for pool in POOLS for levy in r05.LEVELS for arm in TARGETS]
    print('## 账户、配对与段内资金\n')
    table(('层级', '杠杆', '取值', 'v4', '种子 0', '相对 R05（分，±SE）', '正差', '两年净收益',
           '最大回撤', '最差月', '钱在他段上'),
          ((*row, f"{g['score']:.2f}", f"{g['seed0']:.2f}", *pair_fields(g.get('paired')),
            percent(g['compound'], True), percent(g['drawdown']), percent(g['worst_month']),
            percent(g['money_share'])) for *row, g in rows))

    print('## 全池硬线与最差种子\n')
    def accounts_by_year(value):
        return ' / '.join(str(len(value[year])) for year in dn.YEARS)

    table(('杠杆', '取值', '亏损种子', '最低两年收益', '最差单月（月份、种子）',
           '胜率超 35%（2024 / 2025）', '首开少于 52（2024 / 2025）', '通过'),
          ((levy, arm, f"{len(g['loss_seeds'])}/11", percent(g['min_compound'], True),
            f"{percent(g['worst_seed_month']['worst_month'])} "
            f"（{g['worst_seed_month']['worst_month_date']}，{g['worst_seed_month']['seed']}）",
            accounts_by_year(g['annual_win_breaches']), accounts_by_year(g['annual_entry_breaches']),
            '是' if g['eligible'] else '否') for pool, levy, arm, g in rows if pool == '全池'))

    print('## 冻结 v4 分项\n')
    print('年度栏均按 2024 / 2025。2024 公开多空样本不足，该项略过。\n')
    def scores(g):
        annual = [g['annual'][year] for year in dn.YEARS]
        yield number_pair(a['v4'] for a in annual)
        for field in ('return', 'coverage', 'payoff', 'short'):
            yield number_pair(a['parts'][field] for a in annual)
        yield ' / '.join(percent(a['ret'], True) for a in annual)

    table(('层级', '杠杆', '取值', '年度 v4', '收益分', '覆盖分', '盈亏比分', '多空分', '实际收益'),
          ((*row, *scores(g)) for *row, g in rows))

    print('### 胜率分与实际胜率\n')
    table(('层级', '杠杆', '取值', '胜率分（2024 / 2025）', '已平仓胜率（2024 / 2025）', '首开笔数（2024 / 2025）'),
          ((*row, number_pair(g['annual'][y]['parts']['win'] for y in dn.YEARS),
            ' / '.join(percent(g['annual'][y]['win']) for y in dn.YEARS),
            ' / '.join(f"{g['annual'][y]['entries']:.1f}" for y in dn.YEARS))
           for *row, g in rows))

    print('## 实际多头首仓与结构位风险\n')
    table(('层级', '杠杆', '取值', '首开成交', '首仓权重（最小 / P25 / P50 / P75 / P95 / 最大）',
           '含费风险 P50', '含费风险 P95'),
          ((*row, g['weight']['n'],
            ' / '.join(percent(g['weight'][k]) for k in ('min', 'p25', 'median', 'p75', 'p95', 'max')),
            percent(g['risk']['median']), percent(g['risk']['p95'])) for *row, g in rows))

    print('## 主升段时点与利润来源\n')
    print('日 K 上限为 26/28。及时指进入定仓或成交时还剩至少一半段对数涨幅。'
          '定仓前被过滤的原始信号在复用账本中缺统一记录。'
          '半段按 v4，可由段首前的持仓贡献。\n')
    table(('层级', '杠杆', '取值', '及时到定仓', '及时成交', '且段内达到 10%', '吃到半段',
           '段内多头损益', '段外多头损益'),
          ((*row, *(f'{g[k]:.2f}' for k in ('timely_sizing', 'timely', 'timely_at_weight', 'half')),
            percent(g['pnl_in'], True), percent(g['pnl_out'], True)) for *row, g in rows))

    print('### 利润集中度\n')
    print('前三笔以按入场年归属的正利润合计为分母。去最大笔按同一归属从逐笔净损益扣除最大盈利，'
          '以年初权益为分母，保持其余成交记录。跨年交易和融资费用使该值与账户分年收益的口径有差异。\n')
    table(('层级', '杠杆', '取值', '前三笔占正利润（2024 / 2025）', '去最大笔的逐笔净损益（2024 / 2025）'),
          ((*row, ' / '.join(percent(g['annual'][y]['top3']) for y in dn.YEARS),
            ' / '.join(percent(g['annual'][y]['without_largest'], True) for y in dn.YEARS))
           for *row, g in rows))


if __name__ == '__main__':
    main()
