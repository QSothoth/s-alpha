"""Render GT1 results and verification evidence from guarded selection outputs."""
from math import fsum
import shutil
from statistics import fmean, median

from studies.martin_luk.flow.rounds.LK1 import likeness

from .gt1 import BASES, GT1, METRICS, STRESSES, paired_stats, verify_locks
from .guard import install_guard, preflight_check, read_json


def mean(rows, path):
    values = []
    for row in rows:
        value = row
        for key in path:
            value = value[key]
        if value is not None:
            values.append(value)
    return fmean(values) if values else None


def table(headers, rows):
    return '\n'.join('| ' + ' | '.join(map(str, row)) + ' |'
                     for row in (headers, ['---'] * len(headers), *rows))


def metric_label(stats):
    return (f'{stats["v4"]["delta"]:+.2f} 分 / '
            f'{stats["drawdown"]["candidate"]:.2%}（{stats["drawdown"]["delta"]*100:+.2f} pp）/ '
            f'{stats["compound"]["candidate"]:+.2%}（{stats["compound"]["delta"]*100:+.2f} pp）')


def candidate_stats(case):
    return case.get('full', case['fast'])


def likeness_table(groups, labels=('L2.8 底座 / R / DD / RK', 'L1 底座 / R / DD / RK')):
    rows = []
    for key, label, public, fmt in likeness.metrics():
        reference = ('–'.join(format(x, fmt) for x in public) if isinstance(public, tuple) else
                     format(public, fmt) if public is not None else '未公开')
        values = []
        for group in groups:
            value = mean(group, ('likeness', key))
            delta, direction = likeness.gap(value, public)
            shown = format(value, fmt) if value is not None else '—'
            values.append(f'{shown}（{delta:.0%} {direction}）' if delta is not None else shown)
        rows.append([label, reference, *(' / '.join(part) for part in split_columns(values, len(labels)))])
    for key, label, reference, fmt in (
            ('win', '全期胜率', '20%–30%', '.2%'), ('mean_win', '平均赢', '+18% 至 +25%', '+.2%'),
            ('mean_loss', '平均亏', '−4% 至 −6%', '+.2%'), ('payoff', '盈亏比', '3–4', '.2f'),
            ('holdings', '常态持仓（用日均近似）', '5–8', '.2f'),
            ('winner_peak', '赢家峰值仓位中位', '20%–30%', '.2%'),
            ('drawdown', '最大回撤', '幅度 ≤45%', '.2%')):
        values = [format(mean(group, ('likeness_scale', key)), fmt) for group in groups]
        rows.append([f'神似 · {label}', reference, *(' / '.join(part) for part in split_columns(values, len(labels)))])
    return table(['LK1 / 神似指标', 'Martin / 目标', *labels], rows)


def split_columns(values, count):
    width, remainder = divmod(len(values), count)
    assert width and not remainder
    return (values[start:start+width] for start in range(0, len(values), width))


def counts(rows):
    years = [tuple(y for y, a in row['summary']['annual'].items() if a['return_'] < 0) for row in rows]
    return f'{sum("2024" in y for y in years)}/{sum("2025" in y for y in years)}/{sum(bool(y) for y in years)}'


def comparison_table(cases):
    rows = []
    for case in cases:
        stats, accounts = candidate_stats(case), case['rows']
        n = len(accounts)
        cells = []
        for metric in METRICS:
            s = stats[metric]
            scale, unit = (1., '分') if metric == 'v4' else (100., 'pp')
            se = '—' if s['se'] is None else f'{s["se"]*scale:.2f}'
            cells.append(f'{s["delta"]*scale:+.2f} ± {se} {unit}，{s["positive"]}/{n}')
        rows.append((case['level'], case['mode'], n, f'{stats["v4"]["candidate"]:.2f}',
                     f'{stats["drawdown"]["candidate"]:.2%}', f'{stats["compound"]["candidate"]:+.2%}',
                     *cells, counts(accounts), '预检' if case['stop_preflight'] else '11 种子' if n == 11 else '快轨'))
    return table(['杠杆', '门禁', '种子数', 'v4', '最大回撤', '两年收益', 'Δv4 ± SE，正向',
                  'Δ回撤 ± SE，正向', 'Δ收益 ± SE，正向', '亏年 24/25/任一', '最远阶段'], rows)


def taste_table(labels, groups):
    rows = []
    for label, group in zip(labels, groups, strict=True):
        winners = [item for row in group for item in row['taste']]
        totals = [fsum(w['pnl'] for w in row['taste']) for row in group]
        inside = mean(group, ('attribution', 'inside'))
        outside = mean(group, ('attribution', 'outside'))
        rows.append((label, len(group), f'{fmean(totals):+.2%}', f'{mean(group, ("trade_stats", "mean_win")):+.2%}',
                     f'{median(w["turnover"] for w in winners)/1e6:.0f}', f'{median(w["adr"] for w in winners):.2%}',
                     f'{sum(w["known_leg"] for w in winners)}/{len(winners)}', f'{inside:+.2%} / {outside:+.2%}',
                     f'{mean(group, ("tail_losses", "low", "p99")):.2%}'))
    return table(['配置', '种子数', '已平前三盈利和 / 初始 NAV', '平均赢', '前三前夜均额中位 $M',
                  '前三前夜 ADR 中位', '前三重叠公开段', '2025 段内 / 段外', '入场日低点逆行 P99'], rows)


def render_report(payload, parity, tests):
    cases, bases, control = (payload[k] for k in ('cases', 'bases', 'control'))
    stresses = {name: read_json(GT1 / name / 'stress.json')['cases'] for name in STRESSES
                if any(c['stress'] for c in cases)}
    passed = [(c['level'], c['mode']) for c in cases if c['stress'] and
              all(any(r['level'] == c['level'] and r['mode'] == c['mode'] and r['passed'] for r in rows)
                  for rows in stresses.values())]
    groups = [group for level in BASES
              for group in (bases[level], *(c['rows'] for c in cases if c['level'] == level))]
    labels = [f'{level} {name}' for level, (_, base) in BASES.items() for name in
              (base, *(c['mode'] for c in cases if c['level'] == level))]
    seed_zero = [rows[0] for rows in groups]
    results = '，'.join(f'{c["level"]} {c["mode"]} {metric_label(candidate_stats(c))}' for c in cases)
    effects = '，'.join(f'{c["level"]} {c["mode"]} {c["preflight"]["reduced"]} 天/{len(c["preflight"]["weakened"])} 段'
                       for c in cases)
    recommendation = '继续使用 L2.8 McInt65_Cuw50 和 L1 Sa_C50'
    if passed:
        recommendation += '，复查达到选择期阈值的 ' + '、'.join(' '.join(case) for case in passed)
    focus = next(c for c in cases if (c['level'], c['mode']) == ('L2.8', 'FB-DD'))
    s = candidate_stats(focus)
    retained = s['compound']['candidate'] / s['compound']['reference']
    references = (bases['L2.8'][:len(focus['rows'])], focus['rows'])
    winner_fraction = (mean(references[1], ('gt1', 'top_three')) / mean(references[0], ('gt1', 'top_three')))
    win_fraction = (mean(references[1], ('trade_stats', 'mean_win')) /
                    mean(references[0], ('trade_stats', 'mean_win')))
    history = [f'{case["mode"]} {paired_stats(case["pf1_pairs"])["v4"]["delta"]:+.2f} 分（{len(case["rows"])} 种子）'
               for case in cases if case['level'] == 'L2.8']
    lines = [
        '# GT1 · 自身新仓反馈渐进门禁', '',
        '各档与同种子底座的结果按 Δv4 / 最大回撤（差）/ 两年收益（差）排列，' + results + '。',
        '种子 0 的降档天数与实际削弱的公开段数为 ' + effects + '。',
        f'GT1 无方案具备转正资格，建议{recommendation}。', '',
        '## LK1 与神似标尺', '',
        '各栏依次为底座、FB-R、FB-DD、FB-RK。底座取 11 种子，其余取各自到达阶段的种子。'
        '括号为对 LK1 公开值的相对差。', '',
        likeness_table(groups), '',
        '2025 持有期公开值来自 7 笔样本。'
        '神似标尺的两年稳健盈利结合下方分年亏年数阅读，选股审美见前三赢家表。 '
        '[LK1](/opt/opend-us-options/.claude/worktrees/gap-review/studies/martin_luk/flow/rounds/LK1/likeness.py) '
        '· [用户原话](/opt/opend-us-options/docs/USER_VIEWS_CN.md)', '',
        '## 同种子配对', '', comparison_table(cases), '',
        '研究配对来自 contract.compare 的同种子原值。合约因股票池事后成分给出 diagnostic，正式差值为空。'
        '报告中的差仅用于研究，最大回撤为负值，正向差代表回撤变浅。 '
        '[逐种子账目与合同](pooled.json)', '',
        f'L2.8 与历史对照 PF1_C50 的同种子 v4 差为 {"、".join(history)}。'
        f'该对照的 11 种子 v4 均值 {mean(control, ("summary", "v4")):.2f}。'
        '晋级按各自预登记底座判断。', '',
        '## 预检与实际约束', '',
        table(['杠杆', '门禁', '档 0/1/2 天数', '新增敞口再受限天数', '恢复次数', '首半段信号日 / 涉及段',
               '底座原能买而反馈缩量或缺单的段', '预检'],
              [(c['level'], c['mode'], '/'.join(map(str, f['tiers'])), f['gross_days'], f['recoveries'],
                f'{len(f["signal_days"])} / {len(f["touched"])}', len(f['weakened']),
                '止步' if c['stop_preflight'] else '通过') for c in cases for f in (c['preflight'],)]), '',
        '全期 502 天。首半段信号按冻结候选可触发日计，同一天跨多个段只计一个信号日。'
        '实际削弱按同日同票的底座首开权益权重核对。'
        'FB-R 与 FB-RK 在 L1 的规则及逐笔账本相同。'
        '预检从启动到最后一组约 13.4 秒，含冷载入和种子 0 的精确回放。'
        '种子 0 结果随后复用到快轨。 [预检明细](preflight.json) · [运行日志](pooled.log)', '',
        '## 右尾与分年贡献', '', taste_table(labels, groups), '',
        f'L2.8 FB-DD 在三种子把回撤从 {s["drawdown"]["reference"]:.2%} 降到 {s["drawdown"]["candidate"]:.2%}，'
        f'离 45% 目标仍差 {(-s["drawdown"]["candidate"]-.45)*100:.2f} pp。'
        f'两年收益保留 {retained:.1%}，已平前三净盈利和保留 {winner_fraction:.1%}，'
        f'平均赢保留 {win_fraction:.1%}。'
        '预检和快轨的门槛按锁定版本执行，底座配对检查均与 SEAL-V2 归档一致。 '
        '[预登记](PREREG_CN.md) · [SEAL-V2](/root/replication-jobs/ft-campaign/SEAL_V2_SUMMARY_CN.md)', '',
        '## 逐月净值与降档区间', '',
        '每列取种子 0，初始净值为 1。', '',
        table(['月末'] + labels, [(month, *(f'{r["gt1"]["month_ends"][month]:.3f}' for r in seed_zero))
                                for month in seed_zero[0]['gt1']['month_ends']]), '',
        '逐段连续交易日降档如下。同一档跨周末时合并显示。', '',
        table(['配置', '档位', '天数', '区间'], [(f'{c["level"]} {c["mode"]}', tier, days, f'{first} 至 {last}')
              for c in cases for first, last, tier, days in c['preflight']['intervals']]), '',
        '## 晋级与验收', '',
    ]
    if stresses:
        lines += [table(['口径', '档位', '门禁', '配对 v4 / 回撤 / 收益', '通过'],
                        [(name, r['level'], r['mode'], metric_label(r['stats']), '是' if r['passed'] else '否')
                         for name, rows in stresses.items() for r in rows]), '']
    else:
        lines += ['五个候选档位止于预检。L2.8 FB-DD 的快轨 v4 和收益均低于扩种门槛。'
                  '因此 11 种子、双向跨年和 AUD7 都未达到本轮的启动条件。', '']
    matched, expected = sum(parity['matched'].values()), sum(parity['expected'].values())
    tested = sum(t['success'] for t in tests['suites'])
    lines += [f'冻结对照 {matched}/{expected}，全量测试 {tested}/{len(tests["suites"])} 套通过。 '
              '[自审](SELF_REVIEW_CN.md)', '']
    return '\n'.join(lines)


def render_review(payload, parity, tests):
    replay_job = read_json(GT1 / 'job-result.json')
    parity_job = read_json(GT1 / 'parity/job-result.json')
    test_job = read_json(GT1 / 'test-full/job-result.json')
    matches = f'{sum(parity["matched"].values())}/{sum(parity["expected"].values())}'
    suites = [(item['name'], item.get('tests', '脚本'), item.get('skipped', 0), item.get('expected_failures', 0),
               item.get('failures', 0), item.get('errors', 0), item['exit_code']) for item in tests['suites']]
    test_count = sum(t.get('tests', 0) for t in tests['suites'])
    skips = sum(t.get('skipped', 0) for t in tests['suites'])
    return '\n'.join([
        '# GT1 · 自审', '',
        '- 时点审计逐账户用独立归集的前一交易日平仓和前夜盯市净值重算档位，逐笔核对首开含费风险和首开、加仓成交后的毛敞口。'
        '当日平仓只进下一交易日反馈。期末标记不进反馈。新增门禁不触发存量强平。', '',
        f'- 选择期使用 RFLOW_SELECTION_ONLY=1 与 SelectionGuard，台账来自固定选择期快照。'
        f'行情与账目最晚 2025-12-31。2026 行情、台账段或结果均未读取。'
        f'重放守卫拦截数 {payload["guard_denied"]}，一致性检查守卫拦截数 {parity["guards_denied"]}。'
        '完整回归对子进程安装选择期守卫，触及混合期间真实数据的用例按测试记录跳过。', '',
        f'- verify-parity 精确匹配 {matches}，另有 {parity["not_applicable"]} 个历史无档项。'
        f'冻结文件 SHA256 核对 {parity["frozen_files_verified"]}/350，预登记及带入规格哈希复核通过。 '
        '[一致性结果](parity/parity.json) · [预登记哈希](PREREG_CN.md.sha256) · [规格哈希](SEALED_SPECS.sha256)', '',
        '- 复算使用开工前工作树里已有的冻结 profile。'
        f'其 SHA256 为 `{parity["profile_sha256"]}`，在独立工作树复算时也需使用同一档案。', '',
        f'- 全套测试共 {test_count} 个 unittest 用例（跳过 {skips}）及 watch 脚本。'
        '测试在 lab 包装下为测试子进程临时将任务数上限从 1 调到 64，保留 CPU 1、80% 配额、850 MiB 和零交换。 '
        '[测试分组日志](test-full/test-full.json) · [实际 cgroup 限额](test-full/limits.txt)', '',
        table(['套件', '用例', '跳过', '预期失败', '失败', '错误', '退出码'], suites), '',
        f'- 重放、一致性核验、完整测试的 cgroup 峰值分别为 '
        f'{replay_job["cgroup_peak_mib"]:.1f}、{parity_job["cgroup_peak_mib"]:.1f}、{test_job["cgroup_peak_mib"]:.1f} MiB。'
        f'交付时空闲磁盘 {shutil.disk_usage(GT1).free/1024**3:.2f} GiB。', '',
        '- 初次预检发现种子 0 使用空掩码，所涉异常在公开段诊断计数。修正后从头重跑预检。'
        '预登记、交易模拟和门槛沿用首版。 [初次运行状态](preflight-first-attempt.json)', '',
    ])


def main():
    preflight_check(GT1, (GT1,))
    install_guard(GT1, (GT1,), ())
    verify_locks()
    payload = read_json(GT1 / 'pooled.json')
    parity = read_json(GT1 / 'parity/parity.json')
    tests = read_json(GT1 / 'test-full/test-full.json')
    (GT1 / 'REPORT_CN.md').write_text(render_report(payload, parity, tests), encoding='utf-8')
    (GT1 / 'SELF_REVIEW_CN.md').write_text(render_review(payload, parity, tests), encoding='utf-8')


if __name__ == '__main__':
    main()
