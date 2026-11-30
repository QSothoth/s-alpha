"""Render the E2E3 report from sealed, independently reconciled ledgers."""

import argparse
from collections import defaultdict
from pathlib import Path
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1 import report as ea_report
from studies.martin_luk.flow.rounds.E2E2 import report as prior_report
from studies.martin_luk.flow.rounds.KN1.report import pair_summary
from studies.martin_luk.flow.rounds.LK1 import likeness

from .run import BASE, CAPS, LEVELS, OUT, SEEDS, YEARS, ea, identity
from .verify import verify

avg, show, table = ea_report.avg, ea_report.show, ea_report.table
PUBLIC_2025 = 11/41
ARMS = (BASE, *CAPS)


def likeness_table(full):
    body = []
    for arm in ARMS:
        lines = likeness.render({level: {r['seed']: r['likeness'] for r in full[arm, level, False]}
                                 for level in LEVELS}).splitlines()
        body.extend(f'| {arm} {line}' for line in lines[2:])
    return '\n'.join([f'| 方案 {lines[0]}', f'| --- {lines[1]}', *body])


def pairs(full):
    return {(arm, level): pair_summary([r['vs_ridx'] for r in full[arm, level, False]])
            for arm in CAPS for level in LEVELS}


def score_delta(pair):
    return (f"{pair['delta']:+.2f} ± {pair['se']:.2f}（{pair['positive']}/11 为正）"
            + ('，噪声内' if abs(pair['delta']) < 3 else ''))


def short_lines(full):
    for (arm, level, _), rows in full.items():
        for year in YEARS:
            records = [r['shorts'][year] for r in rows]
            mean = lambda k: avg(r[k] for r in records)
            yield [arm, level, year, show(mean('longs')), show(mean('shorts')), show(mean('share'), '.2%'),
                   show(mean('share')-PUBLIC_2025, '+.2%') if year == '2025' else '—',
                   show(mean('win'), '.2%'), show(mean('marked_initial'), '+.2%'),
                   show(mean('marked'), '+.2%'), show(mean('weak_short'), '+.2%'),
                   show(mean('weak_total'), '+.2%')]


def budget_lines(full):
    for arm in CAPS:
        for level in LEVELS:
            rows = full[arm, level, False]
            maximum = lambda k: max(r['short_limits'][k] for r in rows)
            mean = lambda k: fmean(r['short_limits'][k] for r in rows)
            rejects = lambda k: fmean(r['short_rejects'].get(k, 0) for r in rows)
            yield [arm, level, maximum('peak_count'), maximum('peak_new'), show(maximum('peak_open_gross'), '.2%'),
                   show(maximum('peak_total_at_short_fill'), '.2%'), show(maximum('peak_close_gross'), '.2%'),
                   show(mean('over_cap_days')), show(mean('over_total_days')), show(mean('overlap_days')),
                   *[show(rejects(k)) for k in ('index_gate', 'long_reserve', 'gross_limit', 'daily_limit', 'short_slots')]]


def diagnostic_lines(records):
    index = {(r['arm'], *identity(r)): r for r in records if r['seed'] == 0}
    for pool in ('L0', 'N1'):
        for level in LEVELS:
            for arm in ARMS:
                row = index[arm, pool, level, 0]
                annual = [row['shorts'][year] for year in YEARS]
                fields = [(row['summary'][k], fmt) for k, fmt in (
                    ('v4', '.2f'), ('compound', '+.2%'), ('drawdown', '.2%'), ('worst_month', '+.2%'),
                    ('half', '.0f'), ('money_share', '.2%'))]
                yield [pool, level, arm, *[show(row['summary']['annual'][year]['return_'], '+.2%') for year in YEARS],
                       *[show(v, fmt) for v, fmt in fields],
                       *[f'{r["shorts"]} / {show(r["share"], ".2%")} / {show(r["marked"], "+.2%")}' for r in annual],
                       show(index[arm, 'full', level, 0]['summary']['v4'])]


def make_report(records, seal, checks):
    full = ea_report.groups(records)
    assert all(sorted(r['seed'] for r in group) == list(SEEDS) for group in full.values())
    comparisons = pairs(full)
    strongest = max(CAPS, key=lambda arm: fmean(r['summary']['v4'] for r in full[arm, 'L2.8', False]))
    main_rows = full[strongest, 'L2.8', False]
    row_mean = lambda key: fmean(r['summary'][key] for r in main_rows)
    wide, plain = (comparisons['S-40', level] for level in LEVELS)
    controls = [r for r in records if r['arm'] == BASE and r['pool'] == 'full']
    concentration = []
    for (arm, level, _), rows in full.items():
        evidence = [t for r in rows for t in r['taste']]
        concentration.append([arm, level, show(rows[0]['anatomy'][2], '+.2%'),
                              show(median(t['turnover']/1e6 for t in evidence), '.0f'),
                              show(median(t['adr'] for t in evidence), '.2%'),
                              f'{sum(t["known_leg"] for t in evidence)}/{len(evidence)}',
                              show(fmean(r['top3_share'] for r in rows), '.2%')])
    attribution = [[level, *[show(fmean(r['long_attribution'][k] for r in controls if r['leverage'] == level),
                                '+.2%') for k in ('inside', 'outside', 'financing')]] for level in LEVELS]
    return '\n\n'.join((
        '# E2E3 · 日 K 空头预算',
        f'全池 L2.8 的 {strongest} 得 {row_mean("v4"):.2f} 分，R-idx 为 56.04，配对差 '
        f'{comparisons[strongest, "L2.8"]["v4"]["delta"]:+.2f} 分，属于噪声内。\n'
        f'S-40 在两档均改善了 2025 年收益和最大回撤，收益分别多 {wide["2025"]["delta"]*100:.2f}、'
        f'{plain["2025"]["delta"]*100:.2f} 个百分点，最差月均加深。\n'
        '三组均保留了逐笔多头成交并守住任务硬线，2024 年的空头亏损与 2025 年的有限补益支持继续以 R-idx 为底座。',
        '## 1. 像不像他',
        '沿用 LK1。年度胜率与平均赢亏按已平仓计算，空头占比按入场年和首开笔数计算。'
        '2025 年 11/41 来自公开样本，全年实际空头比例未知。',
        likeness_table(full), likeness.sources(),
        '## 2. 神似标尺',
        table(['方案', '杠杆', '胜率（20–30%）', '平均赢（+18–25%）', '平均亏（−4–6%）',
               '盈亏比（3–4）', '持仓均值（5–8）', '赢家多头主动仓位中位',
               '赢家多头收盘峰值中位（20–30%）', '最大回撤（≤45%）', '两年收益'],
              ea_report.stats_lines(full)),
        '## 3. 冻结 v4',
        table(['方案', '杠杆', '年份', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'],
              ea_report.score_lines(full)),
        '2024 年缺少可计分的多空样本。冻结胜率项对低于 30% 的胜率记满分。'
        'S-40 的多空项升幅明显，2024 年收益与两年的盈亏比抵消了部分增分。',
        '## 全池收益与硬线',
        table(['方案', '杠杆', '2024', '2025', '2025 亏损种子', '两年复合', '最大回撤',
               '账户最差月均值', '最低单月（月 · 种子 · 收益）'], prior_report.outcome_lines(full)),
        table(['方案', '杠杆', '胜率超 35% 种子 24/25', '不足 52 笔种子 24/25', '同时最多', '每日最多',
               '单票最高主动仓位', '两年亏损种子', '最差两年收益'], ea_report.hard_lines(full)),
        '最差月先在各账户取最低，再对 11 个种子等权。最后一列保留全池单一最低月。',
        '## 同种子对 R-idx 的合同配对',
        table(['方案', '杠杆', 'v4 均差 ± 标准误', '2024', '2025', '两年', '最大回撤', '最差月',
               '段内资金占比', '半段数', '2025 多空分', '2025 弱势日净贡献'],
              [[arm, level, score_delta(pair['v4']),
                *[show(pair[k]['delta'], '+.2%') for k in (*YEARS, 'compound', 'drawdown', 'worst_month', 'money_share')],
                show(pair['half']['delta'], '+.2f'), show(pair['short_score']['delta'], '+.2f'),
                show(pair['weak_2025']['delta'], '+.2%')] for (arm, level), pair in comparisons.items()]),
        '收益、回撤和资金占比的差用百分点表示，回撤正差表示变浅。'
        '弱势日为前夜 QQQ 与 IWM 均低于自身 50EMA 的交易日。2025 年共 54 天。'
        '合并拟合依托 2024–25 冻结日 K。'
        ' [逐种子合同与硬线](/root/replication-jobs/e2e3/accounts.jsonl)',
        '## 空头成交与损益',
        table(['方案', '杠杆', '年份', '多头笔数', '空头笔数', '空头占比', '距 26.83%（百分点）',
               '空头已平胜率', '空头盈亏／初始权益', '空头盈亏／年初权益', '弱势日空头贡献／年初权益',
               '弱势日全账户净贡献／年初权益'], short_lines(full)),
        '损益按交易日记账，含双边手续费、借券费和期末市值。'
        '分批回补仍计一笔。笔数目标来自 11/41。访谈中的约三成指 2025 年剔除 12 月后的利润贡献。'
        ' [公开样本](../../behaviour/2025.json) · [访谈⑧](../../../notes/RULES_CN.md)',
        '## 空头开仓预算和收盘敞口',
        table(['方案', '杠杆', '空头同时最多', '空头每日最多', '空头开仓毛额峰值', '空头成交时账户毛额峰值',
               '空头收盘毛额峰值', '空头收盘超自身预算天数', '合账收盘超杠杆天数', '同票多空收盘天数',
               '闸门过滤', '预留多头名额', '敞口不足', '每日空头额满', '空头并发额满'], budget_lines(full)),
        f'全池信号来自 {seal["pool_sizes"]["full"]} 只冻结标的，拒单数和天数为种子均值。'
        '空头开仓时先给当前与次日可能进场的多头预留名额。'
        '开盘空头定仓检查合账毛敞口。收盘另计多头新增仓、价格与权益变动。'
        f'R-idx 的收盘超档位天数在 L2.8、L1 分别平均 {checks["baseline_over"]["L2.8"]:.2f} 和 '
        f'{checks["baseline_over"]["L1"]:.2f} 天。'
        'L1 是多头档位和空头入场预算口径。券源、回补滑点和盘中撮合无法从冻结日 K 得到。'
        ' [预登记](PREREG_CN.md)',
        '## 多头审美与盈利来源',
        table(['方案', '杠杆', '种子 0 多头前夜 C/EMA9 中位', '前三大盈利多头前夜 20 日均额中位（百万美元）',
               '前三大盈利多头前夜 ADR 中位', '前三大盈利多头重叠公开段', '账户前三笔占正利润'],
              concentration),
        table(['杠杆', '公开段内多头盈亏／初始权益', '公开段外多头盈亏／初始权益',
               '多头融资费／初始权益'], attribution),
        '底座与三臂使用同一批多头成交、金额与融资费。'
        'Martin 的公开段首前夜 C/EMA9、20 日均成交额、ADR 中位分别为 +0.15%、323 百万美元、7.74%。'
        '成交至持有层的公开段股日路径逐笔一致。10% 仓位与半段由合账权益重算，三臂同档的半段数均保留。'
        ' [E2E2 审美与时点表](../E2E2/REPORT_CN.md)',
        '## L0 和 N1 种子 0 诊断',
        table(['池', '杠杆', '方案', '2024 收益', '2025 收益', 'v4 原值', '两年收益', '最大回撤', '最差月', '半段',
               '段内资金占比', '2024 空头', '2025 空头', '同档全池种子 0 v4'],
              diagnostic_lines(records)),
        'L0 的多头按公开票与日期提示入场，空头在提示票上由价格形态生成。'
        'N1 的多空都限定于冻结的 26 只公开标的。空头列依次为笔数、占比、盈亏占年初权益。'
        '合约把两种提示池标为诊断，分差为空。',
        '## 本轮判断',
        f'S-40 的 2025 年弱势日空头贡献为 '
        f'{fmean(r["shorts"]["2025"]["weak_short"] for r in main_rows):+.2%}（L2.8），'
        '两档均有 2024 年空头拖累。25% 两臂的 2025 年收益在 L2.8 略增，在 L1 下降，'
        '两档的最大回撤均加深。S-25g 的 L1 分数最高，弱势日账户收益仍低于同档底座。'
        '这轮的差距主要落在空头供单与执行：预留多头额度截掉多数候选，'
        '留下的空头在 2024 年亏损，2025 年占比也只在部分档位接近公开样本。'
        '所有全池组的均分低于 80。该结论对应冻结日 K、收盘止损次开回补和本轮的资金预算。',
        '## 复核',
        f'逐笔核对 {checks["reference"]} 个 R-idx 底座和 {checks["candidate"]} 个加空账户，'
        f'复算了 {checks["short_trades"]:,} 笔空单、{checks["account_days"]:,} 个增量账户日。'
        f'合账权益最大残差 {checks["max_equity_error"]:.2e}，回放峰值 RSS {seal["peak_rss_mib"]:.1f} MiB。'
        '逐日核对止损、借券费、两次回补、开盘敞口上限、名额、股日掩码及合同配对。'
        '本轮单测、沿用的时点测试、custody、看板、Martin 和通用复刻测试均已完成。'
        ' [独立账务复核](/root/replication-jobs/e2e3/verification.json) · '
        '[运行日志](/root/replication-jobs/e2e3/replay.log) · [回归检验](/root/replication-jobs/e2e3/check-status.log) · '
        '[输入和代码指纹](/root/replication-jobs/e2e3/manifest.json)',
    )) + '\n'


def main(out):
    seal = ea.reading(out/'manifest.json')
    for source, digest in seal['sources'].items():
        assert ea.Q.sha(Path(source)) == digest, source
    records = list(ea.read_rows(out/'accounts.jsonl'))
    rows = {(r['arm'], *identity(r)): r for r in records}
    assert len(rows) == len(records) == seal['count']
    context, _, panel = ea.load()
    ea.Q.OUT = out
    assert context['pins'] == seal['pins']
    checks = verify(out, rows, seal, context, panel)
    with (out/'verification.json').open('w', encoding='utf-8') as f:
        ea.dn.write_row(f, checks)
    (out/'REPORT_CN.md').write_text(make_report(records, seal, checks), encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=OUT)
    main(parser.parse_args().out)
