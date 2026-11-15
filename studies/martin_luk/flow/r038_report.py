"""Render R038 from saved, verified selection-period artifacts."""
import argparse

from studies.martin_luk.flow import r038_ladder as D

P, R, OUT = D.P, D.R, D.OUT
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')


def parts(row, year):
    return '/'.join('缺失' if row['score']['annual'][year]['parts'][k]['score'] is None else
                    f"{row['score']['annual'][year]['parts'][k]['score']:.4f}" for k in PARTS)


def contribution(row):
    return {k: sum(a['parts'][k]['score'] * a['parts'][k]['weight'] / a['included_weight'] / 2
                   for a in row['score']['annual'].values() if a['parts'][k]['score'] is not None) for k in PARTS}


def diagnostic():
    data = R.P.read(OUT / 'diagnosis.json')
    cases = data['cases']
    lines = ['# R038 第1段：持有阶梯与再买资格', '',
        '28段实际首次成交日均等于段首，0→0′掉分为零；D25分年86.228331/64.614610分，缺口确实集中在2025收益与覆盖。',
        '无再买阶梯最大掉分是首仓E6c止损12.010618分，其次首次收盘破EMA9为11.017259分；3R/5R再掉3.897564分。',
        '这不是所有日K执行的上限：1r仍含事后峰后终点，86.65不能当作可交易候选；真正D25为75.42。', '',
        '沿用R036完整池、37条有日期/54条公开记录及全部28段，非本人423/940笔完整账户。计划见[DIAGNOSTIC_PLAN_CN.md](DIAGNOSTIC_PLAN_CN.md)。', '',
        '## 阶梯（L2.8连续账户）', '',
        '0与0′保持R036首个扣费净浮盈收盘一次加至30%；1–3只加入表述中的固定原始止损、EMA与分批。4直接引用D25，确认/后续加仓及其预算抬止损、排名再买等一并作为残差；不能将3→4说成单一规则效应。', '',
        '1–3的r列允许退出次日后同段内日K买点再试，不受H4资格/排名；仍用事后段窗及峰后终点。非段多头和空头单位管理、费用/借券/融资与0相同。', '']
    order = ('0', '0p', '1', '2', '3', '4')
    previous = None
    rows = []
    for key in order:
        row = cases[key]
        score = row['score']['score']
        retry = cases.get(key + 'r')
        rows.append([key.replace('0p', '0′'), f'{score:.6f}', '—' if previous is None else f'{score-previous:+.6f}',
            row['layers']['annual']['all']['counts']['capture'],
            '—' if retry is None else f"{retry['score']['score']:.6f}/{retry['layers']['annual']['all']['counts']['capture']}",
            '—' if retry is None else f"{retry['score']['score']-score:+.6f}"])
        previous = score
    P.table(lines, ['层', 'v4', '比前级分差', '吃到/28', '池内再买分/段', '再买补回'], rows)
    lines += ['', '分项依次为收益/覆盖/投入盈亏比/胜率/空头，均为各项原始0–100分，不能直接相加；年度权重2024为90、2025为100。', '']
    P.table(lines, ['层/年', '年度v4', '收益', '有效覆盖', '吃到', '笔/已平', '分项'],
        [[key + '/' + y, f"{row['score']['annual'][y]['score']:.6f}", f"{a['return']:+.2%}", f"{a['effective_coverage']:.2%}",
          row['layers']['annual'][y]['counts']['capture'], f"{a['trades']}/{a['closed']}", parts(row, y)]
         for key, row in cases.items() for y, a in row['measured']['annual'].items()])
    lines += ['', '## 逐段金额与capture差（上限(ii)减D25）', '',
        '金额单位为初始权益1，按损益发生日含真实成交费；跨年的SOFI拆年。按两年段内金额差降序，连续复利使后段金额还包含此前本金路径差，不能把绝对金额排序全解释成该段自己的规则损失；capture差不受这种本金放大直接影响。', '']
    P.table(lines, ['段', '上限24/25金额', 'D25 24/25金额', '差额24/25', '上限/D25 capture', 'capture差'],
        [[g['key'], '/'.join(f"{g['upper_amount'][y]:+.6f}" for y in P.YEARS),
          '/'.join(f"{g['d25_amount'][y]:+.6f}" for y in P.YEARS),
          '/'.join(f"{g['amount_gap'][y]:+.6f}" for y in P.YEARS),
          f"{g['upper_capture']:.6f}/{g['d25_capture']:.6f}", f"{g['capture_gap']:+.6f}"] for g in data['segment_gaps']])
    total = sum(sum(g['amount_gap'].values()) for g in data['segment_gaps'])
    top = data['segment_gaps'][:5]
    lines += ['', f"前五段为{'、'.join(g['key'] for g in top)}，合计金额差{sum(sum(g['amount_gap'].values()) for g in top):.6f}，占净段内差{total:.6f}的{sum(sum(g['amount_gap'].values()) for g in top)/total:.2%}。",
        'RGTI、QBTS、AMD等capture已满但金额仍差很大，说明金额还受分批、加仓和前序复利影响；不能只凭金额差说未吃到这些段。TEM/CRCL/PL则是首仓洗出后没有后续入场。', '',
        '## 再买是否混入认票损失', '',
        '代码链为r036_benchmark.full_book → r034_diagnose.oracle_book(a)：只在段首注入本人首次入场，之后保留H4原订单；H4是basic资格后按似然取全市场前5，故第0级后续并没有完整注入“已认识这只票”。', '',
        'raw买点为收盘越前日高，或日内触EMA9/21而收盘收复；它们是原话的简化日K代理，未还原盘中越前K、均线斜率/阻力/支撑重合及3%不追。表中空仓指当日收盘新单前；退出日已退出、当天成交前视为空，同收卖买的统计和阶梯次日重试须区分。', '']
    counts = data['retries']['counts']
    lines += [f"D25段内提前退出{counts['exits']}次；退出以后共{counts['signals']}个买点股票日，其中空仓{counts['flat_signals']}、实际成交{counts['flat_filled']}；未前5共{counts['flat_not_top5']}，细分basic合格但排名外{counts['flat_eligible_ranked_out']}、basic不合格{counts['flat_ineligible']}。不能把资格缺失全称为纯排名。", '']
    P.table(lines, ['段', '提前退出次数', '全部/空仓买点', '空仓前5/订单/成交', '空仓合格排名外/不合格'],
        [[g['key'], sum(x['key'] == g['key'] for x in data['retries']['exits']),
          f"{len(all_rows)}/{len(flat)}", f"{sum(x['h4_top5'] for x in flat)}/{sum(x['offered'] for x in flat)}/{sum(x['filled'] for x in flat)}",
          f"{sum(x['h4_basic'] and not x['h4_top5'] for x in flat)}/{sum(not x['h4_basic'] for x in flat)}"]
         for g in data['entries'] for all_rows in [[x for x in data['retries']['signals'] if x['key'] == g['key']]]
         for flat in [[x for x in all_rows if not x['holding']]]])
    lines += ['', '逐日完整明细（所有段，不仅三只）：', '']
    P.table(lines, ['段', '日', '买点', '当收新单前持仓', 'H4 basic/前5/订单/成交', '前次退出'],
        [[x['key'], x['day'], '/'.join(x['points']), x['holding'],
          '/'.join(str(x[k]) for k in ('h4_basic', 'h4_top5', 'offered', 'filled')), x['last_exit']] for x in data['retries']['signals']])
    lines += ['', '## 结论与下一段', '',
        '只修最大的首仓止损损失，但保留窄止损，修复“错了快砍后无法再试”的衔接；不放宽止损，不再做强势先卖变体。再买主线须按买点及资格分别测，不删掉完整池的亏笔和空单。',
        '收益/覆盖为主要判断：新增小亏会提升冻结胜率项、降低固定三笔空头的占比项，不能只看总分。D25的空头缺口约3.81总分点，本轮不新增空单拿不回，更多多头可能继续恶化。',
        '当前无候选结果；本诊断提交后才预登记。首个systemd --user scope因无用户bus未启动计算，改系统scope后正常；不是指纹中止或重选。', '']
    (OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines))


def final():
    data = R.P.read(OUT / 'execution.json')
    baseline = R.P.read(D.BASE / 'execution.json')
    checks = R.P.read(OUT / 'execution_checks.json')
    refs = R.P.read(P.FLOW / 'rounds/R034/evidence.json')['v5']
    v5_scores = {lev: (refs if lev == 'L2.8' else refs['profiles'][lev])['score']['score'] for lev in ('L1', 'L2', 'L2.8')}
    lines = ['# R038：首仓止损与再买阶梯，四候选未到验收80', '',
        '诊断b8de153先提交，d46891f固定四候选和源码后完整运行一次。P/E/PE/PE3第0级L2.8为79.751473/77.628904/79.804320/79.575629，吃到22/21/22/22段；都未到80，未进入R036第1级阶梯，无G1、2026或晋升，完整版本仍v5。',
        'P、PE的L2分别80.144716、80.016111，但验收档是L2.8，不挪用另一档通过。PE在第0级总分最高，P的收益+覆盖增量反而最大；不能只按总分称PE整体最好。', '',
        '## 诊断与固定候选', '',
        '28段D25实际首次成交均等于段首，无入场日差额；事后峰后EMA9路径86.643214。固定原始E6c且不再买掉12.010618分，首次收盘破EMA9再掉11.017259，3R/5R再掉3.897564；D25加仓预算与排名再买等残差回升15.703698。完整阶梯、分年分项和28段差额见[诊断](DIAGNOSIS_CN.md)。',
        'D25分年86.228331/64.614610分；2025收益+366.84%、覆盖78.56%是主要缺口。36次段内提前退出后的196个代理买点，118个当收新单前为空仓，其中100个basic合格但没进前5、1个CRCL暖机不合格、17个成交；TEM/CRCL/PL这三段内分别10/4/10个后续买点都没进前5。TEM全选择期仍有13次前5，不能把“段内没有”写成全期没有。',
        'P为收盘越前高，E为触EMA9/21且收复，PE联动并集，PE3最多三次额外再试；P/E是联动组件对照。全部保留D25初仓25%/顺了30%、原止损、分批与EMA9，额外单须实际首仓已成交并已平仓，从退出次日以后入场；不曾成交的事后池票不能自动获得额外单。计划与代理边界见[预登记](PLAN_CN.md)。', '',
        '第0级只取消额外再买的H4排名/资格；用户要求排名保留在第1/2级，故本轮第2级没有新增未排名订单，全部三档完整回放逐字段等于原D25。这个相同结果是本轮边界，不能声称已修复全市场认票。', '',
        '两年选择期已经反复使用，无独立样本外结论；3433只冻结静态名单的成分偏差、chart锚点约±1–2日、日K代理与TQQQ既有ETF资料的局限沿R036，不因再买改善而消失。', '',
        '## 第0级与全市场全部档位', '']
    P.table(lines, ['执行/档', '0级分/吃到', '全市场分/吃到', '全市场对H4/v5分差', '0级收益24/25', '全市场收益24/25'],
        [[name + '/' + lev, f"{levels['0']['score']['score']:.6f}/{levels['0']['layers']['annual']['all']['counts']['capture']}",
          f"{levels['2']['score']['score']:.6f}/{levels['2']['layers']['annual']['all']['counts']['capture']}",
          f"{levels['2']['score']['score']-baseline['H4'][lev]['2']['score']['score']:+.4f}/" +
          f"{levels['2']['score']['score']-v5_scores[lev]:+.4f}",
          '/'.join(f"{levels['0']['measured']['annual'][y]['return']:+.2%}" for y in P.YEARS),
          '/'.join(f"{levels['2']['measured']['annual'][y]['return']:+.2%}" for y in P.YEARS)]
         for name, profiles in data.items() for lev, levels in profiles.items()])
    lines += ['', '冻结同档基线精确对照：', '']
    P.table(lines, ['适用于全部四候选', '全市场v4', 'H4/v5', '对H4/v5分差'],
        [[lev, f"{data['D25'][lev]['2']['score']['score']:.6f}", f"{baseline['H4'][lev]['2']['score']['score']:.6f}/{v5_scores[lev]:.6f}",
          f"{data['D25'][lev]['2']['score']['score']-baseline['H4'][lev]['2']['score']['score']:+.6f}/{data['D25'][lev]['2']['score']['score']-v5_scores[lev]:+.6f}"]
         for lev in v5_scores])
    lines += ['', '**明显退步继续标记**：全市场L1相对H4低8.5678分，两年−14.11%/−14.09%；L2.8比v5低11.9499分。四项都未改善这个压力测试，不因池内多吃段就转正。', '',
        '## 分项加分从哪里来', '',
        '下表为相对同档D25第0级的加权总分点变化，已考虑2024排除无来源空头目标后分母90、2025分母100并两年平均；每行加总等于总分变化。', '']
    P.table(lines, ['候选/档', '收益', '覆盖', '盈亏比', '胜率', '空头', '合计', '收益+覆盖'],
        [[name + '/' + lev, *[f"{change[k]:+.6f}" for k in PARTS], f"{sum(change.values()):+.6f}",
          f"{change['return']+change['coverage']:+.6f}"] for name, profiles in data.items() if name != 'D25'
         for lev, levels in profiles.items() for own in [contribution(levels['0'])]
         for old in [contribution(data['D25'][lev]['0'])] for change in [{k: own[k] - old[k] for k in PARTS}]])
    lines += ['', '验收档P的收益+覆盖真实增加4.173108点，PE为3.900489、PE3为3.538053、E为1.441966；并非只有胜率加分。PE额外35笔再试带来胜率项+0.873214、空头项−0.390854；固定三笔空单被更多多头稀释，不能把胜率项增加写成更高的真实胜率。',
        '盈亏比各候选验收档两年仍满分，这是冻结v4目标封顶，并不说明所有持仓路径同样好；公开池缺大量小亏试单，胜率远高于本人约22–25%，不人为补亏单。' +
        f"D25空头缺口{5-contribution(data['D25']['L2.8']['0'])['short']:.6f}总分点，PE扩至{5-contribution(data['PE']['L2.8']['0'])['short']:.6f}；这个固定池靠本轮执行拿不回。", '',
        '### 分年原始分项及行为', '',
        '以下分项顺序收益/覆盖/盈亏比/胜率/空头。全市场每档各候选逐字段相同，统一列D25对应行；第0级全部三档逐候选列出。', '']
    P.table(lines, ['执行/档/级/年', '年度v4', '笔/已平', '收益', '胜率', '投入盈亏比', '覆盖', '分项'],
        [[name + '/' + lev + '/' + level + '/' + y, f"{row['score']['annual'][y]['score']:.6f}",
          f"{a['trades']}/{a['closed']}", f"{a['return']:+.2%}", f"{a['win']:.2%}", f"{a['payoff_invested']:.4f}",
          f"{a['effective_coverage']:.2%}", parts(row, y)]
         for name, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()
         if level == '0' or name == 'D25' for y, a in row['measured']['annual'].items()])
    lines += ['', '## 吃到段的得失与本金路径', '']
    old = {g['key'] for g in data['D25']['L2.8']['0']['layers']['segments'] if g['passed']['capture']}
    P.table(lines, ['候选', '救回', '同时丢失', '额外再试笔L1/L2/L2.8'],
        [[name, '、'.join(sorted(new - old)) or '无', '、'.join(sorted(old - new)) or '无',
          '/'.join(str(data[name][lev]['0']['retry_entries']) for lev in ('L1', 'L2', 'L2.8'))]
         for name in data if name != 'D25' for new in [{g['key'] for g in data[name]['L2.8']['0']['layers']['segments'] if g['passed']['capture']}]] )
    lines += ['', 'E/PE会丢TSLA，PE3不丢原D25段却少救OKLO，不能把多再试当作单调改善。CRCL/PL仍未吃到，说明去排名后还受买点、洗出与持有路径限制；不为两只票再加例外。', '',
        '段内/段外金额按损益发生日；年度贡献除真实上年末权益。集中度与去最大单笔为报告项，融资单列，不把去最大单笔与去最大“增量”混为一谈。', '']
    P.table(lines, ['执行/档/级/年', '段内贡献', '段外贡献', '融资/余项', '前3笔/净利', '去最大单笔收益', '全期峰值总敞口'],
        [[name + '/' + lev + '/' + level + '/' + y, f"{a['inside_return']:+.2%}", f"{a['outside_return']:+.2%}",
          f"{a['residual_return']:+.2%}" if 'residual_return' in a else f"{a['return']-a['inside_return']-a['outside_return']:+.2%}",
          f"{a['top3_share']:.2%}", f"{a['without_top1_return']:+.2%}", f"{row['peak_gross']:.4f}"]
         for name, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()
         if level == '0' or name == 'D25' for y, a in row['attribution'].items()])
    lines += ['', '全期峰值总敞口仅作档位参考，不能解读成对应年度峰值。', '',
        '## 逐层时点与门槛', '',
        '各层按段首前收到峰值的剩余对数涨幅≥50%；仓位层要求及时成交且段内最大仓位≥10%。段窗/日期注入仅为第0级诊断，不能用于全市场晋升。', '']
    P.table(lines, ['执行/档/级', '日K上限', '及时信号', '及时成交', '≥10%仓位', '实际吃到'],
        [[name + '/' + lev + '/' + level, *[row['layers']['annual']['all']['counts'][k] for k in ('daily', 'signal', 'fill', 'weight', 'capture')]]
         for name, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()
         if level == '0' or name == 'D25'])
    P.table(lines, ['候选', '第0级L2.8≥80', '第1级', '全市场accept_by_score', '三档正增量', '去最大增量后金额', 'G1'],
        [[name, name in checks['level0_qualified'], '未启动', data[name]['L2.8']['2']['decision']['status'],
          all(data[name][lev]['2']['score']['score'] > v5_scores[lev] for lev in v5_scores),
          str(data[name]['L2.8']['2']['increment_without_top1']), '未启动'] for name in data if name != 'D25'])
    lines += ['', 'credibility_checks=["positive_all_profiles","positive_without_top1"]。四项验收档均低于80，不启动第1级；全市场与D25同分且低v5，可信检查也不通过。预登记的四项全部跑完，不临时增加第五项。',
        '自我复核、工作树外Codex、源指纹及测试见[SELF_REVIEW_CN.md](SELF_REVIEW_CN.md)。21项冻结输入、受限台账、空头管理与风险输入均沿用；无2026、新数据、原生历史改账、push/PR。', '',
        '## 收尾日志（五句）', '',
        '持有阶梯首仓E6c止损掉分最多12.0106分，其次EMA9为11.0173分；28段入场日期差为零。',
        '再买确被H4资格/前5挡住：空仓买点101个未前5，其中100个已有资格、1个暖机不足。',
        'P/E/PE/PE3第0级L1为73.84/72.44/73.92/74.11、吃到19/20/19/21，L2为80.14/77.75/80.02/79.77、吃到23/21/22/22，L2.8为79.75/77.63/79.80/79.58、吃到22/21/22/22（均/28）；验收档收益+覆盖增量4.1731/1.4420/3.9005/3.5381，胜率+0.4863/1.1328/0.8732/0.9182、空头−0.3294/0.3674/0.3909/0.3021，盈亏比不变。',
        '全市场四项均等D25：L1/L2/L2.8为38.21/43.58/45.62、吃到6/6/8，分项变化为零，L1仍比H4低8.57。',
        'L2.8无人达到80，停在第0级，不进第1级、不跑G1、不晋升。', '']
    (OUT / 'REPORT_CN.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('diagnostic', 'final'))
    globals()[parser.parse_args().action]()
