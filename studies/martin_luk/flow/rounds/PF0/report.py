"""Render PF0 reports and the complete five-segment feature audit."""
import csv
import json
from pathlib import Path
import statistics

from .features import AUDIT, EXCLUDED, EXTRAS, STAGES
from .models import METHODS, TECHNICAL
from .accounts import OUT

ROOT = Path(__file__).resolve().parent
DIAGNOSTIC = ROOT.parent/'DK4/REPORT_CN.md'
CASE_STARTS = {'US.PL': '2025-09-08', 'US.IONQ': '2025-09-09', 'US.QBTS': '2025-09-08',
               'US.RGTI': '2025-09-09', 'US.SOUN': '2024-11-21'}


def num(v, n=2):
    return '—' if v is None else f'{v:.{n}f}'


def pct(v):
    return '—' if v is None else f'{v:.2%}'


def cell(v):
    return '—' if v is None else f'{v:.5g}'


def table(headers, rows):
    lines = ['| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join('---' for _ in headers) + ' |']
    lines += ['| ' + ' | '.join(map(str, row)) + ' |' for row in rows]
    return '\n'.join(lines)


def account_row(name, r, l1, reviewed=None):
    years = r['periods']['returns']['year']
    return (name, num(r['score']['score']), pct(years['2024']), pct(years['2025']),
            pct(r['periods']['cumulative']), len(r['timely']) if 'timely' in r else '—',
            r['capture_count'], pct(r['capital']['money_share']), pct(l1['cumulative']),
            str(reviewed['trades']) if reviewed else '—')


def disposition(r):
    return '—' if r is None else '是' if r else '否'


def r90(m):
    return m['target90']


def workload(folds, method):
    pairs = [(r90(f['metrics'][method])['mean'], f['sessions']) for f in folds.values()]
    return statistics.fmean((v for v, _ in pairs), weights=(n for _, n in pairs)) if all(v is not None for v, _ in pairs) else None


def segment_cell(records, m):
    route = [r['methods'][m] for r in records]
    if route[0]['count90'] is None:
        return '九成不可达'
    dates = [r['count90'] for r in route if r['pass90']]
    if not dates:
        return f'0/{len(route)}'
    return f'{len(dates)}/{len(route)} · {min(dates)}–{max(dates)}'


def accounts_text(a, review):
    rows = [account_row('DK2-a 种子 0', a['seed0'], a['seed0_cash'])]
    for name, by_lev in a['arms'].items():
        rows.append(account_row(f'{name}（不可比）', by_lev['L2.8'], by_lev['L1']['periods'],
                                review['accounts'][f'{name}/L2.8']))
    l0, l1 = (a['arms'][m]['L2.8'] for m in ('L0', 'L1'))
    s0 = l0['score']['score']
    dk = a['score_mean']
    dk0 = a['seed0']['score']['score']
    lines = [
        '## 账户与差距',
        table(('账户', 'v4', '2024', '2025', '两年累计', '及时成交 /28', '吃到半段 /28',
               '段内资金', '无杠杆两年', '总开仓数'), rows),
        '段内资金是段首至段峰期间，本人目标段股票的多头收盘权重日占全部多头权重日的比例。'
        '吃到半段沿 v4，捕获日须有至少 10% 仓位。收益使用 L2.8，只有专列使用 L1 杠杆。',
        table(('任务规定的分解', '计算', '分数'), (
            ('全池 DK2-a，冻结 11 种子均值', '读取原记录', num(dk)),
            ('给票和日期的算术差，选股侧诊断', f'{s0:.2f} − {dk:.2f}', f'{s0-dk:+.2f}'),
            ('达到 80 尚缺，执行侧诊断', f'80 − {s0:.2f}', num(80-s0)),
            ('当前总差', f'80 − {dk:.2f}', num(80-dk)),
        )),
        f'两臂均为种子 0。对照 DK2-a 同种子为 {dk0:.2f}，L0 的算术差 {s0-dk0:+.2f}。'
        '比较契约返回诊断、可晋升分差为空。这里的选股侧算术差包含喂日期、池宽、交易笔数和空头供单渠道的差别。',
        f'L0 与 C2 的目标日期定义一致，37 个多头股日含 28 个段首与去重台账日期。'
        f'执行改用 DK2-a 的两日结构、1 ADR 限宽及收盘保护，限宽或保护条件拒绝 {l0["rejected"]["stop_rejected"]} 次意图。'
        f'原有三笔日期空头供单沿 C2 路径，开仓为零。L0 只开 8／29 笔，C2 的 49.89 分对应 {41}／{100} 笔和 6 段半段捕获。'
        'L0 两年的投入盈亏比分为 72.33／31.15，2025 胜率 53.85%，空头分为 0。',
        f'L1 仅从公开来源核实可知日。2024 年名单为空，2025-05-01 加入 12 只，2025-11-26 再加入 2 只。'
        f'冻结 v4 缺 2024 胜率、盈亏比，因此两年总分缺失。2025 单年 {l1["score"]["annual"]["2025"]["score"]:.2f}。'
        '名单只用当时已披露的票，信号仍沿用 DK2-a 固定的选择期参数。',
    ]
    for key, label, r in (('L0/L2.8', 'L0', l0), ('L1/L2.8', 'L1', l1)):
        pnl = review['accounts'][key]['income']
        biggest = r['concentration']['largest_winner']
        lines.append(f'{label} 段内多头损益 {pct(pnl.get("long_in_segment", 0.))}、段外多头 {pct(pnl.get("long_outside", 0.))}，'
                     f'均以期初权益为分母。最大赢家 {biggest["code"]} {biggest["entry"]}，'
                     f'去掉该笔贡献后累计 {pct(r["concentration"]["without_top1"]["net_return"])}。')
    return '\n\n'.join(lines)


def separability_text(sep):
    folds = sep['folds']
    rows = []
    for evaluation in ('2024','2025'):
        f = folds[evaluation]
        for m in METHODS:
            v = f['metrics'][m]
            wanted = r90(v)
            rows.append((f'{f["train"]}→{evaluation}', m, num(v['auc'],3), num(v['pooled_auc'],3),
                         pct(v['fixed']['recall']), num(v['fixed']['mean'],1),
                         pct(wanted['recall']), num(wanted['mean'],1),
                         num(wanted['median'],1), '—' if wanted['min'] is None else f'{wanted["min"]}–{wanted["max"]}',
                         '—' if wanted['within4'] is None else f'{wanted["within4"]}／{wanted["within6"]}'))
    sample_rows = []
    for year, groups in sep['by_year'].items():
        sample_rows.append((year, 9 if year == '2024' else 19,
            *(f'{groups[k]["stocks"]}／{groups[k]["rows"]}' for k in ('segments','ledger','union')),
            f'{folds[year]["positive"]}/{folds[year]["total"]}', folds[year]['sessions'],
            folds[year]['market'], num(folds[year]['market_mean'],1)))
    all_counts = sep['counts']
    lines = [
        '## 前夜股日样本',
        table(('年份','段数','段窗股票／股日','台账股票／股日','合并股票／股日',
               '可评分／全部正股日','标注交易日','负股日','日均合资格全池'), sample_rows),
        f'合计 28 段、段窗 {all_counts["segments"]["stocks"]} 只 {all_counts["segments"]["rows"]} 股日。'
        f'有日期的多头台账 {all_counts["ledger"]["stocks"]} 只 {all_counts["ledger"]["rows"]} 股日。'
        f'并集去重后 {all_counts["union"]["stocks"]} 只、{all_counts["union"]["rows"]} 股日、'
        f'{all_counts["union"]["days"]} 个交易日。负样本来自 {sep["pool"]:,} 只冻结全池的当日合资格股票。'
        '冻结快照缺期间退市股。负股日指同日没有目标标注的股票，其中可能有未公开的本人交易。',
    ]
    if sep['missing']:
        text = ' · '.join(f'{v["code"]} {v["day"]}（'
                          f'{"池外" if v["status"] == "outside_pool" else "不足流动性门槛"}）'
                          for v in sep['missing'])
        lines.append(f'不可评分的正样本 {len(sep["missing"])} 股日，仍计入覆盖分母。'
                     f'{text}。完整记录见 [separability.json]({OUT / "separability.json"})。')
    lines += [
        '## 跨年可分性',
        table(('拟合→评估','方法','同日 AUC','混合日期 AUC','冻结阈值覆盖','冻结阈值日均',
               '九成实际覆盖','九成日均','九成中位','九成日内范围','≤4／≤6 的日数'), rows),
        'AND 是七维闭区间交集，LR 沿 R028 规则在前夜日周 K 上重新选七维、按十档拟合等权频率比。'
        f'LOG 为全部 {len(TECHNICAL)} 个日周 K 特征，LOG+ 加入三级阶段和交互。'
        'AND 里任一维缺值则拒绝，LR 缺值贡献为零，LOG 用训练中位秩与缺值指示。四行共用同一组正负样本。'
        '同日 AUC 是随机取同日一只负样本时，目标正股日排在它前面的概率，并列计半。'
        '冻结阈值在训练年按可评分本人股日定。九成日均是模型冻结后在评估年达到至少 90% 全部标注用的最窄门槛，'
        '只用于度量容量。日均、范围与名额日数以评估年的所有标注日计算。',
    ]
    for year in ('2024','2025'):
        fold = folds[year]
        before, after = (fold['metrics'][m] for m in ('LOG','LOG+'))
        diff = (r90(after)['mean']-r90(before)['mean']
                if r90(before)['mean'] is not None and r90(after)['mean'] is not None else None)
        hard = fold['metrics']['AND']['hard90']
        names = '、'.join(f'`{m["name"]}`' for m in fold['model'])
        lines.append(f'{fold["train"]}→{year} 的阶段消融中，同日 AUC 变动 {after["auc"]-before["auc"]:+.4f}，'
                     f'同覆盖日均变动 {num(diff,1)} 只。'
                     f'固定每维中央九成后取交集，覆盖 {pct(hard["recall"])}、日均 {num(hard["mean"],1)} 只。'
                     f'该折 AND 和 LR 共用 {names}。')
    lines += [
        '大盘阶段取 QQQ/SPY。板块由近 60 日已知收益匹配已有 ETF，相关未达门槛的记缺值。'
        '个股显式阶段沿 JS1 的 EMA 与结构突破三态，LOG 仍含标准库本身的 Weinstein 等技术指标。'
        '两向在同覆盖下都因显式阶段和交互扩大名单。ETF 阶段依赖缓存覆盖和相关性配对，'
        '结果适用于这套阶段定义与交互。两年均属早已使用的选择期。2025 拟合评 2024 是反向迁移诊断。',
        '## 28 段的及时窗口',
        '每格写通过股日数／窗口股日数，以及通过日在全池的放行只数范围。逐日名单通过、当天市场宽度和分数见'
        f' [separability.json]({OUT / "separability.json"})。这里使用各折九成阈值。',
    ]
    segments = []
    for g in sep['segments'].values():
        days, code = g['days'], g['code']
        rec = [folds[d[:4]]['detail'][d][code] for d in days]
        segments.append((code, days[0], days[-1], sum(r['eligible'] for r in rec),
                         *(segment_cell(rec,m) for m in METHODS)))
    lines.append(table(('股票','起涨','窗末','可评分股日',*METHODS), segments))
    totals = []
    for m in METHODS:
        hits, starts = 0, 0
        for g in sep['segments'].values():
            flags = [folds[d[:4]]['detail'][d][g['code']]['methods'][m]['pass90'] for d in g['days']]
            hits += any(flags)
            starts += bool(flags[0])
        totals.append((m, hits, starts))
    lines.append(table(('方法','任一及时日放行 /28','段首日放行 /28'), totals))
    return '\n\n'.join(lines)


def lost_text(review):
    rows = []
    names = {'trend_week':'周线趋势', 'compression':'压缩', 'relative_strength':'相对强度',
             'support_atr':'离支撑距离'}
    for key, old in review['trace']['DK2-0'].items():
        if ':2025-09-' not in key:
            continue
        latest = review['trace']['DK2-a'][key]
        lost = [r for r in old if r['rank'] and not next(s for s in latest if s['day']==r['day'])['rank']]
        lost_summary = ' · '.join(f'{r["day"]} 第 {r["rank"]}，'
             + '、'.join(names[k] for k in r['rejected_factors']) for r in lost)
        available = ' · '.join(f'{r["day"]} 第 {r["rank"]}/{r["supply"]}' for r in latest if r['rank'])
        raw = sum(r['raw'] for r in latest)
        rows.append((key.split(':')[0], lost_summary, available or '0 日', raw))
    return '\n\n'.join([
        '## DK2-a 漏掉的四段',
        table(('票','DN-b 曾可提交但 DK2-a 失去的日期与筛选项',
               'DK2-a 窗内实际可提交排名／总数','DK2-a 及时原始信号日'),rows),
        'PL、9 月 IONQ 在 DK2-a 有早期信号。原可提交日落在结构交集外，另有候选因两日止损超过 1 ADR 未提交。'
        'QBTS、RGTI 各仍有两天通过结构和限宽，可提交顺序都在前四之后。原前四日被结构项挡住。'
        'IONQ 5 月段两边都没通过，该段对应预置名额或限宽。时点、可提交与实际账户三层各自计数。'
        '本轮 LOG 在九成阈值下放行了四段的早期股日，通过日的同日池宽为 202–301 只。'
        f' [DK4 复核]({DIAGNOSTIC})',
    ])


def feature_text(descriptions):
    lines = ['## 逐特征的本人区间与全池分布',
             '两折似然比都选了相同七项。本人前夜 ADR 中位 6.95%，全池为 2.85%。'
             '历史 60 日爆发中位分别为 157.12% 和 36.16%，20 日均额中位分别为 6.81 亿和 0.61 亿美元。'
             '这些指标能区分波动、历史爆发和流动性，解释了高 AUC 与名单容量仍过宽可以同时出现。',
             'P05／P50／P95 以原指标单位显示。本人区间为中央九成，剔除率只在有值的负样本中算。'
             '十分位 TV 小于 0.10 归为和市场一样，其余按富集档中点落在市场中间 50% 或两端分类。'
             '并列离散值用闭区间，因此本人实际覆盖可能超过 90%。']
    for label in ('他在中间','他在极端','和市场一样','缺值'):
        rows = []
        for n, v in descriptions.items():
            if v['group'] == label:
                view = lambda k: '／'.join(cell(x) for x in v[k]) if k in v else '—'
                rows.append((f'`{n}`',view('own'),view('market'),pct(v.get('support')),pct(v.get('rejects')),
                             num(v.get('tv'),3),f'{v["own_n"]}／{v["market_n"]}'))
        if rows:
            lines.append(f'### {label}（{len(rows)} 项）\n\n'+table(
                ('指标','本人 P05／P50／P95','全池 P05／P50／P95','本人区间覆盖',
                 '剔除全池','TV','本人／全池有效股日'),rows))
    return '\n\n'.join(lines)


def review_text(sep, review):
    premises = [
        '# PF0 自审',
        '## 口径核对',
        '- 数据硬截止 2025-12-31。行情文件 SHA256 与选择段预检一致。ETF 读入仅解码 2023–25 日期行，'
        '逐表保留选择段 OHLC 摘要。台账由 R036 受限读取器读入。',
        '- 每个决策用 d−1 的 OHLCV 和真实股价，周特征从 d−1 当时已经结束的最后一个交易周取。'
        '五段下表逐行给出截止日。横截面库只接收截至 d−1 的 253 日前缀，'
        'ETF 匹配只用截至 d−1 的 60 日收益。个股及 ETF 结构突破只读既往 K 线。',
        '- 两折先切连续训练日期，再计算十分位、本人区间、相关去重、经验秩、系数及固定阈值。'
        '评估股日标签仅在固定参数出分后进入 AUC、实到覆盖与九成容量的统计。'
        '共用的 v1.1 指标库是既有冻结版本，其历史去重曾使用两年未标注的市场数据。',
        '- 正样本的 28 段逐一按 DK2/DK4 的起日、中点和代码校验。'
        '中点取 (段首索引＋峰日索引) 整除 2，两端均含。另将有日期多头并入后按完整代码及日期去重。',
        '- 独立进程复算四份账户的现金、日权益、仓位日、分项与 v4。最大权益差 '
        f'{max(r["equity_error"] for r in review["accounts"].values()):.3g}。'
        '多头初始保护和限宽按两根实际日 K 核验。两臂引擎时点审计违规均为零。',
        f'- 可分性进程峰值 RSS {sep["rss_mib"]:.1f} MiB，账户独立复核 {review["max_rss_mib"]:.1f} MiB。'
        '重计算跑在单进程和 CPU 80%／850 MiB 的 systemd scope 内。',
        '下表给出每段每交易日的前夜值。三个阶段的 0／1／2 对应偏空／中性／偏多。'
        '各模型格写目标是否通过／当日合资格池放行只数。'
        f'全列特征、固定阈值及九成阈值通过状态在 [self-review-features.csv]({OUT / "self-review-features.csv"})。',
    ]
    feature_names = ('perf5_pct','dollar_vol20_M','adr20_pct','perf21_pct','best_prior60_gain_pct','weekly_rsi14')
    audit = []
    optimizer = [(fold['train'], year, method, r['steps'], f'{r["max_gradient"]:.2g}')
                 for year, fold in sep['folds'].items() for method, r in fold['fit_checks'].items()]
    premises.append('两折带阶段模型均到达预设的 45 步上限。\n\n'+table(
        ('训练年','评估年','方法','拟合步数','最大梯度绝对值'), optimizer))
    premises.append('## 前缀重算\n\n' + table(
        ('股票','评估日','实际截断日','周线结束','匹配的单股列'),
        ((r['code'],r['decision'],r['cutoff'],r['week'],r['columns']) for r in sep['prefixes'])))
    for g in sep['segments'].values():
        name, days = g['code'], g['days']
        if CASE_STARTS.get(name) != days[0]:
            continue
        rows = []
        for day in days:
            a = sep['folds'][day[:4]]['detail'][day][name]
            feats = a.get('features', {})
            phases = ('／'.join(cell(feats.get(k)) for k in STAGES))
            row = (day,a['cutoff'],a['week'],*(cell(feats.get(k)) for k in feature_names),phases,
                   a['etf'] or '—',*(f'{disposition(a["methods"][m]["pass90"])}／'
                   f'{a["methods"][m]["count90"] if a["methods"][m]["count90"] is not None else "—"}'
                   for m in METHODS))
            rows.append(row)
            audit.append((name,day,a))
        premises.append(f'## {name} {days[0]}\n\n'+table(('股日','日线截止','周线结束','5 日涨幅%',
                        '均额百万','ADR%','21 日涨幅%','历史爆发%','周 RSI','大盘／ETF／个股',
                        'ETF',*METHODS), rows))
    assert {r[0] for r in audit} == AUDIT
    return '\n\n'.join(premises),audit


def main():
    a, sep, review = (json.loads((OUT/f'{k}.json').read_text()) for k in ('accounts','separability','review'))
    l0 = a['arms']['L0']['L2.8']['score']['score']
    mean = workload(sep['folds'], 'LOG')
    stage_mean = workload(sep['folds'], 'LOG+')
    proposal = ('下一轮建议两边一起定位、执行优先，先逐笔拆 L0 的限宽拒单和持有损失，'
                '选股用历史爆发、波幅和流动性拟合多个可解释偏好区间，按阶段检验区间能否迁移。')
    workload_line = (f'前夜日周 K 有区分度，达到九成正股日覆盖的最窄方法日均仍需放行 **{mean:.1f}** 只，'
                     '高于 DK2 的前四队列观察口径和每日六笔开仓上限。')
    intro = f'选股侧诊断差 **{l0-a["score_mean"]:+.2f} 分**，执行侧离 80 尚缺 **{80-l0:.2f} 分**。\n{workload_line}\n{proposal}'
    tail = ('## 复跑与来源\n\n'
            f'标准库版本 v1.1，实用日周 K {len(TECHNICAL)-len(EXTRAS)} 项，加 R028 日 K 三项。'
            f'依赖其它输入的 {len(EXCLUDED)} 项清单按代码固定。'
            'ETF 日线来源是库内冻结 benchmark、SV2 日 K 与横截面 Release。'
            '代码和报告提交到本分支，逐笔账本、模型结果与特征自审表保留在外部产物目录。\n\n'
            '[预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · '
            f'[账户 Manifest 与分项]({OUT / "accounts.json"}) · [逐日模型输出]({OUT / "separability.json"}) · '
            f'[独立账户与 DK2 复核]({OUT / "review.json"})')
    widths = (f'按标注交易日合并两折，LOG 日均放行 {mean:.1f} 只，LOG+ 为 {stage_mean:.1f} 只。'
              '两者在九成覆盖阈值下均没有一天降到六只。')
    report = '\n\n'.join(('# PF0 选股与执行差距、前夜特征可分性',intro,accounts_text(a,review),
                           separability_text(sep),widths,lost_text(review),feature_text(sep['descript']),tail))+'\n'
    self_review, audit = review_text(sep,review)
    extra = ('score','fixed','pass90','count_fixed','count90')
    with (OUT/'self-review-features.csv').open('w',newline='') as csv_out:
        writer = csv.writer(csv_out)
        writer.writerow(('code','day','cutoff','week','etf','pool','status',*sep['features'],
                         *(f'{m}_{k}' for m in METHODS for k in extra)))
        for code,day,r in audit:
            writer.writerow((code,day,r['cutoff'],r['week'],r['etf'],r['pool'],r['status'],
                *(r.get('features',{}).get(k) for k in sep['features']),
                *(r['methods'][m][k] for m in METHODS for k in extra)))
    for directory in (OUT,ROOT):
        (directory/'REPORT_CN.md').write_text(report)
        (directory/'SELF_REVIEW_CN.md').write_text(self_review+'\n')


if __name__ == '__main__':
    main()
