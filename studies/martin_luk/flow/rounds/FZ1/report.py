"""Summarize the original accounts and the four exact seed-zero checks."""
from pathlib import Path
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import table
from studies.martin_luk.flow.rounds.E2E19.report import SPIRIT, metrics
from studies.martin_luk.flow.rounds.LK1 import likeness

from .run import FREEZE, JOBS, OUT, PERIOD, cache, ea, matching_rows, protect_inputs, require_limits


LABELS = ('PF1 L2.8', 'S-a L1', 'M-c L2.8', 'M-c L1')
YEARS = ea.YEARS


def average(rows, getter, fmt):
    values = [getter(row) for row in rows]
    return '—' if None in values else format(fmean(values), fmt)


def percent_triplet(risk):
    return ' / '.join(format(risk[p], '.2%') for p in ('p95', 'p99', 'max'))


def package(groups, comparisons, tails):
    case_rows, score_rows, winners = [], [], []
    stats = [metrics(rows) for rows in groups]
    for name, rows, stat, taste in zip(LABELS, groups, stats, comparisons, strict=True):
        assert [r['ledger_sha256'] for r in rows] == [r['ledger_sha256'] for r in taste]
        red = [sum(r['summary']['annual'][year]['return_'] < 0 for r in rows) for year in YEARS]
        case_rows.append([name, len(rows), f'{stat["v4"]:.2f}', *(f'{r:+.2%}' for r in stat['annual']),
                          f'{stat["compound"]:+.2%}', f'{stat["drawdown"]:.2%}',
                          f'{red[0]}/{len(rows)}、{red[1]}/{len(rows)}',
                          f'{sum(r["summary"]["compound"] < 0 for r in rows)}/{len(rows)}',
                          f'{stat["fit"]}/8'])
        for year in YEARS:
            score_rows.append([name, year,
                               average(rows, lambda r: r['summary']['annual'][year]['v4'], '.2f'),
                               *(average(rows, lambda r: r['summary']['annual'][year]['parts'][p], '.2f')
                                 for p in ('return', 'coverage', 'payoff', 'win', 'short'))])
        top = [trade for r in taste for trade in r['taste']]
        sample = '、'.join(f'{t["code"]} {t["entry"]}' + (' ✓' if t['known_leg'] else '')
                         for t in taste[0]['taste'])
        winners.append([name, f'{sum(t["known_leg"] for t in top)}/{len(top)}',
                        average(rows, lambda r: r['top3_share'], '.2%'), sample])

    likeness_rows = []
    for key, title, public, fmt in likeness.metrics():
        target = ('–'.join(format(x, fmt) for x in public) if isinstance(public, tuple) else
                  '未公开' if public is None else format(public, fmt))
        if key == 'holding_2025':
            target += '（7 笔）'
        cells = [title, target]
        for rows in groups:
            values = [r['likeness'][key] for r in rows]
            value = fmean(values) if None not in values else None
            error, _ = likeness.gap(value, public)
            cells.append(('—' if value is None else format(value, fmt)) +
                         (f'（差 {error:.1%}）' if error is not None else ''))
        likeness_rows.append(cells)

    spirit_rows = []
    for i, (label, target, fmt, _, _) in enumerate(SPIRIT):
        values = [' / '.join(format(x, fmt) for x in stat['annual']) if i == 7 else
                  format(stat['spirit'][i], fmt) for stat in stats]
        spirit_rows.append([label, target, *(value + (' ✓' if stat['passes'][i] else '')
                                             for value, stat in zip(values, stats, strict=True))])

    attribution = [[name, f'{stat["money_share"]:.2%}', f'{stat["half"]:.2f}',
                    *(average(rows, lambda r: r['attribution'][p], '+.2%')
                      for p in ('inside', 'outside', 'finance'))]
                   for name, rows, stat in zip(LABELS, groups, stats, strict=True)]

    return '\n\n'.join((
        '# FZ1 冻结待考包',
        '主候选冻结为 L2.8 的 QO1/PF1 和 L1 的 S-a，M-c 两档作为低维对照。'
        '同一执行底座为 K-pre、C-50、R-idx 和前夜按资金截单。'
        'PF1 有 105 个技术输入和 3 个阶段输入，S-a 去掉 14 个波动压缩输入，剩 91+3 个。'
        'M-c 有 34+3 个输入，要求前夜完整 20 日平均成交额至少 5,000 万美元。',
        '## 选择期成绩',
        table(['冻结配置', '种子数', 'v4', '2024 收益', '2025 收益', '两年累计',
               '最大回撤均值', '逐年亏损种子', '累计亏损种子', '神似'], case_rows),
        '两年累计先逐账户复利，再取种子均值。两个主候选各 11 个种子的已登记硬线均通过。'
        '单票硬线上限按成交时的主动部署计算。M-c 原账户每档只有三个种子。'
        '两档主候选都离 80 分有距离。'
        ' [QO1](../qo1/REPORT_CN.md) · [SL3](../sl3/REPORT_CN.md) · [SL4](../sl4/REPORT_CN.md) · [WS1](../ws1/REPORT_CN.md)',
        table(['冻结配置', '年', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'], score_rows),
        'v4 的胜率分在 30% 及以下为满分。2024 无公开多空目标。2025 纯多账户的多空分为零。',
        table(['冻结配置', '段内资金', '吃到半段数', '2025 段内贡献', '2025 段外贡献',
               '2025 融资成本'], attribution),
        '前三赢家按各账户已平多头净利润排序。同一股票的持有区间与公开段重合即记一笔。',
        table(['冻结配置', '重合笔数', '占正利润', '种子 0 前三赢家及首开日期'], winners),
        '## LK1 像不像他',
        table(['指标', 'Martin Luk', *LABELS], likeness_rows),
        '括号为相对差。LK1 仓位峰值含价格漂移。单票主动部署峰值为 25%，L2.8 的实际收盘毛敞口可随价格超过 280%。'
        ' [LK1 与出处](../sl3/REPORT_CN.md) · [M-c 口径](../sl4/REPORT_CN.md)',
        '## 神似标尺',
        table(['指标', '目标', *LABELS], spirit_rows),
        '✓ 表示种子均值达标。持仓按收盘计，赢家仓位先取每个种子的收盘峰值仓位中位数再求均值。',
        '## 入场日单笔尾部亏损',
        table(['冻结配置', '首开数', '收盘损失 P95 / P99 / 最差', '全日 Low 暴露 P95 / P99 / 最差'],
              ([label, row['close']['n'], percent_triplet(row['close']), percent_triplet(row['low'])]
               for label, row in zip(LABELS, tails, strict=True))),
        '单笔损失以首开价为基准，计买卖费。正收益记零亏损。全日 Low 可能发生在入场前。'
        ' [SL3 尾部](../sl3/REPORT_CN.md) · [SL4 尾部](../sl4/REPORT_CN.md)',
        REFERENCES, RISKS, EVALUATION,
    )) + '\n'


REFERENCES = """## 历史参考

| 既有口径 | 种子数 | L2.8 v4 / 两年收益 / 最大回撤 | L1 v4 / 两年收益 / 最大回撤 |
| --- | ---: | --- | --- |
| AUD7 原 K-pre 的成交日保护 | 1 | 43.59 / +138.20% / −61.77% | 34.81 / +30.78% / −49.52% |
| 主候选按 AUD7 加成交日保护，沿 QO1 截单 | 1 | PF1 42.52 / +127.35% / −62.95% | S-a 36.63 / +48.98% / −39.39% |
| E8-c 次开 | 11 | 37.61 / +15.21% / −69.47% | 35.42 / +74.24% / −44.68% |
| E2E19 原 K-pre 撤 PF1，改代码序 | 1 | 27.73 / +11.38% / −47.29% | 27.58 / +29.22% / −34.12% |

E2E19 撤模型同组的原 PF1 分数为 50.86 和 36.27。其执行早于 QO1 和 C-50。成交日保护行按先买后跌处理日内不明的 K 线。M-c 没有归档的同口径保护行。 [AUD7](../aud7/AUDIT_CN.md) · [SL3](../sl3/REPORT_CN.md) · [E2E19](../e2e19/REPORT_CN.md)

普通跨年互考沿用常规暖机，保留重复股票，每折从空仓开始。下表每格为种子 0 的单年 v4 / 净收益 / 最大回撤。

| 模型 | 24→25 L2.8 | 24→25 L1 | 25→24 L2.8 | 25→24 L1 |
| --- | --- | --- | --- | --- |
| PF1 | 26.22 / −24.69% / −54.10% | 21.65 / −7.25% / −36.23% | 44.51 / +38.16% / −55.37% | 34.78 / −7.35% / −34.17% |
| S-a | 28.55 / +30.16% / −50.78% | 23.32 / +21.06% / −34.28% | 43.62 / +26.54% / −47.07% | 36.55 / −2.02% / −35.52% |
| S-b+ | 30.79 / +23.18% / −48.29% | 28.17 / +26.54% / −30.61% | 58.78 / +173.54% / −45.50% | 41.00 / +12.50% / −40.83% |
| S-c+ | 30.01 / +12.26% / −46.93% | 27.43 / +10.73% / −32.66% | 61.43 / +216.50% / −30.61% | 42.21 / +49.53% / −28.81% |
| M-b | 32.07 / +93.23% / −38.67% | 26.67 / +27.53% / −30.17% | 62.60 / +182.41% / −51.96% | 45.88 / +53.05% / −36.76% |
| M-c | 34.98 / +113.97% / −39.15% | 24.57 / −12.21% / −37.18% | 54.54 / +91.56% / −59.05% | 40.46 / +36.74% / −28.85% |

这些结果都在 2024–25 选择期内。M-b 在 SL4 的三个合并种子里，L2.8 前三赢家与公开段重合 0/9。 [PFH1](../pfh1/REPORT_CN.md) · [SL2](../sl2/REPORT_CN.md) · [SL4](../sl4/REPORT_CN.md)"""


RISKS = """## 风险清单

- **PF1 跨年迁移弱。** PFH1 按训练年台账和公开段剔除重复票后，2024→2025 及时前四仍只有 4/19，L2.8 段内资金 6.75%。这一折的 19 个评估年起始段都未与训练年重复。反向隔离暖机下，未见票及时前四为 2/6。 [PFH1](../pfh1/REPORT_CN.md)
- **K-pre 对成交日保护约定敏感。** 主配置从次日起挂入场日 Low 保护。AUD7 原 K-pre 有 L2.8 的 97 笔和 L1 的 57 笔无法用日 K 判定先买还是先触止损。前夜预留资金减轻撮合竞争，开盘跳空、旧仓与加仓仍会影响实际可用资金。 [AUD7](../aud7/AUDIT_CN.md) · [QO1](../qo1/REPORT_CN.md)
- **股票池是事后快照。** 固定 3,433 只正股的名单包含事后成分，可能漏掉期间退市股，选择期成绩按合同只作诊断。 [仓库协议](/opt/opend-us-options/docs/TRADER_PROTOCOL_CN.md)
- **SL4 的人工查出处越界一次。** 当时显示了一条 2026 台账记录，发生在预登记后，未进入构建、拟合、预检、回放或结论。项目此前也已登记 Martin 的 2026 区间曾被打开。 [SL4 自审](../sl4/SELF_REVIEW_CN.md) · [仓库协议](/opt/opend-us-options/docs/TRADER_PROTOCOL_CN.md)
- **交易行为仍有差距。** 两个主候选持有中位数只有 1 天，赢家仓位约 13% 和 10%。2025 段外分别拖累 106.00 和 40.75 个百分点。 [SL3](../sl3/REPORT_CN.md)"""


EVALUATION = """## 2026 考法，待授权

1. 得到明确授权后，先锁定日期和数据版本并登记查看。起点为 2026 年首个交易日，终点为授权时指定的最后一个已完整缓存交易日。历史重叠区间按历史复核登记。独立终验另用冻结后首次可见的前向记录。 [仓库协议](/opt/opend-us-options/docs/TRADER_PROTOCOL_CN.md)
2. 使用清单中的固定股票池、原口径复权日 K、成交额，以及 QQQ、IWM、SPY 和 PF1 用到的板块 ETF。用截至 2025-12-31 的 2023–25 日线前缀续接指标，覆盖 255 日和已完成周线等长窗口。先验证数据结束日、可用代码、连续性和指纹。候选按前夜时点评分，用清单固定系数、参考秩、资格与截单。所有账户在评估段起点空仓、净值 1。账户封存后，才加载对应区间确切日期的公开多头标签和已有公开主升浪，标签仅用于评估。数据缺口单列，由既定协议决定评估是否可用。
3. 两个主候选各跑种子 0–10，M-c 两档同一批种子作参考。一次取齐净收益、最大回撤、年度及逐月读数、单笔尾部、持有与仓位、段内外归因，以及同一完整代码的已知多头日期命中（同日和前后 2 个交易日各列分子、分母及无法覆盖数）。一笔成交最多匹配一个公开日期，先匹配同日，再匹配最近交易日。神似保留前七项，年度盈利单列，两年稳健项在单年考法中留空。若公开年度基准或段数据不足，v4 标为不可完整评分并照报有出处的分项。
4. 建议及格线预先锁定。每个主候选至少 8/11 种子净盈利，11 种子平均最大回撤 ≤45%，前七项神似至少 4 项达标，前后 2 个交易日的公开多头日期命中种子均值 ≥30%。完整年度每种子首开 ≥52，胜率 ≤35%，同时持仓 ≤15，主动单票部署 ≤30%，日开 ≤5，零时点违规。完整可计分时仍以冻结 v4 ≥80 为复刻成功线。部分年度不据此宣布完整年度及格。"""


def main():
    require_limits()
    denied = protect_inputs()
    manifest = cache.read_json(FREEZE)
    replay = cache.read_json(OUT / 'replay.json')
    assert replay['freeze_sha256'] == cache.sha(FREEZE) and replay['period'] == PERIOD
    assert len(replay['results']) == len(LABELS)
    assert all(r['v4_difference'] == r['unknown'] == 0 for r in replay['results'])
    seals = {job: cache.read_json(JOBS / job / file)
             for job, file in (('sl3', 'replay.json'), ('sl4', 'replay-pooled.json'))}
    taste_path = JOBS / 'sl3/accounts.jsonl'
    assert cache.sha(taste_path) == seals['sl3']['outputs'][taste_path.name]
    groups, tastes, tails = [], [], []
    for case in manifest['candidates']:
        path = Path(case['accounts'])
        assert cache.sha(path) == manifest['inputs']['archived_files'][str(path)]
        model, level = case['model'], case['leverage']
        rows = matching_rows(path, model, level)
        assert [r['seed'] for r in rows] == case['historical_seeds']
        groups.append(rows)
        tastes.append(matching_rows(taste_path, model, level) if path.parent.name == 'qo1' else rows)
        source = 'sl3' if case['role'] == 'main' else 'sl4'
        tails.append(seals[source]['tails'][f'{model}/{level}'])
    (OUT / 'PACKAGE_CN.md').write_text(package(groups, tastes, tails), encoding='utf-8')
    assert not denied


if __name__ == '__main__':
    main()
