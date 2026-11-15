"""Render saved R040 evidence without reading market data or the ledger."""
from collections import defaultdict
import argparse
import csv
import statistics

from studies.martin_luk.flow.r040_search import OUT, read


def table(headers, rows):
    return '\n'.join(['| ' + ' | '.join(map(str, headers)) + ' |',
                      '|' + '|'.join(['---']*len(headers)) + '|'] +
                     ['| ' + ' | '.join(map(str, row)) + ' |' for row in rows])


def pct(value):
    return '未量' if value is None else f'{100*value:.2f}%'


def part(parts, name, digits=4):
    value = parts.get(name,{}).get('score')
    return '缺失' if value is None else f'{value:.{digits}f}'


def diagnosis():
    saved = read(OUT / 'diagnosis.json')
    lines = ['# R040 第一段：RU 全市场行为差距', '',
             '本段先恢复被误删的 R039 中间账户，再分析行为；没有选择新参数，也没有回改 R039。', '',
             '## 重建核对', '',
             '以已提交 6101dbe 的引擎、RU 并集、D25 管理和20交易日名单重建。三档总分、年度五项、原始 measured、逐层覆盖和峰敞口均与 R039 execution.json 逐字段一致；账户序列化、将独立路由名 audit_watch_retry 统一为 r039_retry（含嵌套持仓快照）后，与树外独立账户逐字段一致。', '']
    lines.append(table(['档', 'v4', '吃到/28', '2024收益', '2025收益', '账户规范JSON SHA256', '撮合秒'],
        [(lev, f"{row['score']['score']:.9f}", row['layers']['annual']['all']['counts']['capture'],
          pct(row['attribution']['2024']['return']), pct(row['attribution']['2025']['return']),
          row['reconstruction']['account_sha256'], f"{row['reconstruction']['replay_seconds']:.3f}")
         for lev,row in saved.items()]))
    lines += ['', '独立参照：`/root/replication-jobs/r039-audit/independent/B_RU-{档}-2_account.json`，文件摘要见 diagnosis.json；未复制快照。', '',
              '## 行为表与偏离', '',
              '笔数按入场年；胜率、均赚亏和赢亏持有期只算真实已平仓，期末虚拟清仓排除。收益分母为每笔累计实际买入金额（含加仓），包括费用和空头借券。单票与总敞口是收盘峰值，允许涨价自然漂移；不是盘中峰值或强制卖回上限。', '']
    targets = {'2024': (423,.25,.15,-.03), '2025': (940,.22,.141,-.021)}
    headers = ['档/年', '笔数（偏离）', '胜率（百分点差）', '均赚（百分点差）', '均亏（百分点差）', '单票峰值', '总敞口峰值', '赢/亏持有日', '同时持仓均值/峰值']
    rows = []
    for lev in ('L1','L2.8'):
        for y,b in saved[lev]['behavior'].items():
            n,w,m,l = targets[y]
            diff = lambda value,target: f'{pct(value)}（{(value-target)*100:+.2f}）'
            rows.append([lev+'/'+y, f"{b['entries']}（{b['entries']/n-1:+.1%}）",diff(b['win_rate'],w),
                         diff(b['mean_win'],m),diff(b['mean_loss'],l),pct(b['single_peak']),pct(b['gross_peak']),
                         f"{b['holding_win']:.2f}/{b['holding_loss']:.2f}",f"{b['concurrent_mean']:.2f}/{b['concurrent_peak']}"])
    lines.append(table(headers, rows))
    lines += ['', '本人目标依次为423/940笔、25%/22%、+15%/+14.1%、−3%/−2.1%、单票25%～30%、总敞口约280%；L1受100%档位约束，不能按280%目标评价其杠杆可达性。本人没有完整赢亏持有日均值与同时持仓分布目标，这两项只报告，不编造误差。', '',
              '## 亏损机制拆分', '',
              '下表每格为亏损笔数/平均投入收益；加仓与未加仓互斥，跳空与其他互斥，两组划分之间重叠，不能重复相加。初始止损为首仓真实成交止损距离。', '']
    lines.append(table(['档/年','初始止损均值/中位','跳空止损亏单','其他亏单','加过仓亏单','未加仓亏单'],
        [[lev+'/'+y,pct(b['stop_width_mean'])+'/'+pct(b['stop_width_median'])] +
         [str(b['loss_groups'][k]['n'])+'/'+pct(b['loss_groups'][k]['mean_loss']) for k in ('gap_stop','other','added','unadded')]
         for lev in ('L1','L2.8') for y,b in saved[lev]['behavior'].items()]))
    lines += ['', '偏离最大的三项是：2024验收803笔比423笔多89.8%，2025均亏−4.37%约为本人2.08倍，单票收盘峰值2024/25为65.28%/57.06%，明显超过25%～30%。2025未加仓亏单平均−4.44%，加仓亏单−4.12%，因此不能把均亏过大主要归咎于加仓；初始止损均值3.65%、中位3.82%已偏宽，跳空组129笔均亏−6.89%。若只用“其他亏单”的均值替代跳空组，整体均亏机械上会少0.697个百分点，这是分组均值桥，不是可实现的跳空过滤收益。', '',
              '## 逐项旋钮归因与搜索方向', '',
              '- 年笔数：RU把原生和似然两路并入同一每日4笔、同时11只和总资金约束；先原生、再似然、最后名单。2024供给过多而2025不足，不能只增大所有年份的同一个名额。检查K、两路候选配额、每日新开和持仓上限，并报告拒单分布。',
              '- 胜率与均赚：入场供给与止损夹取会改变两者；持有、EMA离场、加仓时机和分批固定。v4对≤30%胜率给满分，所以搜索必须使用无封顶的行为距离。',
              '- 均亏：当前止损夹1%～5%、上限半ADR，宽止损与跳空均可能放大亏损；加仓预算仍按请求风险而非资金受限后的首仓实际风险确定。上表是完整亏单的分层描述，不能当作已做控制实验的因果贡献；联合搜索分别测试止损、入场跳过和整笔风险上限。',
              '- 单票峰值：首仓D25请求25%，确认加仓目标30%，随后允许价格上涨或权益下降引起占比漂移。搜索加仓当时市值上限，保留漂移，不按涨价后比例卖回。',
              '- 总敞口和同时只数：由下单资金上限、持仓名额和持有期共同决定；只调下单上限，不启用收盘强制减仓。赢亏持有日只作诊断，因为本轮不调A类退出机制。', '',
              '已读树外 knobs/REPORT_CN.md：每日新开2、似然K=3在其D25底座两年行为距离均改善，但年度收益/覆盖异号；止损上限3%只在2025行为改善；proof_risk关闭、winner_target_weight=25%可改善行为距离但不能直接晋升。该任务底座不是RU，本轮只据此定范围，所有联合结果必须在RU重测。', '',
              '## 环境、勘误与边界', '',
              '21项冻结输入摘要、54条选择期台账摘要沿R036，唯一台账入口为R036受限读取器；未解码/显示2026行，没有新数据、G1、策略晋升或历史记账修改。单进程、BLAS单线程、CPU30%（首个失败调用40%）、850MiB硬内存与0 swap；本段累计峰值见 diagnosis_checks.json。',
              '重建首跑只替换max_gross而遗漏L1资金档位的费率与含费限制，分项断言拦截；改用capital.candidate_rules后评分完全一致。第二次对比内存tuple与JSON list发生类型差异，改为规范JSON后逐字段比较；没有改变候选、行情或撮合算术。失败日志留在本轮work，轮末只留摘要。',
              '两年已反复研究，静态股票池、公开赢家池和日K同收成交代理的限制沿R039。本段没有把诊断分层当作因果消融或新样本外证据。', '']
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(lines))


def trials():
    import json
    with (OUT/'trials.jsonl').open() as stream:
        return [json.loads(line) for line in stream]


def marginals():
    plan = read(OUT/'plan.json')
    samples = trials()
    grouped = defaultdict(list)
    keys = list(plan['ranges'])+['initial_mode']
    for row in samples:
        base = plan['baseline'][row['fold']]['distance']
        for key in keys:
            value = row['theta'][key]
            if key=='initial_risk' and row['theta']['initial_mode']!='risk':
                continue
            if key=='initial_mode':
                label = value
            elif value==plan['defaults'][key]:
                label = '默认'
            else:
                lo,hi = plan['ranges'][key]
                band = min(2,max(0,int(3*(value-lo)/(hi-lo))))
                label = ('低','中','高')[band]
            grouped[row['fold'],key,label].append((row,base))
    data = []
    def average(values):
        values = [v for v in values if v is not None]
        return statistics.fmean(values) if values else None
    for (fold,key,label),rows in sorted(grouped.items()):
        data.append(dict(fold=fold,knob=key,band=label,n=len(rows),
            distance_delta=statistics.fmean(r['metric']['distance']-base for r,base in rows),
            relative_distance_delta=statistics.fmean((r['metric']['distance']-base)/base for r,base in rows),
            capture_delta=statistics.fmean(r['metric']['capture_sum']-plan['baseline'][fold]['capture_sum'] for r,_ in rows),
            feasible_fraction=statistics.fmean(r['feasible'] for r,_ in rows),
            entries=statistics.fmean(r['metric']['behavior']['entries'] for r,_ in rows),
            mean_loss=average(r['metric']['behavior']['mean_loss'] for r,_ in rows),
            single_peak=statistics.fmean(r['metric']['behavior']['single_peak'] for r,_ in rows)))
    with (OUT/'marginal_effects.tsv').open('w') as stream:
        writer = csv.DictWriter(stream,fieldnames=list(data[0]),delimiter='\t')
        writer.writeheader()
        writer.writerows(data)
    text = ['# R040 旋钮边际分组表','','每行是预登记随机池中该参数取值档的训练结果均值；Δ距离为负才改善，未用验证值或v4。连续/整数搜索区间均分三档，默认值另组，首仓风险在weight模式中不生效而排除。每项同时变动同组或其他旋钮，因此这是带样本数的边际关联，不是隔离其余变量的因果效应；第1级capture约束失败也保留。完整数表见[marginal_effects.tsv](marginal_effects.tsv)。','']
    text.append(table(['训练折','旋钮','档','n','Δ距离','Δ距离/基点','Δcapture之和','可行比例','笔数','均亏','单票峰值'],
        [[r['fold'],r['knob'],r['band'],r['n'],f"{r['distance_delta']:+.5f}",pct(r['relative_distance_delta']),
          f"{r['capture_delta']:+.3f}",pct(r['feasible_fraction']),f"{r['entries']:.1f}",pct(r['mean_loss']),pct(r['single_peak'])] for r in data]))
    (OUT/'MARGINAL_EFFECTS_CN.md').write_text('\n'.join(text)+'\n')


def results():
    plan = read(OUT/'plan.json')
    selections = read(OUT/'selections.json')['selections']
    validation = read(OUT/'validation.json')
    result = read(OUT/'results.json')
    samples = trials()
    cases = result['cases']
    summary = '；'.join(f"{name} {case['profiles']['L2.8']['2']['score']['score']:.6f}分/{case['profiles']['L2.8']['2']['layers']['annual']['all']['counts']['capture']}段"
                        for name,case in cases.items())
    highest = max((case['profiles']['L2.8']['2']['score']['score'] for case in cases.values()),default=None)
    verdict = ('所有行为合格项的完整v4仍低于原RU 52.930803和v5 57.566639，是有收益代价的拟合分支，不是总体改进。'
               if highest is not None and highest<52.930802845434 else
               '行为合格项仍未超过v5 57.566639，不作完整系统晋升。' if highest is not None and highest<57.566639 else
               '是否接受还须读取所有分项与可信检查。')
    lines = ['# R040：全市场 B 类行为拟合搜索','',
             f'实际随机试验 {len(samples)} 个配置，最终通过两年行为改善及完整第1级capture护栏的配置 {len(cases)} 个；完整版本仍v5。', '',
             (summary+'。'+verdict) if cases else '没有最终合格配置，不以失败候选补齐前三。', '',
             '第一段[诊断](DIAGNOSIS_CN.md)已先提交cc8d714，恢复RU三个账户并逐字段核对R039分项和独立账户；第二段[预登记](PLAN_CN.md)为8f87a9c。搜索不使用v4或账户收益，所有抽样配置与源码指纹在plan.json；两年历史已反复使用，本轮是条件交叉拟合研究，不是独立样本外。', '',
             '## 预算、试验数与选择封存', '']
    counts = defaultdict(list)
    for r in samples:
        counts[r['fold']].append(r)
    lines.append(table(['训练折','计划/实际','第1级可行数','训练距离改善且可行','封存入选','计时秒'],
        [[fold,f"{plan['fold_trials']}/{len(counts[fold])}",sum(r['feasible'] for r in counts[fold]),
          read(OUT/f'sealed-{fold}.json')['eligible'],','.join(r['id'] for r in selections[fold]) or '无',
          f"{sum(r['wall_seconds'] for r in counts[fold]):.1f}"] for fold in plan['pools']]))
    lines += ['',f"训练摘要只存trials.jsonl一行/试验，共{len(samples)}行；逐配置验证{len(validation['checks'])}次，未按验证结果替补或重排名。年度候选池不重复，簇留一另有预抽池；重建、计时和工程修正的重跑另见SELF_REVIEW_CN.md，不混作新候选。",'',
              '## 两个年度方向和簇留一', '',
              '各折先封存训练前三，所有封存完成后才开启逐配置一次验证；下表按预登记训练相对改善顺序，不按验证结果排序。年间验证平仓起步，最终验收另跑连续2024–25账户。', '']
    lines.append(table(['配置','训练→验证','训练距离/基点','验证距离/基点','训练capture/基点','验证capture/基点','通过'],
        [[r['id'],r['train']+'→'+r['test'],
          f"{r['training']['distance']:.5f}/{plan['baseline'][r['train']]['distance']:.5f}",
          f"{r['validation']['distance']:.5f}/{plan['baseline'][r['test']]['distance']:.5f}",
          f"{r['training']['capture_sum']:.3f}/{plan['baseline'][r['train']]['capture_sum']:.3f}",
          f"{r['validation']['capture_sum']:.3f}/{plan['baseline'][r['test']]['capture_sum']:.3f}",
          '是' if r['passed'] else '否'] for r in validation['checks']]))
    lines += ['', '簇训练窗口为2025年1–8月及11月4日起，彼此独立平仓；测试9月2日至11月3日，覆盖9–10月簇最后的TSLA峰。跨窗段剔除，分段笔数目标按交易日比例折算；公开月统计缺失，不能解释为完全复原本人该簇行为。2024训练也剔除跨到2025峰的SOFI段，最终完整28段验收恢复。', '']
    if result['rejected']:
        lines += ['连续账户的额外第1级护栏拒绝项：', '',table(['配置','原因','capture之和/基点','吃到段数'],
            [[name,r['reason'],f"{r['capture_sum']:.4f}/{r['baseline_sum']:.4f}",r['capture_count']] for name,r in result['rejected'].items()]),'']
    if not cases:
        lines += ['没有合格的最终前3，不把单年好结果补为“两向通过”。本轮没有新配置可用于完整三级交付；年度/簇封存候选与失败原因仍全部保留。','']
    else:
        lines += ['## 保留配置与完整三级阶梯','','第0级为同一B配置下PE喂票重放，仍含本人日期和段峰；第1级固定本人名字、自己的触发；第2级全市场真实名单。原R039第0级79.804320与diag-transfer因果再买76.607018是不同资格基准，不能把本表相邻差值全部解释为纯入场损失。L1/L2/L2.8是档位允许上限，实际下单总敞口上限取该档与配置gross的较小者。','']
        lines.append(table(['参数']+list(cases),[[k]+[r['theta'][k] for r in cases.values()] for k in plan['defaults']]))
        rows = []
        for name,case in cases.items():
            for lev,levels in case['profiles'].items():
                cell = lambda level:f"{levels[level]['score']['score']:.6f}/{levels[level]['layers']['annual']['all']['counts']['capture']}"
                row = levels['2']
                baseline = {'L1':35.649809,'L2':41.793992,'L2.8':57.566639}[lev]
                rows.append([name+'/'+lev,cell('0'),cell('1'),cell('2'),f"{row['score']['score']-baseline:+.6f}",
                             pct(row['attribution']['2024']['return']),pct(row['attribution']['2025']['return'])])
        lines.append(table(['配置/档','0级分/段','1级分/段','2级分/段','2级较v5','2024收益','2025收益'],rows))
        original = read(OUT.parent/'R039/execution.json')['RU']['L2.8']
        lines += ['', '与原RU逐级对照：', '',table(['配置','0级增减','1级增减','2级增减','1→2掉分','较原1→2差值'],
            [[name]+[f"{case['profiles']['L2.8'][k]['score']['score']-original[k]['score']['score']:+.6f}" for k in ('0','1','2')]+
             [f"{case['profiles']['L2.8']['2']['score']['score']-case['profiles']['L2.8']['1']['score']['score']:+.6f}",
              f"{(case['profiles']['L2.8']['2']['score']['score']-case['profiles']['L2.8']['1']['score']['score'])-(original['2']['score']['score']-original['1']['score']['score']):+.6f}"]
             for name,case in cases.items()]),'',
             '第0→1差距缩小不能单独算入场改善：B参数也改变了第0级执行锚点。两个结果仍须按完整全市场收益和1→2损失判断；行为距离改善不抵消这些收益退步。','']
        lines += ['', '## 第2级分项与行为','','分项为冻结v4原始分，收益/覆盖/盈亏比/胜率/空头；年度有效权重2024为90、2025为100。胜率≤30%一律100分，盈亏比和收益也封顶；行为损失没有沿用这些封顶。全部三级分项另见[SCORES_CN.md](SCORES_CN.md)。','']
        lines.append(table(['配置/档/年','年度v4','收益分','覆盖分','盈亏比分','胜率分','空头分'],
            [[name+'/'+lev+'/'+y,f"{row['score']['annual'][y]['score']:.6f}"]+
             [part(row['score']['annual'][y]['parts'],p)
              for p in ('return','coverage','payoff','win','short')]
             for name,case in cases.items() for lev,levels in case['profiles'].items() for row in (levels['2'],) for y in ('2024','2025')]))
        lines += ['',table(['配置/档/年','新开/闭合','胜率','均赚','均亏','单票峰值','总敞口峰值','赢/亏持有日','同持均/峰'],
            [[name+'/'+lev+'/'+y,f"{b['entries']}/{b['closed']}",pct(b['win_rate']),pct(b['mean_win']),pct(b['mean_loss']),
              pct(b['single_peak']),pct(b['gross_peak']),f"{b['holding_win']:.2f}/{b['holding_loss']:.2f}",
              f"{b['concurrent_mean']:.2f}/{b['concurrent_peak']}"]
             for name,case in cases.items() for lev,levels in case['profiles'].items() for y,b in levels['2']['behavior'].items()]),'']
        baseline_behavior = read(OUT/'diagnosis.json')
        lines += ['空头s_Z15供给、管理、基础风险及借券/融资输入固定；下面单列资金与名额竞争造成的实际成交变化。','',
                  table(['配置/档/年','多头新开','空头新开','原RU空头新开','空头差量'],
                    [[name+'/'+lev+'/'+y,b['long_entries'],b['entries']-b['long_entries'],
                      baseline_behavior[lev]['behavior'][y]['entries']-baseline_behavior[lev]['behavior'][y]['long_entries'],
                      (b['entries']-b['long_entries'])-(baseline_behavior[lev]['behavior'][y]['entries']-baseline_behavior[lev]['behavior'][y]['long_entries'])]
                     for name,case in cases.items() for lev,levels in case['profiles'].items() for y,b in levels['2']['behavior'].items()]),'']
        lines += ['本人公开423/940笔来自年度胜负合计；本研究按入场年计新开，另列真实闭合数，跨年与年末未平有口径差异。本人赢亏持有期和完整同持分布无目标，不把模型的数值当本人。','',
                  '## 段内外收益与利润集中度','','金额按损益发生日、段内外互斥，融资另列；下表均除以当年起始权益。前三笔/净利在净利很小时会很大或为负，不等于前三笔胜率。','']
        lines.append(table(['配置/档/年','段内','段外','融资/余项','净收益','前三笔/净利','去最大一笔'],
            [[name+'/'+lev+'/'+y]+[pct(a[k]) for k in ('inside_return','outside_return','residual_return','return','top3_share','without_top1_return')]
             for name,case in cases.items() for lev,levels in case['profiles'].items() for y,a in levels['2']['attribution'].items()]))
        score_rows = []
        for name,case in cases.items():
            for lev,levels in case['profiles'].items():
                for level,row in levels.items():
                    for y,annual in row['score']['annual'].items():
                        score_rows.append([name,lev,level,y,f"{annual['score']:.9f}"]+
                            [part(annual['parts'],p,9)
                             for p in ('return','coverage','payoff','win','short')])
        (OUT/'SCORES_CN.md').write_text('# R040 全三级分项\n\n'+table(['配置','档','级','年','年度v4','收益','覆盖','盈亏比','胜率','空头'],score_rows)+'\n')
    if (OUT/'diagnostic_results.json').exists() and read(OUT/'diagnostic_results.json')['cases']:
        lines += ['', '未通过配置按验证前冻结的诊断顺序补足报表，完整三级/三档、分项、行为和损益见[失败配置诊断](DIAGNOSTIC_RESULTS_CN.md)；它们没有列入上述合格集合，也没有替补验证。','']
    lines += ['', '## 旋钮边际表与验收解释','','全部旋钮取值档、样本数、行为距离变化、capture和可行率见[MARGINAL_EFFECTS_CN.md](MARGINAL_EFFECTS_CN.md)与[marginal_effects.tsv](marginal_effects.tsv)。这是预登记随机干预组合下的边际关联，不能单凭此表声称某个旋钮的独立因果贡献。','','两年行为距离下降不自动等于账户收益进步。是否超过v5/L2.8 57.566639、是否达到80，以及L1收益、去最大单笔与段内外来源必须一起读取；没有独立G1或生产晋升。','','## 复核与边界','','全部关键分数、年度分项、28段capture、段内外和峰敞口由独立事件向量及计分公式重算；风险金额和实际首仓R逐笔核对。执行前缀、完整测试、外部独立复核和工程勘误详见[SELF_REVIEW_CN.md](SELF_REVIEW_CN.md)。','','冻结日K截至2025-12-31、只用既有数据，R036受限台账54条/37有日期；没有2026回放、数据拉取、IE47/v4/历史账修改、push或PR。自然价格漂移保留，所有单票/总敞口限制在下单时执行；空头输入固定，成交数量仍可能因资金竞争改变。两年反复研究、静态股票池、日K同收信号与同收成交、已知赢家段覆盖的偏差仍在。','']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines))


def diagnostics():
    cases = read(OUT/'diagnostic_results.json')['cases']
    if not cases:
        return
    lines = ['# R040 未通过配置的完整诊断','','以下配置均为qualified=false，按DELIVERY_NOTE_CN.md在验证前固定的训练改善顺序取出，不补验证、不更改合格集合。阶梯第0级含事后日期/段峰，不能当作可部署策略。','']
    lines.append(table(['配置','未通过原因','训练→验证距离','年度验证结果'],
        [[name,case['rejection']['reason'],f"{case['validation']['training']['distance']:.6f}→{case['validation']['validation']['distance']:.6f}",
          '通过年度折、未过完整1级' if case['validation']['passed'] else '失败'] for name,case in cases.items()]))
    keys = list(next(iter(cases.values()))['theta'])
    lines += ['',table(['参数']+list(cases),[[k]+[r['theta'][k] for r in cases.values()] for k in keys]),'']
    lines.append(table(['配置/档','0级分/段','1级分/段','2级分/段','收益24/25'],
        [[name+'/'+lev]+[f"{levels[k]['score']['score']:.6f}/{levels[k]['layers']['annual']['all']['counts']['capture']}" for k in ('0','1','2')]+
         [pct(levels['2']['attribution']['2024']['return'])+'/'+pct(levels['2']['attribution']['2025']['return'])]
         for name,case in cases.items() for lev,levels in case['profiles'].items()]))
    lines += ['', '## 第2级行为与年度分项','']
    lines.append(table(['配置/档/年','新开/闭合','胜率','均赚','均亏','单票峰值','总敞口峰值','赢/亏持有日','同持均/峰'],
        [[name+'/'+lev+'/'+y,f"{b['entries']}/{b['closed']}",pct(b['win_rate']),pct(b['mean_win']),pct(b['mean_loss']),
          pct(b['single_peak']),pct(b['gross_peak']),f"{b['holding_win']:.2f}/{b['holding_loss']:.2f}",
          f"{b['concurrent_mean']:.2f}/{b['concurrent_peak']}"]
         for name,case in cases.items() for lev,levels in case['profiles'].items() for y,b in levels['2']['behavior'].items()]))
    lines += ['',table(['配置/档/年','年度v4','收益分','覆盖分','盈亏比分','胜率分','空头分'],
        [[name+'/'+lev+'/'+y,f"{a['score']:.6f}"]+
         [part(a['parts'],p) for p in ('return','coverage','payoff','win','short')]
         for name,case in cases.items() for lev,levels in case['profiles'].items() for y,a in levels['2']['score']['annual'].items()]),'']
    lines += ['## 段内外与集中度','',table(['配置/档/年','段内','段外','融资/余项','净收益','前三笔/净利','去最大一笔'],
        [[name+'/'+lev+'/'+y]+[pct(a[k]) for k in ('inside_return','outside_return','residual_return','return','top3_share','without_top1_return')]
         for name,case in cases.items() for lev,levels in case['profiles'].items() for y,a in levels['2']['attribution'].items()]),'',
        '全部三级分项见[DIAGNOSTIC_SCORES_CN.md](DIAGNOSTIC_SCORES_CN.md)。这些完整账户是诊断验收重放，未重新计算或改写已封存的年折验证。','']
    (OUT/'DIAGNOSTIC_RESULTS_CN.md').write_text('\n'.join(lines))
    rows = [[name,lev,level,y,f"{a['score']:.9f}"]+
            [part(a['parts'],p,9) for p in ('return','coverage','payoff','win','short')]
            for name,case in cases.items() for lev,levels in case['profiles'].items() for level,row in levels.items()
            for y,a in row['score']['annual'].items()]
    (OUT/'DIAGNOSTIC_SCORES_CN.md').write_text('# R040 未通过配置全三级分项\n\n'+table(['配置','档','级','年','年度v4','收益','覆盖','盈亏比','胜率','空头'],rows)+'\n')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('diagnosis','marginals','results','diagnostics'),nargs='?',default='diagnosis')
    globals()[parser.parse_args().action]()


if __name__ == '__main__':
    main()
