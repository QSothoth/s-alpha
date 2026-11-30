"""R034 reporting and explicit, diagnostic-only oracle entry supply."""
from collections import Counter
from dataclasses import asdict
import argparse
import resource

from studies.martin_luk.flow import r034_diagnose as D, r033_report as P
from studies.martin_luk.flow.r033_render import table, number

R, FLOW = D.R,D.FLOW
OUT=FLOW/'rounds/R034'
LEVS=('L1','L2','L2.8')


def oracle(name,lev,mode):
    D.OUT=OUT
    snap,cfg,_=D.setup()
    A=R.E.market(snap)
    plan=R.P.read(OUT/'plan.json')
    rules=R.E.configured_rules(D.configuration(snap,cfg,'v5',lev),plan['candidates'][name])
    book,meta,rules=D.native_book(A,snap,rules,'H4')
    book,meta=D.oracle_book(A,snap,book,meta,mode)
    ac,track=R.E.simulate(A,book,rules,meta,snap['end'])
    rows=D.segments(A,snap,ac,rules)
    R.write(OUT/f'work/oracle-{name}-{lev}-{mode}.json',dict(account=ac,segments=rows,
        track=track,rules=asdict(rules),peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    print('oracle',name,lev,mode,sum(r['passed']['capture'] for r in rows),flush=True)


def evidence():
    P.OUT=OUT
    P.evidence()
    plan=R.P.read(OUT/'plan.json')
    oracles={}
    for n in plan['candidates']:
        oracles[n]={}
        for lev in ('L1','L2.8'):
            oracles[n][lev]={}
            for mode in ('a','b'):
                saved=R.P.read(OUT/f'work/oracle-{n}-{lev}-{mode}.json')
                rows=saved['segments']
                oracles[n][lev][mode]=dict(capture=sum(r['passed']['capture'] for r in rows),
                    capture24=sum(r['passed']['capture'] for r in rows if r['year']=='2024'),
                    capture25=sum(r['passed']['capture'] for r in rows if r['year']=='2025'),
                    segments=rows,rss=saved['peak_rss_mib'])
    R.write(OUT/'oracles.json',oracles)


def render():
    e,result,plan,capital,winners,oracles=(R.P.read(OUT/f) for f in
        ('evidence.json','result.json','plan.json','capital.json','winners.json','oracles.json'))
    names=['v5','H4','B',*plan['candidates']]
    def p(n,l='L2.8'):
        return e[n] if l=='L2.8' else e[n]['profiles'][l]
    def pct(x):
        return '缺失' if x is None else f'{x:+.2%}'
    lines=['# R034：他的票上的执行与赢家杠杆','',
        f"五个固定候选中最高验收分{max(p(n)['score']['score'] for n in plan['candidates']):.2f}；v5仍57.57、80分成功。原生选中：{result['selected'] or '无'}，独立G1：{list(result['g1']) or '未启动'}；selection_only=true，完整版本不自动晋升。",'',
        '第1段先提交41cf3fc，详见[中间层诊断](../R034_DIAG/DIAGNOSIS_CN.md)。H4直接喂本人买入日吃到13/15段（L1/L2.8），喂首个及时信号9/9；O5对账8/28。11个漏段中7个仓位不足/达标晚、EMA或放量早退3、再买晚1。恢复trim股数仍不能救回那4个晚达标段，本轮不删分批卖。','',
        '底座H4，固定原7维十档K5与交叉拟合；T=EMA退出连续2收确认，W=盈利确认后按30%权益目标与抬高的整笔预算止损联动，L=只有未确认仓占L1试仓余额，WL/TWL联动。完整定义及参数出处见[预登记](../R034_EXEC/PLAN_CN.md)。2024反向拟合仅迁移诊断，2024/25均非样本外；只用日K到2025-12-31，不读2026、不拉新数据、不改冻结IE47/v4或历史结果。3段待定不入共同28段。','',
        '实现口径补充：T沿用引擎全局trail_confirm_days，Z15空头的EMA退出也使用两收确认，空头信号、均线、时间与止损参数保持原值；因此T不是纯多头离场的隔离消融。L的“已确认”继续指实际成功proof加仓，已到上限但未成功加仓的浮盈仓仍属未确认；W也保留原后续最多一次的次数限制，不宣称所有赢家都能持续维持30%。这是固定实现的范围，未据结果修改。','',
        '## 三档匹配度、收益与逐层时点','']
    table(lines,['系统/档','v4分','相对v5/H4/B','收益24/25','日K/信号/成交/≥10%/吃到（各/28）'],
        [[n+'/'+l,number(p(n,l)['score']['score']),'/'.join(f"{p(n,l)['score']['score']-p(ref,l)['score']['score']:+.2f}" for ref in ('v5','H4','B')),
          '/'.join(pct(p(n,l)['measured']['annual'][y]['return']) for y in ('2024','2025')),
          '/'.join(str(p(n,l)['layers']['annual']['all']['counts'][k]) for k in ('daily','signal','fill','weight','capture'))]
         for n in names for l in LEVS])
    lines+=['',R.layers.NOTE,'','逐层表首笔信号与首笔段内新开取原口径，段首带入仓不当作段内新开；实际capture始终用完整路径。以下分年各格括号为相对v5的段数变化。','']
    table(lines,['系统/档','年','日K','及时信号','及时成交','≥10%','吃到'],
        [[n+'/'+l,y,*[f"{p(n,l)['layers']['annual'][y]['counts'][k]}/{p(n,l)['layers']['annual'][y]['total']} ({p(n,l)['layers']['annual'][y]['counts'][k]-p('v5',l)['layers']['annual'][y]['counts'][k]:+d})"
          for k in ('daily','signal','fill','weight','capture')]] for n in names for l in LEVS for y in ('2024','2025')])
    lines+=['','## 先知中间层：他的票 + 候选执行','',
        'a=直接喂本人买入日收盘，b=喂H4首个及时信号；其余原段内信号继续供给，不豁免真实名额/资金约束，不在峰值强平；均只交易26个可达段内股票，AMC/GME仍在固定28分母中记0。CRCL买入日不足20根ADR的诊断止损fallback沿用第1段。先知结果不计入候选分数、不用于调参；逐段最大仓位、R、止损及再买见oracles.json。','']
    table(lines,['候选/档','a吃到24/25/合计','b吃到24/25/合计'],
        [[n+'/'+l,*[f"{oracles[n][l][m]['capture24']}/9、{oracles[n][l][m]['capture25']}/19、{oracles[n][l][m]['capture']}/28" for m in ('a','b')]] for n in plan['candidates'] for l in ('L1','L2.8')])
    lines+=['','T验收档吃到7→8段，但L1从6降5，2025收益从H4的81.28%降到18.58%；两收确认的持有增益没有转化为整体收益。W/WL把及时成交10→12、≥10%仓位9→11，吃到仍为7段；TWL喂买入日最多16段，也仅比H4多1段，常规账户仍7段。不能把成交和仓位行的改善记成已拿住赢家。','',
        'W/WL的原H4≥10R赢家51笔中有21笔缺席或降到10R以下，TWL为25笔；W的全部亏损多头平均−2.16R、WL为−2.19R，对照H4为−1.90R。OPEN 2025-08-20同身份从H4的+89.20R变成W/WL/TWL约−2R、stop退出，表明“更大目标+抬高的保护线”仍会洗出老赢家；完整并集同时保留新增赢家，不以此一笔否定本人加仓。L保留原51笔≥10R赢家，却只把验收分提高0.30；修正试仓余额本身没有解决股数目标、风险预算和持有。','',
        'W/WL/TWL相对各自L1的盈利加仓最终利润增量分别+0.2393/+0.2272/+0.4005，资金去向比H4的−0.8836有所改善；但其2025验收收益仅+6.67%/+0.72%/+7.56%，没有补齐v5的收益与覆盖。T/L虽增加该组平均敞口，该组最终利润增量仍为负。结论只否定本轮固定目标、预算保护、确认定义与次数的组合，不外推为赢家加仓或日K不可行。','']
    lines+=['','## v4分项与原生判定','']
    table(lines,['系统/档','年','笔数/已平','胜率','投入盈亏比','有效覆盖','收益/覆盖/盈亏比/胜率/空头分'],
        [[n+'/'+l,y,str(a['trades'])+'/'+str(a['closed']),pct(a['win']),number(a['payoff_invested']),pct(a['effective_coverage']),
          '/'.join(number(p(n,l)['score']['annual'][y]['parts'][k]['score']) for k in D.D.PARTS)]
         for n in names for l in LEVS for y,a in p(n,l)['measured']['annual'].items()])
    lines+=['','胜率≤30%即封顶，盈亏比/收益达本人目标封顶；满分不代表保真。2024空头公开样本不足不计；冻结计分未改。','']
    table(lines,['候选','原生判定','硬线失败','L1/L2/L2.8相对v5分差','去最大增量后金额增量','独立G1'],
        [[n,result['candidates'][n]['decision']['status'],
          ','.join(c['rule']+':'+str(c.get('year') or '全部') for c in result['candidates'][n]['decision']['checks'] if not c['ok']) or '无',
          '/'.join(f"{p(n,l)['score']['score']-p('v5',l)['score']['score']:+.2f}" for l in LEVS),
          f"{p(n)['increment_without_top1']:+.5f}",'已运行' if n in result['g1'] else '未启动'] for n in plan['candidates']])
    lines+=['','credibility_checks固定["positive_all_profiles","positive_without_top1"]，先按原评分与硬线筛选，再由原生流程核对可信性，可能接受者才独立G1；不合格者不运行G1。selection_only即使满足也只记探索分支、完整晋升另有用户决定。','',
        '## 段内外收益、集中度与去最大单笔','']
    table(lines,['系统/档','年','段内','段外','融资/残差','前3笔/净利润','去最大单笔收益','来源'],
        [[n+'/'+l,y,pct(a['inside_return']),pct(a['outside_return']),pct(a['residual_return']),pct(a['top3_share']),pct(a['without_top1_return']),
          '另一种策略' if a['inside']+a['outside']>0 and a['outside_share']>.5 else '段内为主' if a['inside']+a['outside']>0 else '交易净利润为负']
         for n in names for l in LEVS for y,a in p(n,l)['attribution'].items()])
    lines+=['','按日损益发生归段并除当年年初权益，空头归段外；融资残差单列。去最大单笔是固定账面敏感度，没有删单重跑；前3笔超过100%表示其他交易合计拖累。','',
        '## 亏损多头R分布','']
    table(lines,['系统/档','入场年','笔数','均值R','中位R','P10','P1','超出−1R总量'],
        [[n+'/'+l,y,a['n'],number(a['mean'],3),number(a['median'],3),number(a['p10'],3),number(a['p1'],3),number(a['excess_r'])]
         for n in names for l in LEVS for y,a in p(n,l)['losses'].items()])
    lines+=['','含期末未平标记，各笔除实际首仓风险；不能把R之和当账户等额收益，W的抬高线也不能保证跳空不超预算。段内外R及发生明细见outside.json。','',
        '## ≥10R赢家变化','']
    winlines=['# R034 ≥10R赢家完整并集','','对H4/B逐身份配对，原赢家与新赢家均保留；缺席计0金额。R各除自身实际首仓风险，包含复利本金与成交路径差异，非隔离因果收益。']
    rows=[]
    for n in plan['candidates']:
        for l in LEVS:
            for ref in ('H4','B'):
                pairs=winners[n][l][ref]
                old=[r for r in pairs if r['old_r'] is not None and r['old_r']>=10]
                rows.append([n+'/'+l,ref,len(old),sum(r['new_r'] is None for r in old),sum(r['earlier'] for r in old),
                    sum(r['new_r'] is not None and r['new_r']<10 for r in old),
                    sum(r['new_r'] is not None and r['new_r']>=10 and (r['old_r'] is None or r['old_r']<10) for r in pairs),
                    f"{sum((r['new_r'] or 0)-r['old_r'] for r in old):+.2f}"])
                winlines+=['',f'## {n}/{l} 对 {ref}','']
                table(winlines,['身份','原R','新R','原退出/原因','新退出/原因','金额差'],
                    [[str(r['identity']),number(r['old_r']),number(r['new_r']) if r['new_r'] is not None else '未成交',
                      str(r['old_exit'])+'/'+str(r['old_why']),str(r['new_exit'])+'/'+str(r['new_why']),f"{r['new_pnl']-r['old_pnl']:+.5f}"] for r in pairs])
    table(lines,['候选/档','参照','原≥10R','未成交','更早退出','跌至<10R','新增≥10R','配对R差'],rows)
    lines+=['','完整退出原因与金额见[WINNERS_CN.md](WINNERS_CN.md)，不能只挑幸存赢家。','',
        '## 杠杆流向','']
    table(lines,['系统','L2.8−L1日均首仓敞口','盈利加仓敞口','未浮盈加仓敞口','首仓利润增量','盈利加仓利润增量','未浮盈加仓利润增量'],
        [[n,*[f"{capital[n]['L2.8'][c]['mean_gross']-capital[n]['L1'][c]['mean_gross']:+.4f}" for c in D.D.CATEGORIES[:3]],
          *[f"{capital[n]['L2.8'][c]['pnl']-capital[n]['L1'][c]['pnl']:+.4f}" for c in D.D.CATEGORIES[:3]]] for n in names])
    lines+=['','FIFO按加仓当时累计净损益是否为正分类，金额单位为初始权益=1，含已实现分批及清仓费；当时盈利不等于最终赢家。两档完整路径相减不是隔离借款的因果收益，额外容量同时改变本金、名额和后续入场。L只改变试仓余额计法，W另改变目标与有效止损；实际去向以此表为准。','',
        '下表为验收档真实收盘峰值和外层尝试结果。档位限制在下单时按当时权益与成交费核对；价格变化、跳空及原保证金规则可能使后续收盘标记略高于下单上限，未新增强制每日再平衡。risk_or_gross保持原组合标签。','']
    admission=[]
    for n in plan['candidates']:
        saved=R.P.read(OUT/f'work/selection-account-{n}.json')
        reasons=Counter(a['reason'] for a in saved['candidate']['attempts'])
        admission.append([n,number(max(saved['risk_track']['gross']),3),
            *[reasons[k] for k in ('filled','risk_or_gross','max_open','daily_long','same_code')]])
    table(lines,['候选','收盘峰值敞口','filled','risk_or_gross','max_open','daily_long','same_code'],admission)
    lines+=['','## 认票与情境因素','']
    table(lines,['系统','本人名单/同日成交（各/33）','首买名单/同日成交（各/28）','前五联合偏好/多头'],
        [[n,str(p(n)['recognition']['buys']['available'])+'/'+str(p(n)['recognition']['buys']['same_day_fill']),
          str(p(n)['recognition']['legs']['available'])+'/'+str(p(n)['recognition']['legs']['same_day_fill']),
          str(p(n)['preference']['joint']['inside'])+'/'+str(p(n)['preference']['joint']['total'])] for n in names])
    table(lines,['因素','v5','H4/B',*plan['candidates']],
        [[k,'冻结画像','第1段三档原账户',*[v['basis'] for _ in plan['candidates']]] for k,v in plan['context_factors'].items()])
    lines+=['','## 消融与验证','']
    cfg=R.profile.load(FLOW,selection_only=True)
    table(lines,['消融','去掉叶','v4','收益24/25'],
        [[n,'.'.join(a['without']),number(R.scoring.match_score(a['result']['record'],cfg)['score']),
          '/'.join(pct(a['result']['record']['annual'][y]['return']) for y in ('2024','2025'))] for n,a in result['ablations'].items()])
    lines+=['','默认关闭v5/H4完整账户一致；原K5名单固定，候选真实2024-09-30/2025-09-30前缀及完整期、L的L1账户、资金资格、W加仓预算和日K生效时点由独立观测核对，见[验证](../R034_EXEC/TESTS_CN.md)。固定常数下的前缀对账不是独立原始数据G1，也不能排除未来复权影响。','',
        '无候选转正时停检查点，未自动续轮；没有2026、后台采集、删除历史、push或PR。','',
        '## 收尾日志','',
        '先知H4直接喂买入日L1/L2.8吃到13/15段，首及时信号9/9，原O5对账8/28；11个主要漏段为7个仓位不足/达标晚、3个提前离场、1个再买晚。',
        '赢家加仓主要受确认/后续目标股数、整笔风险预算与次数上限约束，30%单票对已足额者绑定，总敞口并非主要限制。',
        '；'.join(f"{n} L1/L2.8 {p(n,'L1')['score']['score']:.2f}/{p(n)['score']['score']:.2f}分、实际吃到{p(n,'L1')['layers']['annual']['all']['counts']['capture']}/{p(n)['layers']['annual']['all']['counts']['capture']}段、先知a吃到{oracles[n]['L1']['a']['capture']}/{oracles[n]['L2.8']['a']['capture']}段" for n in plan['candidates'])+'。',
        '超过v5/L2.8的候选：'+('、'.join(n for n in plan['candidates'] if p(n)['score']['score']>p('v5')['score']['score']) or '无')+'；原生选中：'+str(result['selected'] or '无')+'。',
        '杠杆在盈利加仓的日均敞口/最终利润增量：'+'；'.join(f"{n} {capital[n]['L2.8']['profitable_add']['mean_gross']-capital[n]['L1']['profitable_add']['mean_gross']:+.4f}/{capital[n]['L2.8']['profitable_add']['pnl']-capital[n]['L1']['profitable_add']['pnl']:+.4f}" for n in plan['candidates'])+'，是否最终流向赢家须同时看利润，不能只看资格。','']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines))
    (OUT/'WINNERS_CN.md').write_text('\n'.join(winlines)+'\n')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('oracle','evidence','render'))
    parser.add_argument('--name')
    parser.add_argument('--lev',choices=('L1','L2.8'))
    parser.add_argument('--mode',choices=('a','b'))
    args=parser.parse_args()
    if args.action=='oracle':
        oracle(args.name,args.lev,args.mode)
    else:
        (evidence if args.action=='evidence' else render)()
