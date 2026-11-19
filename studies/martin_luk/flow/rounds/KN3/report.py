"""Check the serialized KN3 ledgers and report the preregistered comparisons."""
from collections import Counter
import resource
from statistics import fmean

from studies.martin_luk.flow.rounds.KN1.report import VIEWS, average, pair_summary, pp, show, table
from studies.martin_luk.flow.rounds.KN3 import run

OUT, ROOT, Q, dn, kn1, kn2 = run.OUT, run.ROOT, run.Q, run.dn, run.kn1, run.kn2
GROUPS = (*run.BASELINES, *run.ARMS)
LABELS = dict(dk2_only='仅 DK2-a', preference_only='仅偏好', both='两边都有', short='空头')


def audit_artifacts(fold, records, seal):
    fresh = {key: row for key, row in records.items() if not row['reused']}
    seen = set()
    for ledger in kn1.jsonl(OUT / f'ledgers-{fold}.jsonl.gz', compressed=True):
        key = ledger['arm'], ledger['leverage'], ledger['seed']
        assert key not in seen
        seen.add(key)
        row, curve = fresh[key], ledger['curve']
        trades = ledger['trades']
        assert Q.digest([trades, curve]) == ledger['sha256'] == row['ledger_sha256']
        assert dn.period_results(curve) == row['periods']
        assert (curve['days'][0], curve['days'][-1]) == tuple(seal['period'])
        counts = Counter(t['entry'][:4] for t in trades)
        for year, annual in row['summary']['annual'].items():
            assert counts[year] == annual['entries']
        total = row['measures']['pnl']['total']
        assert sum(bucket['trades'] for bucket in total.values()) == len(trades)
        kn1.audit.near(sum(bucket['net'] for bucket in total.values()), sum(t['pnl'] for t in trades))
        assert max(Counter(t['entry'] for t in trades).values()) <= 6
    assert seen == fresh.keys() and len(seen) == seal['count']


def aggregate(rows):
    metrics = [r['summary'] for r in rows]
    stats = {name: average(metrics, name) for name in (
        'v4', 'compound', 'drawdown', 'worst_month', 'money_share', 'half', 'segment_days', 'weight_days')}
    for key, attr in (('max_daily', 'max_daily'), ('max_weight', 'max_close_weight')):
        stats[key] = max(r[attr] for r in metrics)
    worst = min(rows, key=lambda r: r['summary']['worst_month'])
    stats['worst'] = {k: worst['summary'][k] for k in ('worst_month_date', 'worst_month')}
    stats['worst']['seed'] = worst['seed']
    stats['lowest_return'] = min(m['compound'] for m in metrics)
    stats['loss_seeds'] = [r['seed'] for r in rows if r['summary']['compound'] < 0.]
    assert len({r['segment_count'] for r in rows}) == 1
    stats['segments'] = rows[0]['segment_count']
    stats['annual'] = annual = {}
    for year in metrics[0]['annual']:
        items = [r['annual'][year] for r in metrics]
        parts = [r['parts'] for r in items]
        annual[year] = {k: average(items, k) for k in ('v4', 'return_', 'entries', 'win')}
        annual[year].update(parts={k: average(parts, k) for k in parts[0]},
                            peak=max(r['peak'] for r in items),
                            win_breaches=sum(r['win'] is None or r['win'] > .35 for r in items),
                            entry_breaches=sum(r['entries'] < 52 for r in items))
    if rows[0]['arm'] in (*run.ARMS, 'T15n'):
        measured = [r['measures'] for r in rows]
        for field in ('timely', 'timely_weight', 'timely_sizing', 'cash_error'):
            stats[field] = average(measured, field)
        stats['attribution'] = {k: fmean(m['attribution'].get(k, 0.) for m in measured)
                                for k in ('long_in_segment', 'long_outside')}
        stats['concentration'] = {year: fmean(m['concentration'][year] for m in measured)
                                  for year in annual}
        if 'pnl' in measured[0]:
            stats['pnl'] = {year: {label: {k: fmean(m['pnl'][year][label][k] for m in measured)
                                           for k in ('trades', 'gains', 'losses', 'net')}
                                    for label in LABELS} for year in measured[0]['pnl']}
            stats['costs'] = dict(financing=fmean(m['attribution']['unassigned_margin'] for m in measured),
                                  valuation_fee=fmean(m['end_fees'] for m in measured))
    return stats


def collect():
    groups, comparisons, manifests = {}, {}, {}
    archive = run.ex1.read(kn2.OUT / 'results.json')['accounts']
    selections = run.ex1.read(kn1.OUT / 'results.json')['groups']
    for fold in run.FOLDS:
        seal = manifests[fold] = run.ex1.read(OUT / f'manifest-{fold}.json')
        assert seal['sources'] == manifests['pooled']['sources']
        assert seal['pins'] == manifests['pooled']['pins'] and seal['masks'] == manifests['pooled']['masks']
        assert all(Q.sha(p) == expected for p, expected in seal['sources'].items())
        assert all(Q.sha(p) == expected for p, expected in seal['inputs'].items())
        assert seal['inputs'][str(kn1.OUT / 'watchlists.jsonl.gz')] == manifests['pooled']['inputs'][
            str(kn1.OUT / 'watchlists.jsonl.gz')]
        records = {}
        for row in kn1.jsonl(OUT / f'accounts-{fold}.jsonl'):
            key = row['arm'], row['leverage'], row['seed']
            assert key not in records and row['fold'] == fold
            assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
            assert tuple(row['manifest']['period']) == tuple(seal['period'])
            records[key] = row
        assert len(records) == len(GROUPS) * len(kn1.LEVELS) * len(dn.SEEDS)
        audit_artifacts(fold, records, seal)
        for lev in kn1.LEVELS:
            for arm in GROUPS:
                key = f'{fold}/{lev}/{arm}'
                rows = [records[arm, lev, seed] for seed in dn.SEEDS]
                stats = groups[key] = aggregate(rows)
                if fold == 'pooled' and arm == 'T15n':
                    assert seal['parity'][lev] == rows[0]['ledger_sha256']
                    assert all(r['reused'] and r['ledger_sha256'] == archive[
                        f"T15n/full/{lev}/{r['seed']}"]['ledger_sha256'] for r in rows)
                if arm in ('R05', 'DK2-a'):
                    for metric in ('v4', 'compound', 'drawdown', 'money_share'):
                        assert stats[metric] == selections[key][metric]
                if arm not in run.ARMS:
                    continue
                for base in (*run.BASELINES, *(() if arm == 'U0' else ('U0',))):
                    pairs = [run.comparison(row, records[base, lev, row['seed']]) for row in rows]
                    assert pairs == [row['pairs'][base] for row in rows]
                    comparisons[f'{key}/{base}'] = pair_summary(pairs)
    target = {lev: selections[f'pooled/{lev}/K10']['money_share'] for lev in kn1.LEVELS}
    return dict(groups=groups, comparisons=comparisons, manifests=manifests, kn1_target=target,
                fresh=sum(m['count'] for m in manifests.values()),
                accounts=len(groups) * len(dn.SEEDS),
                worst_cash_error=max(m['cash_error'] for m in manifests.values()),
                replay_peak_rss=max(m['rss_mib'] for m in manifests.values()))


def render(result):
    groups, comparisons = result['groups'], result['comparisons']
    main = {a: groups[f'pooled/L2.8/{a}'] for a in GROUPS}
    deltas = {a: comparisons[f'pooled/L2.8/{a}/T15n'] for a in ('U1', 'U2')}
    u1, u2, dk = (main[a] for a in ('U1', 'U2', 'DK2-a'))
    lines = ['# KN3 · 偏好名单补充 DK2-a', '',
             f"合并拟合 L2.8 下，U1／U2 相对 T15n 的 v4 差为 "
             f"**{deltas['U1']['v4']['delta']:+.2f}／{deltas['U2']['v4']['delta']:+.2f} 分**，"
             f"两年收益差为 {pp(deltas['U1']['compound']['delta'])}／{pp(deltas['U2']['compound']['delta'])}，"
             f"最大回撤深度差为 {pp(-deltas['U1']['drawdown']['delta'])}／{pp(-deltas['U2']['drawdown']['delta'])}，"
             f"对 DK2-a 按时点诊断列原值（U1／U2／DK2-a 依次为 "
             f"{u1['v4']:.2f}／{u2['v4']:.2f}／{dk['v4']:.2f} 分，"
             f"收益 {u1['compound']:+.2%}／{u2['compound']:+.2%}／{dk['compound']:+.2%}，"
             f"回撤 {u1['drawdown']:.2%}／{u2['drawdown']:.2%}／{dk['drawdown']:.2%}）。",
             f"钱在 Martin 公开主升段上的比例为 U1 **{u1['money_share']:.2%}**、"
             f"U2 **{u2['money_share']:.2%}**、T15n {main['T15n']['money_share']:.2%}，"
             f"KN1 K10 为 {result['kn1_target']['L2.8']:.2%}。",
             '按仅 DK2-a／仅偏好／两边都有拆开，多头逐笔净盈亏为 ' + '，'.join(
                 f"{arm} " + '／'.join(f"{main[arm]['pnl']['total'][key]['net']:+.2%}"
                                        for key in run.SOURCES[:3])
                 for arm in ('U1', 'U2')) + '，分母为账户期初权益。', '',
             '## 假设检验', '']
    for lev in kn1.LEVELS:
        base = groups[f'pooled/{lev}/T15n']
        for arm in run.ARMS:
            row = groups[f'pooled/{lev}/{arm}']
            delta = comparisons[f'pooled/{lev}/{arm}/T15n']['v4']['delta']
            outside = row['attribution']['long_outside']
            loses = row['loss_seeds']
            joint = (outside >= base['attribution']['long_outside']
                     and row['money_share'] >= result['kn1_target'][lev])
            verdict = '两项均达到' if joint else '两项未同时达到'
            status = f'，两年亏损种子 {len(loses)}/11，该档不可用' if loses else '，11 个种子两年均未亏损'
            lines.append(f"- {lev} {arm} 两年收益 {row['compound']:+.2%}，"
                         f"相对 T15n {delta:+.2f} 分{'（噪声内）' if abs(delta) < 3 else ''}。"
                         f"段外多头 {outside:+.2%}（T15n {base['attribution']['long_outside']:+.2%}），"
                         f"段内资金 {row['money_share']:.2%}（KN1 {result['kn1_target'][lev]:.2%}），"
                         f"{verdict}{status}。")
    lines += ['', '## 账户结果', '',
              '每行 11 个同股日掩码种子。净收益、最大回撤、最差月及段内占比按账户计算后等权。'
              '段内资金以公开段首至峰日的多头收盘权重日为分子，全部多头权重日为分母。'
              '半段按冻结 v4，表内分母为各评估期内符合计分口径的已完成段。', '']
    rows = []
    for key, row in groups.items():
        fold, lev, arm = key.split('/')
        worst = row['worst']
        rows.append((VIEWS[fold], lev, arm, f"{row['v4']:.2f}", f"{row['compound']:+.2%}",
                     f"{row['drawdown']:.2%}", f"{row['worst_month']:.2%}",
                     f"{worst['worst_month_date']} / {worst['seed']} / {worst['worst_month']:.2%}",
                     f"{len(row['loss_seeds'])}/11", f"{row['lowest_return']:+.2%}", f"{row['money_share']:.2%}",
                     f"{row['half']:.2f}/{row['segments']}", f"{row['segment_days']:.2f}"))
    lines += table(('区间', '杠杆', '方案', 'v4', '净收益', '最大回撤', '最差月均值', '最低单月／种子／收益',
                    '亏损种子', '最低区间收益', '段内资金', '半段数', '段内权重日'), rows)
    lines += ['', '## 同种子比较', '',
              '差值由 `contract.compare` 返回。DK2-a 的存档无收盘证实、次开加仓路径，按契约列原值。'
              'SE 是同种子差的标准误，11 个种子共享同一市场历史。回撤深度差为正表示回撤更深。', '']
    rows = []
    for key, pair in comparisons.items():
        fold, lev, arm, base = key.split('/')
        a, b = (groups[f'{fold}/{lev}/{name}'] for name in (arm, base))
        score = pair['v4']
        delta = score['delta']
        if delta is None:
            rows.append((VIEWS[fold], lev, f'{arm} / {base}', f"{a['v4']:.2f} / {b['v4']:.2f}（诊断）",
                         '—', '—', f"{a['compound']:+.2%} / {b['compound']:+.2%}",
                         f"{a['drawdown']:.2%} / {b['drawdown']:.2%}", '—'))
        else:
            rows.append((VIEWS[fold], lev, f'{arm} − {base}',
                         f"{delta:+.2f}" + ('（噪声内）' if abs(delta) < 3 else ''),
                         f"{score['se']:.2f}", f"{score['positive']}/11",
                         pp(pair['compound']['delta']), pp(-pair['drawdown']['delta']),
                         pp(pair['money_share']['delta'])))
    lines += table(('区间', '杠杆', '配对', 'v4 差或双方原值', 'SE', '正差', '收益差或原值',
                    '回撤深度差或原值', '段内资金占比差'), rows)
    lines += ['', '## 年度评分与行为', '',
              '笔数按首开年统计，胜率以当年首开的已平交易为分母。2024 缺公开多空目标。'
              '已平仓胜率在 30% 以内时胜率项为 100 分，35% 为行为硬线。'
              '同时持仓峰值取各年所有种子最大值。', '']
    rows, wins = [], []
    for key, group in groups.items():
        fold, lev, arm = key.split('/')
        for year, row in group['annual'].items():
            parts = row['parts']
            fields = VIEWS[fold], lev, arm, year
            rows.append((*fields, f"{row['v4']:.2f}", f"{row['return_']:+.2%}",
                         *(show(parts[p]) for p in ('return', 'coverage', 'payoff', 'short'))))
            wins.append((*fields, f"{row['entries']:.1f}", show(row['win'], '.2%'), show(parts['win']),
                         row['peak'], row['win_breaches'], row['entry_breaches']))
    lines += table(('区间', '杠杆', '方案', '年', '年度 v4', '年度收益', '收益分', '覆盖分', '盈亏比分', '多空分'), rows)
    lines += ['', '### 胜率项与账户行为', '']
    lines += table(('区间', '杠杆', '方案', '年', '首开笔数', '已平胜率', 'v4 胜率分',
                    '同时持仓峰值', '种子胜率超 35%', '种子新仓少于 52'), wins)
    lines += ['', '## 名单来源盈亏', '',
              '按首笔同股日的四项 DK2-a 结构资格与冻结偏好名单打标。'
              '两边都有表示同时具备资格，逐笔成交仍受共同形态、时点和账户限制。'
              'U0 的多头均来自偏好名单，其中与结构资格重叠的票计为两边都有。'
              '期末估值交易扣估值退出费，净值对账时加回这项。所有金额按账户期初权益计。', '']
    rows = []
    for key, group in groups.items():
        if 'pnl' not in group or key.endswith('/T15n'):
            continue
        fold, lev, arm = key.split('/')
        for label, name in LABELS.items():
            p = group['pnl']['total'][label]
            rows.append((VIEWS[fold], lev, arm, name, f"{p['trades']:.1f}", f"{p['gains']:+.2%}",
                         f"{p['losses']:+.2%}", f"{p['net']:+.2%}"))
        costs = group['costs']
        rows.append((VIEWS[fold], lev, arm, '融资 / 估值费加回', '—', '—', '—',
                     f"{costs['financing']:+.2%} / {costs['valuation_fee']:+.2%}"))
    lines += table(('区间', '杠杆', '方案', '首仓来源', '笔数', '盈利合计', '亏损合计', '净盈亏'), rows)
    lines += ['', '## 逐层时点与利润集中', '',
              '合并拟合的日 K 收盘时点上限为 26/28。及时定义为从入场价至段峰仍有至少一半对数涨幅。'
              '10% 行看及时成交后段内最高收盘仓位，半段按 v4 可以计入段首前开出的持仓。'
              '段内外的盈亏按持有日归属，含成交费。前三笔占比以首开年正利润为分母。', '']
    rows = []
    for lev in kn1.LEVELS:
        for arm in ('T15n', *run.ARMS):
            group = groups[f'pooled/{lev}/{arm}']
            values = [f"{group[k]:.2f}" for k in ('timely_sizing', 'timely', 'timely_weight', 'half')]
            pnl = group['attribution']
            concentration = ' / '.join(f"{value:.2%}" for value in group['concentration'].values())
            rows.append((lev, arm, *values, f"{pnl['long_in_segment']:+.2%}",
                         f"{pnl['long_outside']:+.2%}", concentration,
                         group['max_daily'], f"{group['max_weight']:.2%}"))
    lines += table(('杠杆', '方案', '及时到定仓', '及时成交', '及时且达 10%', '半段',
                    '段内多头', '段外多头', '前三笔占正利润 2024 / 2025',
                    '单日首开峰值', '单票最高收盘权重'), rows)
    lines += ['', '## 复算口径', '',
              '在 3,433 只冻结正股上运行。名册快照可能遗漏选择期内退市股。2023 行情用于暖机，'
              '行情截止 2025-12-31。合并拟合是同段评估。跨年参考逐年空仓起跑，'
              '2025 → 2024 为反向迁移，DK2-a 的结构区间继续使用原两年拟合。'
              '2024 独立账户剔除峰日在次年的 SOFI 段，计分分母为 8。'
              '名单数据直接来自 KN1，排序读取交易日前一交易日可知的冻结偏好值。', '',
              '账户用固定 1.5% 首仓、A1 加仓、X3 离场、关闭风险池，每天共用 6 个开仓名额，'
              '最多同时 15 仓。30% 为下单单票约束，表内收盘权重包含行情漂移。'
              '合并 T15n 复用 KN2 的 22 个账户，种子 0 两档的空补充名单逐笔及净值摘要一致。'
              '跨年 T15n 为逐年同口径补跑。R05、DK2-a 取 KN1 同区间对照。', '',
              '独立保护线审计按冻结引擎使用面板的原始数值类型比较 R 门槛。'
              '初次审计将收盘值转为 Python float，VRDN 在 2025-12-04 恰好贴近 2R，'
              '造成审计和回放切换 21EMA 的判定不同。修正审计数值类型后重跑，执行参数沿预登记。', '',
              f"共核对 {result['accounts']} 个账户，其中 {result['fresh']} 个新回放。"
              f"逐日净值重建最大绝对误差 {result['worst_cash_error']:.3g}。"
              f"回放 Python 峰值 RSS {result['replay_peak_rss']:.1f} MiB。", '',
              '[预登记](PREREG_CN.md) · [逐账户结果与来源账](/root/replication-jobs/kn3/) · '
              '[聚合与输入指纹](/root/replication-jobs/kn3/results.json)', '',
              '复算在仓库根目录执行。先另存已有结果，然后按顺序跑回放和报告。', '',
              '```bash',
              'set -e',
              'kn3() {',
              '  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \\',
              '    -p MemoryMax=850M -p MemorySwapMax=0 --working-directory="$PWD" \\',
              '    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \\',
              '    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 "$PWD/.venv/bin/python" -B -m "$@"',
              '}',
              'round=studies.martin_luk.flow.rounds.KN3',
              'for fold in pooled 2024 2025; do kn3 "$round.run" "$fold"; done',
              'kn3 "$round.report"',
              '```', '']
    return '\n'.join(lines)


def main():
    result = collect()
    result['report_peak_rss_mib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    with (OUT / 'results.json').open('x') as stream:
        dn.write_row(stream, result)
    report = render(result)
    for directory in (OUT, ROOT):
        with (directory / 'REPORT_CN.md').open('x') as stream:
            stream.write(report)
    print(f"{result['accounts']} accounts, {result['fresh']} fresh ledgers checked", flush=True)


if __name__ == '__main__':
    main()
