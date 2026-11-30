"""Render AR4 from the guarded replay, audits, and regression evidence."""
import argparse
import os
from pathlib import Path
from statistics import fmean

from . import ar1, ar4, fz2, fz3, fz5, replay, sl6
from .gt1 import pair, paired_stats
from .gt1_report import likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, ROOT, SOURCE_SUFFIXES, install_guard, mixed_review, preflight_check
from .guard import read_json, sha256
from .open_audit import LOG_DIR

OUT = ar4.OUT
STAGES = dict(zip(fz2.STAGES, ('合并', '24→25', '25→24', 'AUD7', '次开'), strict=True))
CHECKS = dict(STAGES, drawdown='回撤', v4='合并 v4', return_ratio='两年收益', holdings='日均持仓',
              winner_peak='赢家仓位', hard_lines='行为硬线')


def paired_record(data, name):
    rows = data['rows'][name]
    controls = data['controls'][ar4.PAIRS[name]]
    return list(rows.values()), [controls[key] for key in rows], paired_stats(data['pairs'][name].values())


def score_cells(stats):
    for key, fmt, scale in (('v4', '.2f', 1), ('compound', '+.2%', 100), ('drawdown', '.2%', 100)):
        s = stats[key]
        yield f'{s["candidate"]:{fmt}} / {s["reference"]:{fmt}}（{s["delta"]*scale:+.2f}）'


def audit_opens():
    current = Path(os.environ[LOG_DIR]) / f'open-{os.getpid()}.json'
    logs = sorted(path for path in OUT.glob('*/audit/open-*.json') if path != current)
    real_profiles = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    prefixes = {path.resolve() for path in replay.INDEX_FILES.values()}
    opened, denied = set(), set()
    jobs = set()
    for path in logs:
        job = path.parent.parent.name
        jobs.add(job)
        data = read_json(path)
        assert job == 'test-full' or not data['denied_paths'], str(path)
        for value in data['readable_paths']:
            p = Path(value)
            if not p.is_relative_to(JOBS) and not p.is_relative_to('/opt/opend-us-options'):
                continue
            if (mixed_review(p) or p in real_profiles or p == JOBS / 'fz1/PACKAGE_CN.md'
                    or p.name in {'trades.csv', 'legs_frozen.json'}
                    or any(part.startswith('eval-2026') for part in p.parts)
                    or p.suffix not in SOURCE_SUFFIXES and any('2026' in part for part in p.parts)
                    or p not in prefixes and any(p.is_relative_to(root) for root in FULL_DATA)):
                raise ValueError(f'Forbidden input was opened during AR4: {p}')
        opened.update(data['readable_paths'])
        denied.update((job, value) for value in data['denied_paths'])
    assert {'preflight-job', 'fast-job', 'parity', 'test-full'} <= jobs
    (OUT / 'OPENED_FILES.txt').write_text('\n'.join([
        '# 交互读取及命令审计', *(OUT / 'source-opens.log').read_text().splitlines(),
        '', '# 守卫下的进程日志', *map(str, logs), str(current),
        '', '# 获准打开路径', *sorted(opened), '', '# 拦截路径', *(f'{job} {p}' for job, p in sorted(denied)), '',
    ]), encoding='utf-8')
    return len(logs), len(opened), len(denied)


def report(pre, fast, decisions, full, full_decisions, frozen, parity, suites):
    path = fz5.OUT / 'pooled.json'
    anchors = fz3.pinned_json(path, frozen['replay_evidence'][str(path)])['cases']
    pooled = fast['pooled']
    records, sample = {}, {}
    for name, ref in ar4.PAIRS.items():
        if name in pooled['rows']:
            records[name] = paired_record(pooled, name)
            sample[name] = '快轨'
        else:
            row, base = pre['rows'][name], anchors[ref]['accounts']['0']
            records[name] = [row], [base], paired_stats([pair(row, base)])
            sample[name] = '预检'
    labels = (ar1.U, fz5.PE, ar4.SMOOTH, 'MW-a', 'MW-b', ar1.M, 'MW-m')
    groups = [records[fz5.PE][1] if name == ar1.U else records['MW-m'][1] if name == ar1.M else records[name][0]
              for name in labels]
    likeness_labels = [f'{name}（{len(rows)}）' for name, rows in zip(labels, groups, strict=True)]
    deltas, changes = [], []
    for name, (rows, refs, stats) in records.items():
        delta = stats['v4']['delta']
        deltas.append(f'{name} {delta:+.2f} 分（{len(rows)} 种子）')
        holdings = '→'.join(f'{mean(group, ("likeness_scale", "holdings")):.2f}' for group in (refs, rows))
        winners = '→'.join(f'{mean(group, ("likeness_scale", "winner_peak")):.2%}' for group in (refs, rows))
        changes.append(f'{name} {holdings} 只 / {winners} / {100 * stats["drawdown"]["delta"]:+.2f} pp')
    promoted = [name for name, item in full_decisions.items() if item['passed']]
    expanded = [name for name, item in decisions.items() if item['passed']]
    outcome = '转正候选为 ' + '、'.join(promoted) + '。' if promoted else 'AR4 无候选转正。'
    sections = [
        '# AR4 · L2.8 杠杆留给赢家',
        '同种子合并 Δv4 为 ' + '、'.join(deltas) + '。\n'
        '日均持仓、赢家峰值仓位中位和最大回撤变化依次为 ' + '，'.join(changes) + '。\n' + outcome,
        '## LK1 与神似标尺',
        likeness_table(groups, likeness_labels),
        '括号为种子数或相对 LK1 公开值差距。2025 持有期参照来自 7 笔公开交易。'
        '收盘仓位和敞口含价格漂移，30% 限制按主动下单计算。神似常态为 5–8 只，本轮转正用 4–6 只。',
        taste_table(likeness_labels, groups),
    ]
    coverage, screens = [], []
    for name, (rows, refs, _) in records.items():
        score = ' / '.join(f'{fmean(map(sl6.coverage, group)):.2f}' for group in (rows, refs))
        timely = ' / '.join(str(sum(s['timely'] for r in group for s in r['segments'].values())) for group in (rows, refs))
        overlap = ' / '.join(f'{sum(w["known_leg"] for r in group for w in r["taste"])}/'
                             f'{sum(len(r["taste"]) for r in group)}' for group in (rows, refs))
        coverage.append((name, ar4.PAIRS[name], len(rows), score, timely, overlap))
        if name in pre['details']:
            audit, action = pre['details'][name], pre['rows'][name]['ar4']
            tiers = '、'.join(f'{label} {n} 天' for label, n in sorted(action['tiers'].items()))
            actual = ' / '.join(f'{action["effective_entry_gross_days"].get(k, 0)}' for k in ('1.0', '1.8', '2.8'))
            screens.append((name, tiers, actual, action['reserve_gross_blocks'], action['proof_adds'],
                            f'{action["proof_notional_initial_nav"]:.2f}x',
                            f'{action["proof_notional_prior_fill_nav"]:.2f}x', action['adds_above_entry_cap'],
                            action['zero_gross_days'], len(audit['blocked']), len(audit['weakened']),
                            '通过' if audit['passed'] else '止步'))
    sections.extend([
        '## 公开段与前三赢家',
        table(('候选', '底座', '种子', '28 段覆盖分 候选 / 底座', '首半段首开合计 候选 / 底座',
               '前三重叠公开段 候选 / 底座'), coverage),
        '28 段覆盖分按各年可评分段数加权。前三重合按已平前三盈利交易与公开段的同票、持有期交集统计。',
        '## 种子 0 预检',
        table(('候选', '请求档位', '实际 1.0x / 1.8x / 2.8x 天数', '敞口挡预留', '加仓笔数',
               '加仓额 / 初始 NAV', '加仓额 / 各笔成交前 NAV 之和口径', '加仓后高于首开上限',
               '加仓敞口归零日', '挡票', '削弱段', '预检'), screens),
        f'四个候选的诊断在底座加载与种子 0 核对后用时 {pre["candidate_seconds"]:.2f} 秒。'
        '挡预留为前夜同一排序及坑位下扣除已占用敞口带来的预留笔数差，成交前再按当时总敞口约束。'
        '成交前净值口径逐笔求加仓额与当时 NAV 的比值再求和。 [段落和实际首开权重](preflight.json)',
        'PE-smooth 同时取消悬崖暂停并遵守本轮的 R-idx 上限。PE-u 的原低、中档使用固定预算，'
        '因此两行的差值包含 R-idx 限额和暂停规则两处变化。',
        '## 各口径配对',
    ])
    lines = []
    for track, data in (('快轨', fast), ('完整轨', full)):
        for stage, detail in data.items():
            for name in detail['rows']:
                rows, refs, stats = paired_record(detail, name)
                loss = [sum(any(a['return_'] < 0 for a in r['summary']['annual'].values()) for r in group)
                        for group in (rows, refs)]
                lines.append((track, name, STAGES[stage], len(rows), *score_cells(stats), f'{loss[0]} / {loss[1]}'))
    for name, (rows, _, stats) in records.items():
        if sample[name] == '预检':
            lines.append(('预检', name, '合并', len(rows), *score_cells(stats), '—'))
    sections.extend([
        table(('阶段', '候选', '口径', '种子', 'v4 候选 / 底座（差）', '净收益（差 pp）',
               '最大回撤（差 pp）', '任一亏损年种子 候选 / 底座'), lines),
        '快轨合并与跨年用种子 0–2，压力用合并种子 0。PE-u 引用冻结账户。'
        '跨年用训练年封存矩阵，评估年空仓起步。固定股票池含事后成分，合同配对为选择期诊断。',
        '## 转正判定',
        table(('候选', '阶段', '通过的门槛', '未通过'),
              [(name, track, '、'.join(CHECKS[k] for k, value in d['checks'].items() if value),
                '、'.join(CHECKS[k] for k, value in d['checks'].items() if not value) or '—')
               for track, items in (('快轨', decisions), ('完整轨', full_decisions)) for name, d in items.items()]
              + [(name, '预检', '—', '削弱段门槛') for name in pre['details'] if name not in decisions]),
        ('扩种候选为 ' + '、'.join(expanded) + '。') if expanded else '无候选触发 11 种子扩展。',
        f'归档一致性 {sum(parity["matched"].values())}/134，冻结文件 {parity["frozen_files_verified"]}/350，'
        f'全量回归 {sum(s["success"] for s in suites)}/{len(suites)} 套。'
        ' [预登记](PREREG_CN.md) · [快轨判定](fast-decision.json) · [自审](SELF_REVIEW_CN.md)',
    ])
    (OUT / 'REPORT_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('revision')
    args = parser.parse_args()
    preflight_check(OUT, (OUT,))
    frozen = ar4.locked_freeze()
    guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
    pre = read_json(OUT / 'preflight.json')
    fast = {stage: read_json(OUT / f'fast-{stage}.json') for stage in STAGES}
    decisions = read_json(OUT / 'fast-decision.json')
    expanded = any(item['passed'] for item in decisions.values())
    full = {stage: read_json(OUT / f'full-{stage}.json') for stage in ar1.MAIN} if expanded else {}
    full_decisions = read_json(OUT / 'full-decision.json') if expanded else {}
    parity = read_json(OUT / 'parity/account-checks.json')
    suites = read_json(OUT / 'test-full/test-full.json')['suites']
    assert parity['matched'] == parity['expected'] == {'V3': 104, 'V4': 30}
    assert parity['frozen_files_verified'] == 350 and not parity['guards_denied']
    assert len(suites) == 6 and all(s['success'] and not s['exit_code'] for s in suites)
    assert not any(d['guard_denied'] for d in (pre, *fast.values(), *full.values()))
    source = ROOT / 'studies/martin_luk/flow/lab/ar4.py'
    code = replay.digest([sha256(ROOT / 'studies/martin_luk/flow/lab/engine.py'), sha256(source)])
    experimental_rows = [*pre['rows'].values(), *(r for data in (*fast.values(), *full.values())
                         for name, rows in data['rows'].items() if name != fz5.PE for r in rows.values())]
    assert all(r['manifest']['code'] == code for r in experimental_rows)
    paths = frozen['lab_sha256']
    assert all(sha256(ROOT / path) == expected for path, expected in paths.items())
    names = ('preflight-job', 'fast-job', *(['full-job'] if expanded else []), 'parity', 'test-full')
    jobs = {name: read_json(OUT / name / 'job-result.json') for name in names}
    assert all(not d['exit_code'] for d in jobs.values())
    disk = min(fz5.disk(OUT), parity['disk_before_gib'], parity['disk_after_gib'],
               *(d['free_gib'] for d in (pre, *fast.values(), *full.values())))
    assert disk >= 3
    nlogs, npaths, denied = audit_opens()
    report(pre, fast, decisions, full, full_decisions, frozen, parity, suites)
    sections = [
        '# AR4 自审',
        f'本地提交 `{args.revision}`。预登记 SHA256 `{ar4.PREREG_SHA}`。FZ5 SHA256 `{ar4.FZ5_SHA}`。',
        f'归档账户 134/134，FZ1 冻结文件 350/350，FZ5 封存 lab 文件 {len(paths)}/{len(paths)}。'
        '两底座的合并种子 0 摘要、台账与掩码逐项吻合。候选的代码指纹均对应提交源码；'
        '排序只复用各折只读分数矩阵，训练资产年份与执行时期逐折核对。'
        ' [逐账户核验](parity/account-checks.json)',
        f'打开文件审计包含 {nlogs} 个进程日志、{npaths} 条去重打开路径、{denied} 条测试拦截记录。'
        '研究和一致性核验成功打开的路径通过盲区检查。指数 CSV 无缓冲截读至 2025-12-31。'
        '前置 Git 工作树级空白检查会扫描已修改的工作树画像，命令没有输出文件内容。'
        '该 shell 层检查在 Python 审计覆盖之外，后续 Git 检查限定为 AR4 文件和暂存项。'
        '回放与回归的打开记录均未使用该画像。 [打开路径与人工记录](OPENED_FILES.txt)',
        'PE-smooth 保留原加仓目标，三档受 R-idx 约束，持仓超额只挡首开。'
        'MW 首开预留与实际成交同用首开敞口；证明加仓在首开前按冻结规则走独立敞口。'
        '未满十笔保持普通档，只有冷反馈降至五个坑位；收盘价格漂移单列。',
        f'各回放阶段与归档核验记录的最小可用磁盘为 {disk:.3f} GiB。回放与 parity 使用 lab，'
        '全量回归按实验台约定用 codex 模式承载串行子进程，各子进程启用选择期守卫。',
        table(('作业', '墙钟秒', '内存峰值 MiB'),
              [(name, f'{d["elapsed_s"]:.2f}', d['cgroup_peak_mib']) for name, d in jobs.items()]),
        table(('回归套件', '用例数', '跳过', '预期失败', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
        '[回归证据](test-full/test-full.json) · [快轨判定](fast-decision.json) · [报告](REPORT_CN.md)',
    ]
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')
    assert not guard.denied and fz5.disk(OUT) >= 3


if __name__ == '__main__':
    main()
