"""Render R029 diagnostics and execution-policy evidence from frozen accounts."""
import argparse
from collections import Counter
from dataclasses import asdict
import os
from pathlib import Path
import resource
import sys

from studies.martin_luk.flow import r029_diagnose as D

OUT, OLD, R = D.OUT, D.OLD, D.R


def report_guard(directory):
    extra=(R.P.WORK/'features.npy').resolve()
    def check(event,args):
        if event in ('socket.connect','socket.bind','socket.getaddrinfo','subprocess.Popen','os.system'):
            raise PermissionError('Offline single-process report')
        if event!='open' or isinstance(args[0],int):return
        path=Path(os.fsdecode(args[0])).resolve()
        writing=args[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)
        if writing and not path.is_relative_to(OUT):raise PermissionError('Only R029 outputs are writable')
        if not writing and ('holdout' in str(path).lower() or path.is_relative_to(R.P.ROOT/'data')
                            or path==R.P.LEDGER):
            raise PermissionError('Full-period inputs are unavailable')
        if not writing and path.suffix in ('.npy','.npz') and path!=extra and not path.is_relative_to(directory):
            raise PermissionError('Only frozen selection arrays are readable')
    sys.addaudithook(check)


def diagnostic():
    data=R.P.read(OUT/'diagnosis.json');summary=data['summary']
    directory,snap=D.inputs();D.guard(directory);A=R.E.market(snap)
    layers={}
    for n in summary:
        for lev in ('L1','L2','L2.8'):
            saved=R.P.read(OUT/f'work/diagnostic-{n}-{lev}.json')
            layers[n,lev]=R.layers.measure(A,saved['account'],snap['legs'])
    lines=['# R029 第1段：资金使用诊断','',
        '只重放冻结v5与R028交叉拟合L1/L2/L4，没有运行新候选；两年连续账户、共同28段、计分v4。系统名L1/L2与杠杆档同名，以下用“系统/杠杆”区分。方法见[诊断计划](DIAGNOSTIC_PLAN_CN.md)，逐笔约束原值在work/diagnostic-系统-杠杆.json，逐日表在daily-系统-杠杆.json，全部汇总和共同段明细在diagnosis.json。','',
        '勘误：R028原表的不加杠杆增分为L1 +2.43、L2 +2.44、L3 +1.35、L4 +2.16、L5 +2.20；“全部+2.2～+2.4”遗漏L3。全样本L2 +7.00仅是参照，不是交叉拟合主结果，不能据此选执行参数。其余Owner现象与原表相符。','',
        '诊断结论：2024的L1候选在L2/L2.8的日均敞口均0.825、峰值仅1.750，日均还空6.26个名额，开仓和加仓都没有触及总敞口上限；升杠杆自然不改变这年收益。主因是固定前K反复落在同票、两倍宽度首仓与有限确认目标，后续又受30%单票和整笔预算约束，并不是资金上限挡住。2025名额与资金开始绑定，不能把2024的闲置解释外推全年。','',
        '共同赢家的差距也不是统一“小仓位”：例如L2的HOOD比v5早4日、初仓6.6%对9.3%，净R反而103.6对90.3；QBTS却晚至9月24日，零加仓、最大仓位19%对33%，净R−2对+165.6。L4的RGTI已拿到大R，但年初本金与实际初始风险金额更小；频繁再入场和退出路径也不同。完整共同段表如下，不能预设加杠杆就补齐缺失赢家。','',
        '段外按入场名次合计：L2的第1/2/3名分别−123.52/+158.59/−313.61R，L4第1–5名为−245.90/+296.84/−361.22/−157.87/−102.14R，第一名也亏。L2的E8=0.25合计+76.12R、0.5为−361.14R；L1却三个E8档都亏，未见共同可用的市况开关。月份、方向及三档完整分组下列，不据这些已看结果新增名次/月度过滤。','',
        '## 1. 杠杆没有用满的原因','',
        'E8仍读取selection-inputs.json的counts：冻结IE47原四门过滤池宽，而不是每日似然前K、观察名单或持仓数。regime_scale用前夜QQQ与EMA21、前夜池宽与截至该夜的20夜均值，各弱一项乘0.5。新选股未重定义这个市场代理，但其值和时点没有损坏，最低档并非常态；本轮没有证据证明应把它替换成新池宽。','',
        '| 系统/杠杆 | 年 | 日均敞口 | 峰值敞口 | 日均持仓 | 空闲名额 | 现金/权益均值 | E8=0.25/0.5/1日数 | 请求风险均值（多头） |','|---|---|---:|---:|---:|---:|---:|---|---:|']
    for n,profiles in summary.items():
        for lev,p in profiles.items():
            for y,a in p['annual'].items():
                d=a['daily'];states=a['e8_days']
                lines.append(f"| {n}/{lev} | {y} | {d['gross']:.3f} | {a['peak_gross']:.3f} | {d['positions']:.2f} | {d['free_slots']:.2f} | {d['cash_fraction']:.2%} | "+'/'.join(str(states.get(str(v),0)) for v in (.25,.5,1.))+f" | {a['mean_requested_risk']:.3%} |")
    lines+=['','现金含卖空收入，现金/权益可为负；日均敞口是收盘实际使用，不能把2.8倍许可当目标必须用满。空闲名额按冻结max_open=11统计；持仓受日内/收盘处理影响，可能短时或收盘超过11，空闲最低记0。','',
        '| 系统/杠杆 | 年 | 多头开仓 | 两倍宽度定仓 | 定仓风险绑定（多空） | 单票绑定（多空） | 总敞口绑定（多空） | 加仓单票/总敞口/风险预算绑定 | 加仓成功/容量拒绝/风险拒绝 |','|---|---|---:|---:|---:|---:|---:|---|---|']
    for n,profiles in summary.items():
        for lev,p in profiles.items():
            for y,a in p['annual'].items():
                e,b,s=a['entries'],a['adds'],a['add_status']
                lines.append(f"| {n}/{lev} | {y} | {a['long_fills']} | {a['two_width']} | {e.get('risk_sizing',0)} | {e.get('single_cap',0)} | {e.get('gross_limit',0)} | "+'/'.join(str(b.get(k,0)) for k in ('single_cap','gross_limit','risk_budget'))+' | '+'/'.join(str(s.get(k,0)) for k in ('filled','budget_rejected','risk_rejected'))+' |')
    lines+=['','绑定指实际最小值；并列可同时计。加仓容量拒绝是原引擎的budget_rejected（尚未进入整笔风险计算），与risk_budget限量不同。风险预算也会截小而成功加仓，不能只数拒绝。两倍定仓将股数减半；它与E8、新仓反馈、阶段放大共同决定请求风险后的实际首仓。初始请求风险、实际金额/比例、size_risk、宽度及各上限逐笔保存；未进入定仓路径的拒单不补造请求值。','',
        '| 系统/杠杆 | 年 | 外层尝试结果（逐项计数） |','|---|---|---|']
    for n,profiles in summary.items():
        for lev,p in profiles.items():
            for y,a in p['annual'].items():
                lines.append(f"| {n}/{lev} | {y} | "+'，'.join(f'{k}={v}' for k,v in sorted(a['attempts'].items()))+' |')
    lines+=['','没有独立“现金必须非负”约束；L1把成本计入总敞口余量，L2/L2.8允许融资。名额、每日新开数、同票已经持有会在定仓之前拒单；初仓并无组合总风险预算（max_new_risk=0），整笔风险预算约束发生在proof确认/加仓。单笔上限对初仓和加仓分别生效；确认目标为4×K2参考股数，其后每次目标1×K2，整笔预算2×开仓请求风险×批次权益。','',
        '## 2. 同一段的赢家差在哪里','',
        '以下同时列共同触及段与“双方都吃到半段”的标记。入场、退出和R是该段涉及的完整交易清单，可能包含段前入场或段后退出；段内损益另列，不把整笔R冒充段内R。初仓为各笔成交额/该批次权益；加仓数是这些交易的成功加仓总数；最大仓位只量该段内收盘，单笔持仓不重叠。','',
        '| 候选/杠杆 | 共同段 | 双方吃到半段 | v5：入场；初仓；加仓；最大仓位；退出；净R；段内金额 | 候选：同口径 |','|---|---|---|---|---|']
    for row in data['shared_segments']:
        n,lev,key=row['candidate'],row['leverage'],row['key']
        both=all(next(g for g in layers[name,lev]['segments'] if g['key']==key)['passed']['capture'] for name in ('v5',n))
        cells=[]
        for name in ('v5',n):
            a=row['accounts'][name]
            cells.append(','.join(a['entries'])+'；'+','.join(f'{x:.1%}' for x in a['initial'])+f"；{a['adds']}；{a['max_fraction']:.1%}；"+','.join(a['exits'])+'；'+','.join(f'{x:+.2f}' for x in a['r'])+f"；{a['segment_pnl']:+.5f}")
        lines.append(f"| {n}/{lev} | {key} | {'是' if both else '否'} | "+' | '.join(cells)+' |')
    lines+=['','金额单位为初始权益=1；跨年连续复利使2025年可用本金不同，段内贡献百分比还要除各自年初权益。不能把2025的+399%对约+80%都归因于首仓减半；漏买不同赢家、入场早晚、反复止损、成功加仓和退出路径均同时变化。','',
        '## 3. 段外亏损的来源','',
        '按日现金流及估值分配整笔的段内/段外部分，再按入场日名次、E8与月份分组。净R分母为该笔实际首仓1R金额；这些R不可直接相加解释账户复利收益。空头无似然名次并归段外，独立列short；v5列native。融资为账户残差，没有硬分给名次或市况。','',
        '| 系统/杠杆 | 分组 | 档 | 全部交易数 | 段外净R | 段外金额 |','|---|---|---|---:|---:|---:|']
    for n,profiles in summary.items():
        for lev,p in profiles.items():
            for group,rows in p['outside'].items():
                for key,a in sorted(rows.items()):
                    lines.append(f"| {n}/{lev} | {group} | {key} | {a['n']} | {a['net_r']:+.2f} | {a['outside_pnl']:+.5f} |")
    lines+=['','## 4. 历史对账与限制','',
        '12个重放的三档年度输入均与R028历史证据一致，L2.8完整交易和净值逐项一致；现金/总敞口从逐笔成交独立重建，逐日与引擎gross核对。未改引擎、冻结IE47、v4或任何旧报告；只读frame观测不会修改引擎局部变量。观察阶段源码摘要记录在各重放；分析阶段修正了同日同票相反方向成交的连接键，按kind与side区分，没有重跑或变更策略。','',
        f"诊断分析峰值{data['peak_rss_mib']:.2f}MiB；逐个重放峰值最高"+f"{max(R.P.read(OUT/f'work/diagnostic-{n}-{lev}.json')['peak_rss_mib'] for n in summary for lev in ('L1','L2','L2.8')):.2f}MiB；均受850MiB限制。输入只到2025-12-31，2026未读，无G1、无新数据；第2段候选须在本段提交后再预登记。"]
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(lines)+'\n')
    D.write(OUT/'diagnostic_layers.json',{n:{lev:layers[n,lev] for lev in ('L1','L2','L2.8')} for n in summary})
    print('R029 diagnostic report rendered',flush=True)


def evidence():
    from studies.martin_luk.flow import r028_report as Q
    from studies.martin_luk.flow.flowfix_20261113 import differences
    plan=R.P.read(OUT/'plan.json');expanded=R.P.read(OUT/'work/plan-expanded.json')
    snap=R.P.read(Path(expanded['_rflow']['inputs'])/'selection-inputs.json')
    assert snap['end']=='2025-12-31'
    cfg=R.profile.load(R.FLOW,selection_only=True)
    report_guard(Path(expanded['_rflow']['inputs']))
    A=R.E.market(snap)
    base=R.wf05_engine.Rules(**{k:v for k,v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    base=R.capital.candidate_rules(base,cfg['capital'],'L2.8')
    old=R.P.read(OLD/'evidence.json');oldfit=R.P.read(R.FLOW/'rounds/R027/plan.json')['preference_bands']
    targets=R.P.read(R.P.OUT/'result.json');out={}
    baseline=R.P.read(OUT/'work/diagnostic-v5-L2.8.json')['account']
    for n in ['v5',*plan['candidates']]:
        print('R029 report evidence',n,flush=True)
        if n=='v5':
            selected=snap['picks'];change={};saved={'candidate':baseline}
        else:
            selected=R.P.read(OUT/f'work/selection-picks-{n}.json')['picks'];change=plan['candidates'][n]
            saved=R.P.read(OUT/f'work/selection-account-{n}.json')
            assert not list(differences(baseline,saved['baseline']))
        picks={snap['calendar'][int(k)]:v for k,v in selected.items()}
        if n=='v5':book,_,rules,metadata=R.wf02_joint.build(A,picks,base)
        else:book,metadata=D.L.entry_book(A,picks,base);rules=R.E.configured_rules(base,change)
        A['_focus_picks']=picks
        if snap.get('short_mode'):
            book,rules=R.rflow_shorts.build(A,snap['panel'],book,rules,snap['short_mode'],max_daily=snap.get('short_daily_limit',1))
        profiles={}
        for lev in ('L2.8','L1','L2'):
            policy=R.capital.candidate_rules(rules,cfg['capital'],lev)
            if lev=='L2.8':
                account=saved['candidate']
                track=(R.P.read(OUT/'work/diagnostic-v5-L2.8.json')['track'] if n=='v5' else saved['risk_track'])
            elif n=='v5':
                diagnostic=R.P.read(OUT/f'work/diagnostic-v5-{lev}.json');account=diagnostic['account'];track=diagnostic['track']
            else:
                path=OUT/f'work/report-account-{n}-{lev}.json'
                if path.exists():
                    cached=R.P.read(path);account,track=cached['account'],cached['track']
                else:
                    account,track=R.E.simulate(A,book,policy,metadata,snap['end'])
                    D.write(path,dict(account=account,track=track))
            measured,_=R.E.measured_record(A,dict(snap,picks=selected),picks,policy,book,account,snap['legs'],cfg)
            if lev=='L2.8' and n!='v5':
                expected=R.P.read(OUT/f'work/selection-{n}.json')['record']
                assert not list(differences(measured['annual'],expected['annual'])),n
            layer=R.layers.measure(A,account,snap['legs'])
            base_ac=baseline if lev=='L2.8' else R.P.read(OUT/f'work/diagnostic-v5-{lev}.json')['account']
            mechanisms=R.diagnostics.measure({'candidate':account,'risk_track':track},A=A,picks=picks,rules=asdict(policy))
            if n!='v5':
                for key in ('unpicked','late_break','top3_cooldown','retry_in_cooldown'):
                    mechanisms[key]=R.diagnostics.rate(None,None,'无点名后观察或冷却机制','不适用：固定同收似然名单')
            profiles[lev]=dict(measured=measured,score=R.scoring.match_score(measured,cfg),layers=layer,
                attribution=R.attribution(A,account,asdict(policy),snap['legs']),
                increment_without_top1=R.rflow_credibility.without_top(account,base_ac),
                diagnostics=mechanisms)
        item=profiles.pop('L2.8');account=saved['candidate']
        item['profiles']=profiles
        if n=='v5':item.update(preference=old['v5']['preference'],recognition=old['v5']['recognition'])
        else:
            item['preference']=Q.overlaps(A,account,oldfit,plan)
            fills={(t['entry'],t['code']) for t in account['trades'] if t['side']>0}
            recognition={}
            for group,key in [('buys','target_buys'),('legs','targets_legs')]:
                rows=[dict(id=t['id'],day=t['day'],code=t['code'],available=t['code'] in picks.get(t['day'],[]),
                    same_day_fill=(t['day'],t['code']) in fills) for t in targets[key]]
                recognition[group]=dict(total=len(rows),details=rows,available=sum(r['available'] for r in rows),
                    same_day_fill=sum(r['same_day_fill'] for r in rows))
            item['recognition']=recognition
        ends={d[:7]:eq for d,eq in zip(account['curve']['days'],account['curve']['equity'])};prior=1.;monthly={}
        for month,eq in ends.items():monthly[month]=eq/prior-1;prior=eq
        item['monthly_returns']=monthly
        out[n]=item;D.write(OUT/'evidence.json',out)
    D.write(OUT/'report_checks.json',dict(selection_end=snap['end'],holdout_used=False,
        annual_inputs_recomputed=True,baseline_accounts_match=True,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def render():
    e=R.P.read(OUT/'evidence.json');plan=R.P.read(OUT/'plan.json');result=R.P.read(OUT/'result.json')
    old=R.P.read(OLD/'evidence.json');names=list(plan['candidates']);all_names=['v5',*names]
    def pct(x):return '—' if x is None else f'{x:+.2%}'
    def num(x):return '—' if x is None else f'{x:.2f}'
    def profile(n,l):return e[n] if l=='L2.8' else e[n]['profiles'][l]
    lines=['# R029：固定似然选股的执行约束修正','',
        '第1段资金诊断先于策略运行提交200f8db；全文及逐笔/逐日凭据见[资金诊断](DIAGNOSIS_CN.md)。本轮五候选、参数来源与停止条件见[预登记](PLAN_CN.md)，既有R028维度、曲线、分档、K及同收打分成交均固定；不增加按名次/月度/E8分组的选股过滤。','',
        '## 1. 三个诊断问题的结论','',
        '杠杆闲置：2024年R028 L1的L2/L2.8日均敞口均0.825、峰值1.750，尚空6.26个名额，开仓/加仓总敞口绑定为零；先受两倍宽度定仓、重复同票与确认/加仓的单票30%和整笔预算限制。E8仍读原IE47四门池，最低档89/502日，未证实输入失真，因此未登记池宽替换。2025已有约1.6倍敞口与名额/资金限制，不能外推全年杠杆无用。','',
        '段内大赢家：仓位不足只是部分原因。L2的HOOD早4日却首仓6.6%对v5 9.3%，QBTS迟到9月24日、零加仓、净R−2对v5 +165.6；L4的RGTI大R已吃到，实际风险金额、年初本金与后续交易路径仍不同。共同触及与共同吃到半段逐段分开，入场、首仓、加仓、最大仓位、离场及R的完整表在第1段；不能靠杠杆承诺补齐迟买或漏买的赢家。','',
        '段外亏损：R028 L2第1/2/3名段外合计−123.52/+158.59/−313.61R，L4第一名也亏；最低E8在L2为正、在L1为负。亏损不只来自后排或统一的弱市档，月份及三档完整分组已列出，没有拿分组结果搜新参数。','',
        '## 2. 数据与执行边界','',
        '冻结2023暖机至2025-12-31，752日×3433代码；2026未读、没有新数据、cache只读。2024用2025拟合仅为迁移诊断，2025用2024拟合，两年连续账户；两年已反复研究，均非独立样本外。静态股票名单有幸存/事后成分偏差、chart日级锚点可能偏移，33笔日级样本与28段首买独立。','',
        'S2/S4仅改1R定仓，保留2R硬保护，因此实际硬止损风险可能高于请求值；H2/H4配套改1R硬保护；C2再限全账户4只，可能影响空头成交。30%单票、整笔预算、原E8、新仓反馈、阶段放大、确认加仓、3R/5R分批与离场均沿用；参数取本人做法，没有按收益搜索。','',
        '执行路径勘误：预登记说明把probe_hard_mult称为未确认仓硬保护，描述不完整。由于v5 confirmed_close_stop=true，live_stop/close_window也将此倍数用于已确认、按收盘止损的持仓；H2/H4/C2实际检验整条收盘止损路径的1R硬保护，不能把效果全归未确认仓。配置、候选与源码未变，预登记后没有按收益重选值。','',
        '## 3. 逐层时点与匹配度','',
        '| 系统 | 日K上限 | 及时信号 | 及时成交 | 仓位≥10% | 吃到半段 | v4匹配度 | 相对v5 | 对应R028/分差 | 2024收益 | 2025收益 |','|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|']
    for n in all_names:
        r=e[n];c=r['layers']['annual']['all']['counts'];a=r['measured']['annual']
        parent=plan['candidates'][n]['selection']['likelihood'] if n!='v5' else None
        compare='—' if parent is None else f"{parent}/{r['score']['score']-old[parent]['score']['score']:+.2f}"
        lines.append('| '+n+' | '+' | '.join(f'{c[k]}/28' for k in ('daily','signal','fill','weight','capture'))+f" | {r['score']['score']:.2f} | {r['score']['score']-e['v5']['score']['score']:+.2f} | {compare} | {pct(a['2024']['return'])} | {pct(a['2025']['return'])} |")
    lines+=['','| 候选 | 硬线失败 | 可信检查 | 独立G1 | 判定 |','|---|---|---|---|---|']
    for n in names:
        c=result['candidates'][n];d=c['decision']
        failures=[f"{x['rule']}:{x.get('year') or '全部'}" for x in d['checks'] if not x['ok']]
        lines.append(f"| {n} | {','.join(failures) or '无'} | {'已由原生评测器计算' if c['record'].get('credibility') else '未达原始筛选，未启动'} | {'已运行，见result.json' if n in result['g1'] else '未启动'} | {d['status']} |")
    lines+=['','下列每个候选相对v5逐段重算；及时信号的12/13段上限没有通过执行扩充。','']
    for n in all_names:lines += [f'### {n}','',*R.layers.render(e[n]['layers'],None if n=='v5' else e['v5']['layers']),'']
    lines+=['## 4. 三档杠杆及相对原候选','',
        '| 系统/杠杆 | v4分 | 相对v5 | 相对对应R028 | 2024收益 | 2025收益 | 及时成交/吃到 | 去最大单笔后利润增量（初始权益） |','|---|---:|---:|---:|---:|---:|---|---|']
    for n in all_names:
        for lev in ('L1','L2','L2.8'):
            r=profile(n,lev);base=profile('v5',lev);a=r['measured']['annual'];c=r['layers']['annual']['all']['counts']
            parent=plan['candidates'][n]['selection']['likelihood'] if n!='v5' else None
            before=None if parent is None else old[parent] if lev=='L2.8' else old[parent]['profiles'][lev]
            inc=r['increment_without_top1']
            lines.append(f"| {n}/{lev} | {r['score']['score']:.2f} | {r['score']['score']-base['score']['score']:+.2f} | "+('—' if before is None else f"{r['score']['score']-before['score']['score']:+.2f}")+f" | {pct(a['2024']['return'])} | {pct(a['2025']['return'])} | {c['fill']}/28、{c['capture']}/28 | {inc:+.5f} |")
    lines+=['','可信检查仍按原生入口：原评分/硬线达标后才执行三档增分均正、去最大单笔增量后净利润增量仍正；表中三档始终完整描述，不替代原判。去最大单笔是配对账面敏感度，不是删单重放。','',
        '| 系统/杠杆 | 年 | 段内贡献 | 段外贡献 | 融资/期末残差 | 前3笔/账户利润 | 去最大单笔收益 | 来源 |','|---|---|---:|---:|---:|---:|---:|---|']
    for n in all_names:
        for lev in ('L1','L2','L2.8'):
            for y,a in profile(n,lev)['attribution'].items():
                positive=a['inside']+a['outside']>0
                tag='另一种策略' if positive and a['outside_share']>.5 else '段内为主' if positive else '交易净利润为负'
                lines.append(f"| {n}/{lev} | {y} | {pct(a['inside_return'])} | {pct(a['outside_return'])} | {pct(a['residual_return'])} | {num(a['top3_share']*100 if a['top3_share'] is not None else None)}% | {pct(a['without_top1_return'])} | {tag} |")
    lines+=['','段内/段外按逐日真实现金流与收盘估值分摊，空头归段外、融资为残差；按损益发生年除各自年初权益。正交易利润中段外过半标另一种策略；利润为负时集中度比例不宜当稳定性指标。','',
        '| 系统 | 年 | 笔数/已平 | 胜率 | 投入盈亏比 | 有效覆盖 | 年分 | 收益/覆盖/盈亏比/胜率/多空分 |','|---|---|---:|---:|---:|---:|---:|---|']
    for n in all_names:
        for y,a in e[n]['measured']['annual'].items():
            s=e[n]['score']['annual'][y];parts='/'.join(num(s['parts'][k]['score']) for k in ('return','coverage','payoff','win','short'))
            lines.append(f"| {n} | {y} | {a['trades']}/{a['closed']} | {a['win']:.2%} | {num(a['payoff_invested'])} | {a['effective_coverage']:.2%} | {s['score']:.2f} | {parts} |")
    lines+=['','胜率≤30%即满分，收益/盈亏比达本人亦封顶；这些满分不代表行为已保真，2024多空样本不足不计。','',
        '| 月份 | '+' | '.join(all_names)+' |','|---|'+'---:|'*len(all_names)]
    for month in e['v5']['monthly_returns']:
        lines.append('| '+month+' | '+' | '.join(pct(e[n]['monthly_returns'][month]) for n in all_names)+' |')
    lines+=['','## 5. 偏好、认票与机制发生率','',
        '| 系统 | 前五偏好联合/全部多头 | 完整n | 本人当日名单/成交（各/33） | 首买名单/成交（各/28） |','|---|---|---:|---|---|']
    for n in all_names:
        p=e[n]['preference']['joint'];r=e[n]['recognition']
        lines.append(f"| {n} | {p['inside']}/{p['total']}（{p['inside']/p['total']:.1%}） | {p['complete']} | {r['buys']['available']}/{r['buys']['same_day_fill']} | {r['legs']['available']}/{r['legs']['same_day_fill']} |")
    lines+=['','偏好中央区间固定沿用PREF_BANDS，只作诊断；本人联合3/33=9.1%、v5 5.9%。没有重拟合这些界；完整逐维分子/有效数和全部实际认票身份在evidence.json。名单相同不保证实际成交或持有相同。CLSK窗口不参加33笔拟合及精确认票，未据窗口挑日。','']
    for offset,label in [(-1,'前收'),(0,'当收')]:
        lines += [f'### 中央区间逐维重合：{label}','','| 量 | 本人P25–P75 | '+' | '.join(all_names)+' |','|---|---|'+'---|'*len(all_names)]
        for row in e['v5']['preference']['dimensions']:
            if row['offset']!=offset:continue
            cells=[]
            for n in all_names:
                x=next(r for r in e[n]['preference']['dimensions'] if r['id']==row['id'])
                cells.append(f"{x['inside']}/{x['total']}；有效{x['complete']}")
            lines.append(f"| {row['id']} {row['name']} | {row['low']:.3f}–{row['high']:.3f} | "+' | '.join(cells)+' |')
    lines+=['','| 机制 | '+' | '.join(all_names)+' |','|---|'+'---|'*len(all_names)]
    for key in e['v5']['diagnostics']:
        cells=[]
        for n in all_names:
            row=e[n]['diagnostics'][key]
            cells.append(row['missing'] or f"{row['n']}/{row['denominator']}（{row['rate']:.1%}）" if row['rate'] is not None else row['missing'] or '零分母')
        lines.append('| '+key+' | '+' | '.join(cells)+' |')
    lines+=['','## 6. 自动逐叶消融','','| 消融 | 去掉叶 | 来源 | v4分 | 2024收益 | 2025收益 |','|---|---|---|---:|---:|---:|']
    cfg=R.profile.load(R.FLOW,selection_only=True)
    for n,a in result['ablations'].items():
        r=a['result']['record'];s=R.scoring.match_score(r,cfg)
        source='等同v5' if a.get('equivalent_to_reference') else '复用'+a['reused_from'] if a.get('reused_from') else '独立重跑'
        lines.append(f"| {n} | {'.'.join(a['without'])} | {source} | {s['score']:.2f} | {pct(r['annual']['2024']['return'])} | {pct(r['annual']['2025']['return'])} |")
    lines+=['','## 7. 情境因素','','| 因素 | '+' | '.join(all_names)+' |','|---|'+'---|'*len(all_names)]
    for key,a in plan['context_factors'].items():
        basis=a['basis'].replace('|rho|','abs(rho)')
        lines.append('| '+key+' | 冻结IE47与v5完整执行，画像有同口径凭据 | '+' | '.join(basis for _ in names)+' |')
    lines+=['','## 8. 核验和停止','',
        '只扩大首仓的S2/S4相对对应R028分数仍降1.69/0.31；配套1R硬保护的H2/H4提高0.96/3.30，但相对v5仍降14.21/11.77。S4虽吃到8段、比v5多4段，收益和整体匹配度仍明显退步；C2按常态4只集中后及时成交与吃到都下降，不能称为更好的方向。H4不加杠杆增分11.13、验收档却减11.77，三档可信性仍未共同成立。','',
        '12个诊断重放、21项原输入摘要、全部实际名单与R028相同、三档共同28段、实际初始宽度及交易预算见核验凭据。全部研究进程单进程、BLAS单线程且MemoryMax=850M；测试详细结果见TESTS_CN.md。没有修改引擎、IE47、计分v4或旧账。','',
        '十个真实行情前缀在固定拟合常数下重建执行，核对2024-09-30和2025-09-30前全部真实成交与净值；这验证执行前缀一致性，不把2024反向拟合改称历史可部署。报告证据峰值539.87MiB，独立核对402.54MiB；没有运行独立G1。','',
        f"选中：{result['selected'] or '无'}；独立G1：{list(result['g1']) or '未启动，无候选达标'}；2026：未读取；完整版本保持v5。",
        '', '本轮只否定或支持固定R028 L2/L4与这五套执行组合；不外推本人偏好无效。没有根据结果加候选或调参；按任务收口到检查点，不自动续轮。','',
        '## 收尾日志','',
        '杠杆闲置的主因是2024首仓两倍宽度定仓、固定K重复同票及加仓单票/整笔预算先约束，E8并未锁在最低档。',
        '共同段收益差含迟买/漏买、初始风险金额、成功加仓、退出与连续本金，QBTS迟到尤其明显；段外第一名也亏，市况/月度没有共同可用开关。']
    for group in (names[:2],names[2:4],names[4:]):
        cells=[]
        for n in group:
            values=[]
            for lev in ('L1','L2.8'):
                p=profile(n,lev);c=p['layers']['annual']['all']['counts']
                values.append(f"{lev} {c['fill']}/{c['capture']}/28、{p['score']['score']:.2f}分")
            cells.append(n+'（及时成交/吃到）：'+'；'.join(values))
        lines.append('；'.join(cells)+'。')
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines)+'\n')
    print('\n'.join(lines[-5:]))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['diagnostic','evidence','render']);args=parser.parse_args()
    globals()[args.action]()
