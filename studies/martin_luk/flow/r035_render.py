"""Render the fixed R035 report from checked selection-period evidence."""
from studies.martin_luk.flow import r035_report as P

R,OUT,FLOW=P.R,P.OUT,P.FLOW
table,number=P.table,P.number


def pct(v):
    return '缺失' if v is None else f'{v:+.2%}'


def main():
    e,result,plan,sources,capital,winners=(R.P.read(OUT/f) for f in
        ('evidence.json','result.json','plan.json','sources.json','capital.json','winners.json'))
    names=list(e)
    candidates=list(plan['candidates'])
    oracles={}
    for n in candidates:
        oracles[n]={}
        for lev in ('L1','L2.8'):
            oracles[n][lev]={}
            for m in ('a','b'):
                saved=R.P.read(OUT/f'work/oracle-{n}-{lev}-{m}.json')
                rows=saved['segments']
                oracles[n][lev][m]=dict(capture=sum(r['passed']['capture'] for r in rows),
                    capture24=sum(r['passed']['capture'] for r in rows if r['year']=='2024'),
                    capture25=sum(r['passed']['capture'] for r in rows if r['year']=='2025'),segments=rows)
    R.write(OUT/'oracles.json',oracles)
    lines=['# R035：似然作信息，等待真实触发','',
        f"四候选最高验收分{max(e[n]['L2.8']['score']['score'] for n in candidates):.2f}；v5/L2.8={e['v5']['L2.8']['score']['score']:.2f}，80分成功。原生选中：{result['selected'] or '无'}；独立G1：{list(result['g1']) or '未启动'}。完整版本仍按原生状态登记，selection_only不自动晋升。",'',
        '只读诊断先提交7019b31，四假设及源码先固定01d9ba9；[预登记](../R035_EXEC/PLAN_CN.md)。S=原生触发似然排序，R=高分原生首仓风险乘2，M=原生触发+前10日K5名单等待越前高，SRM联动三项。四项无似然独立同收直买，无回调收复直接买，离场及空头管理冻结。', '',
        '只用冻结日K至2025-12-31；2024用2025曲线仅迁移诊断，两年均非样本外。共同28段（2024/25为9/19），三段待定不入分母。没有新数据、2026账户或计分改动。', '',
        '## 诊断与底座','',
        'a+H4/L2.8=62.04分、吃到15段，a+v5=56.02、14段，不能写成二者均低于57.57；前者也未达到80。a吃到而b没有的七段均缺及时信号。U似然独立路验收档两年段外亏0.91735个初始权益，但2025原生/重合也亏；问题不能全部归似然。', '',
        'N=原生选股+H4执行，是本轮执行底座，不是新候选：完整账户并非v5恒等复制，亏损R缩小，但选股前端高度相同、吃到仍4段，2024仍是另一种策略、2025段内贡献明显低于v5。下面始终并列v5、H4和N，不用相对弱基准掩盖退步。', '',
        'W已救回UPST/IONQ而丢SOUN/AMPX，先知总数才没变；CRCL/PL在确认前已止损，未查实可以只靠放宽次数弥补的共同残差。本轮没有重复W或改离场。', '',
        '## 三档v4、分年收益与逐层时点','']
    table(lines,['系统/档','v4','相对v5/H4/N','收益24/25','日K/信号/成交/≥10%/吃到（各/28）'],
        [[n+'/'+l,number(v['score']['score']),'/'.join(f"{v['score']['score']-e[ref][l]['score']['score']:+.2f}" for ref in ('v5','H4','N')),
          '/'.join(pct(v['measured']['annual'][y]['return']) for y in ('2024','2025')),
          '/'.join(str(v['layers']['annual']['all']['counts'][k]) for k in ('daily','signal','fill','weight','capture'))]
         for n in names for l,v in e[n].items()])
    lines+=['',R.layers.NOTE,'','信号/成交保持首笔段内新开口径，段首带入仓不算新开；capture始终取完整路径。分年格括号为相对同档v5变化。','']
    table(lines,['系统/档','年','日K','信号','成交','≥10%','吃到'],
        [[n+'/'+l,y,*[f"{v['layers']['annual'][y]['counts'][k]}/{v['layers']['annual'][y]['total']} ({v['layers']['annual'][y]['counts'][k]-e['v5'][l]['layers']['annual'][y]['counts'][k]:+d})"
           for k in ('daily','signal','fill','weight','capture')]] for n in names for l,v in e[n].items() for y in ('2024','2025')])
    lines+=['','## 四候选的账户代价','',
        'S验收档只比N多0.07分，仍低v5约0.72分，吃到同为4段；L1虽50.87分，实际只吃到1段，少于N的2段和H4的6段。2024段外贡献201.80%、段内69.65%，仍标另一种策略；分数不能替代行为验收。', '',
        'R验收档多吃到一段（5/28），分数55.63仍低于N的56.78，2024收益由N的260.47%降至194.79%；放大高似然首仓没有免费获得那一段。M把及时信号从原生11提高到19，验收档只及时成交8段、实际吃到5段，L1/L2.8均低于H4，等待触发仍要面对账户竞争与段外负贡献。', '',
        'SRM验收档19个及时信号变成12个及时成交、11个达标仓位、6个吃到；2025却亏25.95%，触及年度不亏硬线。其纯观察入场两年段外金额−2.05302初始权益，原生+1.17723、重合−0.87789；M的纯观察仅−0.17269，不能将联动的大损失自动归为观察名单单独的效果。', '',
        '来源拆账说明：去掉似然直买是本轮明确改变，但原生与当日重合的交易本身也可能亏，排序、风险和后续名额/复利路径仍有代价。本轮四个固定配置均未达标，不否定所有等待触发或原方法；不据结果追加参数或第五候选。','',
        '## 冻结v4分项与原生判定','']
    table(lines,['系统/档','年','笔/已平','胜率','投入盈亏比','有效覆盖','收益/覆盖/盈亏比/胜率/空头分'],
        [[n+'/'+l,y,f"{a['trades']}/{a['closed']}",pct(a['win']),number(a['payoff_invested']),pct(a['effective_coverage']),
          '/'.join(number(v['score']['annual'][y]['parts'][k]['score']) for k in P.D.D.D.PARTS)]
         for n in names for l,v in e[n].items() for y,a in v['measured']['annual'].items()])
    lines+=['','胜率≤30%封顶、盈亏比/收益达本人目标封顶；2024空头公开样本不足不计。满分不是行为完全相同。接受仍相对v5至少+2分及原硬线，先过冻结评分才做可信检查与独立G1。','']
    table(lines,['候选','原生判定','硬线失败','三档相对v5分差','去最大单笔增量后金额增量','G1'],
        [[n,result['candidates'][n]['decision']['status'],
          ','.join(c['rule']+':'+str(c.get('year') or '全部') for c in result['candidates'][n]['decision']['checks'] if not c['ok']) or '无',
          '/'.join(f"{e[n][l]['score']['score']-e['v5'][l]['score']['score']:+.2f}" for l in P.LEVS),
          f"{e[n]['L2.8']['increment_without_top1']:+.6f}",'已运行' if n in result['g1'] else '未启动'] for n in candidates])
    lines+=['','credibility_checks固定["positive_all_profiles","positive_without_top1"]。去最大单笔增量是相对v5逐身份配对的账面敏感度，保留融资影响，不是删单后重跑。','',
        '## 段内外利润、集中度与去最大单笔','']
    table(lines,['系统/档','年','段内','段外','融资/残差','前3笔/净利','去最大单笔收益','标签'],
        [[n+'/'+l,y,pct(a['inside_return']),pct(a['outside_return']),pct(a['residual_return']),pct(a['top3_share']),pct(a['without_top1_return']),
          '另一种策略' if a['inside']+a['outside']>0 and a['outside_share']>.5 else '段内为主' if a['inside']+a['outside']>0 else '交易净利润为负']
         for n in names for l,v in e[n].items() for y,a in v['attribution'].items()])
    lines+=['','按损益发生日归段，再除当年年初权益；空头归段外、融资单列。期末end为收盘标记，虚拟清仓费另存来源逐笔end_fee。前3笔可超过100%，表示其他交易合计拖累；去最大单笔同为固定账面敏感度。','',
        '## 按入场来源拆的段外净收益','',
        'native=原生触发，both=原生触发且当日也在原始H4有效K5，memory=纯历史观察名单越前高，short单列；both互斥于native。此处both只表信息同日重合，已经没有似然独立入场通道，故独立likelihood笔数和金额均为0。来源归整笔，段内外按发生日；逐笔自身初始风险归一R。','']
    table(lines,['候选/档/年/来源','笔/胜率','段内R','段外R','段外金额/年收益贡献','名额天数','资金天数/权益天数'],
        [[n+'/'+l+'/'+y+'/'+arm,str(a['n'])+'/'+(f"{a['wins']/a['closed']:.1%}" if a['closed'] else '—'),f"{a['inside_r']:+.2f}",f"{a['outside_r']:+.2f}",
          f"{a['outside']:+.6f}/"+(pct(a['outside_return']) if y!='all' else '—'),a['slot_days'],f"{a['capital_days']:.3f}/{a['equity_days']:.3f}"]
         for n in candidates for l in P.LEVS for y in ('2024','2025','all') for arm,a in sources[n][l]['groups'][y].items()])
    lines+=['','资金天数为每日真实收盘市值累加、单位初始权益1；权益天数为每日市值/当收权益累加。它们是路径观察，不是“删掉这路就能赚回来”的因果利润。U原账及其所有占位票最终R见[诊断](../R035_DIAG/DIAGNOSIS_CN.md)。','',
        '## 亏损R与实际首仓风险','']
    table(lines,['系统/档','入场年','亏损多头笔数','平均R','中位R','P10/P1','超出−1R总量'],
        [[n+'/'+l,y,a['n'],number(a['mean'],3),number(a['median'],3),number(a['p10'],3)+'/'+number(a['p1'],3),number(a['excess_r'])]
         for n in names for l,v in e[n].items() for y,a in v['losses'].items()])
    table(lines,['候选/档','首仓请求风险n','均值','中位','P10/P1'],
        [[n+'/'+l,v['requested_risk']['n'],pct(v['requested_risk']['mean']),pct(v['requested_risk']['median']),pct(v['requested_risk']['p10'])+'/'+pct(v['requested_risk']['p1'])]
         for n in candidates for l,v in e[n].items()])
    lines+=['','R/SRM的乘2在原0.5%×E8/反馈/阶段之后，因此实际可能超过0.5%；同时改变K2参考股数与整笔预算，不宣称是仅首仓金额的孤立效应。R的分母随自身初始风险变化，不能将R差直接当复利收益。','',
        '## ≥10R赢家完整并集','']
    winlines=['# R035 ≥10R赢家逐身份并集','','原、新任一≥10R即保留；缺席金额计0，不只挑幸存赢家。']
    rows=[]
    for n in candidates:
        for l in P.LEVS:
            for ref,pairs in winners[n][l].items():
                old=[r for r in pairs if r['old_r'] is not None and r['old_r']>=10]
                rows.append([n+'/'+l,ref,len(old),sum(r['new_r'] is None for r in old),sum(r['earlier'] for r in old),
                    sum(r['new_r'] is not None and r['new_r']<10 for r in old),
                    sum(r['new_r'] is not None and r['new_r']>=10 and (r['old_r'] is None or r['old_r']<10) for r in pairs),
                    f"{sum((r['new_r'] or 0)-r['old_r'] for r in old):+.2f}"])
                winlines+=['',f'## {n}/{l} 对 {ref}','']
                table(winlines,['身份','原R','新R','原退出/原因','新退出/原因','金额差'],
                    [[str(r['identity']),number(r['old_r']),number(r['new_r']),str(r['old_exit'])+'/'+str(r['old_why']),
                      str(r['new_exit'])+'/'+str(r['new_why']),f"{r['new_pnl']-r['old_pnl']:+.6f}"] for r in pairs])
    table(lines,['候选/档','参照','原≥10R','未成交','更早退出','降至<10R','新增≥10R','原赢家配对R差'],rows)
    lines+=['','完整退出原因与金额见[WINNERS_CN.md](WINNERS_CN.md)。这是两个完整路径的比较，含本金、风险、名额和复利差异，不是单笔隔离因果消融。','',
        '## 杠杆去向与敞口口径','']
    table(lines,['系统','L2.8−L1首仓日均敞口','盈利加仓敞口','非盈利加仓敞口','首仓最终利润增量','盈利加仓利润增量','非盈利加仓利润增量'],
        [[n,*[f"{capital[n]['L2.8'][c]['mean_gross']-capital[n]['L1'][c]['mean_gross']:+.4f}" for c in P.D.D.D.CATEGORIES[:3]],
          *[f"{capital[n]['L2.8'][c]['pnl']-capital[n]['L1'][c]['pnl']:+.4f}" for c in P.D.D.D.CATEGORIES[:3]]] for n in names])
    table(lines,['系统','L1收盘峰值','L2收盘峰值','L2.8收盘峰值'],[[n,*[number(e[n][l]['peak_gross'],5) for l in P.LEVS]] for n in names])
    lines+=['','FIFO按加仓时含已实现损益、扣估算清仓费后是否净浮盈分类，单位初始权益1。额外容量改变本金及入场路径，两档相减不是隔离借款的因果收益。下单时限总敞口，涨价后的收盘可超档位；v5自身峰值如上。试仓余额政策未启用，不使用历史确认永久免占额度的说法。空头管理规则未改，实际成交仍可能随资金竞争变化。','',
        '## 各候选先知a/b','',
        'a=本人买入日收盘注入，只有当日原本高分原生触发才携带风险倍数；b=该候选首个及时信号，无及时信号不造订单。其余段内信号与原账户资金/名额约束保留，不在峰日强平。先知仅诊断，不用于候选选择；逐段R、仓位、主类、重叠标记保存在oracles.json。','']
    table(lines,['候选/档','a吃到24/25/合计','b吃到24/25/合计','a段内止损/峰前洗出','b段内止损/峰前洗出'],
        [[n+'/'+l,*[f"{oracles[n][l][m]['capture24']}/9、{oracles[n][l][m]['capture25']}/19、{oracles[n][l][m]['capture']}/28" for m in ('a','b')],
          *[str(sum(r['stop_count'] for r in oracles[n][l][m]['segments']))+'/'+str(sum(r['pre_peak_stop_count'] for r in oracles[n][l][m]['segments'])) for m in ('a','b')]] for n in candidates for l in ('L1','L2.8')])
    lines+=['','## 情境因素与消融','']
    table(lines,['因素','v5/H4/N',*candidates],[[f,'三档完整账户对照',*[v['basis'] for _ in candidates]] for f,v in plan['context_factors'].items()])
    cfg=R.profile.load(FLOW,selection_only=True)
    table(lines,['逐叶消融','去掉叶','v4','收益24/25'],
        [[n,'.'.join(v['without']),number(R.scoring.match_score(v['result']['record'],cfg)['score']),
          '/'.join(pct(v['result']['record']['annual'][y]['return']) for y in ('2024','2025'))] for n,v in result['ablations'].items()])
    lines+=['','消融不参加候选选择；S/R/M三项与SRM联动提供机制对照。每月收益保存在evidence.json/monthly_returns；本人月度收益缺可靠来源，未作月度保真判定。混合原生/观察信号不沿用纯IE47冷却分母，相关旧机制比例未量，真实attempt及来源资金天数已保留。','',
        '## 自我复核与边界','',
        '各候选三档v4分/分项、capture、段内外损益、来源笔数/R/名额及资金天数，用另一代码路径从逐笔成交重算；真实选股与执行截断、默认关闭、冻结输入核验详见[SELF_REVIEW_CN.md](../R035_EXEC/SELF_REVIEW_CN.md)与[TESTS_CN.md](../R035_EXEC/TESTS_CN.md)。独立G1仅按原生资格启动，前缀自检不冒充G1，不排除未来复权影响。','',
        '无转正按用户任务停检查点，不自动续轮；没有新数据、2026评测、删除、push或PR。','',
        '## 收尾日志','',
        '只做他的票，a+H4/L2.8为62.04分、a+v5为56.02，前者超过v5但未到80。',
        'U验收档似然独立入场段外净亏0.91735初始权益，为最大负来源；原生及重合也亏，年份与L1不能混为一谈。',
        '原生+H4不是完整账户恒等v5，执行亏损R缩小，但同一选股前端且2024仍标另一种策略，不能称整体更好。',
        '；'.join(f"{n} L1/L2.8 {e[n]['L1']['score']['score']:.2f}/{e[n]['L2.8']['score']['score']:.2f}分，吃到{e[n]['L1']['layers']['annual']['all']['counts']['capture']}/{e[n]['L2.8']['layers']['annual']['all']['counts']['capture']}段" for n in candidates)+'。',
        '超过v5/L2.8的候选：'+('、'.join(n for n in candidates if e[n]['L2.8']['score']['score']>e['v5']['L2.8']['score']['score']) or '无')+'；原生选中：'+str(result['selected'] or '无')+'。','']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines))
    (OUT/'WINNERS_CN.md').write_text('\n'.join(winlines)+'\n')


if __name__=='__main__':
    main()
