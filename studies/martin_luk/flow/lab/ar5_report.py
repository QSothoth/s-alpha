"""Render the AR5 report and self-review from the selection-only evidence."""
import os
from pathlib import Path
from statistics import fmean

from . import ar1, ar2, ar5, fz2, replay
from .gt1_report import likeness_table, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, ROOT, SOURCE_SUFFIXES, install_guard, mixed_review, read_json, sha256
from .open_audit import LOG_DIR

OUT = ar5.OUT
STAGES = dict(zip(fz2.STAGES, ('合并', '24→25', '25→24', 'AUD7', '次开'), strict=True))
CHECKS = dict(STAGES, reach='新增可达', improvement='覆盖或 v4 改善', pooled_v4='合并 v4 下限',
              drawdown='回撤', hard_lines='行为硬线')


def audit_files():
    current = Path(os.environ[LOG_DIR]) / f'open-{os.getpid()}.json'
    logs = sorted(p for p in OUT.glob('*/audit/open-*.json') if p != current)
    prefixes = {p.resolve() for p in replay.INDEX_FILES.values()}
    profiles = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    inputs = JOBS, ROOT, Path('/opt/opend-us-options')
    opened, blocked, jobs = set(), set(), set()
    for log in logs:
        job = log.parent.parent.name
        jobs.add(job)
        record = read_json(log)
        assert job == 'test-full' or not record['denied_paths'], log
        for value in record['readable_paths']:
            p = Path(value)
            if not any(p.is_relative_to(root) for root in inputs):
                continue
            if (mixed_review(p) or p in profiles or p == JOBS/'fz1/PACKAGE_CN.md'
                    or p.name in {'trades.csv', 'legs_frozen.json'}
                    or (p.suffix not in SOURCE_SUFFIXES and any('2026' in part for part in p.parts))
                    or any(part.startswith('eval-2026') for part in p.parts)
                    or (p not in prefixes and any(p.is_relative_to(root) for root in FULL_DATA))):
                raise ValueError(f'Forbidden path opened: {p}')
        opened.update(record['readable_paths'])
        blocked.update((job, p) for p in record['denied_paths'])
    assert {'ceiling-job', 'fast-job', 'parity', 'test-full'} <= jobs
    (OUT/'OPENED_FILES.txt').write_text('\n'.join((
        '# 交互打开文件及命令', (OUT/'source-opens.log').read_text(encoding='utf-8').rstrip(),
        '', '# 守卫进程日志', *map(str, logs), f'{current}（本报告进程，于退出时写入）',
        '', '# 获准打开路径', *sorted(opened), '', '# 审计拦截路径',
        *(f'{job} {p}' for job, p in sorted(blocked)), '',
    )), encoding='utf-8')
    return len(logs), len(opened), len(blocked)


def ceiling_table(levels):
    rows = []
    for level, arms in levels.items():
        for arm, a in arms.items():
            days = a['watch']
            add, remove, liquid_add, liquid_remove = (
                fmean(d[k] for d in days) for k in ('added', 'removed', 'liquid_added', 'liquid_removed'))
            outside = a['outside']
            rows.append((level, arm, f'{add:.2f} / {remove:.2f} / {add-remove:+.2f}',
                         f'{liquid_add:.2f} / {liquid_remove:.2f}', a['new_triggers'], a['removed_triggers'],
                         a['fundable'], f'{len(a["original_timely"])} / {len(a["original_reachable"])}',
                         len(a['touches']), len(a['new_reachable']), a['outside_raw'],
                         f'{outside["observed"]} / {outside["n"]}',
                         '—' if outside['mean'] is None else f'{outside["mean"]:+.2%}'))
    return table(['档位', '候选', '日均 watch 新增 / 移除 / 净增', '底座流动性后日均增 / 减',
                  '新增原始触发', '移除原始触发', '新增可成交', '原及时 / 原可达段',
                  '新信号触及段', '新增可达段', '段外新增触发', '段外可观察 / 可成交', '段外 5 日均值'], rows)


def account_groups(fast, full, decisions):
    labels, groups = [], []
    for level, base in ar2.BASES.items():
        sample = full.get(level, fast[level])
        controls = sample['controls']
        labels.append(f'{level} {base}（{len(controls)}）')
        groups.append(list(controls.values()))
        for arm in ar5.ARMS:
            source = sample['cases'].get(arm, fast[level]['cases'][arm])
            rows = list(source['rows'].values())
            assert len(rows) == decisions[level][arm]['seeds']
            labels.append(f'{level} {arm}（{len(rows)}）')
            groups.append(rows)
    return labels, groups


def pair_tables(tracks):
    results, gates = [], []
    for phase, decisions in tracks:
        for level, arms in decisions.items():
            for arm, a in arms.items():
                for stage, s in a['stages'].items():
                    values = []
                    for k, fmt, scale in (('v4', '.2f', 1), ('compound', '+.2%', 100), ('drawdown', '.2%', 100)):
                        m = s[k]
                        values.append(f'{m["candidate"]:{fmt}} / {m["reference"]:{fmt}}（{m["delta"]*scale:+.2f}）')
                    n = 1 if stage in ar1.STRESS else a['seeds']
                    results.append((phase, level, arm, STAGES[stage], n, *values, f'{s["coverage"]:+.2f}',
                                    ' / '.join(map(str, s['losses']))))
                failed = '、'.join(CHECKS[k] for k, ok in a['checks'].items() if not ok)
                gates.append((level, arm, phase, a['seeds'], failed or '—', '通过' if a['passed'] else '止步'))
    return (table(['阶段', '档位', '候选', '口径', '种子', 'v4 候选 / 底座（差）',
                   '收益候选 / 底座（差 pp）', '回撤候选 / 底座（差 pp）', 'Δ覆盖分', '亏损年种子 候选 / 底座'],
                  results),
            table(['档位', '候选', '阶段', '种子', '未通过', '判定'], gates))


def main():
    if sha256(OUT/'PREREG_CN.md') != ar5.PREREG_SHA or LOG_DIR not in os.environ:
        raise ValueError('AR5 preregistration and file-open audit are required')
    install_guard(OUT, (OUT,), ())
    before = ar5.disk()
    ceiling = read_json(OUT/'ceiling.json')
    fast = read_json(OUT/'fast-decision.json')
    full_path = OUT/'full-decision.json'
    full = read_json(full_path) if full_path.is_file() else {}
    assert bool(full) == any(a['passed'] for arms in fast.values() for a in arms.values())
    final = {level: dict(arms, **full.get(level, {})) for level, arms in fast.items()}
    jobs = ('ceiling-job', 'fast-job', *(['full-job'] if full else []), 'parity', 'test-full')
    results = {job: read_json(OUT/job/'job-result.json') for job in jobs}
    parity = read_json(OUT/'parity/account-checks.json')
    test = read_json(OUT/'test-full/test-full.json')
    assert parity['matched'] == parity['expected'] == {'V3': 104, 'V4': 30}
    assert parity['frozen_files_verified'] == 350 and len(test['suites']) == 6
    assert not parity['guards_denied'] and all(s['success'] and s['exit_code'] == 0 for s in test['suites'])
    assert all(r['exit_code'] == 0 for r in results.values())
    fast_pool = read_json(OUT/'fast-pooled.json')
    full_pool = read_json(OUT/'full-pooled.json') if full else None
    labels, groups = account_groups(fast_pool['levels'], full_pool['levels'] if full else {}, final)
    tracks = [('快轨', fast), *([('完整轨', full)] if full else [])]
    pairs, gates = pair_tables(tracks)
    counts = '，'.join(f'{level} {arm} {len(a["new_reachable"])}/28 段'
                       for level, arms in ceiling['levels'].items() for arm, a in arms.items())
    pooled = '，'.join(
        f'{level} {arm} {a["stages"]["pooled"]["v4"]["delta"]:+.2f} / {a["stages"]["pooled"]["coverage"]:+.2f}'
        for level, arms in final.items() for arm, a in arms.items())
    promoted = [f'{level} {arm}' for level, arms in full.items() for arm, a in arms.items() if a['passed']]
    verdict = '、'.join(promoted) + ' 通过转正门槛' if promoted else 'AR5 无候选转正'
    if not full:
        verdict += '，没有候选触发 11 种子扩展'
    stages = [read_json(OUT/f'fast-{s}.json') for s in fz2.STAGES]
    stages += [read_json(OUT/f'full-{s}.json') for s in fz2.STAGES] if full else []
    assert not ceiling['guard_denied'] and all(not s['guard_denied'] for s in stages)
    disk = min(before, ceiling['free_gib'], parity['disk_before_gib'], parity['disk_after_gib'],
               *(s['free_gib'] for s in stages))
    assert disk >= 3
    report = [
        '# AR5 · 观察池放量条件', '',
        f'合并种子 0 的 28 段上限估算中，新增可达为 {counts}。',
        f'合并同种子配对的 Δv4 / Δ覆盖分为 {pooled}。',
        f'{verdict}。', '',
        '## LK1 与神似标尺', '', likeness_table(groups, labels), '',
        '括号为种子数或与 LK1 公开值的相对差距。仓位与敞口为收盘盯市，含价格漂移。', '',
        taste_table(labels, groups), '',
        '## 28 段首半段与段外信号', '', ceiling_table(ceiling['levels']), '',
        '观察池日均值覆盖 502 个交易日。段内按同票公开段计，首半段截至起点与峰值的交易日中点。',
        '可成交信号逐笔用固定底座账本的前夜持仓和剩余资金、席位估算。'
        '段外收益从原队列触发价到第 5 个后续交易日收盘，扣双边成本，缺失终点单列。',
        '', '## 同种子配对', '', pairs, '',
        '双向跨年各自使用训练年封存的分数矩阵，评估年空仓起步。'
        '固定股票池带事后成分，合同将配对标为选择期诊断。',
        '', '## 转正门槛', '', gates, '',
        f'冻结账户一致性 134/134，冻结文件 350/350，六套全量回归通过。已记录的磁盘检查最低 {disk:.2f} GiB。',
        '', '[预登记](PREREG_CN.md) · [上限原表](ceiling.json) · [快轨判定](fast-decision.json) · '
        '[自审](SELF_REVIEW_CN.md) · [打开审计](OPENED_FILES.txt)', '',
    ]
    logs, opened, blocked = audit_files()
    peak = max(r['cgroup_peak_mib'] for job, r in results.items() if job != 'test-full')
    suites = '、'.join(f'{s["name"]}（跳过 {s.get("skipped", 0)}）' for s in test['suites'])
    review = [
        '# AR5 · 自审', '',
        f'- 预登记 SHA256 为 `{ar5.PREREG_SHA}`。两档分别以原底座同种子配对，'
        '原账本指纹和汇总与封存值逐个核对。',
        '- 候选只替换 active 与 watch，原 strong_stock、流动性、ADR、A/B 路径和执行配方均沿用。'
        'EMA50 是逐日递推，决策使用前夜数据。回归覆盖放量、缩量、强势股旁路、流动性、ADR 和当日收盘隔离。',
        '- 可达估算保留现有名额、资金与成交，按信号独立验资。'
        '前向收益未模拟后续组合仓位、止损或加仓。实盘约束由回放另行检验。',
        '- 选择期实算和归档一致性用 lab 模式。全量回归按实验台的多进程配方用 codex 模式，'
        '采用历史测试专用的选择期边界，跳过需读混合期资料的用例。',
        f'- 归档一致性 134/134，冻结文件 350/350。六套回归通过，{suites}。',
        f'- 汇总 {logs} 个已退出进程的审计日志，共 {opened} 个获准路径、{blocked} 个审计拦截路径。'
        '报告进程的日志路径也列在审计内。除封存校验过的三只指数截至选择期的 CSV 前缀外，'
        '行情输入来自选择期快照，打开清单中未发现盲区文件。',
        '- 交互检查中，Git 计算了工作树 profile 的变动行数，仅返回统计。'
        '回放、回归和报告使用封存切片或相应守卫，交互未取 profile 正文。',
        f'- 复用只读分数矩阵。已记录的磁盘检查最低 {disk:.2f} GiB，'
        f'选择期计算与一致性任务 cgroup 峰值 {peak:.1f} MiB。',
        '- 快轨首次启动遇到终端编码错误，修正进度日志后用相同配方重跑。首次退出状态和打开日志保留。', '',
        '[文件审计](OPENED_FILES.txt) · [一致性](parity/PARITY_REPORT_CN.md) · [回归结果](test-full/test-full.json)', '',
    ]
    (OUT/'REPORT_CN.md').write_text('\n'.join(report), encoding='utf-8')
    (OUT/'SELF_REVIEW_CN.md').write_text('\n'.join(review), encoding='utf-8')


if __name__ == '__main__':
    main()
