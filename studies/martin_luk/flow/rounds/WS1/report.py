"""Verify the sealed WS1 outputs and write the Chinese study report."""
from itertools import product
from math import isclose, sqrt
from pathlib import Path
import re
from statistics import fmean, stdev

from studies.martin_luk.flow.rounds.E2E1.report import table
from studies.martin_luk.flow.rounds.LK1 import likeness
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines
from studies.martin_luk.flow.rounds.SL2.report import PAIR_FIELDS, pair_cell
from studies.martin_luk.flow.rounds.SL4.replay import assert_selection

from .inputs import OUT, cache, require_limits, resource_use
from .run import ARMS, BASE, FAST, LEVELS, METRICS, OUTPUTS, SEEDS, TARGET, average, ea, fast_decision, losses, paired, vr

FIELDS = (*PAIR_FIELDS, ('top3_overlap', '前三赢家公开段重合数', '.2f'), ('holding', '持仓均值', '.2f'))
SUITES = ('round', 'custody', 'watch-script', 'watch', 'martin', 'replication')
RULES = {
    '扩种': '完成 11 种子', '硬线': '两档全部种子过硬线', '赢家': '两档赢家仓位与盈亏比均上升',
    '覆盖': '两档 v4、两年覆盖分及前三重合均保住', '回撤': '两档回撤不加深',
    '年度': 'L1 2024 收益不降，两档年度亏损种子不增',
    '目标': 'L2.8 赢家仓位 ≥18%、盈亏比 ≥3.5', 'AUD7': '两档保护参考的 v4 与回撤不同时转差',
}
FAST_FLAGS = {'v4': 'v4', 'coverage': '覆盖', 'drawdown': '回撤', 'l1_2024': 'L1 2024'}


def read():
    manifest = cache.read_json(OUT / 'replay.json')
    assert all(cache.sha(OUT / p) == sha for p, sha in manifest['outputs'].items())
    assert all(cache.sha(Path(p)) == sha for p, sha in manifest['hashes'].items())
    rows = {(r['path'], r['model'], r['leverage'], r['seed']): r for r in ea.read_rows(OUT / OUTPUTS[0])}
    assert fast_decision(rows) == manifest['fast']
    expanded = [a for a in ARMS if manifest['fast'][a]['expanded']]
    expected = set(product((vr.MAIN,), TARGET, LEVELS, FAST))
    expected.update(product((vr.STRESS,), TARGET, LEVELS, (0,)))
    if expanded:
        expected.update(product((vr.MAIN,), (BASE, *expanded), LEVELS, SEEDS[len(FAST):]))
    assert rows.keys() == expected and len(rows) == manifest['accounts']
    seen = set()
    for tape in ea.read_rows(OUT / OUTPUTS[1]):
        key = tape['path'], tape['model'], tape['leverage'], tape['seed']
        assert key not in seen
        seen.add(key)
        row = rows[key]
        assert_selection(row, tape)
        measures = likeness.measure(tape, row)
        assert measures.keys() == row['likeness'].keys()
        for field, computed in measures.items():
            saved = row['likeness'][field]
            assert computed == saved or isclose(computed, saved, rel_tol=1e-12, abs_tol=1e-12), (key, field)
        attributed = row['attribution']
        assert isclose(attributed['inside'] + attributed['outside'] - attributed['finance'],
                       METRICS['2025'](row), abs_tol=1e-9)
    assert seen == expected
    comparisons = {}
    for pair in ea.read_rows(OUT / OUTPUTS[2]):
        path, arm, level, seed = key = tuple(pair[k] for k in ('path', 'model', 'leverage', 'seed'))
        assert key not in comparisons
        assert pair == paired(rows[key], rows[path, BASE, level, seed])
        comparisons[key] = pair
    assert comparisons.keys() == {k for k in expected if k[1] != BASE}
    return manifest, rows, comparisons


def delta(rows, field, fmt):
    differences = [r['metrics'][field]['candidate'] - r['metrics'][field]['reference'] for r in rows]
    mean, se = fmean(differences), stdev(differences) / sqrt(len(differences))
    count = f'{sum(d > 0 for d in differences)}/{len(rows)}'
    if fmt.endswith('%'):
        return f'{100 * mean:+.2f} ± {100 * se:.2f} 个百分点（{count}）'
    return f'{mean:+.2f} ± {se:.2f}（{count}）'


def final_decision(arm, seeds, rows):
    verdict = dict.fromkeys(RULES, True)
    verdict['扩种'] = len(seeds) == len(SEEDS)
    for level in LEVELS:
        current, base = ([rows[vr.MAIN, a, level, s] for s in seeds] for a in (arm, BASE))
        change = {name: average(current, name) - average(base, name) for name in METRICS}
        verdict['硬线'] &= all(all(r['hard'].values()) for r in current)
        verdict['赢家'] &= all(change[k] > 0 for k in ('winner_peak', 'payoff'))
        verdict['覆盖'] &= all(change[k] >= 0 for k in ('v4', 'coverage_2024', 'coverage_2025', 'top3_overlap'))
        verdict['回撤'] &= change['drawdown'] >= 0
        verdict['年度'] &= all(losses(current, y) <= losses(base, y) for y in ea.YEARS)
        if level == 'L1':
            verdict['年度'] &= change['2024'] >= 0
        else:
            verdict['目标'] &= average(current, 'winner_peak') >= .18 and average(current, 'payoff') >= 3.5
        stress, reference = [rows[vr.STRESS, a, level, 0] for a in (arm, BASE)]
        verdict['AUD7'] &= any(METRICS[k](stress) >= METRICS[k](reference) for k in ('v4', 'drawdown'))
    return verdict


def report(manifest, rows, pairs):
    windows = {a: SEEDS if manifest['fast'][a]['expanded'] else FAST for a in ARMS}
    groups = {}
    for arm, seeds in windows.items():
        size = len(seeds)
        for a, level in product((BASE, arm), LEVELS):
            groups[f'{a}／{size} 种子', level] = [rows[vr.MAIN, a, level, s] for s in seeds]
    decisions = {a: final_decision(a, seeds, rows) for a, seeds in windows.items()}
    accepted = [a for a in ARMS if all(decisions[a].values())]
    chosen = max(accepted, key=lambda a: (
        sum(METRICS['top3_overlap'](rows[vr.MAIN, a, level, s]) for level, s in product(LEVELS, windows[a])),
        average([rows[vr.MAIN, a, 'L2.8', s] for s in windows[a]], 'v4')), default=None)
    by_arm = {(a, level): [pairs[vr.MAIN, a, level, s] for s in seeds]
              for a, seeds in windows.items() for level in LEVELS}
    runs = []
    winners = []
    for (a, level), data in by_arm.items():
        cover = '／'.join(pair_cell(data, f'coverage_{y}', '.2f') for y in ea.YEARS)
        l1 = (f'，2024 年收益 {pair_cell(data, "2024", "+.2%")}，'
              f'亏损 {losses([rows[vr.MAIN, a, level, s] for s in windows[a]], "2024")}/{len(data)}'
              if level == 'L1' else '')
        runs.append(f'{a} {level} v4 {pair_cell(data, "v4", ".2f")}，配对差 {delta(data, "v4", ".2f")}，'
                    f'覆盖分 {cover}，回撤 {pair_cell(data, "drawdown", ".2%")}{l1}')
        over = '→'.join(str(sum(r['metrics']['top3_overlap'][side] for r in data))
                        for side in ('reference', 'candidate'))
        winners.append(f'{a} {level} 赢家收盘峰值仓位中位 {pair_cell(data, "winner_peak", ".2%")}，'
                       f'平均赢 {pair_cell(data, "mean_win", "+.2%")}，盈亏比 {pair_cell(data, "payoff", ".2f")}，'
                       f'前三赢家与公开段重合 {over}（共 {3 * len(data)} 笔）')
    verdict = f'{chosen} 进入最终封存队列' if chosen else 'WS1 两个取值均不进入最终封存，保留 L2.8 QO1/PF1 与 L1 S-a'
    lines = ['# WS1 · 入场日收盘证实加仓',
             '、'.join(runs) + '。',
             '、'.join(winners) + '。',
             verdict + '。']
    labels = list(dict.fromkeys(a for a, _ in groups))
    lines += ['## LK1 · 像不像他与神似标尺',
              table(['取值', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
                    likeness_lines(groups, labels)),
              '赢家仓位先按每粒种子统计已平盈利多头的收盘峰值仓位中位，再求种子均值。'
              'LK1 的盯市峰值包含价格漂移。硬线看主动部署，逐笔加仓后均核对至多 30%。'
              '前三赢家按净损益排序，持仓与同股公开段至少有一日交集才算重合。 ' + likeness.sources()]
    lines += ['## 快轨与扩种',
              table(['档位／取值', '首日收盘排队', '次开加仓'],
                    ([name, values['queued'], values['filled']] for name, values in manifest['preflight'].items())),
              f'种子 0 至 {manifest["preflight_end"]} 的六个短回放耗时 {manifest["preflight_seconds"]:.2f} 秒，'
              '计分和输入准备在此计时之外。L2.8 固定 PF1，L1 固定 S-a，全程使用 C-50。',
              table(['取值', '档位', '赢家仓位及盈亏比同升', '触发的退步轴',
                     '2024 亏损', '2025 亏损', '两年累计亏损', '扩至 11 种子'],
                    ([a, level, '是' if item['right_tail'] else '否',
                      '、'.join(FAST_FLAGS[k] for k, hit in item['flags'].items() if hit) or '无',
                      *(f'{losses([rows[vr.MAIN, a, level, seed] for seed in FAST], y)}/3' for y in ea.YEARS),
                      f'{item["cumulative_loss"]}/3', '是' if info['expanded'] else '否']
                     for a, info in manifest['fast'].items() for level, item in info['levels'].items())),
              table(['取值', '档位', '口径', '种子', '首日收盘排队', '首日证实次开成交', '后续日证实加仓'],
                    ([a, level, 'AUD7' if path == vr.STRESS else '主口径', seed,
                      r['activation']['queued'], r['activation']['filled'], r['later_adds']]
                     for (path, a, level, seed), r in rows.items() if seed == 0))]
    lines += ['## 配对分差、覆盖与归因',
              table(['档位', '取值', '指标', '底座 → 候选均值', '配对均差 ± 标准误（正差种子）'],
                    ([level, a, label, pair_cell(data, key, fmt), delta(data, key, fmt)]
                     for (a, level), data in by_arm.items() for key, label, fmt in FIELDS)),
              '回撤正差表示收窄。同种子通过冻结合同核对，再用两侧原值计算差分。'
              'R-idx 股票池含事后成分，合同只给选择期诊断，正式差分字段为空。种子共享同一段行情。 '
              '[逐种子合同结果](pairs.jsonl)']
    if any(len(seeds) > len(FAST) for seeds in windows.values()):
        lines += [table(['档位', '取值', '快轨指标', '底座 → 候选均值', '配对均差 ± 标准误（正差种子）'],
                        ([level, a, label, pair_cell(data[:3], key, fmt), delta(data[:3], key, fmt)]
                         for (a, level), data in by_arm.items() if len(data) > 3
                         for key, label, fmt in FIELDS if key in
                         ('v4', 'coverage_2024', 'coverage_2025', 'drawdown', '2024', 'winner_peak', 'payoff')))]
    lines += [table(['取值', '档位', '年份', '覆盖分', '收益分', '盈亏比分', '胜率分', '多空分'],
                    ([a, level, y, *(f'{average(group, k):.2f}' for k in (f'coverage_{y}', f'{y}_return',
                                                                        f'{y}_payoff', f'{y}_win')),
                      f'{average(group, "2025_short"):.2f}' if y == '2025' else '—']
                     for (a, level), group in groups.items() for y in ea.YEARS)),
              '2024 缺公开多空目标，2025 纯多时多空分为零。冻结 v4 胜率分用单侧规则。',
              table(['取值', '档位', '2024 亏损', '2025 亏损', '任一年亏损', '两年累计亏损', '硬线全过'],
                    ([a, level, *(f'{losses(g, y)}/{len(g)}' for y in ea.YEARS),
                      f'{sum(any(METRICS[y](r) < 0 for y in ea.YEARS) for r in g)}/{len(g)}',
                      f'{losses(g, "compound")}/{len(g)}', f'{sum(all(r["hard"].values()) for r in g)}/{len(g)}']
                     for (a, level), g in groups.items()))]
    lines += ['## 头部赢家',
              table(['档位', '取值', '种子 0 前三赢家（✓ 表示与公开段重合）', '前三占正利润均值'],
                    ([level, a, '、'.join(f'{t["code"]} {t["entry"]}{" ✓" if t["known_leg"] else ""}'
                                         for t in g[0]['taste']),
                      f'{fmean(r["top3_share"] for r in g):.2%}'] for (a, level), g in groups.items()))]
    lines += ['## AUD7 · 种子 0 成交日保护参考',
              table(['档位', '取值', '成交日保护退出', 'v4 主口径→保护', '保护相对同档底座',
                     '保护 24／25 覆盖分', '保护 24／25 年收益', '两年累计', '回撤'],
                    ([level, a, r['kf1_audit']['entry_stops'],
                      f'{METRICS["v4"](rows[vr.MAIN, a, level, 0]):.2f} → {METRICS["v4"](r):.2f}',
                      f'{METRICS["v4"](r) - METRICS["v4"](rows[vr.STRESS, BASE, level, 0]):+.2f}',
                      '／'.join(f'{METRICS[f"coverage_{y}"](r):.2f}' for y in ea.YEARS),
                      '／'.join(f'{METRICS[y](r):+.2%}' for y in ea.YEARS),
                      f'{METRICS["compound"](r):+.2%}', f'{METRICS["drawdown"](r):.2%}']
                     for (path, a, level, _), r in rows.items() if path == vr.STRESS)),
              '按 KF1、SL3 的 AUD7 实现，首仓触价后使用已知前日 Low。当日先后无法由日 K 还原时按先买后跌，'
              '前夜资金截单沿主口径。原始 AUD7 K-pre 历史 v4 为 L2.8 43.59、L1 34.81。 '
              '[AUD7](../aud7/AUDIT_CN.md) · [SL3](../sl3/REPORT_CN.md)',
              '## 入场日单笔尾部亏损',
              table(['种子数', '取值／档位', '口径', '首开数', 'P95', 'P99', '最差'],
                    ([n, arm, '收盘损失' if kind == 'close' else '全日 Low 暴露', values['n'],
                      *(f'{values[f]:.2%}' for f in ('p95', 'p99', 'max'))]
                     for n, stats in ((3, manifest['fast_tails']), (11, manifest['tails']))
                     for arm, risk in stats.items()
                     if n == 3 or any(len(w) == 11 for w in windows.values()) and (
                         arm.split('/')[0] == BASE or len(windows[arm.split('/')[0]]) == 11)
                     for kind, values in risk.items())),
              '每笔以首开成交价为基准，计入买卖费，正收益按零亏损计。全日 Low 可能发生在盘中首开之前。']
    lines += ['## 封存判定',
              table(['判据', *ARMS], ([meaning, *('通过' if decisions[a][key] else '未过' for a in ARMS)]
                                     for key, meaning in RULES.items()))]
    if chosen is None:
        w28, w1 = by_arm[ARMS[0], 'L2.8'], by_arm[ARMS[0], 'L1']
        larger = by_arm[ARMS[1], 'L1']
        lines += [
            f'W-d0 在 L2.8 的赢家仓位仅 {pair_cell(w28, "winner_peak", ".2%")}，距 18% 目标仍远。'
            f'L1 的盈亏比 {pair_cell(w1, "payoff", ".2f")}，前三赢家更常压中公开段，'
            f'但 2024 收益 {pair_cell(w1, "2024", "+.2%")}，回撤 {pair_cell(w1, "drawdown", ".2%")}。'
            '同样用 S-a 的 SL3 F-a 在 2024 有 9/11 粒亏损，W-d0 有 0/11。'
            '保留 C-50 化解了这一批亏损年，首日证实单独启用仍牺牲 L1 弱年收益。 [SL3](../sl3/REPORT_CN.md)',
            f'W-d0s 把所有首次证实的目标提高到 30%，L1 2024 收益 {pair_cell(larger, "2024", "+.2%")}，'
            '三个种子均亏损。仓位目标提高后可用资金与后续成交也随之改变，赢家仓位和盈亏比都下滑。',
        ]
    lines += ['[预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · [复算凭据](replay.json) · '
              '[账户](accounts.jsonl) · [账本](ledgers.jsonl.gz)']
    cache.write_json(OUT / 'decision.json', dict(chosen=chosen, final=decisions, seeds=windows))
    return '\n\n'.join(lines) + '\n'


def self_review(manifest, count):
    inputs = cache.read_json(OUT / 'inputs.json')
    shared = inputs['cache']
    verified = [f'- `{name}` `{sha}`' for name, sha in shared['sha256'].items()]
    resources = []
    for name, r in (('冻结分数网格', inputs['resources']), ('回放', manifest['resources']), ('复核', resource_use())):
        resources.append([name, f'{r["rss_mib"]:.1f}', f'{r["cgroup_peak_mib"]:.1f}', r['cpu.max'],
                          r['cpuset.cpus.effective'], r['memory.max'], r['memory.swap.max'], r['pids.max']])
    tests = []
    for suite in SUITES:
        log = (OUT / f'test-{suite}.log').read_text()
        ran = re.findall(r'^Ran (\d+) tests?', log, re.M)[-1]
        result = re.findall(r'^OK.*$', log, re.M)[-1]
        tests.append([suite, ran, result, f'[日志](test-{suite}.log)'])
    return '\n\n'.join([
        '# WS1 自审',
        '## 输入与留出',
        f'共享缓存只读，MANIFEST SHA-256 为 `{inputs["cache_manifest_sha256"]}`。文件哈希逐项一致，'
        f'索引日历最大日期为 {shared["max_date"]}，最后特征时点为 {shared["last_feature_asof"]}。'
        '矩阵按块只读映射，PF1 与 S-a 沿 SL3 冻结系数、参考秩和定宽，PF1 每日分数与原网格逐一相等。',
        '\n'.join(verified),
        '本轮未读取 2026 行情和台账标签。日 K 输入使用已截断面板，指数按既有无缓冲读法逐行读至 '
        '2025-12-31 的字节边界。在既有选择期守卫中读取已冻结标签，混期台账及原始整文件读取受守卫阻断。'
        '测试套件启用选择期文件读取审计，并测试未来缓存日期与混期台账拒绝路径。',
        '## 成交与独立复核',
        f'{count} 个账户逐个核对成交账本 SHA、日期和 LK1 刻度，逐个复算合同配对。底座主口径与 AUD7 的摘要'
        '和分数均逐档逐种子对上 SL3。所有已成交的首日证实加仓都在次开执行，严格核对 +1R、9EMA、入场日 Low、'
        'C-50 与主动部署上限。逐日检查前夜截止时点，所有账户的未知时点为零，2025 段内外与融资平账。',
        '## 资源与测试',
        table(['阶段', '峰值 RSS MiB', 'cgroup 峰值 MiB', 'CPU 配额／周期', 'CPU', '内存硬限 byte', '交换硬限', '任务上限'],
              resources),
        table(['测试', '执行数', '结果', '记录'], tests),
        '跳过项涉及混期数据或需额外子进程、线程的测试。输入准备修正了限额调用的递归绑定，'
        '并将原 PF1 网格文件加入既有选择期允许清单，以完成逐日比对。两次修正后均从只读校验重跑。'
        '合成测试为前夜挂单补齐了日开上限，复验实际首日排队、次开成交和 25%／30% 上限。 '
        '[输入凭据](inputs.json) · [回放凭据](replay.json) · [阶段日志](stage-status.log)',
    ]) + '\n'


if __name__ == '__main__':
    require_limits()
    meta, rows, pairs = read()
    (OUT / 'REPORT_CN.md').write_text(report(meta, rows, pairs), encoding='utf-8')
    (OUT / 'SELF_REVIEW_CN.md').write_text(self_review(meta, len(rows)), encoding='utf-8')
