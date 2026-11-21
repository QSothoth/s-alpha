"""Render SL6 selection-period evidence, parity and file-open audit."""
import argparse
from pathlib import Path
from statistics import fmean

from . import sl6, sl5_report
from .gt1_report import likeness_table, mean, table
from .guard import JOBS, MARTIN, install_guard, mixed_review, preflight_check, read_json

OUT = sl6.OUT
LABEL = sl5_report.STAGE_LABEL
CHECKS = dict(sl5_report.CHECKS, half_top4='前四半数线', coverage='覆盖或重合')
CHECKS['eligibility'] = '零挡票'


def fit_table(fits):
    def pct(rank):
        return '平顶' if rank is None else f'{(rank+1)/2:.1%}'

    def quartiles(values):
        if values is None:
            return '—'
        a, b, c = map(pct, values)
        return f'{b} [{a}, {c}]'

    rows = []
    for key, fit in fits.items():
        for name, p in fit['peaks'].items():
            raw = '—' if p['peak_raw'] is None else f'{p["peak_raw"]:.4g}'
            if 'peak_bin' in p:
                lo, hi = (p['peak_bin']-1)/5, p['peak_bin']/5
                peak = f'{lo:.0%}–{hi:.0%}，箱中点原值 {raw}'
                shape = ' / '.join(f'{v:+.2f}' for v in p['log_ratio'])
            else:
                peak = f'{pct(p["peak"])}，原值 {raw}'
                shape = quartiles(p['observed_peaks'])
            rows.append((key, name, peak, shape, quartiles(p['positive_q']),
                         f'{quartiles(p["public"]["q"])}，n={p["public"]["n"]}'))
    return table(['折 / 模型', '区间列', '全局峰值', '条件峰值 / 五箱 log 比', '训练正例秩', 'Martin 首开前夜秩'], rows)


def peak_summary(fits):
    q = [peak for r in fits.values() if r['fit'] for peak in r['peaks'].values()]
    nb = [peak for r in fits.values() if not r['fit'] for peak in r['peaks'].values()]
    edges = sum(p['peak'] in (-1., 1.) for p in q)
    stage_edges = sum(p['observed_peaks'] is not None and p['observed_peaks'][1] in (-1., 1.) for p in q)
    return (f'Q 的全局峰有 {edges}/{len(q)} 落在秩边界，按训练正例阶段计的条件峰中位有 '
            f'{stage_edges}/{len(q)} 落在边界。NB 有 {sum(p["peak_bin"] == 5 for p in nb)}/{len(nb)} '
            '个折内列的最高似然比落在最高箱。表中的峰描述各模型学到的偏好形状。')


def account_table(stages, preflight):
    lines = []
    for stage, data in stages.items():
        for name, accounts in data['accounts'].items():
            rows = list(accounts.values())
            top = sum(w['known_leg'] for r in rows for w in r['taste'])
            total = sum(len(r['taste']) for r in rows)
            timely = sum(sum(s['timely'] for s in r['segments'].values()) for r in rows)
            segments = sum(len(r['segments']) for r in rows)
            outside = [r['attribution']['outside'] for r in rows if 'attribution' in r]
            lines.append((LABEL[stage], name, len(rows), f'{mean(rows, ("summary", "v4")):.2f}',
                          f'{mean(rows, ("summary", "compound")):+.2%}', f'{mean(rows, ("summary", "drawdown")):.2%}',
                          f'{mean(rows, ("coverage_score",)):.2f}', f'{timely}/{segments}', f'{top}/{total}',
                          f'{mean(rows, ("summary", "money_share")):.2%}', f'{fmean(outside):+.2%}' if outside else '—',
                          len(preflight[stage if stage in sl6.MAIN else 'pooled'][name]['blocked']),
                          f'{sum(r["sl5_hard_lines"] for r in rows)}/{len(rows)}'))
    return table(['口径', '配置', '种子', 'v4', '净收益', '最大回撤', '覆盖分', '及时首开', '前三重合',
                  '段内资金', '25 段外贡献', '挡票', '行为线'], lines)


def pooled_diagnosis(pooled):
    base, q, nb = (list(pooled[name].values()) for name in (sl6.fz2.MODEL, 'U-q', 'U-nb'))

    def timely(rows):
        return sum(g['timely'] for r in rows for g in r['segments'].values())

    def winners(rows):
        matches = sum(w['known_leg'] for r in rows for w in r['taste'])
        return f'{matches}/{sum(len(r["taste"]) for r in rows)}'

    old_outside, q_outside = (mean(rows, ('attribution', 'outside')) for rows in (base, q))
    old_money, nb_money = (mean(rows, ('summary', 'money_share')) for rows in (base, nb))
    return (f'U-nb 在合并账户的前三重合由 {winners(base)} 升至 {winners(nb)}，'
            f'首半段成交由 {timely(base)} 次降至 {timely(nb)} 次，段内资金由 {old_money:.2%} 降至 {nb_money:.2%}。'
            f'U-q 的公开段覆盖有所提高，2025 段外贡献由 {old_outside:+.2%} 降至 {q_outside:+.2%}。')


def render(out, data, preflight, fast, full, fits):
    pooled = data['pooled']['accounts']
    show_pair = sl5_report.pair_text
    promoted = [n for n, d in full.items() if d['passed']]
    gains = '、'.join(f'{name} {d["coverage_delta"]:+.2f} 分 / {d["overlap_delta"]*100:+.2f} pp'
                      for name, d in fast.items())
    sections = [
        '# SL6 · 单峰偏好区间',
        f'跨年三种子，24→25 为 {show_pair(fast, "cross-forward")}，'
        f'25→24 为 {show_pair(fast, "cross-reverse-warm")}。\n'
        f'合并三种子配对为 {show_pair(fast, "pooled")}，28 段覆盖分 / 前三重合率变化为 {gains}。\n'
        + (f'完整轨转正 {"、".join(promoted)}。' if promoted else '本轮无候选转正。'),
        '## LK1 与神似标尺',
        likeness_table([list(rows.values()) for rows in pooled.values()], [f'{name}（3）' for name in pooled]),
        '## 三种子账户与压力',
        '覆盖分按冻结 v4 年度覆盖子分和实有段数加权，合并为 28 段，跨年为该评分年的段。'
        '及时首开是在首半段成交。前三重合以逐种子已平仓前三笔盈利的持有期与公开段重叠计算。'
        '资金是段内权重日占比，2025 段外为盯市归因。压力栏挡票沿用对应合并模型的资格检查。',
        account_table(data, preflight),
        pooled_diagnosis(pooled),
        '年度分项顺序为收益、主升段有效覆盖、盈亏比、胜率、空头。',
        table(['口径', '配置', '2024 v4 分项', '2025 v4 分项'],
              [(LABEL[stage], name, *(sl5_report.parts(list(rows.values()), y) for y in ('2024', '2025')))
               for stage, d in data.items() for name, rows in d['accounts'].items()]),
        '## 转正门槛',
        table(['轨道', '候选', *CHECKS.values(), '全部'],
              [(track, name, *('过' if d['checks'][k] else '未过' for k in CHECKS),
                '过' if d['passed'] else '未过')
               for track, decisions in (('三种子', fast), ('十一种子', full)) for name, d in decisions.items()]),
        '固定股票池含事后成分。contract.compare 保留诊断类别、理由及同种子原值。FZ3 的历史 11 种子 '
        'v4 锚为 McInt65_Cuw50 59.69、PF1_C50 55.37、Sa_C50 38.25。'
        'L2.8 合并相对 PF1_C50 的同种子 v4 差为 '
        + '、'.join(f'{name} {fmean(p["v4"]["candidate"]-p["v4"]["reference"] for p in pairs.values()):+.2f}'
                     for name, pairs in data['pooled']['paired_pf1'].items()) + '。 [FZ3](../fz3/PACKAGE_CN.md)',
        '## 首半段资格、触发与排序',
        table(['口径', '配置', '至少一日合格段', '挡票', '偏好宽度线', '原触发', '及时前四'],
              [(LABEL[stage], name, r['qualified'], len(r['blocked']), r['listed'], r['pending'], r['top4'])
               for stage in sl6.MAIN for name, r in preflight[stage].items()]),
        '宽度线为训练分数日均十只的诊断，前四按原触发池的分数队列计算。 [逐段检查](preflight.json)',
        '## 买到的票与 Martin 的前夜特征',
        '每格为中位 [P25, P75]。账户先按种子取分位数，再取种子均值。次开表中的前夜是成交前一交易日。'
        'Martin 使用有确切首开日期的 33 条公开多头。 [SL5 同口径](../sl5/REPORT_CN.md)',
    ]
    for stage, result in data.items():
        sections += [f'### {LABEL[stage]}', sl5_report.feature_table(result['accounts'], preflight['trader_features'])]
    sections += [
        '## 拟合偏好峰值',
        '秩按折内训练负例参照转成百分位。Q 的全局峰是有效区间内的顶点或边界，条件列按训练正例实际阶段'
        '统计条件峰的中位 [P25, P75]。NB 的五箱列只显示经验分箱项，冻结阶段交互叠加后可改变总分峰值。'
        '原值沿用 L1 对应单位。Martin 分布仅纳入该训练折中原资格且特征有限的公开首开，'
        '训练正例还包含沿用的段标签。 [拟合参数与箱计数](fits.json)',
        peak_summary(fits),
        fit_table(fits),
        table(['折 / 模型', '正 / 负例', '训练日均宽度', '步数', '目标函数', '投影梯度 ∞ 范数'],
              [(key, f'{fit["positive"]:,} / {fit["negative"]:,}', f'{fit["training_width"]:.2f}',
                fit['fit']['steps'] if fit['fit'] else '—', f'{fit["fit"]["loss"]:.6f}' if fit['fit'] else '—',
                f'{fit["fit"]["projected_gradient"]:.2e}' if fit['fit'] else '—') for key, fit in fits.items()]),
        'Q 的容差是 1e−5，步数用尽的行仍有优化残差。 [预登记](PREREG_CN.md)',
        '## 复算',
        '逐种子账目 [合并](fast-pooled.json) · [正向](fast-cross-forward.json) · [反向](fast-cross-reverse-warm.json) · '
        '[AUD7](fast-aud7.json) · [次开](fast-next-open.json)。核验和读取路径见 [自审](SELF_REVIEW_CN.md)。',
    ]
    if full:
        expanded = {stage: read_json(out/f'full-{stage}.json') for stage in sl6.MAIN}
        index = sections.index('## 首半段资格、触发与排序')
        sections[index:index] = [
            '## 十一种子账户', account_table(expanded, preflight),
            '[合并](full-pooled.json) · [正向](full-cross-forward.json) · [反向](full-cross-reverse-warm.json)',
        ]
    else:
        sections.insert(sections.index('## 首半段资格、触发与排序'), '三种子均未满足全部条件，按预登记结束扩种。')
    (out/'REPORT_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


def audit_files(out, source, revision):
    audits = sorted((out/'audit').glob('open-*.json'))
    allowed, denied = set(), set()
    for path in audits:
        log = read_json(path)
        allowed.update(log['readable_paths'])
        denied.update(log['denied_paths'])
    profiles = {MARTIN/'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    roots = Path('/opt/opend-us-options'), JOBS
    excluded = {'legs_frozen.json', 'trades.csv', '2026.json', 'stage-profile-holdout.json'}
    unsafe = [p for p in map(Path, allowed) if any(p.is_relative_to(root) for root in roots)
              and (p in profiles or mixed_review(p) or p == JOBS/'fz1/PACKAGE_CN.md'
                   or p.name in excluded or any(part.startswith('eval-2026') for part in p.parts))]
    assert not unsafe, unsafe
    reviews = [out/'parity/account-checks.json', out/'test-full/test-full.json', out/'input-audit.json']
    jobs = [p for p in sorted(out.glob('*/job-result.json')) if p.parent.name != 'review-job']
    replays = sorted(out.glob('fast-*.json')) + sorted(out.glob('full-*.json'))
    opened = [str(path) for path in (*audits, *reviews, *replays, *jobs, source)]
    hand = source.read_text(encoding='utf-8').splitlines()
    (out/'OPENED_FILES.txt').write_text('\n'.join([
        '人工读取与检查', *sorted(set(hand)), '', '自审读取', *sorted(opened), '',
        '进程审计获准的读取', *sorted(allowed), '', '进程审计拦截的读取', *sorted(denied), '',
    ]), encoding='utf-8')
    parity, full, inputs = map(read_json, reviews)
    resources = [(p.parent.name, read_json(p)) for p in jobs]
    suites = full['suites']
    actual, expected = (sum(parity[k].values()) for k in ('matched', 'expected'))
    assert actual == expected == 134 and parity['frozen_files_verified'] == 350
    assert not parity['guards_denied'] and not inputs['guard_denied']
    assert all(not read_json(path).get('guard_denied') for path in replays)
    assert len(suites) == 6 and all(s['success'] and s['exit_code'] == 0 for s in suites)
    assert all(r['exit_code'] == 0 for _, r in resources)
    sections = [
        '# SL6 · 自审',
        f'代码 `{revision}`。预登记 SHA256 `{sl6.PREREG_SHA}`。FZ3 SHA256 `{sl6.sl5.FREEZE_SHA}`。',
        f'逐进程共审计 {len(audits)} 份记录，获准读取 {len(allowed)} 个唯一路径，拦截 {len(denied)} 个唯一路径。'
        '研究使用 RFLOW_SELECTION_ONLY=1、SelectionGuard 和 Python 文件打开审计。'
        '验证作业对子进程启用 SL5 严格入口，拦截完整工作树 profile 与混合输入。'
        '三个指数仅通过无缓冲 CSV 前缀读取器读至 2025-12-31。'
        ' [全部路径](OPENED_FILES.txt) · [原始进程审计](audit/) · [人工读取](source-opens.log)',
        '手工另读了 SL5 自审以复用严格回归入口。模型、行情和比较均取任务指定的选择期来源。',
        f'冻结文件 {parity["frozen_files_verified"]}/350，账本、摘要和种子遮罩逐项一致 {actual}/{expected}，'
        f'{parity["not_applicable"]} 个缺历史账户。冻结复算守卫拒绝 {parity["guards_denied"]} 次。'
        f'核验最少空闲磁盘 {min(parity["disk_before_gib"], parity["disk_after_gib"]):.2f} GiB。'
        ' [逐账户核验](parity/account-checks.json)',
        'L1 核验每日 t−1 和已完成周。三天独立复算 65M 入池资格。九个拟合逐折核对冻结负例参照'
        ' SHA256、标签会话、正负例数与删失。训练折独立确定中位秩、箱频率和宽度线。'
        '分箱边界复核发现浮点比较可把恰在边界的秩放入左箱。按预登记改成整数中秩分箱，'
        '三个 NB 折在首次账户回放前全部复算。全量测试前验证箱边界、缺失形状和曲率约束。',
        table(['核验日', '输入截止', '已完成周', 'L1 行数', '65M 行数'],
              [(r['day'], r['feature_cutoff'], r['completed_week'], r['prior_rows'], r['eligible_65m'])
               for r in inputs['days']]),
        table(['测试套件', '运行数', '跳过', '预期失败', '退出码'],
              [(r['name'], r.get('tests', '脚本'), r.get('skipped', 0), r.get('expected_failures', 0), r['exit_code'])
               for r in suites]),
        '全量回归按实验台的串行子进程模式运行。跳过原因见各套件日志。 [全量回归](test-full/test-full.json)',
        table(['作业', '退出码', '耗时 s', '内存峰值 MiB'],
              [(name, r['exit_code'], f'{r["elapsed_s"]:.1f}', r['cgroup_peak_mib']) for name, r in resources]),
    ]
    (out/'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review', help='Committed code revision')
    args = parser.parse_args()
    preflight_check(OUT, (OUT,))
    seal = sl6.locks()
    install_guard(Path(seal['selection_inputs']['snapshot']), (OUT,), ())
    if args.review:
        audit_files(OUT, OUT/'source-opens.log', args.review)
    else:
        data = {stage: read_json(OUT/f'fast-{stage}.json') for stage in sl6.STAGES}
        render(OUT, data, *(read_json(OUT/f) for f in ('preflight.json', 'fast-decision.json',
                                                       'full-decision.json', 'fits.json')))


if __name__ == '__main__':
    main()
