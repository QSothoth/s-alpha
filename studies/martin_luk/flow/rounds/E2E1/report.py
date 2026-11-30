"""Render E2E1 scorecards from the archived accounts and verified ledgers."""
from collections import defaultdict
from math import fsum, isfinite
from statistics import fmean, median

from studies.martin_luk.flow.rounds.KN1.report import pair_summary
from studies.martin_luk.flow.rounds.LK1 import likeness

from .diagnose import BASE, OUT, Q
from .run import ARMS, G1, LEVELS, ROOT, YEARS, coverage_counts, g1_rows, load, reading, realized_weights


def avg(values):
    values = [v for v in values if v is not None]
    return fmean(values) if values else None


def show(value, fmt='.2f'):
    return format(value, fmt) if value is not None and isfinite(value) else '—'


def table(header, lines):
    return '\n'.join('| ' + ' | '.join(map(str, row)) + ' |'
                     for row in (header, ['---']*len(header), *lines))


def groups(rows, *, fold='pooled', pool='full'):
    result = defaultdict(list)
    for r in rows:
        if (r['fold'], r['pool']) == (fold, pool):
            result[r['arm'], r['leverage'], r['delayed']].append(r)
    return result


def baseline(context, panel):
    rows = g1_rows()
    out = {}
    for path, pool_filter in ((G1/'ledgers-pooled.jsonl.gz', lambda p: p == 'full'),
                              (BASE/'ledgers.jsonl.gz', lambda p: p != 'full')):
        for ledger in likeness.read_rows(path):
            pool = ledger.get('pool', 'full')
            if ledger['arm'] != 'G1' or not pool_filter(pool):
                continue
            key = 'pooled', pool, ledger['leverage'], ledger['seed']
            row = rows[key]
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            stats = likeness.annual_stats(ledger['trades'])
            short_pnl = fsum(t['pnl'] for t in ledger['trades'] if t['side'] < 0)
            positives = sorted((t['pnl'] for t in ledger['trades'] if t['pnl'] > 0), reverse=True)
            long_ledger = dict(ledger, trades=[t for t in ledger['trades'] if t['side'] > 0])
            out[key] = dict(row, fold='pooled', pool=pool, delayed=False, trade_stats=stats,
                            short_pnl=short_pnl,
                            top3_share=fsum(positives[:3])/fsum(positives),
                            coverage=coverage_counts(context, ledger, row['captures']),
                            realized=realized_weights(long_ledger, panel, context) if pool == 'full' else None,
                            likeness=likeness.measure(ledger, row))
    assert len(out) == 26
    return out


def stats_lines(grouped):
    result = []
    for (arm, level, delay), rows in grouped.items():
        label = f'{arm} 次开' if delay else arm
        values = [avg(r['trade_stats'][key] for r in rows) for key in ('win_rate', 'mean_win', 'mean_loss', 'payoff')]
        output = [label, level, *[show(v, fmt) for v, fmt in zip(values, ('.2%', '+.2%', '+.2%', '.2f'))]]
        for item, field, fmt in (('likeness', 'concurrent_mean', '.2f'),
                                 ('realized', 'winner_active', '.2%'),
                                 ('realized', 'winner_peak', '.2%'),
                                 ('summary', 'drawdown', '.2%'), ('summary', 'compound', '+.2%')):
            output.append(show(avg(r[item][field] for r in rows), fmt))
        result.append(output)
    return result


def score_lines(grouped):
    result = []
    for (arm, level, delayed), rows in grouped.items():
        label = f'{arm} 次开' if delayed else arm
        pooled = fmean(r['summary']['v4'] for r in rows)
        for year in YEARS:
            annual = [r['summary']['annual'][year] for r in rows]
            parts = [show(avg(r['parts'][name] for r in annual))
                     for name in ('return', 'coverage', 'payoff', 'win', 'short')]
            result.append([label, level, year, show(pooled), show(avg(r['v4'] for r in annual)), *parts])
    return result


def diagnostic_lines(summary):
    fields = [('ce9', '前夜 C/EMA9', '+.2%'), ('ce21', '前夜 C/EMA21', '+.2%'), ('r20', '前夜 R20', '+.2%'),
              ('volume_ratio', '前夜量比', '.2f'), ('range_adr', '前夜振幅/ADR', '.2f'),
              ('cloc', '入场日 CLoc', '.2f'), ('low_stop', '收盘到当日 Low', '.2%'),
              ('ce9_adr', '前夜距 EMA9 / ADR', '+.2f'), ('adr', '前夜 ADR', '.2%'),
              ('turnover20', '20 日均成交额（百万美元）', '.1f')]
    data = []
    for key, label, fmt in fields:
        selected = [summary[k][key] for k in ('Martin', 'G1')]
        factor = 1e6 if key == 'turnover20' else 1
        data.append([label, *[' / '.join(show(v/factor, fmt) for v in (p[0], p[2], p[-1])) for p in selected]])
    data.append(['当日破前高', *[f'{summary[k]["pdh"]}/{summary[k]["n"]}' for k in ('Martin', 'G1')]])
    data.append(['账本实际止损风险距离', '分时台账见正文',
                 ' / '.join(show(summary['G1']['actual_stop'][i], '.2%') for i in (0, 2, -1))])
    return data


def coverage_lines(grouped, diagnosis):
    result = []
    for (arm, level, delayed), rows in grouped.items():
        levels = [avg(r['coverage'][m] for r in rows) for m in ('held', 'entry', 'early_entry')]
        levels.extend(avg(r['summary'][m] for r in rows) for m in ('half', 'money_share'))
        if arm == 'G1':
            dist = diagnosis['G1']['ce9']
            signals = '—'
        else:
            first = next(r for r in rows if r['seed'] == 0)
            dist = first['anatomy']
            signals = '{:.1f} / {:.1f} / {}'.format(fmean(first['signal_count']),
                                                     median(first['signal_count']), max(first['signal_count']))
        result.append([arm + (' 次开' if delayed else ''), level,
                       *[show(v) for v in levels[:-1]], show(levels[-1], '.2%'),
                       ' / '.join(show(dist[i], '+.2%') for i in (0, 2, -1)), signals])
    return result


def hard_lines(grouped):
    lines = []
    for (arm, lev, delayed), rows in grouped.items():
        year_wins = [sum(r['summary']['annual'][y]['win'] is None or r['summary']['annual'][y]['win'] > .35
                         for r in rows) for y in YEARS]
        counts = [sum(r['summary']['annual'][y]['entries'] < 52 for r in rows) for y in YEARS]
        peak = max(r['max_holdings'] for r in rows)
        daily = max(r['max_daily'] for r in rows)
        max_active = max(r['realized']['max_active'] for r in rows)
        lost = sum(r['summary']['compound'] < 0 for r in rows)
        label = arm + (' 次开' if delayed else '')
        lines.append([label, lev, '/'.join(map(str, year_wins)), '/'.join(map(str, counts)),
                      peak, daily, show(max_active, '.2%'), f'{lost}/{len(rows)}',
                      show(min(r['summary']['compound'] for r in rows), '+.2%')])
    return lines


def comparison_lines(grouped):
    result = []
    for level in LEVELS:
        for arm, delayed in (('E-b', False), ('E-c', False), ('E-a', True)):
            rows = grouped[arm, level, delayed]
            pair = pair_summary([r['vs_ea'] for r in rows])
            d = pair['v4']
            compared = (f"{d['delta']:+.2f} ± {d['se']:.2f}（{d['positive']}/11 为正）"
                        f"{'，噪声内' if abs(d['delta']) < 3 else ''}" if d['delta'] is not None
                        else '时点不同，诊断')
            result.append([arm + (' 次开' if delayed else ''), level, compared,
                           *[show(pair[key]['delta'], fmt) for key, fmt in
                             (('compound', '+.2%'), ('drawdown', '+.2%'), ('money_share', '+.2%'), ('half', '+.2f'))]])
    return result


def layer_lines(probes, rows):
    keys = ('watch', 'a', 'ep')
    data = []
    for probe in probes:
        days = probe['days']
        key = probe['key']
        outcome = rows['captures'][key]
        joint = next((d['day'][5:] for d in days if d['watch'] and (d['a'] or d['ep'])), '—')
        data.append([key.removeprefix('US.'), *[next((d['day'][5:] for d in days if d[name]), '—') for name in keys], joint,
                     show(outcome['max_weight'], '.1%'), show(outcome['capture'], '.1%')])
    return data


def write_report(records, bases, diagnosis, seal):
    full = groups([*bases.values(), *records])
    first = full['E-a', 'L2.8', False]
    a, b = first[0], full['G1', 'L2.8', False][0]
    pooled_a = fmean(r['summary']['v4'] for r in first)
    pooled_g1 = fmean(r['summary']['v4'] for r in full['G1', 'L2.8', False])
    losing_a = sum(r['summary']['compound'] < 0 for r in first)
    hard = hard_lines(full)
    by_arm = defaultdict(set)
    for row in hard:
        if row[0] != 'G1' and row[2:4] == ['0/0', '0/0'] and row[7] == '0/11':
            by_arm[row[0]].add(row[1])
    feasible = [arm for arm in ARMS if by_arm[arm] == set(LEVELS)]
    paths = {r['vs_g1']['v4']['kind'] for r in records}
    assert paths == {'diagnostic'}
    intro = [
        f'前夜 C/EMA9 中位数在 Martin 的 28 个公开段为 +0.15%，G1 实际长仓为 +6.09%，'
        f'E-a 收盘版种子 0 为 {show(a["anatomy"][2], "+.2%")}。',
        f'合并拟合 L2.8 的 11 种子 v4 均值为 E-a {pooled_a:.2f}、G1 {pooled_g1:.2f}，'
        f'E-a 有 {losing_a}/11 个种子两年亏损。',
        (f'两档逐种子硬线达标的读数为 {"、".join(feasible)}，所有取值仍低于 80 分，G1 配对受成交时点合同限制。'
         if feasible else '三种取值均未满足两档逐种子硬线，G1 配对因成交时点不同保留为诊断，继续保留 G1 对照。'),
    ]
    content = ['# E2E1 · 日 K 原生端到端首版', '\n'.join(intro), '## 1. 像不像他',
               'LK1 逐账户复算后按种子等权。相对差按其公开标尺计算。',
               *[section for arm in ('G1', *ARMS) for section in (
                   f'### {arm}',
                   likeness.render({level: {r['seed']: r['likeness'] for r in full[arm, level, False]}
                                    for level in LEVELS}))], likeness.sources(),
               '## 2. 神似标尺',
               table(['方案', '杠杆', '胜率（20–30%）', '平均赢（+18–25%）', '平均亏（−4–6%）',
                      '盈亏比（3–4）', '持仓均值（5–8）', '赢家主动仓位中位', '赢家收盘峰值中位（20–30%）',
                      '最大回撤（≤45%）', '两年收益'], stats_lines(full)),
               '盈亏按已平仓的含费投入回报。赢家仓位只看已平的多头赢家，主动为首开和加仓成交时的最大仓位，'
               '收盘峰值包含被动漂移。最大回撤为各账户最大回撤的种子均值。'
               'L2.8/L1 是新增仓位和加仓的毛敞口上限。持仓盈利或权益波动可使收盘毛敞口超过该值，'
               'E-a L2.8 的种子平均峰值为 '
               f'{fmean(r["likeness"]["gross_peak"] for r in first):.2%}，见上方 LK1。',
               '## 3. 冻结 v4',
               table(['方案', '杠杆', '年份', 'v4 合并', 'v4 年内', '收益', '覆盖', '盈亏比', '胜率', '空头'],
                     score_lines(full)),
               '2024 空头缺公开基准。2025 仍按冻结权重评空头，E2E1 暂停空头。',
               '## 出处与判定',
               (ROOT/'PREREG_CN.md').read_text(encoding='utf-8').split('\n\n', 2)[1],
               '收盘只有近似成交口径，真实可执行性看次开。G1 有前夜挂单和开盘/盘中路径。'
               '在同一面板、掩码种子和杠杆下，已经把 E2E1 与 G1 逐个送入 contract.compare。'
               '其时点差异使分差为空，表中保留两边原值。'
               '同一收盘路径的 E-b、E-c 相对 E-a 的分差来自 contract.compare。'
               '跨年、L0 和 N1 的结论均作为参考。'
               ' [预登记](PREREG_CN.md)',
               '### 行为硬线',
               table(['方案', '杠杆', '胜率超线种子 24/25', '不足 52 笔种子 24/25', '同时最多', '每日最多',
                      '长仓主动仓位峰值', '两年亏损种子', '最差两年收益'], hard),
               '### 同口径候选配对',
               table(['候选对 E-a 收盘版', '杠杆', 'v4 均差 ± 标准误', '两年收益差', '回撤差', '段内资金差', '半段差'],
                     comparison_lines(full)),
               '## 第 0 步复核',
               table(['读数（P10 / 中位 / P90）', 'Martin 段首', 'G1 多头 L2.8 种子 0'],
                     diagnostic_lines(diagnosis)),
               ('台账 2024–25 明填止损的长仓为 9 笔，中位 3.00%，范围 1.50%–4.00%。前夜量比为 V[p]/mean(V[p−20:p])，'
                '振幅用 H/L−1，ADR 为截至前夜的 20 日均值，成交额用冻结原始成交额字段。'
                '与转来材料的 ADR 中位 7.84% 有约 0.10 个百分点差，成交额中位也因字段口径存在差异；'
                '前夜 EMA 距离、R20、首日收盘位置、破前高和 Low 止损中位复现。'),
               table(['已知段锚定日收盘买', '完成出场', '盈利', '次开中位', '次开均值', '触发日收盘中位'],
                     [[name, item['n'], item['wins'], show(item['ret'][2], '+.2%'), show(item['mean'], '+.2%'),
                       show(item['at_signal'][2], '+.2%')]
                      for name, item in (('Low 或 EMA9', diagnosis['exits9']),
                                         ('Low 或 EMA21', diagnosis['exits21']),
                                         ('EMA21 先站上再破，另保留 Low', diagnosis['armed21']))]),
               '该诊断专看精选公开主升段。先用锚定日收盘入场，之后第一次收盘低于初始 Low 或均线，'
               '在下一可成交开盘出场；无账户、加仓及费用。成交可晚于段峰。',
               '## 28 段与信号宽度',
               table(['方案', '杠杆', '有持仓/28', '段内首开/28', '中点前段内首开/28', '半段/28',
                      '钱在他段上', 'C/EMA9 P10/中位/P90，种子0', '日均/中位/最多信号'],
                     coverage_lines(full, diagnosis)),
               '信号数为掩码与资金约束前的可见触发，含 0 信号日。G1 存档未保存同定义全量信号序列。'
               'G1 的 C/EMA9 列使用 L2.8 种子 0 作为共同参照。钱在段上是长仓收盘权重日比例。',
               '### E-a L2.8 种子 0 漏斗',
               table(['公开段', '中点前首次在池', '首次合格 A 形态', '首次合格 B 形态', '在池且触发', '段内峰值权重', '捕获率'],
                     layer_lines(seal['probes'], a)),
               'A/B 形态列显示日 K 触发，观察池资格与触发须同一天成立。'
               '样本内原型完整交易复盘见逐日自审。 [逐日自审](SELF_REVIEW_CN.md)',
               '## L0、N1 与跨年参考',
               'L0 用能映射到全池的公开长仓提示日和段锚定日供单，N1 预先知道 26 只公开段股票。'
               '历史 L0 G1 还含诊断面板里的 TQQQ，E2E1 仅用冻结全池中的股票。'
               '跨年改变训练阈值和 PF1 排序，按另一年内完结段训练，年初空仓。'
               '所有行是种子 0 的原值，L0 和 N1 的行并列同杠杆全池种子 0。',
               table(['运行组', '用于定阈值的段数', 'ADR 区间', '强势百分位下限'],
                     [[name, param['anchors'], f"{param['adr_low']:.0%}–{param['adr_high']:.0%}",
                       f"{param['strength']:.0%}"] for name, param in seal['limits'].items()]),
               ]
    small = []
    references = g1_rows()
    for fold, pools in [('pooled', ('L0', 'N1')), *[(y, ('full',)) for y in YEARS]]:
        for pool in pools:
            for level in LEVELS:
                base = (bases.get((fold, pool, level, 0)) or references[fold, pool, level, 0])
                for r in [base, *[r for r in records if (r['fold'], r['pool'], r['leverage'], r['seed']) ==
                                 (fold, pool, level, 0) and not r['delayed']]]:
                    same = next((p for p in full[r['arm'], level, False] if p['seed'] == 0), None)
                    small.append([fold, pool, level, r['arm'], show(r['score']['score']),
                                  show(r['summary']['compound'], '+.2%'), r['summary']['half'],
                                  show(r['summary']['money_share'], '.2%'),
                                  show(same['score']['score']) if same else '—'])
    content.append(table(['期间', '池', '杠杆', '方案', 'v4', '净收益', '半段', '段内资金', '合并全池 v4'], small))

    short_pnl = fmean(r['short_pnl'] for r in full['G1', 'L2.8', False])
    base_short = fmean(r['trade_stats']['short_share'] for r in full['G1', 'L2.8', False])
    under = first[0]['coverage']
    channels = []
    for level in LEVELS:
        for arm, delay in [(a, False) for a in ARMS] + [('E-a', True)]:
            rows = full[arm, level, delay]
            channels.append([arm + (' 次开' if delay else ''), level,
                             *[show(avg(r[field].get(key, 0) for r in rows), '.1f') for field, key
                               in [('channels', 'A'), ('channels', 'B'), ('exits', 'signal_low'),
                                   ('exits', 'ema9'), ('exits', 'ema21'), ('exits', 'stale')]]])
    daily = seal['counts']['pooled/full'].values()
    watch = f'全池前夜平均有 {fmean(r["main"] for r in daily):.1f} 只主池、{fmean(r["small"] for r in daily):.1f} 只副池。'
    next_open = full['E-a', 'L2.8', True]
    next_open_score = fmean(r['summary']['v4'] for r in next_open)
    next_open_compound = fmean(r['summary']['compound'] for r in next_open)
    close_compound = fmean(r['summary']['compound'] for r in first)
    core_metrics = ['win_rate', 'mean_loss', 'payoff']
    close_stats = [avg(r['trade_stats'][k] for r in first) for k in core_metrics]
    g1_stats = [avg(r['trade_stats'][k] for r in full['G1', 'L2.8', False]) for k in core_metrics]
    good_joint = sum(any(d['watch'] and (d['a'] or d['ep']) for d in probe['days']) for probe in seal['probes'])
    near_example = sum(probe['days'][0]['near'] for probe in seal['probes'])
    baseline_rows = full['G1', 'L2.8', False]
    ea_money = fmean(r['summary']['money_share'] for r in first)
    g1_money = fmean(r['summary']['money_share'] for r in baseline_rows)
    ea_dd = fmean(r['summary']['drawdown'] for r in first)
    g1_dd = fmean(r['summary']['drawdown'] for r in baseline_rows)
    ea_half = fmean(r['summary']['half'] for r in first)
    g1_half = fmean(r['summary']['half'] for r in baseline_rows)
    content.extend([
        '## 本轮结论',
        f'E-a 收盘版 L2.8 胜率、平均亏损和盈亏比依次为 {close_stats[0]:.2%}、'
        f'{close_stats[1]:+.2%}、{close_stats[2]:.2f}，G1 对应为 {g1_stats[0]:.2%}、'
        f'{g1_stats[1]:+.2%}、{g1_stats[2]:.2f}。'
        f'段首有 {near_example}/28 段符合 A 的近线距离，中点前 {good_joint}/28 段至少一次同时在池并触发。'
        '后者是未扣名额和资金的及时供单上限。',
        f'E-a 收盘版 L2.8 段内资金占 {ea_money:.2%}，半段均值 {ea_half:.2f}/28，最大回撤 {ea_dd:.2%}。'
        f'G1 同种子的汇总原值为 {g1_money:.2%}、{g1_half:.2f}/28 和 {g1_dd:.2%}。'
        '入场贴线与平均亏损改善，公开段资金和半段未达到预登记要求，回撤仍超过神似标尺。'
        'G1 继续作本轮对照。',
        f'E-a 收盘近似和次开稳健性 L2.8 的 v4 原值为 {pooled_a:.2f} 和 {next_open_score:.2f}，'
        f'两年收益均值为 {close_compound:+.2%} 和 {next_open_compound:+.2%}。'
        '次开结果把隔夜跳空、开盘低于保护和成交时点共同反映在账本里。'
        '同一收盘触发分批和加仓时先处理分批，仍满足条件的仓位可在后续收盘再次确认加仓。',
        '## 仓位与离场归因',
        watch,
        table(['方案', '杠杆', 'A 成交', 'B 成交', 'Low 退出', 'EMA9 退出', 'EMA21 退出',
               '时间证伪退出'], channels),
        '## 自审要点',
        f'G1 L2.8 11 种子空头首开平均占 {show(base_short, ".2%")}，整笔含费损益平均 {show(short_pnl, "+.2%")}'
                       '（期初权益单位，含期末合成平仓的账本口径）。转来诊断记为 +0.89%，分母与持有期计法未注明。'
        '空头暂关改变组合占用，单独看空头损益不能归因 E2E1 与 G1 的收益差。',
        f'E-a 种子 0 在 {under["held"]}/28 段有交易区间重合，{under["entry"]}/28 段有段内首开，'
        f'捕获半段 {a["capture_count"]}/28，段内资金 {show(a["capital"]["money_share"], ".2%")}。'
        f'G1 同种子半段 {b["capture_count"]}/28、段内资金 {show(b["capital"]["money_share"], ".2%")}。'
        f'E-a 种子 0 的前三笔正贡献占全部正贡献 {show(a["top3_share"], ".2%")}，'
        f'G1 为 {show(b["top3_share"], ".2%")}。',
        f'两档 112 个账户均逐笔核对入场价、保护线、含费首仓风险、1R 次开加仓、次开卖出和资金恒等式。'
        f'最大资金残差 {max(r["cash_error"] for r in records):.2e}（期初权益单位），'
        f'峰值 RSS {seal["peak_rss_mib"]:.1f} MiB。全部用已冻结日 K，2024–25 同段拟合只能用于研究。',
        '验证日志和运行方法见本轮 README。 [本地完整产物](/root/replication-jobs/e2e1/)',
    ])
    return '\n\n'.join(content) + '\n'


def main():
    records = list(likeness.read_rows(OUT/'accounts.jsonl'))
    manifest = reading(OUT/'manifest.json')
    assert len(records) == manifest['count']
    assert all(Q.sha(path) == digest for path, digest in manifest['sources'].items())
    diagnosis = reading(OUT/'diagnosis.json')['summary']
    context, _, panel = load()
    report = write_report(records, baseline(context, panel), diagnosis, manifest)
    (OUT/'REPORT_CN.md').write_text(report, encoding='utf-8')


if __name__ == '__main__':
    main()
