"""Summarize matched seeds and publish the KN1 evidence."""
from collections import defaultdict
import json
from math import sqrt
from statistics import fmean, stdev

from .lists import ARMS, OUT, fit
from .review import render as render_review, show, table
from .run import BASELINES, LEVELS, ROOT, comparison, dn, jsonl

FOLDS = ('pooled', '2024', '2025')
GROUPS = (*BASELINES, *ARMS)
VIEWS = {'pooled': '2024–25 合并', '2024': '2025 → 2024', '2025': '2024 → 2025'}


def average(rows, field):
    values = [r[field] for r in rows if r[field] is not None]
    return fmean(values) if values else None


def pair_summary(pairs):
    assert len(pairs) == len(dn.SEEDS)
    result = {}
    for metric in pairs[0]:
        records = [pair[metric] for pair in pairs]
        differences = [r['delta'] for r in records]
        if all(v is not None for v in differences):
            result[metric] = dict(delta=fmean(differences),
                                  se=stdev(differences) / sqrt(len(differences)),
                                  positive=sum(d > 0 for d in differences))
        else:
            assert all(v is None for v in differences)
            result[metric] = dict(delta=None, reasons=records[0]['reasons'])
    return result


def aggregate(rows):
    measures = [r['summary'] for r in rows]
    result = {k: average(measures, k) for k in ('v4', 'compound', 'drawdown', 'money_share',
               'segment_days', 'weight_days', 'half', 'worst_month', 'drift_days')}
    candidate = rows[0]['arm'] in ARMS
    annual, pnl = {}, {}
    for year in measures[0]['annual']:
        yearly = [r['annual'][year] for r in measures]
        parts = [r['parts'] for r in yearly]
        annual[year] = dict(**{k: average(yearly, k) for k in ('v4', 'return_', 'entries', 'win')},
                            parts={k: average(parts, k) for k in parts[0]},
                            peak=max(r['peak'] for r in yearly),
                            win_breaches=sum(r['win'] is None or r['win'] > .35 for r in yearly),
                            low_count=sum(r['entries'] < 52 for r in yearly))
        if candidate:
            annual[year]['top3'] = fmean(r['measures']['concentration'][year] for r in rows)
    if candidate:
        for year in rows[0]['measures']['pnl']:
            pnl[year] = {label: {metric: fmean(r['measures']['pnl'][year][label][metric] for r in rows)
                                 for metric in ('trades', 'gains', 'losses', 'net')}
                         for label in ('known', 'other', 'short')}
        for key in ('timely', 'timely_weight'):
            result[key] = fmean(r['measures'][key] for r in rows)
        result['marked_pnl'] = {label: fmean(r['measures']['attribution'].get(label, 0.) for r in rows)
                                for label in ('long_in_segment', 'long_outside')}
    worst = min(measures, key=lambda r: r['worst_month'])
    return dict(result, annual=annual, pnl=pnl,
                max_daily=max(r['max_daily'] for r in measures),
                max_close_weight=max(r['max_close_weight'] for r in measures),
                loss_count=sum(r['compound'] < 0 for r in measures),
                min_month=[worst['worst_month_date'], measures.index(worst), worst['worst_month']],
                pnl_reconcile=dict(margin=fmean(r['measures']['attribution']['unassigned_margin'] for r in rows),
                                   end_fees=fmean(r['measures']['end_fees'] for r in rows)) if candidate else None)


def collect():
    rows, seals = {}, {}
    for fold in FOLDS:
        found = list(jsonl(OUT / f'accounts-{fold}.jsonl'))
        seal = json.loads((OUT / f'manifest-{fold}.json').read_text())
        assert len(found) == len(GROUPS) * len(dn.SEEDS) * len(LEVELS)
        for row in found:
            key = row['fold'], row['leverage'], row['arm'], row['seed']
            assert row['fold'] == fold and key not in rows
            assert row['mask_sha256'] == seal['mask_sha256'][str(row['seed'])]
            assert row['manifest']['period'] == seal['period']
            rows[key] = row
        seals[fold] = seal
        assert all(seal[field] == seals['pooled'][field] for field in ('mask_sha256', 'pins', 'inputs'))
    groups, pairs = {}, {}
    for fold in FOLDS:
        for lev in LEVELS:
            for arm in GROUPS:
                key = f'{fold}/{lev}/{arm}'
                records = [rows[fold, lev, arm, seed] for seed in dn.SEEDS]
                groups[key] = aggregate(records)
                if arm not in ARMS:
                    continue
                for base in BASELINES:
                    runs = [comparison(r, rows[fold, lev, base, r['seed']]) for r in records]
                    assert runs == [r['pairs'][base] for r in records]
                    pairs[f'{key}/{base}'] = pair_summary(runs)
            for arm, base in (('K10', 'L10'), ('K20', 'K10')):
                pairs[f'{fold}/{lev}/{arm}/{base}'] = pair_summary([
                    comparison(rows[fold, lev, arm, seed], rows[fold, lev, base, seed]) for seed in dn.SEEDS])

    counts = defaultdict(list)
    for row in jsonl(OUT / 'watchlists.jsonl.gz', compressed=True):
        for arm, members in row['lists'].items():
            counts[f"{row['fold']}/{arm}"].append(len(members))
    by_list = {k: dict(mean=fmean(v), max=max(v), empty=v.count(0)) for k, v in counts.items()}
    for lev, expected in (('L2.8', (45.24, 42.03)), ('L1', (39.31, 38.37))):
        assert tuple(round(groups[f'pooled/{lev}/{arm}']['v4'], 2) for arm in BASELINES) == expected
    replayed = [r for r in rows.values() if 'measures' in r]
    assert len(replayed) == 288
    return dict(groups=groups, pairs=pairs, lists=by_list, manifests=seals, accounts=len(rows),
                cash_error=max(r['measures']['cash_error'] for r in replayed))


def pp(value):
    return '—' if value is None else f'{value*100:+.2f}pp'


def render(data):
    groups, pairs = data['groups'], data['pairs']
    k = groups['pooled/L2.8/K10']
    r, d = (groups[f'pooled/L2.8/{arm}'] for arm in BASELINES)
    delta = pairs['pooled/L2.8/K10/R05']
    reverse, forward = (groups[f'{year}/L2.8/K10'] for year in ('2024', '2025'))
    forward_base = groups['2025/L2.8/R05']
    reverse_base = groups['2024/L2.8/R05']
    lines = ['# KN1 · PF1 偏好名单接 R05 全池账户', '',
             f"K10 合并样本内 L2.8 为 **{k['v4']:.2f} 分、两年 {k['compound']:+.2%}、回撤 {k['drawdown']:.2%}**，"
             f"相对 R05 分差 {delta['v4']['delta']:+.2f}，收益差 {pp(delta['compound']['delta'])}，"
             f"回撤深度差 {pp(-delta['drawdown']['delta'])}，DK2-a 的三个原值为 "
             f"{d['v4']:.2f}、{d['compound']:+.2%}、{d['drawdown']:.2%}。",
             f"钱在 Martin 公开主升段上的比例为 **{k['money_share']:.2%}**，较 R05 的 "
             f"{r['money_share']:.2%} 变化 {pp(delta['money_share']['delta'])}，DK2-a 原值 {d['money_share']:.2%}。",
             f"跨年 K10 的 L2.8 读数为 2024 拟合评 2025 **{forward['v4']:.2f} 分、{forward['compound']:+.2%}**"
             f"（R05 {forward_base['v4']:.2f} 分、{forward_base['compound']:+.2%}），"
             f"2025 拟合评 2024 **{reverse['v4']:.2f} 分、{reverse['compound']:+.2%}**"
             f"（R05 {reverse_base['v4']:.2f} 分、{reverse_base['compound']:+.2%}）。", '',
             '## 账户结果', '',
             '每行 11 个同股日掩码种子。回撤、最差月、段内资金占比逐账户计算后等权。'
             '段内资金占比为段首至峰日收盘多头权重日除以全部多头权重日，分母覆盖整个评估期。'
             '半段取冻结 v4 的有效捕获至少 50%。合并分母为 28 段，2024 和 2025 各为 9、19 段。', '']
    rows = []
    for fold in FOLDS:
        for lev in LEVELS:
            for arm in GROUPS:
                g = groups[f'{fold}/{lev}/{arm}']
                when, seed, worst = g['min_month']
                rows.append([VIEWS[fold], lev, arm, show(g['v4']), show(g['compound'], '+.2%'),
                             show(g['drawdown'], '.2%'), show(g['worst_month'], '.2%'),
                             f'{when} / {seed} / {worst:.2%}', show(g['money_share'], '.2%'),
                             show(g['half']), show(g['segment_days']), show(g['weight_days']),
                             f"{g['loss_count']}/11"])
    lines += table(('区间', '杠杆', '方案', 'v4', '净收益', '最大回撤', '各账户最差月均值',
                    '最低单月 / 种子 / 收益', '段内资金', '半段数', '段内权重日', '多头总权重日',
                    '亏损种子'), rows)

    lines += ['', '## 配对比较', '',
              'R05 的对照沿同一执行时点。DK2-a 的 manifest 缺少 R05 的收盘证实、次开加仓路径，'
              '合同返回两边原值和空分差。K10−L10 量显式阶段块，K20−K10 量名单宽度。'
              'SE 是同种子差的标准误，种子复用同一市场历史。', '']
    rows = []
    for key, metrics in pairs.items():
        fold, lev, arm, base = key.split('/')
        result = metrics['v4']
        diff = result['delta']
        if diff is None:
            a, b = [groups[f'{fold}/{lev}/{k}']['v4'] for k in (arm, base)]
            row = [f'{a:.2f} / {b:.2f}（诊断）', '—', '—', '—', '—', '—']
        else:
            row = [f'{diff:+.2f}' + ('（噪声内）' if abs(diff) < 3 else ''), show(result['se']),
                   f"{result['positive']}/11", pp(metrics['compound']['delta']),
                   pp(-metrics['drawdown']['delta']), pp(metrics['money_share']['delta'])]
        rows.append([VIEWS[fold], lev, f'{arm} − {base}', *row])
    lines += table(('区间', '杠杆', '配对', 'v4 差或双方原值', 'SE', '正差', '收益差',
                    '回撤深度差', '段内资金占比差'), rows)

    lines += ['', '## 年度分项与行为', '',
              '2024 多空项缺少公开目标，冻结 v4 排除该项。'
              '年度胜率按首开年份分组，以已平仓笔为分母。持仓峰值取 11 个账户中最高值。'
              '胜率 >35% 或年开仓 <52 的种子按各年列出，配置对首仓及加仓实行 30% 单票上限。'
              '表内单票最高收盘权重包含随行情产生的漂移。', '']
    score_rows, behavior_rows = [], []
    for key, g in groups.items():
        fold, lev, arm = key.split('/')
        for year, a in g['annual'].items():
            label = [VIEWS[fold], lev, arm, year]
            score_rows.append([*label, show(a['v4']), *(show(a['parts'][k])
                               for k in ('return', 'coverage', 'payoff', 'short'))])
            behavior_rows.append([*label, show(a['return_'], '+.2%'), show(a['entries'], '.1f'), show(a['win'], '.2%'),
                                  show(a['parts']['win']), a['peak'], g['max_daily'],
                                  show(g['max_close_weight'], '.1%'), a['win_breaches'], a['low_count']])
    lines += table(('区间', '杠杆', '方案', '年份', '年度 v4', '收益分', '覆盖分', '盈亏比分', '多空分'),
                   score_rows) + ['']
    lines += table(('区间', '杠杆', '方案', '年份', '年度收益', '首开数', '实际胜率', 'v4 胜率分', '持仓峰值',
                    '全期单日开仓峰值', '全期单票最高收盘权重', '超胜率线', '低于笔数线'), behavior_rows)

    lines += ['', '## 名单内已知票与其他票的盈亏', '',
              '已知票沿 PF1，由公开段与选择期公开多头台账按完整代码核对，分组仅用于归因。'
              '逐笔净盈亏含成交费和期末估值退出费，按首开年份归属，以整个账户期初权益为单位。'
              '空头与融资单列。组合净收益以账户真实日净值计，期末估值退出费加回后与逐日归因对齐。', '']
    rows = []
    for key, g in groups.items():
        fold, lev, arm = key.split('/')
        for year, pnl in g['pnl'].items():
            known, other, short = (pnl[k] for k in ('known', 'other', 'short'))
            totals = g['pnl_reconcile'] if year in (fold, 'total') else {}
            rows.append([VIEWS[fold], lev, arm, year,
                         *(show(p['trades'], '.1f') if k == 'trades' else show(p[k], '+.2%')
                           for p in (known, other) for k in ('trades', 'gains', 'losses', 'net')),
                         show(short['net'], '+.2%'), show(totals.get('margin'), '+.2%'),
                         show(totals.get('end_fees'), '+.2%'), show(g['annual'].get(year, {}).get('top3'), '.2%')])
    lines += table(('区间', '杠杆', '方案', '首开年', '已知笔数', '已知盈利', '已知亏损', '已知净利',
                    '其他笔数', '其他盈利', '其他亏损', '其他净利', '空头净利', '融资', '估值费加回',
                    '前三笔占总正利润'), rows)

    lines += ['', '## 从名单到段内持仓', '',
              'PF1 的及时名单、限宽可成交与前四沿原上游口径，及时窗为段首至交易日索引中点。'
              '实际及时成交沿 EX10b，以入场价至段峰仍有至少半段对数涨幅为准。'
              '达到权重指及时成交且段内最高权重达到 10%。段内和段外损益逐持有日按收盘市值与费用归因。', '']
    upstream = json.loads((fit.OUT / 'upstream.json').read_text())['views']['pooled']
    rows = []
    for lev in LEVELS:
        for arm, pf1 in ARMS.items():
            g = groups[f'pooled/{lev}/{arm}']
            u = upstream[pf1]['counts']
            rows.append([lev, arm, f"{u['listed']} / {u['fill']} / {u['top4']}", show(g['timely']),
                         show(g['timely_weight']), show(g['half']),
                         *(show(v, '+.2%') for v in g['marked_pnl'].values())])
    lines += table(('杠杆', '方案', '上游名单 / 可成交 / 前四', '实际及时成交', '及时且达 10%',
                    '吃到半段', '段内多头损益', '段外多头损益'), rows)

    lines += ['', '## 假设与硬线', '']
    for lev in LEVELS:
        for arm in ARMS:
            g = groups[f'pooled/{lev}/{arm}']
            v4 = pairs[f'pooled/{lev}/{arm}/R05']['v4']['delta']
            money = pairs[f'pooled/{lev}/{arm}/R05']['money_share']['delta']
            failures = sum(a['win_breaches'] + a['low_count'] for a in g['annual'].values())
            financial = '两年亏钱，判为不可用' if g['compound'] < 0 else '两年等权复合收益为正'
            lines.append(f"- {arm} / {lev}，v4 {v4:+.2f}，段内资金 {pp(money)}，{financial}。"
                         f"胜率或笔数年度违例共 {failures} 项，亏损种子 {g['loss_count']}/11。")

    lines += ['', '## 名单宽度、时点与复算', '',
              '模型、阈值、三折拟合年和已知多头定义沿 PF1。特征复建后对 1,004 组股日名单与名单内'
              '对数赔率逐日精确校验。LOG 仍含技术阶段特征。K10 和 K20 使用 LOG+ 三级阶段。'
              'R05 保持原有预置、再试、加仓和离场规则，使用前夜概率处理同一成交时点的多头名额冲突。'
              '收盘代理仍以日 K 模拟看板收盘前发单，盘中无法从日 K 还原。', '']
    lines += table(('区间', '方案', '实到日均', '最高只数', '空名单日'), [
        [VIEWS[fold], arm, show(row['mean']), row['max'], row['empty']]
        for fold in FOLDS for arm in ARMS for row in (data['lists'][f'{fold}/{arm}'],)])
    rss = max(m['rss_mib'] for m in data['manifests'].values())
    lines += ['', '全池为 3,433 只冻结正股，快照可能缺少当年退市股。2023 用于暖机，账户只评 '
              '2024–25。合并拟合和评估用同一时期。跨年账户各自空仓起跑，只切换 PF1 的训练年。'
              '2025→2024 用后来拟合的参数，按反向迁移看。2026 留出未用于计算。', '',
              '2025 年首日即开始的两段需要前夜权益才能计覆盖。首次运行在计分时停下，修正后以空仓起点'
              '净值 1 作为这两段的期初权益。该锚点只进入覆盖计算，账户净值、交易时点和候选参数沿预登记。'
              '其余两组的首日没有公开段起始，继续使用原回放和各自的源码指纹。', '',
              f"{data['accounts']} 个账户结果含 44 个 MS1/EX10b 对照存档。286 个本轮新账户和两个归档种子 0 "
              f"R05 复放通过净值与评分复核，最大净值误差 {data['cash_error']:.2e}，"
              f'账户峰值 RSS {rss:.1f} MiB。', '',
              f'[预登记]({ROOT / "PREREG_CN.md"}) · [十笔逐日自审](SELF_REVIEW_CN.md) · '
              '[结果与输入指纹](/root/replication-jobs/kn1/results.json)', '',
              '在仓库根目录依次运行下列命令。复算前另存原输出，创建 KN1 的 work 目录。', '',
              '```bash',
              'round=studies.martin_luk.flow.rounds.KN1',
              'mkdir -p /root/replication-jobs/kn1/work',
              'run_kn1() {',
              '  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \\',
              '    -p MemoryMax=850M -p MemorySwapMax=0 --working-directory="$PWD" \\',
              '    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \\',
              '    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 "$PWD/.venv/bin/python" -B -m "$@"',
              '}',
              'run_kn1 "$round.lists" build',
              'run_kn1 "$round.lists" score',
              'for fold in pooled 2024 2025; do run_kn1 "$round.run" "$fold"; done',
              'run_kn1 "$round.report"',
              '```', '']
    return '\n'.join(lines)


def main():
    data = collect()
    fit_row = json.loads((fit.OUT / 'fits.json').read_text())['folds']['pooled']
    cutoff = fit_row['cutoffs'][ARMS['K10']]['probability']
    cases = json.loads((OUT / 'sample-trades.json').read_text())
    report = render(data)
    review = render_review(cases, cutoff)
    for folder in (OUT, ROOT):
        (folder / 'REPORT_CN.md').write_text(report, encoding='utf-8')
        (folder / 'SELF_REVIEW_CN.md').write_text(review, encoding='utf-8')
    (OUT / 'results.json').write_text(json.dumps(data, indent=2, allow_nan=False) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
