"""Render SL7 evidence and the selection-only read inventory."""
import argparse
from pathlib import Path
from statistics import fmean

from . import replay, sl5_report, sl6, sl6_report, sl7
from .gt1_report import likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, ROOT, install_guard, mixed_review, preflight_check, read_json

CHECKS = dict(sl5_report.CHECKS, coverage='28 段覆盖')
CHECKS['eligibility'] = '零挡票'


def description(name, decisions, pooled):
    stats = decisions[name]['stats']
    values = '、'.join(f'{stats[stage]["v4"]["candidate"]:.2f} / {stats[stage]["compound"]["candidate"]:+.2%}'
                      for stage in (*sl6.MAIN[1:], 'pooled'))
    cover = mean(pooled[name].values(), ('coverage_score',))
    return f'{name} 为 {values}，覆盖 {cover:.2f}'


def paired_deltas(fast, full):
    return table(['种子', '候选', '24→25 Δv4 / Δ收益', '25→24 Δv4 / Δ收益',
                  '合并 Δv4', '合并 Δ覆盖', 'AUD7 Δv4', '次开 Δv4'],
                 [(size, name,
                   *(f'{s[stage]["v4"]["delta"]:+.2f} / {s[stage]["compound"]["delta"]*100:+.2f} pp'
                     for stage in sl6.MAIN[1:]),
                   f'{s["pooled"]["v4"]["delta"]:+.2f}', f'{record["coverage_delta"]:+.2f}',
                   f'{s["aud7"]["v4"]["delta"]:+.2f}', f'{s["next-open"]["v4"]["delta"]:+.2f}')
                  for size, decisions in ((3, fast), (11, full))
                  for name, record in decisions.items() for s in (record['stats'],)])


def report(out):
    fast, full, preflight, fits = (read_json(out/f'{name}.json')
                                  for name in ('fast-decision', 'full-decision', 'preflight', 'fits'))
    stages = {stage: read_json(out/f'fast-{stage}.json') for stage in sl6.STAGES}
    expanded = {stage: read_json(out/f'full-{stage}.json') for stage in sl6.MAIN}
    pooled = stages['pooled']['accounts']
    l2 = {k: v for k, v in pooled.items() if k not in ('Sa_C50', sl7.L1_BLEND)}
    l2_stages = dict(stages, pooled=dict(stages['pooled'], accounts=l2))
    l1 = {k: pooled[k] for k in ('Sa_C50', sl7.L1_BLEND)}
    l1_pair = stages['pooled']['paired'][sl7.L1_BLEND]
    l1_rows, l1_base = (l1[k].values() for k in (sl7.L1_BLEND, 'Sa_C50'))
    l1_v4_gap = fmean(p['v4']['candidate']-p['v4']['reference'] for p in l1_pair.values())
    l1_cover_gap = mean(l1_rows, ('coverage_score',))-mean(l1_base, ('coverage_score',))
    signs = full[sl7.NB]['checks']
    repeats = signs['cross_both'] and signs['cross_advantage']
    passed = [n for n, data in full.items() if data['passed']]
    baseline = sl6.fz2.MODEL
    subjects = (baseline, *sl7.MAIN_NAMES)

    def timely(rows):
        return sum(sum(g['timely'] for g in r['segments'].values()) for r in rows.values())

    def loss_years(rows):
        return ' / '.join(str(sum(r['summary']['annual'][y]['return_'] < 0 for r in rows.values()))
                          for y in ('2024', '2025'))

    l1_top = [winner for r in l1_rows for winner in r['taste']]
    l1_half = timely(l1[sl7.L1_BLEND])
    l1_segments = sum(len(row['segments']) for row in l1_rows)
    l1_blocked = len(preflight['pooled'][sl7.L1_BLEND]['blocked'])
    sections = [
        '# SL7 · U-nb 与 LR 排名融合',
        '三种子按 24→25、25→24、合并的 v4 / 净收益和合并 28 段覆盖分排列，'
        + '，'.join(description(n, fast, pooled) for n in sl7.MAIN_NAMES) + '。\n'
        + ('11 种子确认 U-nb 的双向跨年优势' if repeats else '11 种子未确认 U-nb 的双向跨年优势')
        + f'，合并 v4 / 覆盖相对底座差为 {full[sl7.NB]["stats"]["pooled"]["v4"]["delta"]:+.2f}'
        f' / {full[sl7.NB]["coverage_delta"]:+.2f} 分。\n'
        + (f'本轮转正 {"、".join(passed)}。' if passed else '本轮无候选转正。'),
        '## LK1 与神似标尺',
        likeness_table([list(rows.values()) for rows in l2.values()], [f'{name}（3）' for name in l2]),
        '2025 持有期以 7 笔公开交易为参照。神似标尺的选股审美见合并前三赢家表。',
        '## 三种子账户及压力',
        '覆盖分按年度 v4 覆盖子分和实有段数加权，合并为 28 段，跨年为该评分年可计分段。'
        '首半段成交按段×种子计，前三指已平仓前三盈利交易与公开段的同票持有期交集。'
        '资金按持仓权重日计，2025 段外为盯市贡献，压力各用种子 0。',
        sl6_report.account_table(l2_stages, preflight),
        '## 十一种子账户',
        sl6_report.account_table(expanded, preflight),
        '合并期 2024 / 2025 亏年种子数为 '
        + '、'.join(f'{name} {loss_years(rows)}（{len(rows)} 种子）' for name, rows in
                   expanded['pooled']['accounts'].items()) + '。',
        '## 配对与转正',
        paired_deltas(fast, full),
        table(['种子', '候选', *CHECKS.values(), '总判定'],
              [(size, name, *('过' if d['checks'][key] else '未过' for key in CHECKS),
                '过' if d['passed'] else '未过')
               for size, decisions in ((3, fast), (11, full)) for name, d in decisions.items()]),
        '固定股票池含事后成分。contract.compare 保留诊断类别、理由和逐种子原值。'
        '合并相对 PF1_C50 的三种子配对 Δv4 为 '
        + '、'.join(f'{n} {fmean(p["v4"]["candidate"]-p["v4"]["reference"] for p in pairs.values()):+.2f}'
                    for n, pairs in stages['pooled']['paired_pf1'].items()) + ' 分。 [FZ3](../fz3/PACKAGE_CN.md)',
        '24→25 的两种融合都提高了收益，公开段覆盖子分下降。种子 0 的次开压力中两个版本均未保住 v4。',
        table(['24→25 配置', '2025 v4 分项（收益 / 覆盖 / 盈亏比 / 胜率 / 空头）'],
              [(n, sl5_report.parts(list(rows.values()), '2025'))
               for n, rows in stages['cross-forward']['accounts'].items()]),
        '## 首半段资格与成交',
        table(['口径', '配置', '合格段', '挡票', '宽度线曾入围', '原触发曾入围', '及时前四'],
              [(sl6_report.LABEL[stage], name, r['qualified'], len(r['blocked']), r['listed'], r['pending'], r['top4'])
               for stage in sl6.MAIN for name, r in preflight[stage].items() if name not in l1]),
        '相同执行下，合并三种子原资格、触发和前三盈利重合可分别对照。首半段成交为 '
        + '、'.join(f'{name} {timely(pooled[name])} 次' for name in subjects)
        + '。宽度线仅用于诊断。 [逐段资格与触发](preflight.json)',
        '## 前夜止损宽度',
        table(['训练折', '宽度箱', '正例', '原资格池', 'log 似然比'],
              [(fold, label, p, n, f'{ratio:+.3f}')
               for fold in sl7.cache.FOLDS for fit in (fits[f'{fold}/{sl7.STOP_BLEND}']['stop'],)
               for label, p, n, ratio in zip(sl7.BIN_NAMES, fit['positive'], fit['pool'], fit['log_ratio'], strict=True)]),
        '前夜宽度来自日 K 代理，正例以冻结训练标签计。'
        '各折 >5% 箱的正例 / 原资格池占比分别为 '
        + '、'.join(f'{fold} {fit["positive"][-1]/sum(fit["positive"]):.1%} / {fit["pool"][-1]/sum(fit["pool"]):.1%}'
                    for fold in sl7.cache.FOLDS for fit in (fits[f'{fold}/{sl7.STOP_BLEND}']['stop'],))
        + '。缺值贡献为零。 [训练样本与参数指纹](fits.json)',
        '## 合并前三赢家与前夜特征',
        taste_table(list(l2), [list(rows.values()) for rows in l2.values()]),
        sl5_report.feature_table(l2, preflight['trader_features']),
        '## L1 参考',
        f'B-50 + Sa_C50（三种子）v4 {mean(l1_rows, ("summary", "v4")):.2f}（差 {l1_v4_gap:+.2f}），'
        f'收益 {mean(l1_rows, ("summary", "compound")):+.2%}，回撤 {mean(l1_rows, ("summary", "drawdown")):.2%}，'
        f'覆盖 {mean(l1_rows, ("coverage_score",)):.2f}（差 {l1_cover_gap:+.2f}），首半段成交 {l1_half}/{l1_segments}，'
        f'前三重合 {sum(w["known_leg"] for w in l1_top)}/{len(l1_top)}，段内资金 {mean(l1_rows, ("summary", "money_share")):.2%}，'
        f'2025 段外 {mean(l1_rows, ("attribution", "outside")):+.2%}，挡票 {l1_blocked}。',
        '## 复算',
        '[预登记](PREREG_CN.md) · [三种子合并](fast-pooled.json) · [正向](fast-cross-forward.json) · '
        '[反向](fast-cross-reverse-warm.json) · [AUD7](fast-aud7.json) · [次开](fast-next-open.json) · '
        '[十一种子合并](full-pooled.json) · [正向](full-cross-forward.json) · '
        '[反向](full-cross-reverse-warm.json) · [自审](SELF_REVIEW_CN.md)',
    ]
    (out/'REPORT_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


def review(out, revision):
    audits = sorted((out/'audit').glob('open-*.json'))
    allowed, denied = set(), set()
    for path in audits:
        evidence = read_json(path)
        allowed.update(evidence['readable_paths'])
        denied.update(evidence['denied_paths'])
    profiles = {MARTIN/'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    prefixes = {p.resolve() for p in replay.INDEX_FILES.values()}
    forbidden = {'trades.csv', 'legs_frozen.json', '2026.json', 'stage-profile-holdout.json'}
    unsafe = [p for p in map(Path, allowed)
              if p.is_relative_to(JOBS) or p.is_relative_to(Path('/opt/opend-us-options'))
              if p in profiles or mixed_review(p) or p == JOBS/'fz1/PACKAGE_CN.md' or p.name in forbidden
              or any(part.startswith('eval-2026') for part in p.parts)
              or p not in prefixes and any(p.is_relative_to(root) for root in FULL_DATA)]
    assert audits and not unsafe, unsafe
    parity_path = out/'parity/account-checks.json'
    nb_path = out/'nb-parity.json'
    tests_path = out/'test-full/test-full.json'
    input_path = out/'input-audit.json'
    manual = out/'source-opens.log'
    jobs = sorted(p for p in out.glob('*/job-result.json') if p.parent.name != 'review-job')
    run_paths = sorted(out.glob('fast-*.json')) + sorted(out.glob('full-*.json'))
    reviews = [parity_path, nb_path, tests_path, input_path, manual, *jobs, *audits, *run_paths]
    (out/'OPENED_FILES.txt').write_text('\n'.join([
        '人工读取与检查', *sorted(set(manual.read_text(encoding='utf-8').splitlines())), '',
        '自审读取', *sorted(map(str, reviews)), '',
        '进程审计获准读取', *sorted(allowed), '', '进程审计拦截读取', *sorted(denied), '',
    ]), encoding='utf-8')
    parity, tests, inputs = map(read_json, (parity_path, tests_path, input_path))
    actual, expected = (sum(parity[key].values()) for key in ('matched', 'expected'))
    resources = {p.parent.name: read_json(p) for p in jobs}
    assert actual == expected == 134 and parity['frozen_files_verified'] == 350
    assert set(read_json(nb_path)) == sl7.cache.FOLDS.keys()
    assert not parity['guards_denied'] and not inputs['guard_denied']
    assert all(not read_json(path).get('guard_denied') for path in run_paths)
    assert len(tests['suites']) == 6 and all(s['success'] and s['exit_code'] == 0 for s in tests['suites'])
    assert all(r['exit_code'] == 0 for n, r in resources.items() if n != 'fit-initial')
    sections = [
        '# SL7 · 自审',
        f'本地提交 `{revision}`。预登记 SHA256 `{sl7.PREREG_SHA}`。FZ3 SHA256 `{sl7.sl5.FREEZE_SHA}`。',
        f'共审计 {len(audits)} 个进程，获准读取 {len(allowed)} 个唯一路径，拦截 {len(denied)} 个唯一路径。'
        '白名单内三个混合期指数文件由无缓冲前缀读取器在 2025-12-31 截止。全量回归的子进程由选择期入口约束，'
        '历史用例的拦截与跳过列在原始日志。 [完整路径](OPENED_FILES.txt) · [进程日志](audit/) · '
        '[人工记录](source-opens.log) · [自审进程日志](review-audit/)',
        '文件级红线例外。所有拟合、回放和两轨裁决完成后，一次未限定路径的 Git 空白检查触及了工作树'
        '已有本地改动的混合期 profile.json，命令没有输出文件内容。该检查在研究作业之外，后续 Git 检查限定到 '
        'SL7 的新增文件。拟合、回放、计分及核验的 Python 审计中没有该路径的获准读取。'
        '本轮不能证明整轮文件级零打开。',
        '每日逐列核对冻结 LR 与原资格池的有限支持。合并 L1 的 65M 部分复用原 U-nb 分数，'
        '其余股票用同一模型评分。首次拟合对全池与 65M 分批打分比较了逐位结果，'
        '浮点分批产生约 1e−6 的差，断言在首次评估前中止。修正后 65M 部分直接复用原值，'
        '保持 SL6 的批次及得分。预登记保持锁定。止损分箱用独立夹具核验边界、缺失和验证行变更对训练计数无影响。',
        '独立调用 SL6 原入口，三折 U-nb 网格 SHA256、训练宽度线、标签会话、正负例数和参照指纹逐项一致。'
        ' [U-nb 复算](nb-parity.json)',
        table(['核验日', '输入截止', '已完成周', 'L1 行数', '65M 行数'],
              [(r['day'], r['feature_cutoff'], r['completed_week'], r['prior_rows'], r['eligible_65m'])
               for r in inputs['days']]),
        f'冻结内容 SHA256 一致 {parity["frozen_files_verified"]}/350，账本、摘要及掩码一致 {actual}/{expected}。'
        f'无历史档项 {parity["not_applicable"]} 个。核验前后最低空闲磁盘 '
        f'{min(parity["disk_before_gib"], parity["disk_after_gib"]):.2f} GiB。 [逐账户核验](parity/account-checks.json)',
        table(['测试套件', '运行数', '跳过', '预期失败', '退出码'],
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in tests['suites']]),
        '全量测试使用支持串行子进程的 codex 包装模式。拟合、账户回放和冻结核验使用 lab 模式。'
        ' [全量回归](test-full/test-full.json)',
        table(['作业', '退出码', '耗时 s', '内存峰值 MiB'],
              [(n, r['exit_code'], f'{r["elapsed_s"]:.1f}', r['cgroup_peak_mib']) for n, r in resources.items()]),
    ]
    (out/'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review', metavar='REVISION')
    args = parser.parse_args()
    out = sl7.OUT
    seal = sl7.seal_for(out)
    preflight_check(out, (out,))
    guard = install_guard(Path(seal['selection_inputs']['snapshot']), (out,), ())
    if args.review:
        review(out, args.review)
    else:
        report(out)
    assert not guard.denied


if __name__ == '__main__':
    main()
