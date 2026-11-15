"""Render the fixed R037 comparison, including the cost of selling winners early."""
from collections import Counter
from dataclasses import asdict
import resource

from studies.martin_luk.flow import r037_execute as X

D,P,R,OUT=X.D,X.P,X.R,X.OUT


def pct(v):
    return '缺失' if v is None else f'{v:+.2%}'


def num(v):
    return '缺失' if v is None else f'{v:.4f}'


def main():
    A,snap,cfg,pins=D.setup()
    B=P.with_etf(A)
    ledger,_=P.ledger()
    evidence=R.P.read(OUT/'execution.json')
    previous=R.P.read(D.BASE/'execution.json')
    refs=R.P.read(P.FLOW/'rounds/R034/evidence.json')
    details={}
    for name in ('D25',*X.CANDIDATES):
        saved=R.P.read(OUT/f'work/{name}-L2.8-level0.json')
        details[name]=dict(accounting=D.accounting(B,saved['account'],saved['rules'],snap['legs'],ledger),
            segments=P.D.segments(B,snap,saved['account'],R.wf05_engine.Rules(**saved['rules'])),
            exits=dict(Counter(e['action'] for t in saved['account']['trades'] if t['side']>0
                               for e in t['executions'] if e['action'] not in ('entry','add'))))
    def ref(name,lev):
        return refs[name] if lev=='L2.8' else refs[name]['profiles'][lev]
    def get(name,lev='L2.8',level='0'):
        return evidence[name][lev][level]
    def count(row):
        return row['layers']['annual']['all']['counts']['capture']
    def caught(name):
        return {g['key'] for g in get(name)['layers']['segments'] if g['passed']['capture']}
    lines=['# R037：第0级峰后回吐修复，五项均未到80','',
        '第1段只读诊断53684e8先提交，65e03c7固定五项及源码后运行一次。C/T/V/CT/TV第0级验收分75.186233/75.115308/74.523976/74.737957/74.108299，吃到19/19/17/19/17段；均低于D25的75.421471、19段。第0级门槛未过，未进入第1级阶梯、未运行独立G1或2026账户，没有候选转正，完整版本仍v5。','',
        '边界、原话、日线代理和选择规则见[预登记](PLAN_CN.md)；[段外拆账表](DIAGNOSIS_CN.md)、[诊断结论](DIAGNOSIS_NOTES_CN.md)、[自检](SELF_REVIEW_CN.md)。54条公开记录中37条有日期，17条仅窗口；完整池口径与R036相同，并非本人423/940笔真实账户。台账只调用R036受限读取器，未全表解码；日K/ETF代理、同日重试不可拆、静态池和反向交叉拟合的边界不变。','',
        '## 第1段查实什么','',
        'D25峰后原仓的价格回吐，2024/25分别−162.34/−149.77个年度收益百分点，占段外净亏约93%/91%；峰后再买0/−3.82，段前0，故仅修强势卖出。本人明确亏损和空单保留。收盘持仓最多4/7只、日新开最多2/3笔，所有attempt仅filled/same_code，没有持仓数、每日新开或资金拒单；不能为用满280%凭空加票或放大单票上限。','',
        '九段主因是两段当收已晚、三段止损后无有效再买、四段提前卖出及持有缺口；峰仓均≥25%，仓位不足不是当前主因。本人公开交易偏向赢家、缺数百笔试单，H4与D25自身执行又会改变已平笔数和胜负，因此胜率差既有构成也有执行，不能人为补亏单。完整逐段R034对照和费用前10笔见诊断。','',
        '## 固定五项与同档基线','',
        'C=恢复既有10日50%/252日成交额高潮全卖；T=首次上涨且距9EMA≥3倍前日ADR额外卖首仓15%；V=月内新高且高于9EMA、成交额创年新高全卖；CT/TV为相应联动。全部保留D25首仓25%/顺了30%、3R/5R各15%与9EMA离场；新增仅多头收盘信号，不改d/e资格和空头风险输入。三倍ADR是日线代理，不能说成他的原话数值。','']
    P.table(lines,['执行/档','第0级分/吃到','全市场分/吃到','全市场相对v5/H4','0级收益24/25','全市场收益24/25'],
        [[name+'/'+lev,num(get(name,lev)['score']['score'])+'/'+str(count(get(name,lev))),
          num(get(name,lev,'2')['score']['score'])+'/'+str(count(get(name,lev,'2'))),
          '/'.join(f"{get(name,lev,'2')['score']['score']-ref(b,lev)['score']['score']:+.4f}" for b in ('v5','H4')),
          '/'.join(pct(get(name,lev)['measured']['annual'][y]['return']) for y in P.YEARS),
          '/'.join(pct(get(name,lev,'2')['measured']['annual'][y]['return']) for y in P.YEARS)]
         for name in ('D25',*X.CANDIDATES) for lev in ('L1','L2','L2.8')])
    P.table(lines,['基线/档','第0级分/吃到','全市场分/吃到'],
        [['H4/'+lev,num(previous['H4'][lev]['0']['score']['score'])+'/'+str(count(previous['H4'][lev]['0'])),
          num(previous['H4'][lev]['2']['score']['score'])+'/'+str(count(previous['H4'][lev]['2']))] for lev in ('L1','L2','L2.8')]+
        [['v5/'+lev,'本轮不换池重跑',num(ref('v5',lev)['score']['score'])+'/'+str(count(ref('v5',lev)))] for lev in ('L1','L2','L2.8')])
    lines+=['','所有候选L2.8全市场均低于v5；V/TV相对D25掉约2分且少两段，标为明显变差。T全市场L1两年收益为负，不能拿第0级局部指标遮盖。C/CT全市场相对D25有小幅改善，仍远低v5；本轮没有全市场接受资格。','',
        '### 分年分项（验收档）','']
    P.table(lines,['执行/级/年','笔/已平','收益','胜率','投入盈亏比','有效覆盖','收益/覆盖/盈亏比/胜率/空头分'],
        [[n+'/'+level+'/'+y,f"{a['trades']}/{a['closed']}",pct(a['return']),pct(a['win']),num(a['payoff_invested']),pct(a['effective_coverage']),
          '/'.join(num(get(n,level=level)['score']['annual'][y]['parts'][p]['score']) for p in P.PARTS)]
         for n in ('D25',*X.CANDIDATES) for level in ('0','2') for y in P.YEARS for a in [get(n,level=level)['measured']['annual'][y]]])
    lines+=['','胜率≤30%、投入盈亏比及收益达到目标时分项封顶是冻结v4的规则，不表示行为已相同。空头2024样本不足，分项排除并按90权重归一；2025仍计交易笔数占比，不替换为利润占比。','',
        '### 损益来源与集中度（同档完整账户）','']
    P.table(lines,['执行/档/级/年','段内贡献','段外贡献','融资','前3笔/交易净利','去最大单笔收益'],
        [[n+'/'+lev+'/'+level+'/'+y,pct(a['inside_return']),pct(a['outside_return']),pct(a['residual_return']),pct(a['top3_share']),pct(a['without_top1_return'])]
         for n in ('D25',*X.CANDIDATES) for lev in ('L1','L2.8') for level in ('0','2') for y,a in get(n,lev,level)['attribution'].items()])
    lines+=['','## 峰后回吐改善是否抵偿卖早','',
        '下面按每个账户自身上年末权益作年度贡献；不是固定本金独立因果效应。a为不含费用的峰后原仓价格损益，段内/段外沿用净费用口径。C/T/V的具体退出改变了后续再入场、本金和加仓，不能仅把两笔相减当成独立因果损失。','']
    P.table(lines,['候选/年','a回吐贡献','a相对D25改善','段内贡献变化','段外贡献变化','年度收益变化','高潮/新增分批/信号退出次数'],
        [[n+'/'+y,pct(a['groups'].get('a',{}).get('amount',0.)/a['initial']),
          pct(a['groups'].get('a',{}).get('amount',0.)/a['initial']-details['D25']['accounting']['annual'][y]['groups'].get('a',{}).get('amount',0.)/details['D25']['accounting']['annual'][y]['initial']),
          pct(get(n)['attribution'][y]['inside_return']-get('D25')['attribution'][y]['inside_return']),
          pct(get(n)['attribution'][y]['outside_return']-get('D25')['attribution'][y]['outside_return']),
          pct(get(n)['attribution'][y]['return']-get('D25')['attribution'][y]['return']),
          '/'.join(str(details[n]['exits'].get(k,0)) for k in ('climax','signal_trim','signal'))]
         for n in X.CANDIDATES for y,a in details[n]['accounting']['annual'].items()])
    lines+=['','退出次数列是两年全部事件总数（按年行重复展示），不是各年度次数；逐事件可从work完整交易核对。完整候选拆账存report_details.json，诊断D25/H4的a–f分年表与每类最差10笔单独保留。','',
        '## 吃到段、丢失段与逐层时点','']
    P.table(lines,['候选','对D25分差','救回段','丢失段'],[[n,f"{get(n)['score']['score']-get('D25')['score']['score']:+.6f}",
        '、'.join(sorted(caught(n)-caught('D25'))) or '无','、'.join(sorted(caught('D25')-caught(n))) or '无'] for n in X.CANDIDATES])
    lines+=['','V/TV新增的AMC/GME半段命中有冻结v4的计量效应：峰日开盘先按原3R/5R各卖15%，开盘成交高于当天收盘，V再于收盘卖尽剩余70%；全平日capture用全部卖出加权价，D25仍留仓时该日按收盘涨幅计。真实成交与权益可复现，但不应将这两段写成新信号突破日K时点上限。daily层只量首日收盘相对段峰收盘的剩余涨幅，与该卖出VWAP口径不同；v4保持冻结，这项差异只披露。V/TV共救回三段、丢五段，净少两段，不把净少两段误写成只丢两段。','']
    P.table(lines,['执行/级','年','日K上限','及时信号','及时成交','且仓位≥10%','实际吃到'],
        [[n+'/'+level,y,*[get(n,level=level)['layers']['annual'][y]['counts'][k] for k in ('daily','signal','fill','weight','capture')]]
         for n in ('D25',*X.CANDIDATES) for level in ('0','2') for y in P.YEARS])
    for n in X.CANDIDATES:
        lines+=['',f'### {n} 未吃到段（主类互斥，其他机制可重叠）','']
        P.table(lines,['段','主类','capture','峰仓','段内R','含峰日/峰前止损','重叠标记'],
            [[g['key'],g['primary'] if g['passed']['daily'] else '日K收盘不可达半段',num(g['capture']),pct(g['max_weight']),num(g['segment_r']),
              f"{g['stop_count']}/{g['pre_peak_stop_count']}",str(g['attribution'])] for g in details[n]['segments'] if not g['passed']['capture']])
    lines+=['','## 分年敞口与口径锁定','',
        '补充的[单票绑定调用证据](CONSTRAINTS_CN.md)显示D25确认/加仓24/45次被单票30%的费用修正余额约束，总敞口绑定0次；30%已经是原话上端，不能为凑280%擅自放到更高。两个完整账户只读重放均逐字段复现R036，未新增候选。','',
        '下表只用对应年份收盘值，补足R036报告把全期峰值重复放在分年行的表述；历史原报告不回写。单票/总敞口均是收盘值，下单限制不等于每日收盘再平衡线。','']
    exposure_rows=[]
    for name in ('v5','H4','D25',*X.CANDIDATES):
        for level in (('2',) if name=='v5' else ('0','2')):
            if name=='v5':
                ac=P.D.D.D.load('v5','L2.8')['account']
            else:
                source=D.BASE if name=='H4' else OUT
                ac=R.P.read(source/f'work/{name}-L2.8-level{level}.json')['account']
            occ=D.occupancy(B if level=='0' else A,ac)
            for y in P.YEARS:
                own=[r for r in occ if r['day'].startswith(y)]
                peak=max(own,key=lambda r:r['gross'])
                exposure_rows.append([name+'/'+level,y,peak['day'],num(peak['gross']),max(r['positions'] for r in own),pct(max(r['single'] for r in own))])
    P.table(lines,['执行/级','年','敞口峰日','总敞口','峰值持仓数','单票收盘峰值'],exposure_rows)
    lines+=['','所有候选空头management_by_kind、s_Z15及s_r036_close规则、E8风险输入、借券/分批/期限均冻结；winner_margin关闭，未启用旧试仓余额逻辑。新增信号只对多头；空头实际金额可随账户本金变化，不声称与D25绝对金额相同。','',
        '## 全市场触发代价与可信检查','',
        '五项仍是冻结H4送达执行层的2510股票×日，每天5只；这是K5之后宽度，不冒称全市场K5之前合格池宽度。无新增选股或触发；同票退出变化会改变实际成交量。下表段外入场平均R只统计实际成交的整笔，金额按损益发生日，两者不能互相代替。','']
    costs=[]
    for n in X.CANDIDATES:
        for lev in ('L1','L2.8'):
            ac=R.P.read(OUT/f'work/{n}-{lev}-level2.json')['account']
            for y in P.YEARS:
                ts=[t for t in ac['trades'] if t['entry'].startswith(y) and (t['side']<0 or not any(g['code']==t['code'] and g['first_date']<=t['entry']<=g['peak_date'] for g in snap['legs']))]
                costs.append([n+'/'+lev,y,get(n,lev,'2')['trigger_counts'][y],len(ts),num(sum(t['r'] for t in ts)/len(ts)),
                    num(get(n,lev,'2')['attribution'][y]['outside']),pct(get(n,lev,'2')['attribution'][y]['outside_return'])])
    P.table(lines,['候选/档','年','触发股票日','段外入场笔','整笔平均R','段外金额','段外年度贡献'],costs)
    P.table(lines,['候选','全市场三档相对v5分差','去最大增量后金额差','accept_by_score','G1'],
        [[n,'/'.join(f"{get(n,lev,'2')['score']['score']-ref('v5',lev)['score']['score']:+.4f}" for lev in ('L1','L2','L2.8')),
          num(get(n,level='2')['increment_without_top1']),get(n,level='2')['decision']['status'],'未启动'] for n in X.CANDIDATES])
    lines+=['','credibility_checks=["positive_all_profiles","positive_without_top1"]。候选验收档均低于v5，三档正增量及去最大增量正值均未通过；不把同工作树自检或外部背靠背复算称为独立G1。','',
        '## 闸门、解释与停止','',
        '事后峰值/峰后9EMA的86.73/86.64分依然是涨幅与资源可达性证据，不是因果保证。查明回吐来源只说明哪里损失大，不能识别因果可卖的峰值；新增强势卖出也会提前处置仍有后续涨幅的仓位。五项整体未进步，只否定这五项代理×现有数据×D25配置，不否定本人强势卖出或所有日K执行。','',
        '第0级未到80，第1级同池原生/H4/并集触发及相邻掉分未量；同步全市场只是执行压力测试，不能代替完整阶梯。未追加候选、未转正、不跑G1；原生账本、冻结IE47、计分v4与所有历史报告未改。执行代码和21项冻结摘要核对见execution_checks.json，自检/前缀/测试及外部复核见SELF_REVIEW_CN.md。','',
        '## 收尾日志（五句以内）','',
        '第0级段外亏损约九成来自段内原仓在段峰后的回吐，再买和段前入场不是主因。',
        '未吃到九段主要是当收已晚2段、止损未再买3段、提前卖出与持有缺口4段。',
        'D25收盘最多4/7只、每日新开最多2/3笔，名额和资金未拒单；当前可同时做的票少，无法靠放宽名额自然用满280%。',
        'C/T/V/CT/TV验收档第0级为75.19/75.12/74.52/74.74/74.11、吃到19/19/17/19/17，全市场为46.34/45.06/43.56/45.75/43.51、吃到8/8/6/8/6（均/28）。',
        '五项均未到80，全部低于D25第0级75.42；按预算停止，无阶梯、独立G1或晋升。']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines)+'\n')
    P.write('report_details.json',dict(cases=details,exposure=exposure_rows,frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    main()
