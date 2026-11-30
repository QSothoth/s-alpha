"""Render the AR3 report from its locked selection-period accounts."""
from math import fsum, prod
from statistics import fmean

from . import ar1, ar2, ar3, ar3_shorts, fz3, replay
from .ar1_report import STAGES
from .gt1_report import likeness_table, table
from .guard import install_guard, preflight_check, read_json, sha256

ARMS = ar3_shorts.ARMS
LEVELS = tuple(ar2.BASES)


def profit_share(rows, archive, cutoff):
    fractions = []
    for seed, row in rows.items():
        months = row['sleeve']['monthly']
        pnl = fsum(months[m]['pnl'] for m in months if '2025-01' <= m <= cutoff)
        returns = archive[seed]['periods']['returns']['month']
        initial = prod(1+r for month, r in returns.items() if month < '2025-01')
        ending = prod(1+r for month, r in returns.items() if month <= cutoff)
        prior_short = fsum(months[m]['pnl'] for m in months if m < '2025-01')
        profit = ending-initial+pnl
        assert initial+prior_short > 0
        if profit > 0:
            fractions.append(pnl/profit)
    return fmean(fractions) if fractions else None


def report(out):
    frozen = ar1.load_inputs()
    path = ar1.FZ4/'pooled.json'
    archived = {
        'L2.8': fz3.pinned_json(path, frozen['replay_evidence'][str(path)])['cases'][ar1.M]['accounts'],
        'L1': fz3.pinned_json(ar2.ar1b.OUT/'pooled.json', ar2.AR1B_SHA['pooled'])['rows'],
    }
    pre = read_json(out/'preflight.json')
    fast = {stage: read_json(out/f'fast-{stage}.json') for stage in STAGES}
    decisions = read_json(out/'fast-decision.json')
    assert decisions == ar3.decide(fast, {level: ARMS for level in LEVELS})
    full = read_json(out/'full-decision.json')
    expanded = full.get('expanded', True)
    promoted = [f'{level} {arm}' for level in LEVELS for arm, d in full.get(level, {}).items() if d['passed']]
    groups, gates, pairs, profits, limits = [], [], [], [], []
    first, second = [], []
    pooled = fast['pooled']['levels']

    for level in LEVELS:
        account = pooled[level]
        groups.append(list(account['bases'].values()))
        for arm in ARMS:
            rows = account['cases'][arm]
            groups.append([r['combined'] for r in rows.values()])
            stats = decisions[level][arm]['stages']
            first.append(f'{level} {arm} ' + '／'.join(f'{stats[s]["independent"]:+.3%}' for s in ar1.MAIN))
            short_score = fmean(r['combined']['score']['annual']['2025']['parts']['short']['score'] for r in rows.values())
            tail = stats['pooled']['paired']['v4']
            second.append(f'{level} {arm} {tail["delta"]:+.2f}／0→{short_score:.2f}')
            failed = [key for key, ok in decisions[level][arm]['checks'].items() if not ok]
            reasons = {}
            for stage in STAGES:
                reasons.update({f'{stage}_{k}': f'{STAGES[stage]} {name}' for k, name in (
                    ('independent', '独立空头盈利'), ('combined_return', '合账收益'),
                    ('combined_drawdown', '合账回撤'), ('execution', '执行上限'), ('v4', 'v4'))})
            gates.append((level, arm, '、'.join(reasons[k] for k in failed) or '通过'))
            for stage, label in STAGES.items():
                s = stats[stage]
                v4, ret, dd = (s['paired'][k] for k in ('v4', 'compound', 'drawdown'))
                se = '—' if v4['se'] is None else f'{v4["se"]:.2f}'
                pairs.append((level, arm, label, s['n'], f'{s["independent"]:+.3%}', f'{s["attached"]:+.3%}',
                              s['loss_seeds'], f'{v4["reference"]:.2f}→{v4["candidate"]:.2f}',
                              f'{v4["delta"]:+.2f} ± {se}', f'{ret["delta"]*100:+.2f}', f'{dd["delta"]*100:+.2f}'))
            actual = fmean(r['combined']['likeness']['2025/short_share'] for r in rows.values())
            target = next(iter(rows.values()))['combined']['score']['annual']['2025']['parts']['short']['target']
            fmt = lambda n: '—' if n is None else f'{n:+.3%}'
            profits.append((level, arm, f'{actual:.3%}', f'{target:.3%}',
                            *(fmt(profit_share(rows, archived[level], m)) for m in ('2025-11', '2025-12'))))
            records = [r[book] for data in fast.values() for r in data['levels'][level]['cases'][arm].values()
                       for book in ('sleeve', 'independent')]
            limits.append((level, arm, max(r['longest'] for r in records), max(r['holdings_peak'] for r in records),
                           f'{max(r["gross_peak"] for r in records):.2%}',
                           f'{max(r["count"]/r["long_count"] for r in records):.2%}'))
            for r in records:
                assert abs(fsum(m['pnl'] for m in r['monthly'].values())-r['pnl']) < 1e-9
            assert pre['arms'][arm]['fills'][level] == rows['0']['sleeve']['count']

    for group in groups:
        for row in group:
            row['likeness_scale'] = replay.likeness_scale(row)
    labels = tuple(f'{level} 底座 / SH-a / SH-b / SH-c' for level in LEVELS)
    months = pre['arms'][ARMS[0]]['monthly']
    monthly_rows = []
    for month in months:
        raw = ' / '.join(str(pre['arms'][arm]['monthly'][month]) for arm in ARMS)
        entries = [fmean(r['sleeve']['monthly'][month].get('fills', 0) for r in pooled[level]['cases'][arm].values())
                   for level in LEVELS for arm in ARMS]
        pnls = [' / '.join(f'{fmean(r[k]["monthly"][month]["pnl"] for r in pooled[level]["cases"][arm].values()):+.3%}'
                           for arm in ARMS)
                for level in LEVELS for k in ('independent', 'sleeve')]
        monthly_rows.append((month, raw, ' / '.join(f'{n:.2f}' for n in entries[:3]),
                             ' / '.join(f'{n:.2f}' for n in entries[3:]), *pnls))

    funnel = pre['funnel']
    preflight_wall = read_json(out/'preflight-job/job-result.json')['elapsed_s']
    result = ('转正候选为 ' + '、'.join(promoted)) if promoted else '本轮无候选转正'
    lines = [
        '# AR3 · 首破 50EMA 后首次反抽做空', '',
        '独立空头净盈亏按合并、24→25、25→24 排列，' + '，'.join(first) + '。',
        '合并 Δv4 与 2025 多空分变化依次为 ' + '，'.join(second) + '。',
        result + ('，快轨候选已按原门槛复判。' if expanded else '，六个组合均止于快轨，未扩到 11 种子，也未纳入 FZ5。'), '',
        '## LK1 与神似标尺', '',
        likeness_table(groups, labels), '',
        '各列是合并期同配对种子均值。L2.8 底座为 McInt65_Cuw50，L1 底座为 U-nb-L1。'
        'LK1 持有期统计多单，2025 参照来自 7 笔公开交易。赢家峰值仓位按多头赢家计算。', '',
        '## 空头利润占比与首开占比', '',
        table(('档位', '候选', '2025 首开空头占比', 'v4 计分目标',
               '2025 年 1–11 月空头利润占比', '2025 全年空头利润占比'), profits), '',
        'Martin 自述 2025 年前 11 个月约三成利润来自空头，全年约 10%–15%。'
        '上表按种子取合账利润为正的空头利润占比，分母用同窗合账净利润。'
        'v4 目标来自 2025 选择期台账的首开占比。 [空头原话](/opt/opend-us-options/.claude/worktrees/gap-review/studies/martin_luk/notes/RULES_CN.md:19)', '',
        '## 配对与门槛', '',
        table(('档位', '候选', '口径', '种子', '独立空头净盈亏', '叠加空头净盈亏', '独立亏损种子',
               'v4 底座→合账', 'Δv4 ± SE', '合账收益差 pp', '合账回撤差 pp'), pairs), '',
        '合账回撤差为正表示回撤变浅。多头原曲线和账本与归档逐种子匹配。'
        '股票池含事后成分，冻结合同将配对列为选择期诊断。'
        '压力测试沿用冻结底座种子 0。 [预登记](PREREG_CN.md) · [判定原值](fast-decision.json)', '',
        table(('档位', '候选', '快轨未过条件'), gates), '',
        table(('档位', '候选', '空头最长持有日', '同时持仓峰值', '收盘空头毛敞口峰值',
               '空头对多头首开比峰值'), limits), '',
        '执行表包括两个子账与全部口径。开仓金额通过 25% 的下单检查，收盘盯市后六个组合均触及超限。'
        '最长持有、笔数比例和同时持仓均在预算内。借券按年化 3% 计，已计卖出与回补费用。实际可借数量和费率缺数据。', '',
        '## 信号漏斗与逐月盈亏', '',
        table(('信号年', '首破后的首次反抽', '三条均线条件通过', '65M 和信号日高低点合格',
               '合格池中周线通过', '合格池中 IWM 相对弱'), [
            (year, *(row[k] for k in ('first_rebound', 'falling_emas', 'liquid', 'weekly', 'iwm_weaker')))
            for year, row in funnel.items()]), '',
        f'预检核对成交与分布用时 {pre["seconds"]:.2f} 秒，含输入校验和冷启动的包装器作业用时 {preflight_wall:.2f} 秒。'
        'SH-a 的 5 个信号全在 2024 年 12 月。SH-b 在 2025 年只有 4 月的一个信号，挂单未成交。'
        'SH-c 放宽指数 50EMA 条件后，2025 跨年折转为小幅盈利，反向折净亏约 0.82%。'
        '按冻结规则，完整形态没有覆盖需要补分的 2025，放宽条件也没有同时保住两折净盈利。', '',
        '逐月盈亏为当月末空头盯市盈亏减去上月末，除以折初权益。'
        '各单元格按 SH-a、SH-b、SH-c 排列。信号按出信号月份数，成交按执行月份数。', '',
        table(('月份', '预检信号数', 'L2.8 成交数', 'L1 成交数', 'L2.8 独立', 'L2.8 叠加',
               'L1 独立', 'L1 叠加'), monthly_rows), '',
        '[信号预检](preflight.json) · [合并账目](fast-pooled.json) · [24→25](fast-cross-forward.json) · '
        '[25→24](fast-cross-reverse-warm.json) · [AUD7](fast-aud7.json) · [次开](fast-next-open.json) · [自审](SELF_REVIEW_CN.md)',
    ]
    return '\n'.join(lines)+'\n'


def main():
    out = ar3.OUT
    preflight_check(out, (out,))
    guard = install_guard(out, (out,), ())
    if sha256(out/'PREREG_CN.md') != ar3.PREREG_SHA:
        raise ValueError('AR3 preregistration changed')
    content = report(out)
    assert not guard.denied
    (out/'REPORT_CN.md').write_text(content, encoding='utf-8')


if __name__ == '__main__':
    main()
