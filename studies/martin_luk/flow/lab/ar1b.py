"""Confirm AR1's unchanged U-nb-L1 recipe on all eleven selection seeds."""
import argparse
from dataclasses import asdict
import os
from shutil import disk_usage
from statistics import fmean

from . import ar1, cache, fz2, fz3, replay
from .ar1_report import STAGES
from .gt1 import METRICS, pair, paired_stats
from .gt1_report import likeness_table, table, taste_table
from .guard import JOBS, check_dates, install_guard, preflight_check, read_json
from .report import finalize_parity, write_text
from .sl6 import coverage
from .verify_parity import run_parity

OUT = JOBS / 'ar1b'
NAME, BASE = 'U-nb-L1', 'Sa_C50'
AR1_SHA = {
    'pooled': '3cd0bfe4210147f4c1992766950b4d6469402db23ae9bd693ada5c20cf271ed4',
    'cross-forward': 'd0c0c822f07e4ff840023732edfaed05fc395f35892979a800c957465fbb7ec9',
    'cross-reverse-warm': 'b58d0686e89c9a253d1e111040aeb2d43af92167245a50b2b78af3e9bf99329a',
    'aud7': '86bb3131d689ab492485f40348bf742ddeb7e873989c598fc993c136d7acd6ff',
    'next-open': '3a597dfacd0fa6aca0c97aa36a69cfa2ce1660e5509e13d3b6f6f0b02414d818',
}
LOSS_LIMITS = {'cross-forward': 3, 'cross-reverse-warm': 8}
PARITY = {'V3': 104, 'V4': 30}


def loss_years(rows):
    negative = [{year for year, annual in row['summary']['annual'].items() if annual['return_'] < 0}
                for row in rows]
    return {year: sum(year in years for years in negative) for year in ('2024', '2025')
            if year in rows[0]['summary']['annual']} | {'any': sum(map(bool, negative))}


def run_stage(runner, frozen, stage):
    base_specs, recipes, archive = ar1.stage_inputs(runner, frozen, stage)
    recipe = recipes[NAME]
    saved = fz3.pinned_json(ar1.OUT / f'fast-{stage}.json', AR1_SHA[stage])
    if saved['guard_denied'] or replay.digest(asdict(recipe)) != replay.digest(saved['specs'][NAME]):
        raise ValueError(f'AR1 recipe or guard differs: {stage}')

    seeds = tuple(map(str, range(11))) if stage in ar1.MAIN else ('0',)
    controls = {seed: archive[BASE][seed] for seed in seeds}
    prior = saved['rows'][NAME]
    if stage in ar1.MAIN:
        replayed = ar1.evaluate(runner, base_specs[BASE], 0)[0]
        exact = fz2.seed_zero(replayed, controls['0'])
        rows = {}
        for seed in seeds:
            rows[seed] = ar1.evaluate(runner, recipe, int(seed))[0]
            if seed in prior:
                fz2.seed_zero(rows[seed], prior[seed])
    else:
        exact = fz2.seed_zero(saved['controls'][BASE]['0'], controls['0'])
        rows = prior

    for seed in seeds:
        for row, spec in ((rows[seed], recipe), (controls[seed], base_specs[BASE])):
            check_dates(row['manifest']['period'])
            if (row['name'], row['model'], row['fold'], row['leverage'], row['seed']) != (
                    spec.name, spec.model, spec.fold, 'L1', int(seed)):
                raise ValueError(f'Account identity differs: {stage} / {spec.name} / {seed}')
    pairs = {seed: pair(rows[seed], controls[seed]) for seed in seeds}
    if any(metric['kind'] != 'diagnostic' or len(metric['reasons']) != 2
           or not all('fed hindsight' in reason for reason in metric['reasons'])
           for matched in pairs.values() for metric in matched.values()):
        raise ValueError(f'Unexpected comparison contract: {stage}')
    losses = [loss_years(list(group.values())) for group in (rows, controls)]
    if stage in LOSS_LIMITS and losses[1]['any'] != LOSS_LIMITS[stage]:
        raise ValueError(f'FZ4 published loss count differs: {stage}')
    available = disk_usage(OUT).free / 1024**3
    if runner.guard.denied or available < 3:
        raise ValueError(f'Guard or disk floor failed: {stage}')
    print(f'{stage}: seed 0 summary difference = {exact["summary_max_delta"]}, free = {available:.3f} GiB', flush=True)
    return dict(stage=stage, spec=asdict(recipe), seeds=seeds, rows=rows, controls=controls,
                pairs=pairs, stats=paired_stats(pairs.values()), losses=losses, base_seed_zero=exact,
                baseline_source=str(ar1.FZ4 / f'{stage}.json'), ar1_source_sha256=AR1_SHA[stage],
                guard_denied=runner.guard.denied, free_gib=available)


def confirm(frozen):
    runner = ar1.start_runner(OUT, frozen)
    for stage in fz2.STAGES:
        cache.write_json(OUT / f'{stage}.json', run_stage(runner, frozen, stage))


def paired_cell(stat, n, scale):
    se = f' ± {stat["se"] * scale:.2f}' if stat['se'] is not None else ''
    return f'{stat["delta"] * scale:+.2f}{se}，{stat["positive"]}/{n}'


def render(frozen):
    preflight_check(OUT, (OUT,))
    guard = install_guard(frozen['selection_inputs']['snapshot'], (OUT,), ())
    data = {stage: read_json(OUT / f'{stage}.json') for stage in STAGES}
    parity = read_json(OUT / 'parity/account-checks.json')
    fast = read_json(OUT / 'test-fast/test-fast.json')
    if (parity['matched'] != PARITY or parity['expected'] != PARITY or parity['frozen_files_verified'] != 350
            or parity['guards_denied'] or not fast['success'] or any(d['guard_denied'] for d in data.values())):
        raise ValueError('Verification is incomplete')
    pooled = data['pooled']
    pooled_v4 = pooled['stats']['v4']
    checks = {stage: data[stage]['losses'][0]['any'] < limit for stage, limit in LOSS_LIMITS.items()}
    checks.update({stage: data[stage]['stats']['v4']['delta'] >= -1 for stage in ('pooled', *ar1.STRESS)})
    hard_lines = all(row['ar1_hard_lines'] for row in pooled['rows'].values())
    passed = all(checks.values())
    cache.write_json(OUT / 'decision.json', dict(checks=checks, passed=passed, ar1_hard_lines=hard_lines))
    groups = [list(pooled[key].values()) for key in ('rows', 'controls')]
    labels = [NAME, BASE]

    def delta_row(stage, d):
        n = len(d['seeds'])
        v4, drawdown, ret = (d['stats'][key] for key in METRICS)
        losses = ' / '.join(f'{loss["any"]}/{n}' for loss in d['losses'])
        return (STAGES[stage], n, f'{v4["candidate"]:.2f} / {v4["reference"]:.2f}',
                paired_cell(v4, n, 1), f'{ret["candidate"]:+.2%} / {ret["reference"]:+.2%}',
                paired_cell(ret, n, 100), f'{drawdown["candidate"]:.2%} / {drawdown["reference"]:.2%}',
                paired_cell(drawdown, n, 100), losses)

    forward, reverse = (data[s]['losses'] for s in LOSS_LIMITS)
    gates = {'pooled': 'Δv4 ≥ −1 分', **{s: 'Δv4 ≥ −1 分' for s in ar1.STRESS},
             **{s: f'亏损年种子数 < {limit}/11' for s, limit in LOSS_LIMITS.items()}}
    write_text(OUT, 'REPORT_CN.md', [
        '# AR1b · U-nb-L1 十一种子确认', '',
        f'合并 11 种子，{NAME} 对 {BASE} 的配对 Δv4 为 {pooled_v4["delta"]:+.2f} ± '
        f'{pooled_v4["se"]:.2f} 分，{pooled_v4["positive"]}/11 个种子录得正差。',
        f'跨年亏损年种子数为 24→25 {forward[0]["any"]}/11 对 {forward[1]["any"]}/11，'
        f'25→24 {reverse[0]["any"]}/11 对 {reverse[1]["any"]}/11。',
        f"{NAME} 在 AR1b {'达到' if passed else '未达到'}转正门槛。", '',
        '## LK1 与神似标尺', '', likeness_table(groups, labels), '',
        '2025 年公开持有期参照为 7 笔。单票仓位与毛敞口按收盘盯市，含价格漂移。', '',
        taste_table(labels, groups), '',
        '## 配对结果', '',
        table(('口径', '种子', 'v4 候选 / 底座', 'Δv4 分 ± SE，正向', '收益 候选 / 底座',
               'Δ收益百分点 ± SE，正向', '回撤 候选 / 底座', 'Δ回撤百分点 ± SE，正向',
               '任一亏损年 候选 / 底座'),
              [delta_row(stage, d) for stage, d in data.items()]), '',
        '正向计严格大于零的配对差。收益按每个账户的期末权益计算，回撤差为正表示回撤改善。'
        '合并亏损种子按两年中任一年净收益为负计。AUD7 和次开沿用 AR1 种子 0，单种子不估标准误。', '',
        table(('口径', '锁定门槛', '结果'), [(STAGES[s], gates[s], '通过' if ok else '未通过')
                                          for s, ok in checks.items()]), '',
        f"AR1 合并行为硬线在 11 种子中{'全部通过' if hard_lines else '有未通过项'}。"
        f'28 段覆盖分为 {fmean(map(coverage, groups[0])):.2f} 对 {fmean(map(coverage, groups[1])):.2f}。'
        '覆盖分用于复刻诊断，转正以本轮五项门槛为准。', '',
        'U-nb-L1 沿用 AR1 的 U-nb 排序与流动性资格、Sa_C50 的 L1 执行。三种口径均按种子配对，'
        '跨年仅用训练年冻结矩阵，从空仓与 1.0 NAV 开始。合并及双向跨年的底座均直接引用 FZ4，'
        '种子 0 重放的摘要最大差值均为 0，账本与掩码指纹均一致。'
        ' [FZ4 归档](../fz4/PACKAGE_CN.md) · [AR1 执行配置](../ar1/PREREG_CN.md)', '',
        '固定股票池含事后成分。合同分类为选择期诊断，AR1b 转正只按本轮门槛判定。', '',
        f'归档一致性 134/134，冻结文件 350/350，lab fast 通过 {fast["tests"]} 项（跳过 {fast["skipped"]} 项）。'
        ' [归档核验](parity/account-checks.json) · [快速回归](test-fast/test-fast.json)', '',
        '[合并](pooled.json) · [24→25](cross-forward.json) · [25→24](cross-reverse-warm.json) · '
        '[AUD7](aud7.json) · [次开](next-open.json) · [判定](decision.json) · [自审](SELF_REVIEW_CN.md)',
    ])
    if guard.denied or disk_usage(OUT).free < 3 * 1024**3:
        raise ValueError('Report guard or disk check failed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('confirm', 'verify-parity', 'report'))
    phase = parser.parse_args().phase
    if 'RFLOW_LAB_OPEN_LOG' not in os.environ:
        parser.error('File-open auditing is required')
    frozen = ar1.load_inputs()
    if phase == 'confirm':
        confirm(frozen)
    elif phase == 'verify-parity':
        out = OUT / 'parity'
        result = run_parity(out)
        if (result['matched'] != result['expected'] or result['frozen_files_verified'] != 350
                or result['guards_denied'] or result['disk_after_gib'] < 3):
            raise ValueError('Frozen account parity failed')
        finalize_parity(out, result)
    else:
        render(frozen)


if __name__ == '__main__':
    main()
