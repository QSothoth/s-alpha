"""Verify the replay artifacts, then publish the selection-period report."""

from collections import Counter
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E5.attribution import segment_days
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.E2E7.report import likeness_table
from studies.martin_luk.flow.rounds.E2E8.report import attributed_rows, coverage_rows
from studies.martin_luk.flow.rounds.E2E11.report import (
    PAIR_FIELDS, PCT, expectation_lines, mean_expectation, pair_values,
)
from studies.martin_luk.flow.rounds.LK1 import likeness

from .preflight import ARMS, BASE, OUT, ROOT, distance, ea, permitted, pools, qualified
from .run import (
    ACCOUNTS, LEDGERS, REFERENCES, cases, closed_returns, controls, hard_lines as check_hard_lines, key, pair,
)


INTERPRETATION = (
    '**L2.8。** 撤 EP 后段外拖累和峰后回吐减轻，段内贡献、半段及用资同时下降。'
    '两年收益接近底座，平均回撤仍超过六成，等权期望仍略负。'
    '种子 0 在 CY1 和次开口径下高于各自对照，改代码序后两年亏损。\n\n'
    '**L1。** 撤 EP 后等权期望转正，累计投入加权期望也提高，半段、段内资金和两年收益同时增加，'
    '平均回撤缩到 45% 内，达标种子仍是 7/11。中点前实际新开段数和持仓交叠段数下降。'
    '平均亏损仍约 −5.8%。次开和 CY1 的两年收益均低于合并拟合的收盘读数。\n\n'
    '保留 N-noB 作为 L1 的研究候选，E8-c 继续作为全池对照。'
    '11% 阈值及其与撤 EP 的交互停在供单门禁，账户回放只检验了撤 EP。'
    '这组结果来自现有 A 类规则、冻结观察池和 2024–25 拟合区间。'
)


def verify():
    measured = ea.reading(OUT/'preflight.json')
    seal = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/name) == digest for name, digest in seal['outputs'].items())
    records = measured['records']
    assert len({r['segment'] for r in records}) == 28
    assert measured['counts'] == {a: sum(r['first'][a] is not None for r in records) for a in ARMS}
    assert seal['chosen'] == measured['chosen'] == qualified(measured['counts'])
    references = controls()
    assert seal['reproduced'] == {
        level: references[BASE, 'full', level, 0, 'PF1', False]['ledger_sha256'] for level in ea.LEVELS}
    rows = {key(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    assert tuple(rows) == tuple(cases(seal['chosen'])) and len(rows) == seal['count']
    seen, checks = set(), Counter()
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        assert k not in seen
        seen.add(k)
        row = rows[k]
        arm, _, level, seed, _, _ = k
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert row['mask_sha256'] == seal['masks'][str(seed)]
        assert row['hard'] == check_hard_lines(row)
        assert likeness.measure(ledger, row) == row['likeness']
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        assert row['timing']['unknown'] == 0 and row['cash_error'] < 1e-8
        di = {d: i for i, d in enumerate(ledger['curve']['days'])}
        legs = [dict(code=code, first=di[start], peak=di[end], key=r['segment'])
                for r in records for code, start, end in [r['segment'].split(':')]]
        context = dict(di=di, snap=dict(legs=legs))
        assert row['coverage'] == ea.coverage_counts(context, ledger, row['captures'])
        assert row['expectation'] == closed_returns(ledger, segment_days(context), context)
        assert all(permitted(arm, t['channel'], distance(t['fill'], t['stop']), measured['threshold'])
                   for t in ledger['trades'])
        assert row['vs_base'] == pair(row, references[BASE, *k[1:]])
        checks['base_pairs'] += 1
        if 'vs_main' in row:
            assert row['vs_main'] == pair(row, rows[arm, 'full', level, 0, 'PF1', False])
            checks['sensitivity_pairs'] += 1
        checks['trades'] += len(ledger['trades'])
        checks['max_cash_error'] = max(checks['max_cash_error'], row['cash_error'])
    assert seen == rows.keys()
    return references | rows, seal, measured, dict(checks, ledgers=len(seen),
        preflight_rss_mib=measured['peak_rss_mib'], replay_rss_mib=seal['peak_rss_mib'])


def main_pairs(full, chosen):
    for arm in chosen:
        for level in ea.LEVELS:
            pairs = [r['vs_base'] for r in full[arm, level, False]]
            yield [arm, level, len(pairs), *[pair_values(pairs, k, fmt) for k, fmt in PAIR_FIELDS],
                   *[pair_values(pairs, k, PCT) for k in
                     ('expectation_equal', 'expectation_deployed_weight', 'expectation_loss')]]


def seed_rows(index, chosen):
    for arm in chosen:
        for level in ea.LEVELS:
            for pool, sort, delayed, label in REFERENCES:
                row = index[arm, pool, level, 0, sort, delayed]
                yield [arm, level, label, show(row['vs_main']['v4']['reference']),
                       *[pair_values([row['vs_base']], k, fmt) for k, fmt in PAIR_FIELDS]]


def render(index, seal, measured, checks):
    chosen = seal['chosen']
    arms = (BASE, *chosen)
    full = groups(index[a, 'full', level, seed, 'PF1', False]
                  for a in arms for level in ea.LEVELS for seed in ea.SEEDS)
    q, counts, records = (measured[k] for k in ('quantiles', 'counts', 'records'))
    only_ep = 'N-noB'
    gate_threshold = measured['threshold']
    p80 = q['A']['values'][5]
    assert chosen == [only_ep]
    first, second = ea.LEVELS
    ep_rows = [full[only_ep, level, False] for level in (first, second)]
    expected = '／'.join(show(mean_expectation(rows, 'all', 'equal'), PCT) for rows in ep_rows)
    conclusions = [
        f'28 段锚定日中，非 EP 的收盘到低点距离 P80 为 {p80:.2%}，上取整到 {gate_threshold:.1%}。',
        f'N-tight 和 N-both 的首半段可入场分别为 {counts["N-tight"]}/28 和 {counts["N-both"]}/28，'
        '均低于 22/28，停在门禁。',
        f'只去掉 EP 的 N-noB 两档各跑 11 个种子，L2.8／L1 等权期望为 {expected}，'
        '保留 L1 的改善读数。',
    ]
    return '\n\n'.join([
        '# E2E12 · A 类止损距离与 EP 消融',
        '\n'.join(conclusions),
        '## LK1 · 像不像他',
        likeness_table(full, arms),
        '公开数字按 LK1 定义。模拟收盘单票峰值包含价格漂移。'
        f' [公开数字]({ROOT.parents[2] / "notes/SOURCES.md"}) · [LK1 口径]({ROOT.parent / "LK1/likeness.py"})',
        '## 神似标尺',
        table(['方案', '档', '胜率 20–30%', '平均赢 +18% 至 +25%', '平均亏 −4% 至 −6%', '盈亏比 3–4',
               '平均持仓 5–8', '赢家主动仓位中位', '赢家收盘峰值中位 20–30%', '最大回撤 ≤45%', '两年收益',
               '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单交叠公开段',
               '前三笔占正利润'], spirit_rows(full)),
        '审美按每种子贡献最大的三笔已平仓多头量化，公开段段首前夜 20 日均额和 ADR 中位为 323 百万美元及 7.74%。',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '胜率项在胜率 ≤30% 时满分。2024 缺公开多空基准，2025 年纯多账户多空项为零。',
        '## 锚定日止损距离与门禁',
        table(['锚定日分组', '段数', '最小', 'P10', 'P25', '中位', 'P75', 'P80', 'P90', '最大'],
              ([group, row['n'], *[show(x, '.2%') for x in row['values']]] for group, row in q.items())),
        '锚定价采用 E2E1 的同日收盘代理。EP 沿 E8-c 的跳空、量比、收盘位置识别，分组时不限定观察池。'
        '未达 EP 的锚定日归入非 EP（A），其中有当天未触发 A 规则的股日。'
        'E2E1 台账另有 9 笔明填长仓止损，实际止损距离中位 3.00%，范围 1.50%–4.00%。'
        f'本轮非 EP 的日 K 代理中位 {q["A"]["values"][3]:.2%}，高于任务书引用的 2–4%。'
        f'锚定日来自公开图表，个别可能偏移。 [E2E1 口径]({ROOT.parent / "E2E1/REPORT_CN.md"})',
        table(['方案', '中点前可入场', '账户处理'], [
            [BASE, f'{counts[BASE]}/28', '冻结对照'],
            *[[a, f'{counts[a]}/28', '独立 EP 消融' if a == only_ep else
               '按门禁回放' if a in chosen else '低于 22/28，门禁停止'] for a in ARMS[1:]],
        ]),
        '中点使用段首与峰日的交易日下标，含中点。统计 E8-c 日 K 触发与合法开仓价，位于排序、随机掩码、'
        '名额及资金约束之前。E8-c 原供单只有 20/28 段，单独删除信号无法达到 22/28。'
        f'N-tight 放开前夜观察池的诊断上限为 '
        f'{sum(bool(r["tight_without_watch"]) for r in records)}/28，仅看价格距离为 '
        f'{sum(bool(r["width_only"]) for r in records)}/28。放开池子只用于定位差距。'
        'N-tight 有两段首次合格日推迟（SMR、2025-05 IONQ）。N-noB 移除 PL 唯一的首半段机会，'
        '2024-11 COIN 的首次机会从 11 月 11 日推迟到 11 月 15 日。'
        ' [逐段供单](/root/replication-jobs/e2e12/preflight.json)',
        table(['公开段', '锚定分组', '开盘跳空', '锚定距离', '中点', *ARMS],
              ([r['segment'], r['group'], show(r['gap'], PCT), show(r['width'], '.2%'), r['midpoint'],
                *[r['first'][a] or '—' for a in ARMS]] for r in records)),
        '## 每笔期望',
        table(['方案', '档', '范围', '已平仓笔数', '种子', '胜率', '等权', '首开仓位加权',
               '累计投入仓位加权', '平均赢', '平均亏'], expectation_lines(full)),
        '单笔口径沿 E2E11，含费盈亏除以整笔实际买入金额，融资留在账户层。权重按首开权益归一，'
        '先算种子内期望，再等权平均各种子。段内按交易持有区间与公开段相交，整笔收益归入同组。'
        f' [完整口径]({ROOT.parent / "E2E11/REPORT_CN.md"})',
        '## 全池收益、回撤与硬线',
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年收益', '最大回撤', '最差月均值',
               '最差单月'], outcome_lines(full)),
        table(['方案', '档', '胜率超线种子 24／25', '低于 52 笔 24／25', '同持最多', '日首开最多',
               '主动单票最大', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        '## 公开段与段外损益',
        table(['方案', '档', '2025 段内', '2025 段外', '其中段后净损益', '11–12 月对全年贡献',
               '11–12 月复合', '2025 半段', '两年半段', '平均持仓', '两年钱在他段上'], attributed_rows(full)),
        table(['方案', '档', '持仓交叠段', '段内开仓段', '中点前新开段', '日均信号', '回撤 ≤45% 种子'],
              coverage_rows(full)),
        '段内外损益按股日及 2025 年期初权益归因。段内资金按该段收盘权重日占比。'
        f' [股日归因]({ROOT.parent / "E2E5/attribution.py"})',
        '## 合同配对与种子 0 参考',
        table(['候选', '档', '配对数', 'v4', '2024 收益', '2025 收益', '两年收益', '最大回撤', '半段', '段内资金',
               '等权期望', '投入加权期望', '平均亏'], main_pairs(full, chosen)),
        table(['候选', '档', '种子 0 口径', '候选全池主跑 v4', 'v4', '2024 收益', '2025 收益', '两年收益',
               '最大回撤', '半段', '段内资金'], seed_rows(index, chosen)),
        '双值顺序是 E8-c／候选，来自 `contract.compare`。现有冻结池含事后信息（2026-10 快照，缺期间退市股），'
        '合同只返回诊断原值，分差为空。L0 给票和日期、N1 给票。撤 PF1 使用完整代码序。'
        'CY1 仅换成对年拟合概率排序，连续跑两年，仍保留合并拟合的观察池和入场参数。'
        '次开只换首次成交价格与时钟。 [逐账户合同](/root/replication-jobs/e2e12/accounts.jsonl)',
        '## 分档判读',
        INTERPRETATION,
        '## 时点与复算',
        table(['环节', '最晚所用数据与成交时点'], [
            ['观察池、近线、收窄、排序、指数闸门', '前一交易日收盘'],
            ['主跑开仓', '当日完成 K 线确认，收盘代理成交'],
            ['次开参考', '信号日收盘确认，次日开盘尝试，穿越保护线时跳过'],
            ['原结构保护、EMA、T-D、加仓、分批', '收盘确认，随后开盘执行'],
            ['样本', '2023 暖机，2024–25 合并拟合'],
        ]),
        f'核验 {checks["ledgers"]} 个候选账本、{checks["base_pairs"]} 个底座配对和 '
        f'{checks["sensitivity_pairs"]} 个种子 0 对照。两档种子 0 主跑 E8-c 逐笔哈希重现。'
        f'门禁、回放峰值 RSS 为 {checks["preflight_rss_mib"]:.1f}／{checks["replay_rss_mib"]:.1f} MiB。'
        ' [复算](README_CN.md) · [封存清单](/root/replication-jobs/e2e12/manifest.json) · '
        '[核验](/root/replication-jobs/e2e12/verification.json)',
    ])+'\n'


def main():
    index, seal, measured, checks = verify()
    report = render(index, seal, measured, checks)
    for directory in (ROOT, OUT):
        (directory/'REPORT_CN.md').write_text(report, encoding='utf-8')
    pools.DUMP(OUT/'verification.json', checks)
    print(checks)


if __name__ == '__main__':
    main()
