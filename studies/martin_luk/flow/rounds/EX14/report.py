"""Render the EX14 tables from independently reconciled accounts."""
from statistics import fmean

from .run import BASE, LEVELS, OUT, RULES, SEEDS, dn, ex1

YEARS = dn.YEARS
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')


def score(value):
    return '—' if value is None else f'{value:.2f}'


def table(lines, headings, rows):
    for values in (headings, ['---'] * len(headings), *rows):
        lines.append('| ' + ' | '.join(map(str, values)) + ' |')
    lines.append('')


def paired_accounts(accounts, pool, lev, arm):
    return [accounts[arm, pool, lev, seed] for seed in SEEDS]


def profile_row(label, group, year):
    records = [a['annual'][year] for a in group]
    def average(key):
        return fmean(r[key] for r in records)
    parts = [score(fmean(r['parts'][part] for r in records)) if records[0]['parts'][part] is not None else '—'
             for part in PARTS]
    return (*label, year, score(average('v4')), *parts, f"{average('ret'):+.2%}",
            f"{average('win'):.2%}", f"{average('trades'):g}" if len(records) == 1 else f"{average('trades'):.1f}")


def year_counts(record, field):
    return '／'.join(str(v) for v in record[field])


def render(result):
    run = result['run']
    accounts = {(r['arm'], r['pool'], r['leverage'], r['seed']): r for r in result['accounts']}
    best = run['best']
    a = accounts[best, 'L0', 'L2.8', 0]
    q = accounts[BASE, 'L0', 'L2.8', 0]
    candidate = paired_accounts(accounts, 'full', 'L2.8', best)
    reference = paired_accounts(accounts, 'full', 'L2.8', BASE)
    mean = lambda rows, field: fmean(r[field] for r in rows)
    paired = run['paired'][f'full/L2.8/{best}']
    noise = '（噪声内）' if abs(paired['mean']) < 3 else ''
    passed = '达到' if run['supports'] else '未达到'
    lines = [
        '# EX14 · 2R 前收盘保护', '',
        f"L0 L2.8 种子 0 的最高读数是 {best} **{a['score']:.2f}**，Q1 为 **{q['score']:.2f}**，"
        f"2025 年半段由 **{q['half_segments']['2025']}** 增至 **{a['half_segments']['2025']}**。",
        f"本轮{passed}预登记的联合门槛，L0 的分数变化在 3 分噪声范围内，两档均停在种子 0。",
        f"全池 L2.8 的 11 个配对种子中，{best} 的 v4 均差为 **{paired['mean']:+.2f} ± {paired['se']:.2f}**{noise}，"
        f"两年平均收益为 **{mean(candidate, 'cumulative'):+.2%}**，Q1 为 **{mean(reference, 'cumulative'):+.2%}**，"
        f"平均最大回撤分别为 **{abs(mean(candidate, 'drawdown')):.2%}** 和 **{abs(mean(reference, 'drawdown')):.2%}**。", '',
        '## 种子 0 的收益、回撤和半段', '',
        'L0 使用票名和日期提示，属于不可比诊断。`contract.compare` 返回两侧原值，契约差值为空。'
        '两年收益按账户净值复合。半段按冻结 v4 的 10% 权重和 50% 捕获门槛，按公开段的起始年份列。'
        '全池为 EX13 沿用的 3,433 只冻结股票，2026-10 名册可能缺少选择期内退市股。', '',
    ]
    seed0, exits, annual = [], [], []
    for lev in LEVELS:
        for arm in RULES:
            diag, full = (accounts[arm, pool, lev, 0] for pool in ('L0', 'full'))
            half = lambda r: '／'.join(str(r['half_segments'][y]) for y in YEARS)
            comp = diag['comparison']
            label = '—' if arm == BASE else ('噪声内' if abs(comp['candidate'] - comp['reference']) < 3 else '达到 3 分')
            seed0.append((lev, arm, score(diag['score']), f"{diag['cumulative']:+.2%}", f"{diag['drawdown']:.2%}",
                          half(diag), label, score(full['score']), f"{full['cumulative']:+.2%}",
                          f"{full['drawdown']:.2%}", half(full)))
            for record in (diag, full):
                exits.append((record['pool'], lev, arm, *(year_counts(record, field) for field in
                             ('early', 'added_early', 'reentered', 'reopened_segments')),
                             record['early_after_weight_295']))
                annual.extend(profile_row((record['pool'], lev, arm), [record], y) for y in YEARS)
    table(lines, ('杠杆', '组别', 'L0 v4', 'L0 两年', 'L0 回撤', 'L0 半段 24／25', 'L0 判读',
                  '全池 v4', '全池两年', '全池回撤', '全池半段 24／25'), seed0)

    lines.extend(['## 早退与同段重开', '',
                  '早退计入实际次开全平的收盘保护信号。到信号当晚为止的完整收盘均低于 2R。'
                  '早退按清仓年统计，重开按段首年统计。段内重开只计本次清仓后的首个新首仓，'
                  '允许清仓当日稍后开新仓，最晚到段峰日。'
                  '29.5% 一列给出实际加仓权重接近 30% 的早退笔数，两年合计。', ''])
    table(lines, ('股票池', '杠杆', '组别', '早退 24／25', '已加仓早退 24／25', '段内重开 24／25',
                  '重开的段 24／25', '加仓 ≥29.5% 后早退'), exits)
    lines.extend(['## 年度 v4 分项与实际收益', '',
                  '胜率项单独列。实际胜率以已平仓交易为分母，开仓数按入场年统计。'
                  '冻结胜率项在 30% 及以下给满分，硬线是 35%。2024 年公开多空样本不足，该项略过。', ''])
    for arm, group in ((BASE, reference), (best, candidate)):
        annual.extend(profile_row(('全池 11 种子均值', 'L2.8', arm), group, y) for y in YEARS)
    table(lines, ('股票池', '杠杆', '组别', '年', '年度 v4', '收益分', '覆盖分', '盈亏比分', '**胜率分**',
                  '多空分', '实际收益', '实际胜率', '开仓数'), annual)

    lines.extend(['## 全池 L2.8 的 11 个配对种子', '',
                  '按 L0 L2.8 的最高原值选中 E1。全池差值取自 `contract.compare`。'
                  '种子 0 无扰动，种子 1–10 对每对使用同一 2% 股日掩码。'
                  '± 为同种子差的样本标准误。各账户分别算回撤，再对种子等权。', ''])
    pairs = []
    for seed, b, c in zip(SEEDS, reference, candidate, strict=True):
        delta = c['comparison']['delta']
        label = ' 噪声内' if abs(delta) < 3 else ''
        pairs.append((seed, score(b['score']), score(c['score']), f'{delta:+.2f}{label}',
                      f"{b['cumulative']:+.2%}", f"{c['cumulative']:+.2%}",
                      f"{b['drawdown']:.2%}", f"{c['drawdown']:.2%}"))
    pairs.append(('均值', score(mean(reference, 'score')), score(mean(candidate, 'score')),
                  f"{paired['mean']:+.2f} ± {paired['se']:.2f}{noise}",
                  f"{mean(reference, 'cumulative'):+.2%}", f"{mean(candidate, 'cumulative'):+.2%}",
                  f"{mean(reference, 'drawdown'):.2%}", f"{mean(candidate, 'drawdown'):.2%}"))
    table(lines, ('种子', 'Q1 v4', f'{best} v4', '配对分差', 'Q1 两年', f'{best} 两年',
                  'Q1 回撤', f'{best} 回撤'), pairs)
    lines.extend([f"{paired['positive']}／{paired['pairs']} 对同种子 v4 较高。", ''])
    pair_counts = []
    for arm, group in ((BASE, reference), (best, candidate)):
        half = '／'.join(f"{fmean(r['half_segments'][y] for r in group):.2f}" for y in YEARS)
        averages = ['／'.join(f'{fmean(r[key][i] for r in group):.2f}' for i in range(2))
                    for key in ('early', 'added_early', 'reentered', 'reopened_segments')]
        pair_counts.append((arm, half, *averages))
    table(lines, ('组别', '平均半段 24／25', '平均早退 24／25', '平均已加仓早退 24／25',
                  '平均段内重开 24／25', '平均重开段 24／25'), pair_counts)
    return '\n'.join(lines)


if __name__ == '__main__':
    print(render(ex1.read(OUT/'results.json')))
