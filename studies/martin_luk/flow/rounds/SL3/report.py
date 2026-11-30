"""Verify sealed ledgers and render the selection-period report."""
import argparse
from collections import Counter, defaultdict
from itertools import product
from math import isclose, sqrt
import re
from statistics import fmean, median, stdev

from studies.martin_luk.flow.rounds.E2E1.report import table
from studies.martin_luk.flow.rounds.E2E19.report import metrics
from studies.martin_luk.flow.rounds.LK1 import likeness
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines
from studies.martin_luk.flow.rounds.SL2.report import FA_FIELDS, FA_LABELS, PAIR_FIELDS, pair_cell

from .replay import ARMS, AUD7, BASE, EXPECTED, FA, LEVELS, METRICS, SA, SEEDS, ea, key, paired, validate, vr
from .runtime import OUT, require_limits

FIELDS = (*PAIR_FIELDS, ('holding', '持仓均值', '.2f'))
CANDIDATES = (SA, FA)


def delta(rows, field, fmt):
    differences = [r['metrics'][field]['candidate'] - r['metrics'][field]['reference'] for r in rows]
    assert len(differences) == len(SEEDS)
    avg, se = fmean(differences), stdev(differences) / sqrt(len(differences))
    n = sum(d > 0 for d in differences)
    if fmt.endswith('%'):
        return f'{avg * 100:+.2f} ± {se * 100:.2f} 个百分点（{n}/11）'
    return f'{avg:+.2f} ± {se:.2f}（{n}/11）'


def read():
    manifest = ea.reading(OUT/'replay.json')
    assert all(ea.Q.sha(OUT/name) == sha for name, sha in manifest['outputs'].items())
    assert all(ea.Q.sha(path) == sha for path, sha in manifest['hashes'].items())
    rows = {(r['path'], *key(r)): r for r in ea.read_rows(OUT/'accounts.jsonl')}
    assert set(rows) == {(vr.MAIN, *k) for k in EXPECTED} | {
        (AUD7, *k) for k in product(ARMS, LEVELS, (0,))}
    seen = set()
    for tape in ea.read_rows(OUT/'ledgers.jsonl.gz'):
        ident = tape['path'], *key(tape)
        assert ident not in seen
        seen.add(ident)
        row = rows[ident]
        validate(row, tape)
        recalculated = likeness.measure(tape, row)
        assert set(recalculated) == set(row['likeness'])
        for field, value in recalculated.items():
            archived = row['likeness'][field]
            assert value == archived or isclose(value, archived, rel_tol=1e-12, abs_tol=1e-12), field
        attribution = row['attribution']
        assert isclose(attribution['inside'] + attribution['outside'] - attribution['finance'],
                       METRICS['2025'](row), abs_tol=1e-9)
    assert seen == rows.keys() and len(seen) == manifest['accounts'] + manifest['aud7'] == 72
    groups, pairs = defaultdict(list), defaultdict(list)
    for (path, model, level, _), row in rows.items():
        if path == vr.MAIN:
            groups[model, level].append(row)
    for pair in ea.read_rows(OUT/'pairs.jsonl'):
        path, model, level, seed = (pair[k] for k in ('path', 'model', 'leverage', 'seed'))
        assert pair == paired(rows[path, model, level, seed], rows[path, BASE, level, seed])
        pairs[path, model, level].append(pair)
    for path, model, level in product((vr.MAIN, AUD7), CANDIDATES, LEVELS):
        assert sorted(r['seed'] for r in pairs[path, model, level]) == list(SEEDS if path == vr.MAIN else (0,))
    return manifest, rows, groups, pairs


def metric_table(pairs, fields):
    return table(['指标', '取值', '档位', '底座 → 候选均值', '配对均差 ± 标准误（正差种子）'], (
        [label, model, level, pair_cell(pairs[vr.MAIN, model, level], field, fmt),
         delta(pairs[vr.MAIN, model, level], field, fmt)]
        for field, label, fmt in fields for level, model in product(LEVELS, CANDIDATES)))


def annual_lines(groups):
    for (model, level), rows in groups.items():
        returns = [[METRICS[k](r) for r in rows] for k in ('2024', '2025', 'compound')]
        loss24, loss25, loss2 = (sum(x < 0 for x in series) for series in returns)
        any_loss = sum(a < 0 or b < 0 for a, b in zip(*returns[:2], strict=True))
        yield [model, level, *(f'{fmean(series):+.2%}' for series in returns),
               f'{loss2}/11', f'{loss24}/11', f'{loss25}/11', f'{any_loss}/11',
               f'{metrics(rows)["annual_good"]}/11', f'{sum(all(r["hard"].values()) for r in rows)}/11',
               f'{min(METRICS["drawdown"](r) for r in rows):.2%}']


def spirit_summary(stat):
    names = ('胜率', '平均赢', '平均亏', '盈亏比', '持仓', '赢家仓位', '回撤', '两年都赚钱')
    return '、'.join(n for n, passed in zip(names, stat['passes'], strict=True) if passed) or '无'


def lead(pairs, stats, recommendations):
    sentences = []
    for level in LEVELS:
        candidates = []
        for model in CANDIDATES:
            group = pairs[vr.MAIN, model, level]
            cov = '／'.join(pair_cell(group, f'coverage_{y}', '.2f') for y in ea.YEARS)
            stat = stats[model, level]
            candidates.append(f'{model} 的 v4 为 {pair_cell(group, "v4", ".2f")}，配对差 {delta(group, "v4", ".2f")}，'
                              f'2024／2025 覆盖分 {cov}，2025 段外 {pair_cell(group, "outside", "+.2%")}，'
                              f'回撤 {pair_cell(group, "drawdown", ".2%")}，'
                              f'神似 {stat["fit"]}/8（{spirit_summary(stat)}）')
        sentences.append(f'{level} 的 11 种子结果为 ' + '，'.join(candidates) + '。')
    sentences.append(f'研究底座建议 L2.8 {recommendations[0]}、L1 {recommendations[1]}，'
                     '合同因股票池存在事后成分将本轮列为选择期诊断。')
    return '\n\n'.join(sentences)


def report(manifest, rows, groups, pairs, recommendations, rationale):
    stats = {k: metrics(v) for k, v in groups.items()}
    aud7 = []
    for level, model in product(LEVELS, ARMS):
        main, stress = (rows[path, model, level, 0] for path in (vr.MAIN, AUD7))
        aud7.append([model, level, stress['kf1_audit']['entry_stops'],
                     f'{METRICS["v4"](main):.2f} → {METRICS["v4"](stress):.2f}',
                     f'{METRICS["v4"](stress) - METRICS["v4"](main):+.2f}',
                     *(f'{METRICS[k](stress):+.2%}' for k in ('2024', '2025', 'compound', 'outside', 'drawdown')),
                     *(f'{METRICS[f"coverage_{y}"](stress):.2f}' for y in ea.YEARS)])
    taste = []
    for (model, level), group in groups.items():
        winners = [t for r in group for t in r['taste']]
        taste.append([model, level, f'{median(t["turnover"] for t in winners)/1e6:.1f}',
                      f'{median(t["adr"] for t in winners):.2%}',
                      f'{sum(t["known_leg"] for t in winners)}/{len(winners)}',
                      f'{fmean(r["top3_share"] for r in group):.2%}'])
    tail = [
        [arm, {'close': '收盘损失', 'low': '全日 Low 暴露'}[kind], risk['n'],
         *(f'{risk[q]:.2%}' for q in ('p95', 'p99', 'max'))]
        for arm, risks in manifest['tails'].items() for kind, risk in risks.items()
    ]
    seed_rows = []
    for level, seed in product(LEVELS, SEEDS):
        entries = [rows[vr.MAIN, model, level, seed] for model in ARMS]
        seed_rows.append([level, seed, *('／'.join(f'{METRICS[y](r):+.2%}' for r in entries)
                                       for y in ('2024', '2025', 'compound'))])
    v4_parts = ('return', 'coverage', 'payoff', 'win', 'short')
    annual_v4 = []
    for level, model, year in product(LEVELS, ARMS, ea.YEARS):
        values = [r['summary']['annual'][year] for r in groups[model, level]]
        annual_v4.append([model, level, year, f'{fmean(r["v4"] for r in values):.2f}',
                          *('—' if values[0]['parts'][k] is None else f'{fmean(r["parts"][k] for r in values):.2f}'
                            for k in v4_parts)])

    return '\n\n'.join((
        '# SL3 · 11 种子封存',
        lead(pairs, stats, recommendations),
        '## LK1 · 像不像他与神似标尺',
        table(['取值', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
              likeness_lines(groups, ARMS)),
        ('神似表按 11 个种子的均值判断。赢家仓位取已平盈利多头的收盘峰值仓位中位，'
         '两年都赚钱要求两个年度的种子均值为正。盈亏比使用 LK1 的 3–4 区间。'
         '逐种子年度盈亏见下表。 ' + likeness.sources()),
        '## 各档取舍',
        rationale,
        ('两档对照均按 SL1、SL2 统一为 PF1 + K-pre + C-50 + QO1 前夜资金截单。'
         '历史 QO1 的 L1 用 C-60，v4 为 37.15，两年收益 +94.41%，最大回撤 −33.61%。 '
         '[QO1](../qo1/REPORT_CN.md) · [SL1](../sl1/REPORT_CN.md) · [SL2](../sl2/REPORT_CN.md)'),
        '## v4、覆盖和归因配对',
        metric_table(pairs, FIELDS),
        ('分差为同档同种子候选减底座，标准误为配对差的样本标准差除以 √11。'
         '括号计严格正差，回撤为负数，所以回撤正差代表变浅。种子共享行情。'
         '28 个公开段的覆盖、及时首开、段内持有和资金按冻结 v4 与原账本口径计算。'
         '段内和段外贡献按 2025 年初净值作逐日盯市，含交易费，融资单列。'
         '合同分类为选择期诊断，合同的正式差分字段为空。 '
         '[逐种子合同结果](pairs.jsonl)'),
        table(['取值', '档位', '年', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'], annual_v4),
        '2024 多空分缺公开目标。2025 纯多时多空分为零。胜率分按冻结 v4 的单侧规则计分，神似胜率按 20%–30% 双侧区间。',
        '## 逐年稳健与头部赢家',
        table(['取值', '档位', '2024 均值', '2025 均值', '两年均值', '累计亏损',
               '2024 亏损', '2025 亏损', '任一年亏损', '两年各盈', '硬线全过', '最深回撤'], annual_lines(groups)),
        table(['档位', '种子', '2024 PF1／S-a／S-a+F-a', '2025 同序', '两年同序'], seed_rows),
        table(['取值', '档位', '前三前夜成交额中位（百万美元）', '前三前夜 ADR 中位',
               '前三赢家与公开段重合', '前三占正利润均值'], taste),
        '硬线仓位按主动部署峰值计，LK1 的单票及毛敞口峰值按收盘盯市计。',
        '## AUD7 · 成交日保护参考',
        table(['取值', '档位', '当日保护退出', '种子 0 v4', '相对原口径', '2024 收益', '2025 收益',
               '两年累计', '2025 段外贡献', '回撤', '2024 覆盖', '2025 覆盖'], aud7),
        ('沿 KF1 的 AUD7 成交日保护压力口径，成交后当日使用前夜风险锚。'
         '日内先后不明时按先买后跌触线处理，沿既有资金截单。 '
         '[AUD7](../aud7/AUDIT_CN.md) · [KF1](../kf1/REPORT_CN.md)'),
        '## 主口径首开尾部',
        table(['取值／档位', '口径', '首开数', 'P95', 'P99', '最差'], tail),
        '全日 Low 暴露可能包含成交前低点。 [预登记](PREREG_CN.md) · [账户](accounts.jsonl) · [账本](ledgers.jsonl.gz) · [自审](SELF_REVIEW_CN.md)',
    )) + '\n'


def self_review(manifest, groups):
    fit = ea.reading(OUT/'fit.json')
    reuse = Counter(r['origin'] for group in groups.values() for r in group)
    fa = [[r['leverage'], r['seed'], *(r['fa'][k] for k in FA_FIELDS)]
          for level in LEVELS for r in sorted(groups[FA, level], key=lambda r: r['seed'])]
    stage_log = (OUT/'stage-status.log').read_text()
    suites = ('round', 'custody', 'watch-script', 'watch', 'martin', 'replication')
    assert all(f'test-{suite} passed\n' in stage_log for suite in suites)
    tests = []
    for suite in suites:
        log = (OUT/f'test-{suite}.log').read_text()
        if suite == 'watch-script':
            result = re.search(r'^(\d+) passed$', log, re.MULTILINE)
            assert result
            tests.append([suite, int(result[1]), 0, 0])
            continue
        result = re.search(r'Ran (\d+) tests? in .*\n\nOK(?: \(([^)]*)\))?', log)
        assert result
        details = {k.strip(): int(v) for k, v in re.findall(r'([\w ]+)=(\d+)', result[2] or '')}
        n, skipped, expected = int(result[1]), details.get('skipped', 0), details.get('expected failures', 0)
        tests.append([suite, n-skipped-expected, skipped, expected])
    return '\n\n'.join((
        '# SL3 自审',
        '## 生效与复核',
        ('SL1 与 SL2 的冻结合并参数、参考秩摘要、定宽和输入指纹逐项相等。'
         '本轮重建只做常规暖机，PF1 分数逐日与原网格相等。'
         '两个偏好网格的及时前四均为 18/28，S-a+F-a 复用 S-a 网格。'
         'SL1、SL2 均有 K-pre 资金截单主口径的短跑账户可查，'
         f'复用 SL1 {reuse["sl1"]}、SL2 {reuse["sl2"]}、QO1 {reuse["qo1"]} 个，'
         f'以及本轮新回放 {reuse["SL3"]} 个主口径和 {manifest["aud7"]} 个压力账户。 '
         '[合并特征系数](fit.json) · [预检与凭据](replay.json)'),
        ('逐个账本核对曲线全日历、成交与证实时点、价格范围及账本摘要。'
         '主口径底座 L2.8 与 QO1 逐种子摘要一致，AUD7 底座 L2.8 与 KF1 种子 0 摘要一致。'
         '前夜截点逐日等于前一交易日，所有账户未知时点为零。独立从 72 个账本复算 LK1，'
         '重对 44 个主口径及 4 个压力合同配对。归因与年度收益平账。'),
        ('首次回放的设置校验把内存元组与归档 JSON 数组判为差异。'
         '改用既有的设置摘要口径后完整重跑回放。 [回放记录](replay.log)'),
        table(['档位', '种子', *FA_LABELS], fa),
        '新增和跳过弱收盘次开退出按同一笔 F-a 成交的两套弱收盘判定统计。',
        '## 数据与资源',
        ('运行使用已截断行情、选定的标签台账副本和指数严格前缀。行情止于 2025-12-31，'
         '没有读取或整文件哈希 2026 行情及留出标签。测试入口安装选择期读文件守卫。'),
        (f'研究阶段固定 CPU 1、80% 配额、850 MiB 硬限、无交换、单任务单线程。'
         f'特征、拟合评分和回放峰值 RSS 为 {fit["feature_rss_mib"]:.1f}、{fit["rss_mib"]:.1f}、'
         f'{manifest["rss_mib"]:.1f} MiB。工作数组已清理。 [运行日志](stage-status.log)'),
        table(['测试', '通过', '跳过', '预期失败'], tests),
        '跳过项目涉及真实混期输入或额外线程与子进程，逐项原因见测试日志。',
        '## 结论边界',
        ('合并拟合覆盖了全部选择期，11 种子检验同一段行情下的掩码敏感性。'
         'SL2 已经报告常规跨年互考，使用原冻结参数与同一市场历史。'
         '股票池的事后成分仍触发合同诊断，2026 留出保持封存。'),
    )) + '\n'


def main():
    require_limits()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--decision', action='store_true', help='render the two reports from decision.json')
    args = parser.parse_args()
    manifest, rows, groups, pairs = read()
    if args.decision:
        decision = ea.reading(OUT/'decision.json')
        assert not (OUT/'work').exists()
        review = self_review(manifest, groups)
        body = report(manifest, rows, groups, pairs, [decision[level] for level in LEVELS], decision['rationale'])
        (OUT/'REPORT_CN.md').write_text(body, encoding='utf-8')
        (OUT/'SELF_REVIEW_CN.md').write_text(review, encoding='utf-8')
    else:
        print(metric_table(pairs, FIELDS))
        print(table(['取值', '档位', '2024', '2025', '两年', '累计亏损', '2024 亏损', '2025 亏损',
                     '任一年亏损', '两年各盈', '硬线全过', '最深回撤'], annual_lines(groups)))
        print(table(['取值', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
                    likeness_lines(groups, ARMS)))


if __name__ == '__main__':
    main()
