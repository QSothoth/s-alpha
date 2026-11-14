"""Render R029 diagnostics and execution-policy evidence from frozen accounts."""
import argparse
from collections import Counter
from pathlib import Path
import resource

from studies.martin_luk.flow import r029_diagnose as D

OUT, OLD, R = D.OUT, D.OLD, D.R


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


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['diagnostic']);args=parser.parse_args()
    globals()[args.action]()
