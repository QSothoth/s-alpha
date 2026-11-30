"""Render the gated R036 stage-zero result and full selection-ledger reconciliation."""
import resource

from studies.martin_luk.flow import r036_benchmark as P

R, OUT, table = P.R, P.OUT, P.table


def number(v, digits=2):
    return '缺失' if v is None else f'{v:.{digits}f}'


def pct(v):
    return '缺失' if v is None else f'{v:+.2%}'


def count(row):
    return row['layers']['annual']['all']['counts']['capture']


def main():
    A, snap, cfg, pins = P.setup()
    A = P.with_etf(A)
    rows, digest = P.ledger()
    e, upper = (R.P.read(OUT/f) for f in ('execution.json','upper.json'))
    references = R.P.read(P.FLOW/'rounds/R034/evidence.json')
    def ref(n, lev):
        return references[n] if lev=='L2.8' else references[n]['profiles'][lev]
    def get(n,lev='L2.8',level='0'):
        return e[n][lev][level]
    saved = {n:R.P.read(OUT/f'work/{n}-L2.8-level0.json') for n in ('H4','D25')}
    seg = {n:{r['key']:r for r in P.D.segments(A,snap,a['account'],R.wf05_engine.Rules(**a['rules']))}
           for n,a in saved.items()}
    for group in seg.values():
        for row in group.values():
            if not row['passed']['capture'] and not row['passed']['daily']:
                row['primary'] = '收盘已晚'
    def match(n,row):
        code, day = 'US.'+row['ticker'],row['entry_date']
        side = 1 if row['side']=='long' else -1
        ts = [t for t in saved[n]['account']['trades'] if t['code']==code and t['side']==side]
        exact = [t for t in ts if day and t['entry']==day]
        carrying = [t for t in ts if day and t['entry']<day<=t['exit']]
        gs = [g for g in snap['legs'] if g['code']==code and side>0 and
              ((day and g['first_date']<=day<=g['peak_date']) or
               (not day and row['window_lo']<=g['first_date']<=row['window_hi']))]
        return exact,carrying,gs
    def describe(n,row):
        exact,carrying,gs = match(n,row)
        if not row['entry_date']:
            return '无买入日；'+('已有段锚点'+','.join(g['first_date'] for g in gs)+'（不能认定对应此笔）' if gs else '仅保留池成员，不能逐笔定日')
        ts = exact or carrying
        if not ts:
            return '未成交；'+','.join(sorted({a['reason'] for a in saved[n]['account']['attempts']
                if a['code']=='US.'+row['ticker'] and a['day']==row['entry_date']}))
        t = ts[0]
        trims = [x['time'] for x in t['executions'] if x['action']=='trim']
        return ('收盘新开' if exact else '已有'+t['entry']+'仓，未另开')+'；'+t['exit']+'/'+t['why']+f"；{t['r']:+.2f}R"+('；分批'+','.join(trims) if trims else '；无分批')
    def relation(actual,target,width=False):
        if actual is None:
            return '不可配对'
        if actual*target<0:
            return '方向相反'
        ratio = abs(actual/target)
        lo,hi = (.8,1.25) if width else (.5,2)
        return '同量级' if lo<=ratio<=hi else '偏大' if ratio>hi else '偏小'
    lines = ['# R036 第0段：先把“他的票”基准做实', '',
        '指定事后离场能超过80，五个因果执行候选尚未达到：D25最高75.421471分、19/28段；同执行全市场45.616788分、8/28段。按硬顺序停在第0段，未启动第1段阶梯或第2段入场拟合；不是证明所有日K执行封顶。完整版本仍v5，无转正、无独立G1、无2026回放。', '',
        '预登记45da39b，五候选与源码固定d8596d4；[计划](PLAN_CN.md)、[独立复算](SELF_REVIEW_CN.md)。选择期两年均已反复使用，不是样本外；现有全市场是3433只冻结静态股票名单，存在幸存/事后成分偏差，TQQQ仅补入第0级。', '',
        '## 台账与旧基准核实', '',
        '台账2024–25共有54条公开记录，其中37条带entry_date，另17条只有窗口；“只有37笔”应解释为37条带日期记录，不是完整公开台账总数。37条中CLSK仍是window占位，不能当精确日；AMC与QUBT各有同日两笔，日K收盘合并为一次尝试，无法还原当天先亏后重入。带日期的10条有R（5条为−1），9条有止损宽度。本人实际423/940笔，没有完整卖出日/逐笔仓位/账户现金流；少数note有卖出日期也不足以对账+283%/+970%。', '',
        'R035_DIAG及外部审计已给出同口径a+H4/L2.8=62.041516、a+v5=56.024686，分别15/14段，直接引用、不重复回放。R020 O5的52.87分/8段只过滤已有信号，并非在本人日期入场；REPLICATION_CN早期结果没有当前28段、连续账户、v4同口径的可替代中间层。', '',
        '旧62.041516离100的分项损失：收益15.8452、覆盖10.7356、盈亏比0.8500、胜率5.5278、空头5.0000，owner估计核实成立。这里是到100的损失，不是到80还需37.96分。', '',
        '## 指定事后上限：80是否可达', '',
        '初始单票25%，首个扣费累计净浮盈收盘加到30%，下单时总敞口≤资本档、最多11只/每日新多4笔；涨价后允许越过名义上限，不每日强制再平衡。持有到段峰收盘，或峰后首次收盘低于EMA9；两者均使用峰值未来信息，仅作事后执行资源诊断。28段全部尝试，包括不及时的AMC/GME；非逐段本金重置。完整池额外有日期记录以现有H4单位管理路径为参照，同票重叠真实拒绝；无日期又无段的记录不造买入日。', '',
        '下表“段池”没有亏损样本时，冻结v4的盈亏比缺失、总分不可计算；没有把其盈亏比强行填成100分。完整池峰值路径86.73分是达到80的一个可行事后构造，不声称它是所有仓位路径的数学最大值。']
    table(lines,['池/离场/档','v4','收益24/25','吃到/28','分年收益/覆盖/盈亏比/胜率/空头分'],
        [[k,number(r['score']['score']),'/'.join(pct(r['measured']['annual'][y]['return']) for y in P.YEARS),count(r),
          '；'.join(y+':'+ '/'.join(number(r['score']['annual'][y]['parts'][p]['score']) for p in P.PARTS) for y in P.YEARS)] for k,r in upper.items()])
    lines += ['', '完整峰值路径的2025收益+2085.73%，超过本人目标；峰后9EMA+1110.86%也超过目标。因此本轮已知段的涨幅总量不是80分封顶原因。真正因果的“从买入起第一次破9EMA”可能在峰前洗出，不能把峰后离场的86.64直接认作E9候选。事后账户胜率高且笔数少，仍不满足生产晋升硬线；此处只检验用户要求的80分数可达性。', '',
        '## 五个因果执行候选与第0级门槛', '',
        'E9=首次收盘破9EMA；W25/W30在E9上把顺利确认目标改为25%/30%；F30再把多头请求风险固定0.5%；D25改为首仓直接25%、顺了目标30%。具体字段和出处见预登记，不在结果后调参。D25初始风险随止损宽度约0.25–1.25%，不是固定0.5%；空头管理与其E8风险输入保留。所有候选继续原整笔风险预算/止损上移，未启用旧试仓余额开关。', '',
        '第0级完整池保留a的后续段内信号，再加入所有有日期记录和28段锚点；段窗本身是诊断标签。没有给无日期亏损/空单编造成交日。补齐有日期亏损提高胜率匹配分，不能把这部分加分称为执行改善。']
    table(lines,['执行/档','第0级分/吃到','第1级','第2级分/吃到','第2级相对v5/H4','第0级收益24/25','第2级收益24/25'],
        [[n+'/'+lev,number(get(n,lev)['score']['score'])+'/'+str(count(get(n,lev))), '门槛未过，未启动',
          number(get(n,lev,'2')['score']['score'])+'/'+str(count(get(n,lev,'2'))),
          '/'.join(f"{get(n,lev,'2')['score']['score']-ref(b,lev)['score']['score']:+.2f}" for b in ('v5','H4')),
          '/'.join(pct(get(n,lev)['measured']['annual'][y]['return']) for y in P.YEARS),
          '/'.join(pct(get(n,lev,'2')['measured']['annual'][y]['return']) for y in P.YEARS)]
         for n in ('H4',*P.CANDIDATES) for lev in ('L1','L2','L2.8')])
    lines += ['', '这里第2级是第0段按要求同步评估的全市场执行压力测试，未开展第2段的入场候选；不能把0→2差当成相邻阶梯掉分。H4完整池67.793895比旧a的62.041516高5.752379分，混有补入票与样本构成变化。其加分分解为覆盖+3.0370、盈亏比+0.8500、胜率+1.5694、空头+1.1896，收益反而−0.8936；主要是补入AMC/GME的部分捕获与亏损/空单样本构成，并非执行参数改善。E9/W25/W30/F30/D25均未达第0级80；D25在L1为71.70，L2/L2.8同为75.42，多给总杠杆没有继续改善；它的全市场L1相对H4退8.57分，应标明显变差。E9全市场L1退6.13分；W25的全市场L2.8在2025亏损。F30全市场虽比H4提高2.93分，仍低v5约8.84分，L1也低于H4，不是成功候选。', '',
        'D25到100的缺口分解为收益10.1298、覆盖4.0210、胜率6.6173、空头3.8104，投入盈亏比已满分；到80仍差4.5785。2024/25收益+244.50%/+366.84%，2025收益项仍是最大缺口。不能靠提高已经满分的盈亏比补足，也不能通过增加事后亏单人为压低胜率来拟合账户。', '',
        '### 验收档分项、段内外及集中度']
    def caught(n):
        return {r['key'] for r in get(n)['layers']['segments'] if r['passed']['capture']}
    table(lines,['执行','相对完整池H4分差','救回的段','同时丢失的段'],
        [[n,f"{get(n)['score']['score']-get('H4')['score']['score']:+.4f}",
          '、'.join(sorted(caught(n)-caught('H4'))) or '无',
          '、'.join(sorted(caught('H4')-caught(n))) or '无'] for n in P.CANDIDATES])
    table(lines,['执行/级/年','笔/已平','收益','胜率','投入盈亏比','有效覆盖','收益/覆盖/盈亏比/胜率/空头分'],
        [[n+'/'+level+'/'+y,str(a['trades'])+'/'+str(a['closed']),pct(a['return']),pct(a['win']),number(a['payoff_invested']),pct(a['effective_coverage']),
          '/'.join(number(get(n,level=level)['score']['annual'][y]['parts'][p]['score']) for p in P.PARTS)]
         for n in ('H4',*P.CANDIDATES) for level in ('0','2') for y in P.YEARS for a in [get(n,level=level)['measured']['annual'][y]]])
    table(lines,['执行/级/年','段内','段外','融资/残差','前3笔/净利','去最大单笔收益','收盘峰值敞口'],
        [[n+'/'+level+'/'+y,pct(a['inside_return']),pct(a['outside_return']),pct(a['residual_return']),pct(a['top3_share']),pct(a['without_top1_return']),number(get(n,level=level)['peak_gross'],4)]
         for n in ('H4',*P.CANDIDATES) for level in ('0','2') for y,a in get(n,level=level)['attribution'].items()])
    lines += ['', '损益按发生日归段，空头归段外，融资单列；期末end为标记，虚拟清仓费不挤入真实权益。前3笔可超过净利100%，去最大单笔为固定账面敏感度。胜率≤30%、收益/盈亏比达目标时分项封顶，并不等于行为相同。各档完整分项与集中度保存在execution.json，L1收益已并列。', '',
        '## 逐笔R与首仓止损宽度', '',
        '段内R按每笔自身实际首仓股数×止损距离归一后相加；与他某一笔R仅能作数量级对照。R的“同量级”取同号且0.5–2倍，止损宽度取0.8–1.25倍。AMC/QUBT同日多次尝试不可拆分；AMD通过2x ETF、TQQQ日内卖出都不是当前标的/收盘时点的完全复刻。']
    rrows=[]
    for row in rows:
        if not row['r_multiple']:
            continue
        values=[]
        for n in ('H4','D25'):
            exact,carrying,gs = match(n,row)
            t = (exact or carrying or [None])[0]
            segment_r = sum(seg[n][g['key']]['segment_r'] for g in gs) if gs and row['entry_date'] else None
            actual = segment_r if segment_r is not None else t['r'] if t else None
            width = abs(t['fill']-t['stop'])/t['fill']*100 if t else None
            label = relation(actual,float(row['r_multiple'])) if row['entry_date'] else '无日，不能配对'
            values.append(('段R' if segment_r is not None else '笔R')+number(actual)+'；首仓%'+number(width)+'；'+label)
        rrows.append([row['id']+'/'+row['ticker'],row['entry_date'] or row['window_lo']+'~'+row['window_hi'],row['r_multiple'],*values])
    table(lines,['本人笔/票','日期/窗口','本人R','H4','D25'],rrows)
    table(lines,['本人笔/票','本人止损%','H4首仓%/对照','D25首仓%/对照'],
        [[row['id']+'/'+row['ticker'],row['stop_pct'], *[
          (number(abs(t['fill']-t['stop'])/t['fill']*100)+'/'+relation(abs(t['fill']-t['stop'])/t['fill']*100,float(row['stop_pct']),True)) if t else '未成交'
          for n in ('H4','D25') for t in [(match(n,row)[0] or match(n,row)[1] or [None])[0]]]]
         for row in rows if row['entry_date'] and row['stop_pct']])
    lines += ['', '### 原话逐条对照实际执行', '',
        '以下只列2024–25原记录。引用的是本地已提供台账原话，未联网；无日期记录不以窗口内最好结果代替其本人那一笔。SMCI“误早卖/次日PDH更好”、COIN“9EMA前恐慌卖”是本人对错误的复盘，不应把错误动作硬设成策略规则。分钟/开盘区间/AVWAP在本轮均没有被日K重建。']
    table(lines,['笔/票/精度','trigger 原文','note 原文','H4实际执行','D25实际执行'],
        [[r['id']+'/'+r['ticker']+'/'+r['precision'],r['trigger'],r['note'] or '—',describe('H4',r),describe('D25',r)] for r in rows])
    lines += ['', '### D25仍漏的段', '', '止损含峰日；峰前另列。主类互斥，其他机制保留在segment_reconciliation.json；不把未及时的AMC/GME和买入后洗出混为一类。']
    missing = [r for r in seg['D25'].values() if not r['passed']['capture']]
    table(lines,['段','主类','capture','峰仓','段内R','含峰日止损/峰前','H4→D25 capture','退出/再买'],
        [[r['key'],r['primary'],number(r['capture'],3),pct(r['max_weight']),number(r['segment_r']),
          str(r['stop_count'])+'/'+str(sum(t['why'] in P.D.D.STOPS and t['exit']<r['key'].split(':')[2] for t in saved['D25']['account']['trades']
              if t['code']==r['key'].split(':')[0] and r['key'].split(':')[1]<=t['exit']<=r['key'].split(':')[2])),
          number(seg['H4'][r['key']]['capture'],3)+'→'+number(r['capture'],3),
          str([(t['entry'],t['exit'],t['why']) for t in r['trades']])] for r in missing])
    P.write('segment_reconciliation.json',seg)
    lines += ['', '## 全市场触发代价与资格', '',
        '本段只改执行，五项的全市场触发集合相同：2024为1260、2025为1250个股票×日，每日5只（502个交易日），没有新增触发。它们是送到执行层的信号，不是2510笔实际成交。段外金额按发生日；“段外入场平均R”只针对实际成交、入场不在任何已知段内的整笔交易，不能冒充全部未成交触发的平均结果。']
    costs=[]
    for n in P.CANDIDATES:
        ac=R.P.read(OUT/f'work/{n}-L2.8-level2.json')['account']
        outside=[t for t in ac['trades'] if t['side']<0 or not any(g['code']==t['code'] and g['first_date']<=t['entry']<=g['peak_date'] for g in snap['legs'])]
        for y in P.YEARS:
            own=[t for t in outside if t['entry'].startswith(y)]
            a=get(n,level='2')['attribution'][y]
            costs.append([n,y,get(n,level='2')['trigger_counts'][y],len(own),number(sum(t['r'] for t in own)/len(own),3),
                number(a['outside'],6),pct(a['outside_return'])])
    table(lines,['执行','年','触发股票×日','段外入场笔','整笔平均R','段外金额/初始权益1','段外年度贡献'],costs)
    table(lines,['执行','第2级L1/L2/L2.8相对v5','去最大增量后金额增量','原生判定','G1'],
        [[n,'/'.join(f"{get(n,lev,'2')['score']['score']-ref('v5',lev)['score']['score']:+.2f}" for lev in ('L1','L2','L2.8')),
          number(get(n,level='2')['increment_without_top1'],6),get(n,level='2')['decision']['status'],'未启动'] for n in P.CANDIDATES])
    lines += ['', 'credibility_checks=["positive_all_profiles","positive_without_top1"]。全部候选验收档低于v5，冻结accept_by_score均为branch；未达标不跑独立G1。第0级和事后账户是喂票诊断，不接受为全市场策略。', '',
        '## 阶梯闸门与后续', '',
        '| 级 | 状态 | 分数/相邻掉分 |\n|---|---|---|\n| 0：完整本人池、本人日期、因果执行 | D25最高75.421471，19/28 | 尚差4.578529到80；事后可行86.729219 |\n| 1：同池、原生/H4/并集触发 | 硬门槛未过，未启动 | 未量；不能编造0→1掉分 |\n| 2：全市场同三种触发 | 第1/2段未启动；本段仅测原H4触发下五项执行 | 未量相邻掉分；D25执行压力测试45.616788，不是完整阶梯 |', '',
        '未使用第0级结果继续造第六个执行候选，未开展setup入场候选或按收益选择跨年阈值；五项预算已完成并按用户边界停检查点。这个失败只属于本轮五个固定执行×已知票与锚点，不否定本人做法，也不说明日K因果上限就是75.42。后续若继续，第0级残差仍应先解决，不能跳到认票拟合。', '',
        '## 勘误、读取偏差与验证', '',
        '任务指定的外部审计路径不存在，实际已读取/root/replication-jobs/r034-audit/AUDIT_CN.md；其低严重度F5文案问题是R035只R/SRM乘2，历史不改。secret_guard安装器遇到既有hooksPath拒绝覆盖，已核对当前提交钩子确实执行本checkout的secret_guard.py，两次预登记提交均通过。', '',
        '台账边界确认误显示一行S07/2026，未用于计算；随后只匹配2024–25记录头再解码，并封存54条摘要。status仅复述既有留出汇总，没有载入留出行情/账户。不能声称全程没有读取偏差。', '',
        '上限工具修复字符串数组拼接、补days字段及maintenance=None三个工程问题。最终审查发现补入多头未统一25%初仓，已统一25%→盈利30%并按持仓比例执行参照卖出；原86.56/86.27存于upper_before_uniform_weight.json，修正后86.73/86.64。候选执行函数没有改动，没有据结果改参数或重选五项。独立数值路径另外显式处理“无亏损则盈亏比缺失”，避免旧通用复算器min(NaN)将其变成满分；主评分一直使用冻结v4，没有这个错误。完整自检、前缀、测试与资源见SELF_REVIEW_CN.md。', '',
        '## 收尾日志（五句以内）', '',
        '完整池事后峰值/峰后9EMA为86.73/86.64分，80在事后可达；五个因果执行最高D25 75.42，未达第0级硬目标，不能称封顶。',
        '第0级D25 75.42、19/28；第1级与相邻掉分未量，第1/2段按门槛未启动，同执行全市场压力测试45.62、8/28。',
        '逐笔发现AMC/QUBT日内重试不能由同日收盘一笔对账、TQQQ日内13R和AMD杠杆产品存在口径差，止损宽度与退出节奏逐条保留。',
        'E9/W25/W30/F30/D25的第0级分为68.00/64.87/67.27/71.60/75.42、吃到15/14/14/19/19，第1级未启动，第2级压力测试45.07/46.94/47.46/48.73/45.62、吃到7/6/6/8/8。',
        '全市场仍2510个股票×日、每日5只，段外金额与成交平均R见表，全部验收档低于v5/L2.8的57.57，无转正或G1，停止在第0段检查点。']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines)+'\n')
    P.write('report_checks.json',dict(frozen_inputs=pins,selection_ledger_sha256=digest,
        selection_rows=len(rows),dated_r_rows=sum(bool(r['entry_date'] and r['r_multiple']) for r in rows),
        dated_stop_rows=sum(bool(r['entry_date'] and r['stop_pct']) for r in rows),
        stage1_started=False,stage2_started=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__=='__main__':
    main()
