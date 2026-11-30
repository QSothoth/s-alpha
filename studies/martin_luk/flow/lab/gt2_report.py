"""Render the locked GT2 selection-period evidence."""
from collections import defaultdict
from statistics import fmean

from .gt1 import STRESSES, paired_stats
from .gt1_report import comparison_table, likeness_table, mean, metric_label, table, taste_table
from .gt2 import CONTROL, GT2, MODES, verify_locks
from .guard import install_guard, preflight_check, read_json


def monthly_width(days):
    groups = defaultdict(list)
    for day in days:
        groups[day['day'][:7]].append(day)
    return table(['月份', '交易日', '合格池日均', '领涨日均', '落后日均', 'BR-a/c 天数', 'BR-b 天数'], [
        (month, len(group), *(f'{fmean(day[key] for day in group):.1f}'
                             for key in ('eligible', 'leaders', 'laggards')),
         sum(d['next_open_reduced'] for d in group),
         sum(d['next_open_reduced'] and d['index_below'] == 0 for d in group))
        for month, group in groups.items()
    ])


def winner_retention(case, base_rows):
    rows = case['rows']
    seeds = {row['seed'] for row in rows}
    matched = [row for row in base_rows if row['seed'] in seeds]
    top, base_top = (fmean(sum(winner['pnl'] for winner in row['taste']) for row in group)
                     for group in (rows, matched))
    path = ('trade_stats', 'mean_win')
    return top / base_top, mean(rows, path) / mean(matched, path)


def render(out):
    preflight_check(out, (out,))
    install_guard(out, (out,), ())
    verify_locks()
    payload = read_json(GT2 / 'pooled.json')
    early = read_json(GT2 / 'preflight.json')
    width = read_json(GT2 / 'breadth.json')
    parity = read_json(GT2 / 'parity/parity.json')
    tests = read_json(GT2 / 'test-full/test-full.json')['suites']
    cases, bases = payload['cases'], payload['bases']
    trials = [case for case in cases if case['mode'] in MODES]
    stress = {name: read_json(GT2 / name / 'stress.json')['cases'] for name in STRESSES
              if any(case['stress'] for case in trials)}
    passed = []
    for case in trials:
        if not case['stress']:
            continue
        key = case['level'], case['mode']
        if all(any((item['level'], item['mode']) == key and item['passed'] for item in rows)
               for rows in stress.values()) and all(p['v4']['delta'] is not None for p in case['pairs']):
            passed.append(' '.join(key))
    pairs = '，'.join(f'{c["level"]} {c["mode"]} {metric_label(c.get("full", c["fast"]))}'
                     f'（{len(c["rows"])} 种子）' for c in trials)
    weakest = '，'.join(f'{level} ' + '/'.join(str(len(c['preflight']['weakened']))
                         for c in trials if c['level'] == level) + ' 段' for level in bases)
    days_a = sum(d['next_open_reduced'] for d in width)
    days_b = sum(d['next_open_reduced'] and d['index_below'] == 0 for d in width)
    status = ('，'.join(passed) + ' 达到转正条件' if passed else
              'GT2 无候选转正，继续使用 L2.8 McInt65_Cuw50 和 L1 Sa_C50')
    labels, groups = [], []
    for level, rows in bases.items():
        labels.append(f'{level} 底座')
        groups.append(rows)
        for case in cases:
            if case['level'] == level:
                labels.append(f'{level} {case["mode"]}')
                groups.append(case['rows'])
    lines = [
        '# GT2 · 领涨与落后名单宽度门禁', '',
        f'同种子研究配对依次列 Δv4、最大回撤及其差、两年收益及其差，{pairs}。',
        f'选择期 {len(width)} 个交易日，BR-a/c 退潮 {days_a} 天，BR-b 生效 {days_b} 天，'
        f'种子 0 按 BR-a/b/c 顺序削弱 {weakest}。',
        f'{status}。', '',
        '## LK1 与神似标尺', '',
        '列内依次为底座、BR-a、BR-b、BR-c、FB-DD。底座使用封存 11 种子，各试验行使用实际运行的种子数。'
        '神似标尺的两年稳健盈利见亏年数，选股审美见右尾表。', '',
        likeness_table(groups, tuple(f'{level} 底座 / a / b / c / FB-DD' for level in bases)), '',
        '## 同种子研究配对', '', comparison_table(cases), '',
        '固定股票池带事后成分，contract.compare 将比较标为诊断。表里的差使用同种子合同原值，'
        '用于研究判读。正的回撤差代表回撤变浅。 [逐种子合同](pooled.json)', '',
        '## 预检及逐月宽度', '',
        table(['档位', '候选', '生效天数', '首半段信号日', '涉及段', '削弱段', '预检'], [
            (c['level'], c['mode'], c['preflight']['days'], len(c['preflight']['signal_days']),
             len(c['preflight']['touched']), len(c['preflight']['weakened']),
             '止步' if c['stop_preflight'] else '通过') for c in trials]), '',
        f'自回放入口计，信号和区间在 {early["signal_seconds"]:.2f} 秒就绪，'
        f'精确削弱段在 {early["exact_seconds"]:.2f} 秒完成，超过任务书的 5 秒目标。'
        '种子 0 账目直接复用于快轨。'
        '逐月只数取当月每日收盘名单的算术均值，生效天数按下一交易日计算。 [预检](preflight.json) · [每日名单](breadth.json)',
        '', monthly_width(width), '',
        '### 退潮区间', '',
        '区间按实际执行日期，连续交易日合并。BR-c 宽度部分和 BR-a 相同，FB-DD 另按各账户前夜净值运行。', '',
        table(['门禁', '首日', '末日', '交易日'], [
            (mode, first, last, n) for mode in ('BR-a', 'BR-b')
            for first, last, n in next(c['preflight']['intervals'] for c in trials if c['mode'] == mode)]), '',
        '## 右尾、段内贡献与叠加消融', '', taste_table(labels, groups), '',
        table(['档位', '候选', '种子数', '前三赢家净利保留', '平均赢保留'], [
            (c['level'], c['mode'], len(c['rows']), *(f'{ratio:.1%}' for ratio in winner_retention(c, bases[c['level']])))
            for c in cases]), '',
        table(['档位', '种子数', 'BR-c 相对 FB-DD 的配对读数', '种子 0 宽度边际削弱段'], [
            (c['level'], len(c['feedback_pairs']), metric_label(paired_stats(c['feedback_pairs'])),
             len(c['preflight']['weakened_vs_feedback'])) for c in trials if c['mode'] == 'BR-c']), '',
        table(['配置', '种子数', '首半段成交（均值，满 28）', '吃到至少半段（均值）', '钱在段上'], [
            (label, len(rows), f'{fmean(sum(s["timely"] for s in r["segments"].values()) for r in rows):.1f}',
             f'{mean(rows, ("summary", "half")):.1f}', f'{mean(rows, ("summary", "money_share")):.2%}')
            for label, rows in zip(labels, groups, strict=True)]), '',
        '## 晋级与验收', '',
    ]
    for case in trials:
        stat = case['fast']
        keep = stat['compound']['candidate'] / stat['compound']['reference']
        if case['stop_preflight']:
            outcome = f'削弱 {len(case["preflight"]["weakened"])} 段，超过 5 段预检线。'
        else:
            outcome = (f'快轨回撤改善 {stat["drawdown"]["delta"]*100:+.2f} pp，'
                       f'v4 差 {stat["v4"]["delta"]:+.2f}，两年收益保留 {keep:.1%}'
                       f'，{"扩到 11 种子" if case["advance"] else "未达扩种线"}。')
        lines.append(f'- {case["level"]} {case["mode"]} {outcome}')
    if stress:
        for name, rows in stress.items():
            for row in rows:
                verdict = '通过' if row['passed'] else '止步'
                lines.append(f'- {name} {row["level"]} {row["mode"]} {metric_label(row["stats"])}，{verdict}。')
    else:
        lines += ['', '没有候选达到 11 种子、双向跨年或 AUD7 的启动条件。']
    lines += ['', f'冻结一致性 {sum(parity["matched"].values())}/{sum(parity["expected"].values())}，'
              f'全量测试 {sum(s["success"] for s in tests)}/{len(tests)} 套通过。'
              '本轮人工读取盲区违例见自审。 [自审](SELF_REVIEW_CN.md)', '']
    (out / 'REPORT_CN.md').write_text('\n'.join(lines), encoding='utf-8')


if __name__ == '__main__':
    render(GT2)
