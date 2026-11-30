"""Render the fixed R026 evidence without ranking or tuning any parameter."""
from studies.martin_luk.flow import r026_report as R
from studies.trader_replication.rflow import layers


def number(v,d=2):return '—' if v is None else f'{v:.{d}f}'
def pct(v):return '—' if v is None else f'{v*100:+.2f}%'
def fraction(n,total):return f'{n}/{total}（{100*n/total:.1f}%）' if total else f'{n}/0'
def counts(item):return item['layers']['annual']['all']['counts']


def main():
    evidence=R.P.read(R.OUT/'evidence.json')
    result=R.P.read(R.OUT/'result.json')
    plan=R.P.read(R.OUT/'plan.json')
    base=evidence['v5'];names=list(plan['candidates'])
    lines=['# R026任务（流程R027）：按本人偏好区间选股，横截面与观察池回调', '', 'R026初次P2适配层误沿用IE47权重，记录前工程中止；本轮按同参数修复为等权距离，使用第一次固定指纹重开。原输出保留，不计入策略结论；其余四候选重跑核对一致。', '',
           '本轮按用户任务书固定五个候选、六个自动逐叶消融；区间直接取本人拟合折P25–P75及其中点，没有网格，也没有按收益或匹配度挑中心、尺度和阈值。主结果为2024用2025拟合、2025用2024拟合的连续账户；跨年不重置持仓。反向拟合是用户指定的偏好迁移诊断，不是2024年当时可部署的前向模型；检验年的本人交易不进入该年的拟合。全样本拟合只作参照，不进入候选判定。', '',
           '## 1. 数据与任务书勘误', '',
           '仅使用已有冻结2023暖机至2025-12-31选择期，752日×3433只。代码名单存在静态名单与幸存偏差，不声称无偏历史全市场。2026没有加载、重放或拆段；没有新数据、独立样本外结论或交易资格。', '',
           '公开多头34笔，其中33笔日级样本（2024年12、2025年21）参与拟合，CLSK一笔仅有日期窗口，不把占位日当真实买入日；34笔认票给上下界。TQQQ只补本人拟合特征，不扩入股票候选池。28段首买独立来自冻结计分输入，公开交易和段表不互补。公开台账偏赢单，chart锚点可能偏移。', '',
           '- PREF_BANDS原认票是当收横截面；本轮名单必须d−1收盘确定，因此13维与P2原因子/四门区间均按本人买入前收拟合，不能直接套用原当收区间或原A/B2命中数。',
           '- P1/P3/P5每晚取10只，只对下一交易日有效，无5日观察和10夜冷却；次日沿用原生收盘过前高触发。P2保留原IE47扫描范围、分行情适用因子、10夜冷却及5日观察；K从3改10。因此P2差异包含排序、软四门和名额宽度，不能声称是纯排序的独立因果效应。',
           '- P2四门不再硬拒绝：原值在本人中央区间内罚分0，区间外按标准化距离降序；先比四门平均罚分，再比原分行情适用因子的等权中心距离（同因子不重复计权），同分代码升序。7个原因子未替换。',
           '- P3历史爆发保持精确60日涨幅、端点距前夜10–250日，前夜完整20日ADR≥4%、额≥5000万。PREF_BANDS旧B1的ADR/额在其当日指标内已滞后一日，本轮按任务的“前收可知”统一取名单夜，阈值未调。',
           '- P5用前夜及以前的涨幅≥1ADR、50日收盘新高、RS21前10%事件；最近事件年龄定义为次日到该事件的交易日数，含前夜事件年龄1。回撤取前夜20日高点回撤/ADR；两者都由拟合折确定。成员按事件年龄和回撤滚动重建，不依赖账户或永久保留名单。',
           '- P4只把原初始止损距离夹到2.0–3.5%；其余同P1，因此v5的两倍试仓硬止损及两倍宽度定仓继续保留，并不是R023的1R硬止损及定仓方案。',
           '- 所有候选保留v5的E8池宽风险输入、空头、反馈、仓位、名额、加减仓和离场；新名单宽度没有改市况。主计分仍v4。参数拟合以外的策略进程不读台账、票名标签或段后收益。', '',
           '## 2. 交叉拟合与全样本参照', '',
           '| 候选 | 拟合 | 日K上限 | 及时信号 | 及时成交 | 仓位≥10% | 吃到半段 | v4匹配度 | 2024收益 | 2025收益 |',
           '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for name in ['v5',*sum(([n,'Full_'+n] for n in names),[])]:
        e=evidence[name];c=counts(e);a=e['measured']['annual']
        lines.append(f"| {name.removeprefix('Full_')} | {'全样本参照' if name.startswith('Full_') else '冻结基准' if name=='v5' else '交叉拟合主结果'} | "+
            ' | '.join(f'{c[k]}/28' for k in ('daily','signal','fill','weight','capture'))+
            f" | {number(e['score']['score'])} | {pct(a['2024']['return'])} | {pct(a['2025']['return'])} |")
    lines += ['', 'P1/P3预登记目标为及时信号≥14/28、及时成交≥11/28；P5与P1同口径比较。最高分选择只沿用rflow对已固定候选的判定规则，没有用它选任何区间参数。两年已被反复研究，交叉拟合只是选择期内部迁移，不是新的独立样本外。', '',
              '| 候选 | v4相对v5分差 | 硬线失败 | 可信检查 | 目标14信号/11成交 | 判定 |', '|---|---:|---|---|---|---|']
    for n in names:
        decision=result['candidates'][n]['decision']
        failed=[f"{r['rule']}:{r.get('year') or '合计'}" for r in decision['checks'] if not r['ok']]
        cred=result['candidates'][n]['record'].get('credibility')
        c=counts(evidence[n])
        lines.append(f"| {n} | {number(decision['gain'])} | {', '.join(failed) or '无'} | {'已进入原生检查' if cred else '未通过原始转正筛选，原生未执行'} | {c['signal']>=14}/{c['fill']>=11} | {decision['status']} |")
    lines += ['', '## 3. 逐层时点表与相对v5变化', '',layers.NOTE,'']
    for n in ['v5',*names]:
        lines += [f'### {n}：交叉拟合主结果' if n!='v5' else '### v5：重算基准','',
                  *layers.render(evidence[n]['layers'],None if n=='v5' else base['layers']),'']
        if n!='v5':
            lines += [f'### {n}：全样本参照','',*layers.render(evidence['Full_'+n]['layers'],base['layers']),'']
    lines += ['## 4. 偏好重合度', '',
              '为与PREF_BANDS的v5 5.9%、本人9.1%可比，下表诊断区间使用其固定的两年全样本P25–P75；这些诊断区间不参与主结果策略拟合或判定。13维、P2因子与四门的原值均列出，前收/当收分别报告。JSON另存13维按各自拟合折的前收重合分子/有效数。', '',
              '| 候选 | 拟合 | 前五联合/全部多头 | 前五联合/完整数 | IE47前夜原四门池内分位中位 | 可量/全部 |',
              '|---|---|---:|---:|---:|---:|']
    for n in ['v5',*sum(([n,'Full_'+n] for n in names),[])]:
        p=evidence[n]['preference'];j=p['joint'];rank=p['ie47_prior_percentile']
        lines.append(f"| {n.removeprefix('Full_')} | {'全样本' if n.startswith('Full_') else '主结果'} | {fraction(j['inside'],j['total'])} | {fraction(j['inside'],j['complete'])} | {number(rank['p50'])} | {rank['n']}/{rank['total']} |")
    lines += ['', '本人参照：前五联合3/33=9.1%（完整3/32），前夜原四门池内分位中位59.028（23/33可量）。固定前五为D037期权量当收、D097期权量前收、D062前收5日涨幅、D095历史爆发前收、D035历史爆发当收；并非五个独立因素。池外缺失分位不当0。', '']
    for offset,label in [(-1,'前收'),(0,'当收')]:
        lines += [f'### 各维中央区间重合：{label}', '',
                  '| 维度 | 本人P25–P75 | v5 | '+' | '.join(names)+' |', '|---|---|'+'---:|'*6]
        rows=[r for r in base['preference']['dimensions'] if r['offset']==offset]
        for row in rows:
            cells=[]
            for n in ['v5',*names]:
                x=next(r for r in evidence[n]['preference']['dimensions'] if r['id']==row['id'])
                cells.append(f"{fraction(x['inside'],x['total'])}；有效{x['complete']}")
            lines.append(f"| {row['id']} {row['name']} | {number(row['low'],3)}–{number(row['high'],3)} | "+' | '.join(cells)+' |')
        lines += ['', '同维全样本参照（分母均为各候选实际多头笔数）：', '',
                  '| 维度 | '+' | '.join(names)+' |', '|---|'+'---:|'*5]
        for row in rows:
            cells=[]
            for n in names:
                x=next(r for r in evidence['Full_'+n]['preference']['dimensions'] if r['id']==row['id'])
                cells.append(f"{fraction(x['inside'],x['total'])}；有效{x['complete']}")
            lines.append(f"| {row['id']} {row['name']} | "+' | '.join(cells)+' |')
        lines.append('')
    lines += ['## 5. 认票：34笔买入与28段首买', '',
              '“前夜新名单”只计对应前一晚新点名；“当日可用名单”对P2/v5包含未过期且未消耗的5日观察，对P1/P3/P4/P5等于前夜名单；触发日仍算在名单。实际同日成交只在本人锚点当天计，不放宽日期。28段另报统一冻结尺子的段内及时成交，两者含义不同。', '',
              '| 候选 | 33笔前夜新名单 | 33笔可用名单 | 33笔同日成交 | 34笔名单下–上界 | 34笔同日成交下–上界 | 28段前夜新名单 | 28段可用名单 | 28段首日成交 | 28段及时成交 |',
              '|---|---:|---:|---:|---|---|---:|---:|---:|---:|']
    for n in ['v5',*sum(([n,'Full_'+n] for n in names),[])]:
        r=evidence[n]['recognition'];b,g=r['buys'],r['legs'];w=r['window']['bounds']
        lines.append(f"| {n} | {b['nominated']}/33 | {b['available']}/33 | {b['same_day_fill']}/33 | {w['available'][0]}–{w['available'][1]}/34 | {w['same_day_fill'][0]}–{w['same_day_fill'][1]}/34 | {g['nominated']}/28 | {g['available']}/28 | {g['same_day_fill']}/28 | {counts(evidence[n])['fill']}/28 |")
    lines += ['', 'CLSK窗口每个候选的逐日命中数及边界在evidence.json；下界要求窗口所有可能日期均命中，上界只需一天。台账同日同票多笔买入保留重复分母，系统同日一次入场可能对应两条公开买入，不解释为买了两次。', '']
    for group,label in [('buys','33笔日级公开买入'),('legs','28段首买')]:
        lines += [f'### {label}：主结果逐笔', '', '| 记录 | 日期/代码 | '+' | '.join(names)+' |', '|---|---|'+'---|'*5]
        for row in base['recognition'][group]['details']:
            cells=[]
            for n in names:
                x=next(r for r in evidence[n]['recognition'][group]['details'] if r['id']==row['id'])
                cells.append('/'.join('是' if x[k] else '否' for k in ('nominated','available','same_day_fill')))
            lines.append(f"| {row['id']} | {row['day']} {row['code']} | "+' | '.join(cells)+' |')
        lines += ['', '单元格依次为“前夜新名单/当日可用名单/首日成交”。','']
    lines += ['## 6. 收益结构、集中度与三档杠杆', '',
              '段内/段外按真实执行现金流与逐日收盘估值分摊，不用整笔交易是否碰过段来归类；只有多头、相同代码、段首到峰日的当日损益进段内，空头列段外。融资和末日估值费用保留显式残差。跨年交易按实际损益发生年分摊。只有交易净利润为正且段外超过一半才标“另一种策略”；亏损年不把负分母比例解释成盈利来源。', '',
              '| 候选 | 年份 | 段内收益贡献 | 段外收益贡献 | 融资/费用残差 | 段外/交易净利润 | 前3笔/账户净利润 | 去最大单笔收益 | 来源标签 |', '|---|---|---:|---:|---:|---:|---:|---:|---|']
    for n in ['v5',*sum(([n,'Full_'+n] for n in names),[])]:
        for y,a in evidence[n]['attribution'].items():
            positive=a['inside']+a['outside']>0
            tag='另一种策略' if positive and a['outside_share']>.5 else '交易净利润为负' if not positive else '段内为主'
            lines.append(f"| {n} | {y} | {pct(a['inside_return'])} | {pct(a['outside_return'])} | {pct(a['residual_return'])} | {number(a['outside_share']*100) if positive else '不适用'}% | {number(a['top3_share']*100)}% | {pct(a['without_top1_return'])} | {tag} |")
    lines += ['', '| 候选 | L1分差 | L2分差 | L2.8分差 | L1收益2024/2025 | L2收益2024/2025 | L2.8收益2024/2025 |', '|---|---:|---:|---:|---|---|---|']
    for n in ['v5',*sum(([n,'Full_'+n] for n in names),[])]:
        e=evidence[n];deltas=[];returns=[]
        for lev in ('L1','L2','L2.8'):
            row=e if lev=='L2.8' else e['profiles'][lev]
            baseline=base if lev=='L2.8' else base['profiles'][lev]
            deltas.append(number(row['score']['score']-baseline['score']['score']))
            returns.append('/'.join(pct(row['measured']['annual'][y]['return']) for y in ('2024','2025')))
        lines.append('| '+n+' | '+' | '.join(deltas+returns)+' |')
    lines += ['', '三档分差在所有候选上作描述报告，原生可信检查仍仅在原增分与硬线达标后执行。去最大单笔增量结果及最大5笔增量身份在evidence.json，按代码、入场日和方向配对；没有用全样本参照决定转正。', '',
              '| 主结果 | 年份 | 笔数 | 已平仓 | 胜率 | 投入盈亏比 | 有效覆盖 | v4年度分 | 收益/覆盖/盈亏比/胜率/多空分 |', '|---|---|---:|---:|---:|---:|---:|---:|---|']
    for n in ['v5',*names]:
        for y,a in evidence[n]['measured']['annual'].items():
            s=evidence[n]['score']['annual'][y]
            parts='/'.join(number(s['parts'][k]['score']) for k in ('return','coverage','payoff','win','short'))
            lines.append(f"| {n} | {y} | {a['trades']} | {a['closed']} | {number(a['win']*100)}% | {number(a['payoff_invested'])} | {number(a['effective_coverage']*100)}% | {number(s['score'])} | {parts} |")
    lines += ['', '冻结v4的胜率项在胜率≤30%时满分100，收益项达到本人收益即封顶100，投入盈亏比达到本人即封顶100；这些满分不意味着逐笔、信号或利润来源已保真。2024本人多空样本不足，不计该分项。', '', '### 月度收益（主结果）', '', '| 月份 | v5 | '+' | '.join(names)+' |', '|---|'+'---:|'*6]
    for month in base['monthly_returns']:
        lines.append('| '+month+' | '+' | '.join(pct(evidence[n]['monthly_returns'][month]) for n in ['v5',*names])+' |')
    lines += ['', '本人没有可核实的月度收益，不做同期月度拟合。', '', '## 7. 自动逐叶消融', '',
              '| 消融 | 去掉的叶 | 来源/是否重跑 | v4匹配度 | 2024收益 | 2025收益 |', '|---|---|---|---:|---:|---:|']
    for n,a in result['ablations'].items():
        r=a['result']['record'];score=R.scoring.match_score(r,R.profile.load(R.FLOW,selection_only=True))
        source='等同冻结v5' if a.get('equivalent_to_reference') else '复用'+a['reused_from'] if a.get('reused_from') else '独立重跑'
        lines.append(f"| {n} | {'.'.join(a['without'])} | {source} | {number(score['score'])} | {pct(r['annual']['2024']['return'])} | {pct(r['annual']['2025']['return'])} |")
    lines += ['', 'P4去掉区间名单只保留止损范围的账户也已独立重算分层与收益来源；全部6个消融由rflow生成。自动消融只作机制对照，不参与选参数或候选选择。', '',
              '## 8. 情境因素逐项对照', '', '| 因素 | v5 | '+' | '.join(names)+' |', '|---|---|'+'---|'*5]
    descriptions={
        'F0':['33日级/34全部，公开样本偏赢单']*6,
        'F1':['原IE47取高分','13维前收中心距离','原因子中心距离+软门','13维+历史爆发门','同P1','13维+事件回调门'],
        'F2':['原两年固定拟合','跨年拟合','跨年拟合','跨年拟合','跨年拟合','跨年拟合'],
        'F3':['原四门','价≥2、额≥1000万','原周扫描范围+基本资格','另ADR≥4%、额≥5000万','同P1','同P1'],
        'F4':['原止损/2R硬止损','同v5','同v5','同v5','初始2–3.5%，其余同v5','同v5'],
        'F5':['5日观察/10夜冷却','隔夜名单仅次日','原观察冷却/K10','隔夜名单仅次日','同P1','事件成员等待回调/次日名单'],
        'F6':['静态股票面板/IPO暖机','同v5，不扩ETF池','同v5','同v5','同v5','同v5'],
        'F7':['无真实催化标签','前收量价代理','原因子代理','历史爆发代理','同P1','强势事件代理，无新闻标签'],
        'F8':['月收益及来源已重算']*6}
    for f,cells in descriptions.items():lines.append('| '+f+' | '+' | '.join(cells)+' |')
    lines += ['', '各候选逐笔画像及台账发生率的分子、分母、缺失原因在evidence.json的diagnostics。未知的本人持仓、完整加减仓与月收益继续标未量，不用年度摘要反推。', '', '## 9. 固定参数与验证', '',
              '详细前收训练区间、中心、尺度、样本量在parameters.json及plan.json；各年模型只带数值常数，不带本人票名、日期或收益标签。价格/成交额的表中区间是log单位，其余原值。', '',
              '| 维度 | 2024账户用2025拟合 P25/P75/中心/尺度 | 2025账户用2024拟合 P25/P75/中心/尺度 |', '|---|---|---|']
    for i,name in enumerate(R.B.SCORE_FIELDS):
        cells=[]
        for y in ('2024','2025'):
            m=plan['preference_bands']['crossfit'][y]['score']
            cells.append('/'.join(number(m[k][i],5) for k in ('low','high','centre','scale')))
        lines.append('| '+name+' | '+' | '.join(cells)+' |')
    lines += ['', '先写合成单测、确认失败，再实现适配；原6项时点测试与新增等权反例共7项在预登记时全部通过。另对7个股票完整序列核对新公式与PREF_BANDS一致。主回放每个候选均独立重放v5并核对冻结年度量，报告又将保存的完整基准账户与R020原账户逐笔对账，并重算每个候选的L2.8计分输入。验证凭据在verification.json和independent_checks.json；测试与资源见TESTS_CN.md。', '',
              '复算顺序：r026_prepare（只在预登记前冻结常数）→rflow resume/open/plan/review/prereg/run→r026_report references→r026_report evidence→r026_render→rflow verify/record/checkpoint。新缓存只写R027/work，旧R026/work仅只读复用，flow/cache/inputs逐项SHA256保持不变。未删除任何已有文件。', '', '## 10. 结论与停止位置', '']
    a,b=counts(evidence['P1']),counts(evidence['P5'])
    score1,score5=evidence['P1']['score']['score'],evidence['P5']['score']['score']
    dominates=b['signal']>=a['signal'] and b['fill']>=a['fill'] and b['capture']>=a['capture'] and score5>=score1 and (b!=a or score5>score1)
    comparison=(f"P5{'在本轮略优于' if dominates else '没有在及时信号、及时成交、吃到与匹配度上共同优于'}P1：信号{b['signal']}对{a['signal']}、成交{b['fill']}对{a['fill']}、吃到{b['capture']}对{a['capture']}、匹配度{score5:.2f}对{score1:.2f}；"+
                ('改善体现为吃到和匹配度，及时信号与成交未提高，尚不能认定观察池有必要。' if dominates else '本轮没有证明观察池必要。'))
    d=result['candidates']['P2']['decision']['gain'];c=counts(evidence['P2']);v=counts(base)
    lines += [comparison, '',f"P2相对v5，取区间连同软四门和K10的组合带来匹配度{d:+.2f}分，及时信号{c['signal']-v['signal']:+d}段、及时成交{c['fill']-v['fill']:+d}段、吃到{c['capture']-v['capture']:+d}段；这是固定配置的结果，不能归因于单一排序旋钮。", '']
    if result['selected'] is None:
        lines += ['五候选均未被选中，完整版本维持v5；未运行独立G1。按照任务书记账后进入检查点等待owner，不再开候选轮。各候选剩余最大损失层：'+ '、'.join(n+'='+evidence[n]['layers']['largest_loss_layer'] for n in names)+'。只否定本轮固定区间、输入与v5执行组合，不否定本人方法。','']
    else:
        lines += [f"选择期合格者为{result['selected']}，独立G1凭据见本轮g1；selection_only保留探索分支，不晋升完整版本、不动留出。",'']
    lines += ['## 收尾日志','']
    def logpart(n):
        c=counts(evidence[n]);return f"{n}及时信号/成交/吃到={c['signal']}/{c['fill']}/{c['capture']}（各/28），匹配度{evidence[n]['score']['score']:.2f}"
    lines += [logpart('P1')+'；'+logpart('P2')+'。',logpart('P3')+'；'+logpart('P4')+'。',logpart('P5')+'。',
              '前五偏好联合重合度：'+'、'.join(n+' '+fraction(evidence[n]['preference']['joint']['inside'],evidence[n]['preference']['joint']['total']) for n in names)+'；v5为5.9%，本人9.1%。',comparison]
    rendered='\n'.join(lines)+'\n'
    (R.OUT/'REPORT_CN.md').write_text(rendered)
    task_folder=R.FLOW/'rounds/R026'
    abort=task_folder/'ENGINEERING_ABORT_CN.md'
    if not abort.exists():
        abort.write_text((task_folder/'REPORT_CN.md').read_text())
    task_report=rendered.replace(
        '# R026任务（流程R027）：', '# R026任务最终报告（流程R027）：', 1).replace(
        'R026初次P2适配层误沿用IE47权重，',
        '本文件保留任务书指定的报告入口，与R027记账报告由同一渲染器生成；工程中止原文另存[ENGINEERING_ABORT_CN.md](ENGINEERING_ABORT_CN.md)。R026初次P2适配层误沿用IE47权重，',1)
    for artifact in ('evidence.json','verification.json','independent_checks.json',
                     'parameters.json','plan.json','TESTS_CN.md'):
        task_report=task_report.replace(artifact,'../R027/'+artifact)
    (task_folder/'REPORT_CN.md').write_text(task_report)
    print(comparison)


if __name__=='__main__':main()
