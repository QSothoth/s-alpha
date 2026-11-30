"""Render and audit the AR1 selection-period evidence."""
import argparse
import os
from pathlib import Path
from shutil import disk_usage
from statistics import fmean

from . import ar1, cache, fz3, replay
from .gt1_report import likeness_table, table
from .guard import FULL_DATA, JOBS, ROOT, SOURCE_SUFFIXES, install_guard, mixed_review, preflight_check, read_json, sha256
from .report import write_text
from .sl6 import coverage

STAGES = dict(zip(ar1.fz2.STAGES, ('合并', '24→25', '25→24', 'AUD7', '次开'), strict=True))
CHECKS = dict(v4='合并 v4', hard_lines='合并行为硬线', aud7='AUD7', drawdown='回撤',
              return_ratio='两年收益', concentration='集中度')
CHECKS.update({'next-open': '次开', 'cross-forward': '24→25', 'cross-reverse-warm': '25→24'})


def triplet(row):
    return f'{row["v4"]:.2f} / {row["compound"]:+.2%} / {row["drawdown"]:.2%}'


def averages(rows):
    return {name: fmean(r['summary'][name] for r in rows) for name in ('v4', 'compound', 'drawdown')}


def groups(frozen):
    out = ar1.OUT
    pre = read_json(out/'preflight.json')
    source = ar1.FZ4/'pooled.json'
    archive = fz3.pinned_json(source, frozen['replay_evidence'][str(source)])['cases']
    fast = read_json(out/'fast-pooled.json')
    full_path = out/'full-pooled.json'
    full = read_json(full_path) if full_path.exists() else dict(rows={})
    result = {}
    for name, base in ar1.PAIRS.items():
        if name in full['rows']:
            pooled = full
        elif name in fast['rows']:
            pooled = fast
        else:
            result[name] = ([pre['rows'][name]], [archive[base]['accounts']['0']])
            continue
        result[name] = (list(pooled['rows'][name].values()), list(pooled['controls'][base].values()))
    return pre, result


def report(frozen, parity, suites):
    out = ar1.OUT
    pre, pooled = groups(frozen)
    fast = read_json(out/'fast-decision.json')
    full_path = out/'full-decision.json'
    full = read_json(full_path) if full_path.exists() else {}
    promoted = [name for name, d in full.items() if d['passed']]
    assert set(full) == {name for name, d in fast.items() if d['passed']}
    pairs, concentrations, labels, lk1, accounts = [], [], [], [], []
    for name, (rows, controls) in pooled.items():
        seeds = len(rows)
        base = ar1.PAIRS[name]
        candidate, reference = map(averages, (rows, controls))
        pairs.append(f'{name} 对 {base} Δv4 {candidate["v4"]-reference["v4"]:+.2f}（{seeds} 种子）')
        hold, peak = ([fmean(r['likeness_scale'][metric] for r in group) for group in (controls, rows)]
                      for metric in ('holdings', 'winner_peak'))
        concentrations.append(f'{name} {hold[0]:.2f}→{hold[1]:.2f} 只 / {peak[0]:.2%}→{peak[1]:.2%} / '
                              f'{100*(candidate["drawdown"]-reference["drawdown"]):+.2f} 个百分点')
        for label, data in ((base, controls), (name, rows)):
            label = f'{label}（{seeds}）'
            if label not in labels:
                lk1.append(data)
                labels.append(label)
        accounts.append((name, base, seeds, triplet(candidate), triplet(reference),
                         f'{fmean(map(coverage, rows)):.2f} / {fmean(map(coverage, controls)):.2f}',
                         f'{sum(s["timely"] for r in rows for s in r["segments"].values())} / '
                         f'{sum(s["timely"] for r in controls for s in r["segments"].values())}'))

    def staged_rows(track, decisions):
        for stage in STAGES:
            for name, d in decisions.items():
                stats = d['summary'][stage]
                v4, ret, dd = (stats[k] for k in ('v4', 'compound', 'drawdown'))
                lose, base = d['losing'][stage]
                n = 1 if stage in ar1.STRESS else track
                yield (name, STAGES[stage], n, f'{v4["candidate"]:.2f} / {v4["reference"]:.2f}',
                       f'{v4["delta"]:+.2f}', f'{ret["candidate"]:+.2%} / {ret["reference"]:+.2%}',
                       f'{ret["delta"]*100:+.2f}', f'{dd["candidate"]:.2%} / {dd["reference"]:.2%}',
                       f'{dd["delta"]*100:+.2f}', f'{lose}/{n} / {base}/{n}')

    summary = ['# AR1 · 渐进敞口与持仓集中', '',
               '合并同种子配对读数为 ' + '、'.join(pairs) + '。',
               '日均持仓、赢家峰值仓位中位和回撤改善依次为 ' + '，'.join(concentrations) + '。',
               ('十一种子转正 ' + '、'.join(promoted) + '。' if promoted else '本轮无候选转正。'), '',
               '## LK1 与神似标尺', '', likeness_table(lk1, labels), '',
               '2025 持有期参照来自 7 笔公开交易。收盘盯市的敞口与单票权重含价格漂移。'
               '神似常态持仓参照为 5–8 只，转正集中度使用预登记的 LK1 3–4 只。', '',
               '## 合并配对', '',
               table(('候选', '底座', '种子', '候选 v4 / 两年收益 / 回撤', '底座 v4 / 两年收益 / 回撤',
                      '覆盖子分 候选 / 底座', '及时首开 候选 / 底座'), accounts), '',
               '## 种子 0 预检', '']
    audits = []
    for name, d in pre['details'].items():
        signals, total = d.get('signals_l1'), d.get('signals_total')
        signal_counts = (f'{len(signals["signal_days"])}/{len(total["signal_days"])} 日，'
                         f'{len(signals["touched"])}/{len(total["touched"])} 段') if signals is not None else '—'
        day_counts = ' / '.join(map(str, d['tiers'])) if 'tiers' in d else '—'
        audits.append((name, day_counts, d.get('switches', '—'), signal_counts, d.get('paused', '—'),
                       len(d['blocked']), len(d['weakened']), '通过' if d['passed'] else '止步'))
    summary.extend([table(('候选', '1.0x / 1.8x / 2.8x 天数', '切换', '低档首半段触发 / 全部触发',
                           '暂停天数', '挡票', '削弱段', '预检'), audits), '',
                    '档位天数来自种子 0 的实际前夜持仓，暂停日另计。触发日按交易日去重，段数以 28 段为全集。'
                    f'三条阶梯的读数在候选回放开始后约 3 秒内打印，'
                    f'底座和候选预检共 {pre["seconds"]:.2f} 秒，另有一次性冷启动。'
                    ' [被削弱段与原始权益权重](preflight.json)', '',
                    '## 快轨、压力与转正', '',
                    table(('候选', '口径', '种子', 'v4 候选 / 底座', 'Δv4', '收益 候选 / 底座',
                           'Δ收益 pp', '回撤 候选 / 底座', 'Δ回撤 pp', '亏损 候选 / 底座'),
                          [*staged_rows(3, fast), *staged_rows(11, full)]), '',
                    table(('候选', '轨道', '通过', '未通过'),
                          [(name, track, '、'.join(CHECKS[k] for k, ok in d['checks'].items() if ok) or '—',
                            '、'.join(CHECKS[k] for k, ok in d['checks'].items() if not ok) or '—')
                           for track, decisions in (('三种子', fast), ('十一种子', full))
                           for name, d in decisions.items()]), ''])
    if not full:
        summary.extend(['快轨无人达到扩种条件，11 种子完整轨未触发。U-nb-L1 在 24→25 的三种子'
                        '将平均收益和 v4 提高，但两组均无亏损种子，严格少于底座的条件未通过。'
                        'FZ4 的 Sa_C50 在此方向 11 种子有 3 个亏损种子。', ''])
    summary.extend(['PE-u 在合并降回撤并达到赢家峰值仓位区间，正向跨年的收益和 v4 均下滑，'
                    '两项成交压力也各少于底座 4 分以上。', '',
                    '固定股票池含事后成分。配对文件保留冻结合同的诊断分类、理由及原值。'
                    '仓位阶梯之外，U-nb-L1 复用 U-nb 的 6500 万流动性资格与排序，'
                    '并使用 Sa_C50 的 L1 执行。', '',
                    f'归档一致性 {sum(parity["matched"].values())}/{sum(parity["expected"].values())}，'
                    f'全量回归通过 {sum(x["success"] for x in suites)}/{len(suites)} 套。'
                    ' [账户一致性](parity/account-checks.json) · [全量回归](test-full/test-full.json)', '',
                    '[预登记](PREREG_CN.md) · [配对及判定](fast-decision.json) · [盲区与资源审计](SELF_REVIEW_CN.md)'])
    write_text(out, 'REPORT_CN.md', summary)


def review_reads(out):
    current = Path(os.environ['RFLOW_LAB_OPEN_LOG'])/f'open-{os.getpid()}.json'
    smoke = {'test-guard-smoke', 'test-guard-probe'}
    audits = sorted(path for path in out.glob('*/audit/open-*.json')
                    if path != current and (path.stat().st_size or path.parent.parent.name not in smoke))
    paths, denied, incidents = set(), [], []
    live_profiles = {ROOT/'studies/martin_luk/flow/profile.json',
                     Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    for path in audits:
        data = read_json(path)
        for opened in data['readable_paths']:
            if path.parent.parent.name == 'test-with-profile' and Path(opened) in live_profiles:
                incidents.append(f'{path.relative_to(out)}: {opened}')
            else:
                paths.add(opened)
        denied.extend((path.parent.parent.name, denied_path) for denied_path in data['denied_paths'])
    prefixes = {p.resolve() for p in replay.INDEX_FILES.values()}
    for path in map(Path, paths):
        if not path.is_relative_to(JOBS) and not path.is_relative_to('/opt/opend-us-options'):
            continue
        if (mixed_review(path) or path in live_profiles or path == JOBS/'fz1/PACKAGE_CN.md'
                or path.name in {'trades.csv', 'legs_frozen.json'}
                or any(part.startswith('eval-2026') for part in path.parts)
                or path.suffix not in SOURCE_SUFFIXES and any('2026' in part for part in path.parts)
                or path not in prefixes and any(path.is_relative_to(p) for p in FULL_DATA)):
            raise ValueError(f'Forbidden file open in AR1 audit: {path}')
    if not incidents or any(job not in {'test-full', 'test-with-profile', *smoke} for job, _ in denied):
        raise ValueError('Missing audit or forbidden open in research')
    write_text(out, 'OPENED_FILES.txt', [
        '# Python 审计捕获的成功打开路径（去重）', *sorted(paths),
        '# 测试守卫拦截，文件未打开', *(f'{job}: {path}' for job, path in sorted(set(denied))),
        '# 首次全量测试成功打开活画像，补守卫后复跑', *sorted(incidents),
        '# 交互及 shell 层读取见 source-opens.log',
    ])
    return len(audits), len(paths), len(denied), len(incidents)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('revision', nargs='?')
    parser.add_argument('--test-full', action='store_true')
    args = parser.parse_args()
    out = ar1.OUT
    if args.test_full:
        from . import test_runner

        test_runner.LAB = Path(__file__).with_name('sl5_site')
        raise SystemExit(test_runner.test(out/'test-full', 'full'))
    if args.revision is None:
        parser.error('The local revision is required')
    preflight_check(out, (out,))
    frozen = ar1.load_inputs()
    guard = install_guard(Path(frozen['selection_inputs']['snapshot']), (out,), (cache.L1, cache.L2))
    parity = read_json(out/'parity/account-checks.json')
    suites = read_json(out/'test-full/test-full.json')['suites']
    assert parity['matched'] == parity['expected'] == {'V3': 104, 'V4': 30}
    assert parity['frozen_files_verified'] == 350 and not parity['guards_denied']
    assert len(suites) == 6 and all(s['success'] and not s['exit_code'] for s in suites)
    for path in sorted(out.glob('fast-*.json')):
        assert not read_json(path).get('guard_denied', 0)
    assert not read_json(out/'preflight.json')['guard_denied']
    disk, jobs = (out/'disk.tsv').read_text(encoding='utf-8').strip(), []
    for name in ('preflight-job', 'preflight-retry', 'fast-job', 'parity', 'test-with-profile', 'test-full'):
        result = read_json(out/name/'job-result.json')
        assert result['exit_code'] == (1 if name == 'preflight-job' else 0)
        peak = result['cgroup_peak_mib']
        jobs.append((name, result['exit_code'], f'{result["elapsed_s"]:.2f}', '—' if peak is None else f'{peak:.1f}'))
    logs, paths, denied, incidents = review_reads(out)
    report(frozen, parity, suites)
    assert not guard.denied and disk_usage(out).free >= 3*1024**3
    write_text(out, 'SELF_REVIEW_CN.md', [
        '# AR1 自审', '',
        f'- 本地提交 `{args.revision}`。预登记 SHA-256 `{sha256(out/"PREREG_CN.md")}`。',
        '- 归档回放核对 FZ1 的 350 个文件指纹以及 134/134 个可比账户，另 6 项原轮次无归档。',
        '- 三折只读复用 FZ4 固定矩阵。训练日年份、评估折、种子掩码与对照账本指纹均已核对。',
        f'- 核对 {logs} 个已完成 Python 进程审计，去重路径 {paths} 个，回归拦截 {denied} 次。'
        ' 交互读源和报告进程本身另附清单。 [打开路径](OPENED_FILES.txt) · [交互记录](source-opens.log)'
        ' · [报告进程审计](report-job/audit/)',
        '- QQQ、SPY 与 IWM 指数只按冻结的原始 CSV 前缀读入，读到 2025-12-31 即停止。'
        '研究进程及评分只用固定选择期，回归守卫跳过会接触真实混合数据的测试。'
        '临时目录里的同名 CSV 是单测夹具。',
        f'- 首次全量回归的审计确认 {incidents} 个进程打开了工作树的活画像。'
        '这发生在研究回放完成后。改用 SL5 已有的活画像回归守卫并重跑六套，'
        '复跑审计未再出现该路径。首次测试和守卫拦截记录保留。',
        '- 守卫的首次冒烟漏导出原入口的 `protected` 属性，原边界用例报错。'
        '兼容性验证通过后，改用已有的 SL5 入口从第一套重跑。 [冒烟记录](test-guard-smoke/test-lab-round.log)',
        '- 启动时的全仓 Git 状态命令在 Python 审计之外，只展示了路径与状态。'
        ' 它可能为判定工作树差异访问混合配置字节，无法事后逐次证实系统打开情况。'
        ' 研究、回放、评分及一致性只加载 FZ4 固定画像。',
        '- 首次预检回放已完成，写 JSON 时 NumPy 整数类型引发失败。'
        ' 统一转为 Python 整数后复跑得到相同预检读数。预登记及判定未改。',
        '', '## 磁盘记录', '', '```tsv', disk, '```', '',
        '所有大矩阵均以只读方式复用。本轮无新增 .npy 或遗留的临时矩阵。', '',
        '## 作业记录', '',
        table(('阶段', '退出码', '墙钟秒', 'cgroup 峰值 MiB'), jobs), '',
        table(('回归套件', '测试数', '跳过', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', '—'), s['exit_code']) for s in suites]), '',
    ])


if __name__ == '__main__':
    main()
