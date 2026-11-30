"""Render AR2's audited evidence and account comparisons."""
import argparse
from math import isfinite
import os
from pathlib import Path
from shutil import disk_usage
from statistics import fmean

from . import ar2_hooks, engine
from .ar2 import ARMS, BASES, CONTROL, OUT, PREREG_SHA
from .fz2 import STAGES
from .gt1_report import likeness_table, table, taste_table
from .guard import install_guard, read_json, sha256
from .replay import digest

STAGE_LABELS = dict(zip(STAGES, ('合并', '24→25', '25→24', 'AUD7', '次开'), strict=True))
GATE_LABELS = dict(pooled='合并 v4／覆盖', holding='持有期', drawdown='回撤', hard_lines='行为硬线',
                   **{'cross-forward': '24→25', 'cross-reverse-warm': '25→24', 'aud7': 'AUD7', 'next-open': '次开'})


def net(info):
    value = info['mean']
    pct = f'{value:+.2%}' if value is not None else '—'
    return f'{info["observed"]}/{info["n"]}，{pct}'


def account_metrics(rows):
    rows = list(rows)
    count = len(rows)
    mean = lambda part, key: fmean(r[part][key] for r in rows)
    overlap = [w['known_leg'] for r in rows for w in r['taste']]
    return (f'{mean("summary", "v4"):.2f}', f'{mean("summary", "compound"):+.2%}',
            f'{mean("summary", "drawdown"):.2%}', f'{mean("ar2", "holding"):.2f}',
            f'{mean("ar2", "coverage"):.2f}', f'{sum(r["ar2"]["half_entries"] for r in rows)}/{count}',
            f'{mean("trade_stats", "payoff"):.2f}', f'{mean("trade_stats", "mean_win"):+.2%}',
            f'{mean("trade_stats", "mean_loss"):+.2%}', f'{sum(overlap)}/{len(overlap)}')


def report(pre, upper, shape, fast, full, decisions, parity, tests):
    groups, labels, metrics = [], [], []
    opening = []
    paired, gates, probes, limits = [], [], [], []
    for level, name in BASES.items():
        pooled = fast['pooled']['levels'][level]
        group = list(pooled['controls'].values())
        labels.append(f'{level} {name}（{len(group)}）')
        groups.append(group)
        if level == 'L2.8':
            ref = list(fast['pooled']['reference'].values())
            labels.append(f'{CONTROL}（{len(ref)}）')
            groups.append(ref)
        level_deltas = []
        for arm in ARMS:
            u, p = upper[level][arm], pre[level]['cases'][arm]
            audit, c = p['audit'], p['row']['ar2']
            limits.append((level, arm, len(u['raw_first_half']), len(u['new_first_half']),
                           len(u['extended_midpoint']), len(u['union']), len(u['previously_unentered']),
                           u['triggers'], u['possible'], u['canceled_exits'], u['extended'],
                           net(u['outside_entry']), net(u['outside_extension'])))
            probes.append((level, arm, f'{c["k21_triggers"]}/{c["k21_fills"]}',
                           f'{c["weak_close_buffered"]}/{c["ema9_buffered"]}',
                           f'{c["q2x_triggers"]}/{c["q2x_fills"]}', c['standby_reserved'],
                           f'{pre[level]["control"]["ar2"]["holding"]:.1f}→{c["holding"]:.1f}',
                           len(audit['blocked']), len(audit['weakened']), f'{c["seconds"]:.2f}'))
            if arm in decisions['fast'][level]:
                d = decisions['fast'][level][arm]
                stats = d['stages']
                level_deltas.append(f'{arm} {stats["pooled"]["v4"]["delta"]:+.2f}')
                group = list(pooled['cases'][arm]['rows'].values())
                groups.append(group)
                labels.append(f'{level} {arm}（{len(group)}）')
                gates.append((level, arm, '快轨', '、'.join(GATE_LABELS[k] for k, v in d['checks'].items()
                                                        if not v) or '全部通过'))
            else:
                base = pre[level]['control']
                own = p['row']
                delta = own['summary']['v4']-base['summary']['v4']
                level_deltas.append(f'{arm} {delta:+.2f}（预检）')
                groups.append([own])
                labels.append(f'{level} {arm}（1）')
                gates.append((level, arm, '预检', f'挡票 {len(audit["blocked"])} 段、削弱 {len(audit["weakened"])} 段'))
        opening.append(f"{level} 的 " + '、'.join(level_deltas))

    for track, data in [('快轨', fast), ('完整轨', full)]:
        for stage, record in data.items():
            if stage in ('aud7', 'next-open') and track == '完整轨':
                continue
            ref = record['reference']
            if track == '快轨':
                metrics.append((track, STAGE_LABELS[stage], CONTROL, len(ref), *account_metrics(ref.values())))
            for level, account in record['levels'].items():
                controls = account['controls']
                metrics.append((track, STAGE_LABELS[stage], f'{level} {BASES[level]}', len(controls),
                                *account_metrics(controls.values())))
                for arm, case in account['cases'].items():
                    rows = case['rows']
                    d = decisions['fast' if track == '快轨' else 'full'][level][arm]
                    s = d['stages'][stage]
                    paired.append((track, STAGE_LABELS[stage], level, arm, len(rows), f'{s["v4"]["delta"]:+.2f}',
                                   f'{s["compound"]["delta"]*100:+.2f}', f'{s["drawdown"]["delta"]*100:+.2f}',
                                   f'{s["coverage"]["delta"]:+.2f}', f'{s["holding"]["delta"]:+.2f}'))
                    metrics.append((track, STAGE_LABELS[stage], f'{level} {arm}', len(rows),
                                    *account_metrics(rows.values())))
    for level, group in pre.items():
        stopped = [a for a, case in group['cases'].items() if not case['audit']['passed']]
        if stopped:
            metrics.append(('预检', '合并', f'{level} {BASES[level]}', 1, *account_metrics([group['control']])))
            metrics.extend(('预检', '合并', f'{level} {a}', 1, *account_metrics([group['cases'][a]['row']]))
                           for a in stopped)

    promotions = [f'{level} {arm}' for level, cases in decisions.get('full', {}).items()
                  for arm, d in cases.items() if d['passed']]
    screened = any(d['passed'] for rows in decisions['fast'].values() for d in rows.values())
    final = ('转正 ' + '、'.join(promotions)) if promotions else '本轮无候选转正'
    expansion = '达到快轨门槛的候选已按原门槛复判' if screened else '11 种子扩跑门槛未触发'
    lines = [
        '# AR2 · 日 K 回调、离场缓冲与隔夜队列',
        '账本估算中，ALL 在 L2.8 与 L1 分别触及 '
        f'{len(upper["L2.8"]["ALL"]["union"])}/28 与 {len(upper["L1"]["ALL"]["union"])}/28 段，'
        '两档此前未及时首开的新增段分别为 '
        f'{len(upper["L2.8"]["ALL"]["previously_unentered"])} 与 {len(upper["L1"]["ALL"]["previously_unentered"])} 段。',
        '合并同种子 Δv4 分别为 ' + '，'.join(opening) + '。',
        final + '，' + expansion + '。',
        '## LK1 与神似标尺',
        likeness_table(groups, labels),
        '括号内为种子数。2025 的公开持有期中位来自 7 笔。单票仓位及毛敞口按收盘盯市，含价格漂移。',
        taste_table(labels, groups),
        '## 首半段可达上限与段外代价',
        '上限是合并种子 0 的固定底座台账估计。新增票日使用前夜持仓、验资和剩余首开名额。'
        '延长用原仓续持反事实，至原卖出后第 5 个交易日，沿用结构止损。段外均值用可观察笔数计算，'
        '新增以成交价至第 5 日收盘的成本后收益计，延长以原离场至反事实离场的增量收益计。'
        '两种估算持有区间不同，段数按公开段去重。',
        table(('档位', '候选', '原始新增触发段', '可成交前半段', '续持跨中点段', '合计段', '原未及时首开段',
               '全部新增触发', '预计可成交笔', '取消离场信号', '预计可延长笔',
               '段外新增可观察/笔数与均值', '段外延长可观察/笔数与均值'), limits),
        '## 种子 0 触发与预检',
        table(('档位', '候选', 'K-21 触发/成交', '弱收/9EMA 缓冲', 'Q-2x 候补触发/成交', '候补票单',
               '持有中位天数', '挡票段', '削弱段', '候选回放秒'), probes),
        'K-21 形态漏斗按票日计。确认突破列只检查越过前高，尚未经过前夜资金及名额分配。',
        table(('档位', '满足形态', '原 watch', '流动性合格', '旧通道未覆盖', '次日越过前高'),
              [(lev, *s.values()) for lev, s in shape.items()]),
        '## 达标判定',
        table(('档位', '候选', '最远阶段', '未通过条件'), gates),
        'L2.8 的 X-buf、Q-2x 与 ALL 均在种子 0 超过 5 段削弱线。'
        'L1 的 ALL 提高合并 v4 和持有期，但覆盖分、24→25 收益及次开 v4 下滑。'
        'L1 的 X-buf 延长持有期，反向跨年和次开退步，合并回撤超过容忍线。',
        '## 配对变化',
        'Δ 为候选减同档同种子底座。回撤差为正表示改善，收益与回撤单位为百分点。'
        '覆盖为合并 28 段加权分，跨年按该年可评分公开段数加权。',
        table(('轨道', '口径', '档位', '候选', '种子', 'Δv4', 'Δ收益 pp', 'Δ回撤 pp',
               'Δ覆盖分', 'Δ持有天数'), paired),
        '## 账户指标',
        '持有期为各账户已平多头交易日中位的均值，首半段为成交总次数／种子数，前三重合为'
        '各账户按净盈利选取的前三笔已平多头与公开段重合数／总前三笔数。',
        table(('轨道', '口径', '配置', '种子', 'v4', '收益', '最大回撤', '持有天数', '覆盖分', '首半段',
               '盈亏比', '平均赢', '平均亏', '前三重合'), metrics),
        f'固定股票池含事后成分，冻结合同将配对标为选择期诊断。归档一致性 '
        f'{sum(parity["matched"].values())}/{sum(parity["expected"].values())}，冻结文件 '
        f'{parity["frozen_files_verified"]}/350，全量回归 {sum(s["success"] for s in tests["suites"])}/'
        f'{len(tests["suites"])} 套。',
        '[预登记](PREREG_CN.md) · [上限原表](ceiling.json) · [预检原表](preflight.json) · '
        '[形态漏斗](shape-funnel.json) · [门槛判定](fast-decision.json) · [自审](SELF_REVIEW_CN.md)',
    ]
    (OUT/'REPORT_CN.md').write_text('\n\n'.join(lines)+'\n', encoding='utf-8')


def self_review(revision, parity, tests, datasets, hook_rows):
    paths, refused = set(), set()
    job_dirs = ('ceiling-job', 'preflight-job', 'fast-job', 'shape-job', 'parity', 'test-full')
    audits = [p for directory in job_dirs for p in sorted((OUT/directory/'audit').glob('open-*.json'))]
    assert all(list((OUT/directory/'audit').glob('open-*.json')) for directory in job_dirs)
    for p in audits:
        a = read_json(p)
        paths.update(a['readable_paths'])
        refused.update(a['denied_paths'])
    mixed_profile = '/studies/martin_luk/flow/profile.json'
    assert all(not path.endswith(mixed_profile) for path in paths)
    assert not any(read_json(p)['denied_paths'] for p in audits if p.parent.parent.name != 'test-full')
    (OUT/'OPENED_FILES.txt').write_text('\n'.join(sorted(paths))+'\n', encoding='utf-8')
    jobs = [(name, read_json(OUT/name/'job-result.json')) for name in job_dirs]
    assert all(r['exit_code'] == 0 for _, r in jobs)
    free = [data['free_gib'] for data in datasets]
    final_disk = disk_usage(OUT).free/1024**3
    minimum = min(*free, parity['disk_before_gib'], parity['disk_after_gib'], final_disk)
    assert isfinite(minimum) and minimum >= 3
    lines = [
        '# AR2 自审',
        f'- 本地提交 `{revision}`。预登记 SHA-256 `{PREREG_SHA}`。',
        '- 冻结代码未编辑，账户成交走原实验台。新 hooks 仅由 AR2 调用。三折均复用只读矩阵，'
        '逐账户核对同种子掩码和同档底座归档，次开 Q-2x 账本与底座一致。',
        f'- {hook_rows} 条预检及快轨候选记录的执行源码指纹与提交版本一致。'
        '预检复用到快轨的种子 0 记录在两处分别计数。',
        f'- {len(audits)} 个研究与回归 Python 进程记录了 {len(paths)} 个去重打开路径。'
        f'回归阶段记录 {len(refused)} 个被拒绝路径。工作树活画像由 SL5 回归守卫拦截。'
        '三个指数 CSV 只读取至选择期截点。 [打开文件](OPENED_FILES.txt)',
        '- 交互阶段的全仓 Git 状态检查发生在文件审计外。它只展示路径与状态，'
        '是否探测过工作树混合期文件的内容，无法用 Python 打开审计核实。后续 Git 检查限定于本轮代码。',
        f'- 归档一致性 {sum(parity["matched"].values())}/{sum(parity["expected"].values())}，'
        f'另 {parity["not_applicable"]} 个历史预检项无归档，'
        f'{parity["frozen_files_verified"]} 个冻结文件校验无差异。 [一致性明细](parity/account-checks.json)',
        f'- 作业记录的最低可用磁盘为 {minimum:.3f} GiB，收尾为 {final_disk:.3f} GiB。'
        '未生成新分数矩阵。研究使用 lab 的 850 MiB、禁 swap、单 CPU 配额，'
        '全量回归依实验台说明用 codex 包装器串行启子进程，每个子进程安装选择期守卫和审计。',
        '## 作业',
        table(('阶段', '退出码', '墙钟秒', 'cgroup 峰值 MiB'),
              [(name, r['exit_code'], f'{r["elapsed_s"]:.2f}', f'{r["cgroup_peak_mib"]:.1f}') for name,r in jobs]),
        '## 全量回归',
        table(('套件', '测试数', '跳过', '退出码'),
              [(s['name'], s.get('tests','脚本'), s.get('skipped','—'), s['exit_code']) for s in tests['suites']]),
        '[回归明细](test-full/test-full.json) · [报告进程审计](report-job/audit/)',
    ]
    (OUT/'SELF_REVIEW_CN.md').write_text('\n\n'.join(lines)+'\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('revision')
    args = parser.parse_args()
    if 'RFLOW_LAB_OPEN_LOG' not in os.environ:
        parser.error('File-open auditing is required')
    install_guard(OUT, (OUT,), ())
    assert sha256(OUT/'PREREG_CN.md') == PREREG_SHA
    pre, upper, shape = (read_json(OUT/f'{file}.json') for file in ('preflight', 'ceiling', 'shape-funnel'))
    parity = read_json(OUT/'parity/account-checks.json')
    tests = read_json(OUT/'test-full/test-full.json')
    tracks = {track: {stage: read_json(path) for stage in STAGES
                      if (path := OUT/f'{track}-{stage}.json').is_file()} for track in ('fast', 'full')}
    decisions = {track: read_json(path) for track in tracks if (path := OUT/f'{track}-decision.json').is_file()}
    datasets = [pre, upper, shape, *tracks['fast'].values(), *tracks['full'].values()]
    assert all(not data['guard_denied'] for data in datasets)
    assert parity['matched'] == parity['expected'] and not parity['guards_denied']
    assert len(tests['suites']) == 6 and all(s['success'] and not s['exit_code'] for s in tests['suites'])
    hook_rows = [case['row'] for account in pre['levels'].values() for case in account['cases'].values()]
    hook_rows.extend(row for track in tracks.values() for data in track.values()
                     for account in data['levels'].values() for case in account['cases'].values()
                     for row in case['rows'].values())
    fingerprint = digest([sha256(engine.__file__), sha256(ar2_hooks.__file__)])
    assert all(row['manifest']['code'] == fingerprint for row in hook_rows)
    report(pre['levels'], upper['levels'], shape['stats'], tracks['fast'], tracks['full'],
           decisions, parity, tests)
    self_review(args.revision, parity, tests, datasets, len(hook_rows))


if __name__ == '__main__':
    main()
