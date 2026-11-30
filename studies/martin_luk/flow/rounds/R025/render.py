"""Render the R024 Chinese report from pinned report evidence."""
import json
from collections import Counter
from pathlib import Path

from studies.trader_replication.rflow import diagnostics, layers

HERE = Path(__file__).resolve().parent


def read(path):
    return json.loads(path.read_text())


def table(head, rows):
    return ['| '+' | '.join(head)+' |','|'+'---|'*len(head),
            *['| '+' | '.join(str(c) for c in row)+' |' for row in rows], '']


def number(x, digits=2):
    return '不可识别' if x is None else f'{x:+.{digits}f}'


def pct(x):
    return '缺失' if x is None else f'{x*100:+.2f}%'


def render():
    evidence, result, plan = [read(HERE/name) for name in ('report-evidence.json','result.json','plan.json')]
    facts = evidence['accounts']
    lines=['# R024任务：资金让位与同日排序（流程R025）', '',
        ('名额占用的修正不足以转化。K3、K4均未达到预登记的及时成交12/28，记账后进入手动检查点，等待owner，不再加轮。'
         if evidence['stage5_stop'] else '至少一个成套候选达到及时成交12/28，逐项对照实际吃到6/28和原有评分门槛。'),
        '本轮未选中候选，按原标准记为探索分支，现行完整版本保持v5。K4达到2分增分门槛，但去最大单笔增量后的净利润增量为负，未过可信检查；K1的2024年亏损，K2/K3/K5未达增分门槛。',
        '首次R024因独立G1输入缺失而工程中止，修复提交d49c591后由R025承接完全相同的5候选；原始输出和中止原因保留在[工程中止报告](../R024/REPORT_CN.md)。',
        '本轮只用2024、2025选择期；未准备或运行2026留出。结论仅适用于本轮固定规则、现有数据与执行方式。候选及消融沿用v4计分，独立G1状态见下表，未运行不等于通过。', '',
        '## 候选与预登记目标', '']
    names=list(plan['candidates'])
    lines+=table(['账户','及时信号','及时成交','仓位≥10%','实际吃到','匹配度','相对v5','相对L4'],[
        [n,*[str(facts[n]['layers']['annual']['all']['counts'][k])+'/28' for k in ('signal','fill','weight','capture')],
         f"{facts[n]['profiles']['L2.8']['score']:.4f}",
         number(facts[n]['profiles']['L2.8']['score']-facts['v5']['profiles']['L2.8']['score']),
         number(facts[n]['profiles']['L2.8']['score']-facts['L4']['profiles']['L2.8']['score'])]
        for n in ('v5','L4',*names)])
    lines+=table(['候选','底版','新增规则','预登记目标','实际读数','独立G1','流程判定'],[
        [n,'v5' if n=='K5' else 'R023 L4',', '.join(k for k in ('yield_mature_winner','fresh_ignition_order','pool_breadth_min') if k in plan['candidates'][n]['trade']),
         plan['overview_targets'][n]['expected'],
         (f"成熟占位{facts[n]['occupancy']['mature']}，L4={facts['L4']['occupancy']['mature']}" if n=='K1' else
          f"同日挤占可解除{facts[n]['occupancy']['same_day_displaced']}/{facts[n]['occupancy']['missed']}，L4=11/15" if n=='K2' else
          f"及时成交{facts[n]['layers']['annual']['all']['counts']['fill']}/28；吃到{facts[n]['layers']['annual']['all']['counts']['capture']}/28"),
         ('通过' if result.get('g1',{}).get(n,{}).get('passed') else '未通过' if n in result.get('g1',{}) else '未运行'),result['candidates'][n]['decision']['status']]
        for n in names])
    lines += table(['候选','增分','所需增分','未通过的原判定项'],[
        [n,number(result['candidates'][n]['decision']['gain']),result['candidates'][n]['decision']['min_gain'],
         '；'.join(([f"增分不足{result['candidates'][n]['decision']['min_gain']}"] if result['candidates'][n]['decision']['gain']<result['candidates'][n]['decision']['min_gain'] else [])+
            [c['rule']+(' '+c['year'] if 'year' in c else '')+'='+str(c.get('value',c.get('deltas'))) for c in result['candidates'][n]['decision']['checks'] if not c['ok']]) or '无']
        for n in names])
    lines+=['最高分、硬线和可信检查由原评分入口判定。胜率项在≤30%时得满分，不能说明利润或保真已足够；本轮不改这个口径。', '',
            '## 执行口径与任务书勘误','',
            '通用make_room_kind并非只卖亏损仓，它按来源与确认状态筛选；本轮底版该映射为空，审计关于成熟赢家不让位的结论适用于R023实际配置。Y1先经过现有rotate、rotation_score和make_room_kind，再在仍满总名额时为当收批次排名第一的待成交多头选择赢家。成熟为交易日持有≥10且按原始止损距离的当收浮盈≥10R，每日最多1次。新单通过定仓后才卖旧，双方成交价都是当收。',
            'M2在换仓前检查池来源，池信号不能占最后一个空位。保留这条现有代码约束，故Y1不绕过native_reserve，也不因只剩一个保留空位就卖旧。O1排在最前的池单若被M2挡，后排原生单也不能冒充当日排名第一来触发Y1。此交互可能压低Y1触发率。historical_roster本身包含留位，因此消融中仅移除显式reserve_native_slot不等于完全取消M2，本轮沿用R023现有耦合。',
            '输入ADR20为百分比。延伸度沿用标准指标(close/EMA21−1)/(ADR20/100)，O1为当日百分比涨幅/当日ADR20减前夜延伸度；Y1按当收延伸度选最拉伸者。只读当收及以前；同分保留现有次序，空头的相对次序保留。',
            'B1按resolve后持续观察、花名册触发代码的去重只数，包含已持有信号；少于6拦池单不拦原生。它是宽度代理，不是行业题材识别。原审计41对同日描述与成组分档均为事后观察，D1不复现，不能当独立验证。',
            'RULES_CN第16行是3R或5R卖15%，没有全仓让位的精确原话；Y1完整来源写“常见交易员做法：卖强买新，资金转向新领涨”。第9行领涨名单支持方向，O1来自OBSERVE观察二、三的事后假设；B1引用第8行同题材多只出现，6只为固定工程阈值。',
            '第1段重放v5只比较R020的candidate和risk_track，因为R020外层baseline是v4；L4比较完整保存对象。v5的855笔、L4的1034笔及v4评分均零差异，见../R024_ENGINE/replay.json。', '',
            '## 逐层时点表与台账发生率','',
            '标准发生率表的“盈利仓被换出”沿用why=rotate且整笔净R为正的旧定义，不包含新Y1的yield_mature。Y1另列实际让位次数、逐笔成本和完整账户净值差，不能用旧行的低比例证明没有卖掉赢家。','']
    for n in ('v5','L4',*names):
        lines += ['### '+n+'','']
        lines += layers.render(facts[n]['layers'],facts['v5']['layers'] if n not in ('v5',) else None)+['']
        if n in names:
            lines += table(['层','2024相对L4','2025相对L4','合计相对L4'],[
                [label,*[f"{facts[n]['layers']['annual'][y]['counts'][k]-facts['L4']['layers']['annual'][y]['counts'][k]:+d}" for y in ('2024','2025','all')]]
                for k,label in layers.LABELS.items()])
        lines += diagnostics.render(facts[n]['rates'])+['']
    lines += ['## Y1卖旧买新逐笔账','',
        '无Y1对照采用同机制配置去掉Y1：K1对R023 L4，K3对K2，K4和K5用自动逐叶消融。另对原L4或v5做同身份联结。身份为代码、原入场日、方向、来源及原始成交与止损价格，对照必须至少持有到让位日，否则记不可识别，不补造反事实。',
        '浮动R只按价格与原始止损距离；整笔净R包含已经发生的分批卖、加仓和费用。按任务书保留“对照最终净R−卖时浮动R”的差，另用“对照最终净R−实际卖旧整笔净R”作同口径让位成本；净值为新单净R减该成本。不同路径的仓位和后续权益也不同，R的加总是账面敏感度，不是因果账户收益。仅汇总可比身份，未知成本不计入合计；原账户end为选择期末估值。另列仅开关Y1的两本完整账户在2025年末的净值差，单位为初始权益百分点，涵盖整个路径的反馈，不需要逐笔配对。', '']
    lines += table(['候选','无Y1对照','Y1次数','可比身份','Y1组合期末净值差pp','浮动R到最终R差','同口径让位成本R','新买入R','新单减浮动差R','新单减净R成本R'],[
        [n,facts[n]['yield_ledger']['control'],s['events'],s['paired'],number(facts[n]['yield_ledger']['account_net_effect']*100),number(s['mark_to_final_gap']),number(s['realized_r_cost']),number(s['incoming_r']),number(s['net_new_less_mark_cost']),number(s['net_new_less_cost'])]
        for n in names if 'yield_ledger' in facts[n] for s in [facts[n]['yield_ledger']['summary']['no_y1']]])
    for n in names:
        if 'yield_ledger' not in facts[n]:continue
        ledger=facts[n]['yield_ledger']
        lines += ['### '+n+'逐笔','']
        lines += table(['让位日','卖旧票 / 原入场日','当收价','卖时浮动R','实际卖旧净R','无Y1最终R / 退出日','浮动差 / 成本R','买新票 / 当收价','新单退出 / 原因 / R','新单减成本R'],[
            [r['day'],r['evicted']+' '+r['entry'],f"{r['price']:.6f}",number(r['mark_r']),number(r['sold_net_r']),
             number(r['comparisons']['no_y1']['original_final_r'])+' '+str(r['comparisons']['no_y1']['original_exit']),
             number(r['comparisons']['no_y1']['mark_to_final_gap'])+' / '+number(r['comparisons']['no_y1']['realized_r_cost']),
             r['incoming']+f" {r['incoming_price']:.6f}",r['incoming_exit']+' '+r['incoming_why']+' '+number(r['incoming_r']),number(r['comparisons']['no_y1']['net_new_less_cost'])]
            for r in ledger['rows']])
        lines += ['相对任务书原账户的同身份账：','']
        lines += table(['日期','卖旧票','原账户最终R','浮动R到最终R差','同口径成本R','新单减成本R'],[
            [r['day'],r['evicted'],number(r['comparisons']['original']['original_final_r']),number(r['comparisons']['original']['mark_to_final_gap']),number(r['comparisons']['original']['realized_r_cost']),number(r['comparisons']['original']['net_new_less_cost'])]
            for r in ledger['rows']])
    lines += ['## 收益结构与资金档','',
        '段内为冻结28段的同票多头从起涨日至峰值逐日损益，其余日期及空头归段外，融资残差单列并逐年对回权益变化。段外净贡献超过交易净利润一半标“另一种策略”；亏损年另说明该比值不能当盈利来源比例。集中度以各笔当年市值贡献计算；去最大笔是算术敏感度，不重放权益。','']
    lines += table(['账户','L1收益2024 / 2025','L2.8收益2024 / 2025','相对v5分差L1 / L2 / L2.8','相对L4分差L1 / L2 / L2.8','三档相对v5均正','去最大增量后的净利润增量'],[
        [n,' / '.join(pct(facts[n]['profiles']['L1']['annual'][y]['return']) for y in ('2024','2025')),
         ' / '.join(pct(facts[n]['profiles']['L2.8']['annual'][y]['return']) for y in ('2024','2025')),
         ' / '.join(number(facts[n]['profiles'][lev]['score']-facts['v5']['profiles'][lev]['score']) for lev in ('L1','L2','L2.8')),
         ' / '.join(number(facts[n]['profiles'][lev]['score']-facts['L4']['profiles'][lev]['score']) for lev in ('L1','L2','L2.8')),
         '是' if all(facts[n]['profiles'][lev]['score']>facts['v5']['profiles'][lev]['score'] for lev in ('L1','L2','L2.8')) else '否',
         number(facts[n]['increment_without_top1'],5)] for n in ('v5','L4',*names)])
    lines += table(['账户','年','L2.8收益','有效覆盖 / 吃到','投入盈亏比','胜率','入场 / 平仓','空单占比'],[
        [n,y,pct(row['return']),pct(row['effective_coverage'])+f" / {row['capture_full_count']}/{row['segments']}",f"{row['payoff_invested']:.4f}",pct(row['win']),f"{row['trades']} / {row['closed']}",pct(row['short_share'])]
        for n in ('v5','L4',*names) for y,row in facts[n]['profiles']['L2.8']['annual'].items()])
    lines += table(['账户','年','段内收益pp','段外收益pp','融资残差pp','段外占交易净利润','前3笔占全年净利润','去最大笔后收益','归类'],[
        [n,y,number(row['inside_return']*100),number(row['outside_return']*100),number(row['residual_return']*100),pct(row['outside_share']),pct(row['top3_share']),pct(row['without_top1_return']),
         '另一种策略'+('；交易净亏损，比值仅算术' if row['inside']+row['outside']<=0 else '') if row['outside_share'] is not None and row['outside_share']>.5 else '含本人段内来源'+('；交易净亏损' if row['inside']+row['outside']<=0 else '')]
        for n in ('v5','L4',*names) for y,row in facts[n]['attribution'].items()])
    lines += ['## 损失段首及时日的占位构成','',
        '沿R023_OCCUPANCY同口径，只取有及时信号却未及时成交的段，在首次及时日按实际attempt held快照联结整笔最终结果。各候选的损失段集合会改变，占位下降不能单独解释为因果改善，须连同损失段数看。同仓挡住两段计两次，≥5R、小赢、亏损互斥；段票是另一个维度，可与结果重叠。end为选择期末估值。成熟占位另外用当日浮盈≥10R且持有≥10交易日衡量。同日可解除段数沿用原审计的名额算术，不重放权益、资金或B1资格，不解释为因果贡献。','']
    lines += table(['账户','损失段数','占位次数','最终≥5R','小赢','亏损','段票','当收成熟赢家占位','同日先成交非段票可解除段数'],[
        [n,*[facts[n]['occupancy'][k] for k in ('missed','total','big','small','loss','target','mature')],facts[n]['occupancy']['same_day_displaced']]
        for n in ('v5','L4',*names)])
    for n in names:
        occ=facts[n]['occupancy']
        lines+=['### '+n+'剩余损失','']
        lines+=table(['段','首及时日','拒绝原因','持仓 / 当日已开多','成熟赢家占位'],[
            [r['segment'],r['day'],r['reason'],f"{r['positions']} / {r['new_longs']}",r['mature_occupants']] for r in occ['rows']])
        lines.append('逐层损失：'+str(facts[n]['layers']['annual']['all']['losses'])+'。')
        lines.append('')
    lines += ['## 成套候选剩余损失的层与机制', '',
        'K1让位18次，把损失段首及时日成熟赢家占位从40降到31，但及时成交仅比L4多1段、吃到少1段，开启Y1的完整账户期末净值反而少132.56pp。O1单开把同日先成交非段票可解除的动态损失段数从11/15降到6/14，及时成交也仅多1段，成熟赢家占位仍为40次。局部诊断改善没有解决总库存和后续持有。', '',
        '成套以后，K3/K4的Y1只成交2/3次；O1把池信号排到队首，而M2仍先挡池信号，后排原生不能接替队首触发Y1。这是固定规则的交互。两者在无Y1对照上的组合净值虽改善，但当次换入的新单合计为亏损，不能据组合路径改善就说当次新领涨选对。', '',
        'K4的高分偏在2024：有效覆盖50.83%、投入盈亏比6.02；2025有效覆盖仅5.60%、吃到1/19，低于v5的29.63%和3/19。其2024交易净利润56.37%在段外，且去最大单笔增量后的净利润增量为负，不能称为本轮已成立的新版本。K5吃到6/28，但及时成交仍9/28、匹配度下降，单开Y1相对无Y1的两年期末净值少624.96pp。', '']
    for n in ('K3','K4'):
        counts=facts[n]['layers']['annual']['all']['counts']
        reasons=Counter(r['reason'] for r in facts[n]['occupancy']['rows'])
        lines += [f"{n}：日K上限{counts['daily']}→及时信号{counts['signal']}→及时成交{counts['fill']}→仓位达10% {counts['weight']}→实际吃到{counts['capture']}。"
                  f"现口径最大损失层为{facts[n]['layers']['largest_loss_layer']}，"
                  f"相对L4及时成交变化{counts['fill']-facts['L4']['layers']['annual']['all']['counts']['fill']:+d}段、吃到变化{counts['capture']-facts['L4']['layers']['annual']['all']['counts']['capture']:+d}段。", '']
        lines += ['损失段首及时日拒绝原因：'+('、'.join(f'{k} {v}次' for k,v in sorted(reasons.items())) or '无')+'。', '']
        lines += ['上游仍无及时信号的段：'+'、'.join(facts[n]['layers']['annual']['all']['missing']['signal'])+'。', '']
        if 'yield_ledger' in facts[n]:
            ledger=facts[n]['yield_ledger']
            lines += [f"Y1实际触发{len(ledger['rows'])}次，仅开启Y1的完整账户期末净值差为{ledger['account_net_effect']*100:+.2f}个初始权益百分点。"
                      '这项差额包括以后信号、定仓和持有的路径反馈，不能逐项归因给首日某个占仓。', '']
    lines += ['及时成交层只数段内新入场，段首以前已买入不会计作该段及时成交；same_code也不能一概当作坏票占位。K3的IONQ在2025-04-23已入场，早于5月8日段首，整笔最终+35.43R；K4的SMCI在2024-01-04已入场，早于1月5日段首，整笔最终+82.03R。两例在层表中未过及时成交，却确有持仓，实际吃到仍由独立覆盖算法计算。本轮保持冻结口径，不把它们列为可由卖旧买新解除的名额损失。', '',
        'native_reserve仍先于Y1，满11仓时池信号卖一仓后仍会占最后保留位；本轮未改变M2。daily_long是同日已成交数量约束，Y1不增加每日4笔上限。pool_breadth是B1资格约束，不能靠卖一仓解除。'
              '首及时日已有及时信号而被这些约束挡住，归在现口径名额；上游没有及时信号的段仍归合计点名/触发。成交后仓位不足或未拿住的损失另见逐层表，不用新增信号数替代。', '']
    lines += ['## 逐叶消融与情境因素','']
    lines += table(['消融','移除项','复用来源','匹配度','相对母候选','选择期分年收益'],[
        [n,'.'.join(row['without']),row.get('reused_from','单独评测') if not row.get('equivalent_to_reference') else '冻结基准',
         f"{row['decision']['candidate']['score']:.4f}",number(row['decision']['candidate']['score']-result['candidates'][row['parent']]['decision']['candidate']['score']),
         ' / '.join(pct(row['result']['record']['annual'][y]['return']) for y in ('2024','2025'))]
        for n,row in result['ablations'].items()])
    context_lines = (HERE/'CONTEXT_CN.md').read_text().splitlines()
    first = next(i for i,line in enumerate(context_lines) if line.startswith('| 因素 |'))
    last = first+1
    while last < len(context_lines) and context_lines[last].startswith('|'):
        last += 1
    lines += context_lines[first:last]+['', '完整分年、半年和月度情境对照见[情境报告](CONTEXT_CN.md)。', '']
    lines += ['因素表来自原生情境生成器的选择期实测，各项本轮用途和依据在plan.context_factors与WHY_CN.md。实际账户分年收益、覆盖、盈亏比、胜率、交易数、名额及离场机会成本已在前表逐候选对照。本人没有完整持仓、逐月收益与全部止损明细，不补值。', '',
        '## 验证、边界与停止','',
        '实现时点合成测试先失败后通过；默认关闭与v5、L4逐笔核对通过，详见../R024_ENGINE/REPORT_CN.md。rflow固定代码、数据摘要、预登记与逐叶消融，核验和记账调用原评分入口。',
        'Y1/O1/B1时点与G1输入截断合成测试12项通过；相关G1、适配器与指纹测试52项通过，watch测试41项通过，custody测试238项通过。报告另由verify.py直接核对原始账户、逐层读数、逐笔成本、占位快照、年度权益与冻结输入摘要，结果见VERIFICATION.json。已知历史档案字段与缓存测试失败未用本轮结果掩盖，执行边界见工程中止报告。',
        f"报告计算峰值RSS {evidence['resources']['peak_rss_mib']:.2f} MiB，systemd scope上限850 MiB；单线程、逐账户和逐资金档处理。冻结面板只读，无新数据、无2026留出、无清理历史文件。",
        ('按第5条停止：名额占用的修正不足以转化。剩余损失在上述逐层损失和逐段拒绝中列明；不能由新增信号或个别新成交抵消卖掉老赢家的代价，等待owner决定。'
         if evidence['stage5_stop'] else '未触发第5条的及时成交停止条件；实际吃到和原评分门槛仍分别判定。'),
        '原始选择账户在本轮work下，不将面板或大账户提交Git。报告与report-evidence.json、report-<账户>.json、plan.json、WHY_CN.md、result.json及VERIFICATION.json共同保留可复算凭据。', '',
        '复算报告需要本机保留的选择期输入和完整账户，在仓库根目录依次运行以下命令。策略重放仍须原rflow预登记，不据报告再改参数。', '',
        '```bash',
        'systemd-run --scope -p MemoryMax=850M -p CPUQuota=60% -q env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.rounds.R025.report',
        'systemd-run --scope -p MemoryMax=850M -q env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.rounds.R025.render',
        'systemd-run --scope -p MemoryMax=850M -q env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.rounds.R025.verify',
        '```', '',
        '## 收尾日志','']
    lines += ['；'.join(f"{n}及时成交{facts[n]['layers']['annual']['all']['counts']['fill']}/28、吃到{facts[n]['layers']['annual']['all']['counts']['capture']}/28、匹配度{facts[n]['profiles']['L2.8']['score']:.2f}" for n in names)+'。']
    lines += ['Y1组合期末净值差与已配对R账净值（R账为新单减浮动差 / 减整笔净R成本，独立候选不得相加）：'+ '；'.join(f"{n}组合净值{number(facts[n]['yield_ledger']['account_net_effect']*100)}pp，R账{number(facts[n]['yield_ledger']['summary']['no_y1']['net_new_less_mark_cost'])} / {number(facts[n]['yield_ledger']['summary']['no_y1']['net_new_less_cost'])}R，可比{facts[n]['yield_ledger']['summary']['no_y1']['paired']}/{facts[n]['yield_ledger']['summary']['no_y1']['events']}次" for n in names if 'yield_ledger' in facts[n])+'。']
    lines += [('触发第5条，停止加轮并等待owner。' if evidence['stage5_stop'] else '未触发第5条。')]
    (HERE/'REPORT_CN.md').write_text('\n'.join(lines)+'\n')


if __name__=='__main__':
    render()
