"""Rebuild R028 report evidence, keeping full-sample fits out of selection."""
import argparse
from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import resource
import subprocess
import sys

from studies.martin_luk.flow import r026_report as R
from studies.martin_luk import rflow_likelihood as L

OUT=R.FLOW/'rounds/R028'
WORK=OUT/'work'


def references():
    state,current=R.rounds.active(R.FLOW)
    cfg=R.profile.load(R.FLOW,selection_only=True);R.rounds.guard(R.FLOW,current,cfg)
    plan=R.P.read(WORK/'plan-expanded.json');reference=deepcopy(plan)
    reference['candidates']={'Full_'+k:v for k,v in R.P.read(OUT/'plan.json')['candidates'].items()}
    reference['likelihood_fit']='full';reference.pop('credibility_checks',None)
    path=WORK/'plan-full-reference.json'
    if path.exists():
        if R.P.read(path)!=reference:raise ValueError('reference changed')
    else:R.write(path,reference)
    for name in reference['candidates']:
        output=WORK/f'selection-{name}.json'
        if output.exists():continue
        subprocess.run(['systemd-run','--scope','-p','MemoryMax=850M','-q',sys.executable,'-B',
            '-m','studies.trader_replication.rflow.worker',str(R.FLOW),str(R.P.ROOT/'studies/martin_luk/rflow_evaluator.py'),
            str(path),name,'selection',str(output)],check=True,cwd=R.P.ROOT)


def recognize(A,account,picks,mode):
    if mode=='v5':return R.recognition(A,{},account,picks,mode)
    days=list(map(str,A['days']));traded={(t['entry'],t['code']) for t in account['trades'] if t['side']>0}
    targets=R.P.read(R.P.OUT/'result.json');result={}
    for group,key in [('buys','target_buys'),('legs','targets_legs')]:
        details=[dict(id=r['id'],day=r['day'],code=r['code'],nominated=r['code'] in picks.get(r['day'],[]),
            available=r['code'] in picks.get(r['day'],[]),same_day_fill=(r['day'],r['code']) in traded) for r in targets[key]]
        result[group]=dict(total=len(details),details=details,**{k:sum(r[k] for r in details) for k in ('nominated','available','same_day_fill')})
    window=next(r for r in R.P.ledger_rows() if r['precision']=='window')
    possible=[d for d in days if window['window_lo']<=d<=window['window_hi']]
    n=sum(window['code'] in picks.get(d,[]) for d in possible);f=sum((d,window['code']) in traded for d in possible)
    flags=dict(nominated=n,available=n,same_day_fill=f)
    result['window']=dict(days=len(possible),counts=flags,bounds={k:[result['buys'][k]+int(n==len(possible)),result['buys'][k]+int(n>0)] for k,n in flags.items()})
    return result


def overlaps(A, account, oldfit, plan):
    """Keep the historical comparison and add every dimension selected this round."""
    import numpy as np
    value=R.overlaps(A,account,oldfit,'crossfit');value.pop('fold_score_overlap')
    selected={c['name'] for ms in plan['preference_likelihood'].values()
        for models in ms.values() for model in models.values() for c in model['dimensions']}
    existing={r['id'] for r in value['dimensions']}
    raw=np.load(R.P.WORK/'features.npy',mmap_mode='r')
    di={str(d):i for i,d in enumerate(A['days'])};ci={str(c):j for j,c in enumerate(A['codes'])}
    longs=[t for t in account['trades'] if t['side']>0]
    for item in R.P.read(R.P.OUT/'result.json')['distributions']:
        if item['name'] not in selected or item['id'] in existing:continue
        x=np.array([raw[di[t['entry']]+item['offset'],ci[t['code']],R.P.FI[item['name']]] for t in longs])
        lo,hi=item['his']['p25'],item['his']['p75'];finite=np.isfinite(x)
        value['dimensions'].append(dict(id=item['id'],name=item['name'],offset=item['offset'],
            inside=int((finite&(x>=lo)&(x<=hi)).sum()),complete=int(finite.sum()),total=len(x),low=lo,high=hi))
    return value


def evidence():
    plan=R.P.read(OUT/'plan.json');expanded=R.P.read(WORK/'plan-expanded.json')
    snapshot=R.P.read(Path(expanded['_rflow']['inputs'])/'selection-inputs.json')
    cfg=R.profile.load(R.FLOW,selection_only=True);A=R.E.market(snapshot)
    base=R.wf05_engine.Rules(**{k:v for k,v in snapshot['merge_rules'].items() if k in R.E.RULE_FIELDS})
    base=R.capital.candidate_rules(base,cfg['capital'],'L2.8')
    results=R.P.read(OUT/'result.json');out={}
    from studies.martin_luk.flow.flowfix_20261113 import differences
    oldfit=R.P.read(R.FLOW/'rounds/R027/plan.json')['preference_bands']
    labels=['v5',*plan['candidates'],*('Full_'+n for n in plan['candidates'])]
    labels += [n for n,a in results['ablations'].items() if not a.get('equivalent_to_reference') and not a.get('reused_from')]
    for label in labels:
        print('R028 evidence',label,flush=True)
        if label=='v5':
            saved=R.P.read(R.P.ACCOUNT);change={};expected=expanded['_rflow']['reference']
        else:
            saved=R.P.read(WORK/f'selection-account-{label}.json');expected=R.P.read(WORK/f'selection-{label}.json')['record']
            change=(expanded['candidates'][label] if '__ablation_' in label else plan['candidates'][label.removeprefix('Full_')])
            if list(differences(saved['baseline'],R.P.read(R.P.ACCOUNT)['candidate'])):raise ValueError('baseline differs')
        pp=WORK/f'selection-picks-{label}.json'
        selected=R.P.read(pp)['picks'] if pp.exists() else snapshot['picks']
        picks={snapshot['calendar'][int(k)]:v for k,v in selected.items()}
        mode=change.get('selection',{}).get('likelihood','v5')
        if mode=='v5':book,_,_,metadata=R.wf02_joint.build(A,picks,base)
        else:book,metadata=L.entry_book(A,picks,base)
        book=R.B.narrow_book(book,change.get('selection',{}).get('stop_band'))
        rules=base;A['_focus_picks']=picks
        if snapshot.get('short_mode'):
            book,rules=R.rflow_shorts.build(A,snapshot['panel'],book,rules,snapshot['short_mode'],max_daily=snapshot.get('short_daily_limit',1))
        account=saved['candidate'];altered=dict(snapshot,picks=selected)
        measured,_=R.E.measured_record(A,altered,picks,rules,book,account,snapshot['legs'],cfg)
        if list(differences(measured['annual'],expected['annual'])):raise ValueError('measurement differs: '+label)
        preference=overlaps(A,account,oldfit,plan)
        item=dict(layers=R.layers.measure(A,account,snapshot['legs']),measured=measured,
            score=R.scoring.match_score(measured,cfg),attribution=R.attribution(A,account,asdict(rules),snapshot['legs']),
            preference=preference,recognition=recognize(A,account,picks,mode),
            diagnostics=R.diagnostics.measure(saved,A=A,picks=picks,rules=asdict(rules)),profiles={})
        item['increment_without_top1']=R.rflow_credibility.without_top(account,R.P.read(R.P.ACCOUNT)['candidate'])
        item['top5_profit_increments']=R.rflow_credibility.increments(account,R.P.read(R.P.ACCOUNT)['candidate'])[:5]
        month_ends={d[:7]:eq for d,eq in zip(account['curve']['days'],account['curve']['equity'])};prior=1.;monthly={}
        for month,eq in month_ends.items():monthly[month]=eq/prior-1;prior=eq
        item['monthly_returns']=monthly
        for name in ('L1','L2'):
            policy=R.capital.candidate_rules(rules,cfg['capital'],name,'weakest_first')
            record,_=R.E.simulate(A,book,policy,metadata,snapshot['end'])
            measure,_=R.E.measured_record(A,altered,picks,policy,book,record,snapshot['legs'],cfg)
            item['profiles'][name]=dict(measured=measure,score=R.scoring.match_score(measure,cfg))
        out[label]=item;R.write(OUT/'evidence.json',out)
    R.write(OUT/'verification.json',dict(selection_end=snapshot['end'],holdout_used=False,
        baseline_replays_match=True,measurement_recomputed=True,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
        frozen_inputs=R.rounds.input_fingerprints(Path(expanded['_rflow']['inputs'])),independent_g1=list(results['g1'])))


def render():
    e=R.P.read(OUT/'evidence.json');result=R.P.read(OUT/'result.json');plan=R.P.read(OUT/'plan.json')
    names=list(plan['candidates']);all_names=['v5',*sum(([n,'Full_'+n] for n in names),[])]
    def counts(n):return e[n]['layers']['annual']['all']['counts']
    def pct(x):return '—' if x is None else f'{x*100:+.2f}%'
    def number(x):return '—' if x is None else f'{x:.2f}'
    lines=['# R028：偏好似然选股（联动轮）','',
        '按任务固定五候选，先提交认票再运行账户；方法、候选、分档去重和时点见[PLAN_CN.md](PLAN_CN.md)。主结果2024用2025拟合、2025用2024拟合，账户跨年连续；全样本仅参照，不参与判定。2024反向拟合是迁移诊断，不能称当时可部署。两年已反复研究，不是独立样本外。',
        '', '## 1. 数据与口径','',
        '冻结2023暖机至2025-12-31，752日×3433代码；未读2026、不拉新数据。静态名单存在幸存/事后成分偏差，chart日级锚点可能偏移；33笔日级拟合保留同日同票重复、CLSK窗口只报上下界，28段首买独立。TQQQ仅补拟合、不扩股票池。',
        '', '本轮d日收盘分数取前K并在d日同收成交，取消IE47点名、5日观察与过前高触发；同分代码升序，不加随机抖动。基本资格用前价/前完整均额与当日有效OHLCV；L3硬筛同R027 P3，使用前收ADR/额及前收可见历史爆发。仓位、E8原池宽、空头、名额、加减仓与持有同v5；L5只夹初始止损，仍保留v5两倍硬止损及两倍宽度定仓。',
        '', '每维本人每档+1伪计数，覆盖标准指标草案的+2；TV用十分位未平滑分布，L2只在最终曲线改五档。并列边界合并，缺失不训练且贡献0，不把缺失当尾部。原始指标的前/当收视图参与训练折内选择；IE47已拟合分数、门控秩和名单状态不作指标。',
        '', '特征构建初次运行在账户前主动停止以去掉重复计算，未产出拟合/账户结果；部分数组保留在work/partial-unoptimized-features.npy。优化后校验R027原数组摘要只读复用，并对7股所有测量公式与PREF_BANDS核对。此过程发生于正式开轮与指纹固定前，没有工程重开轮。',
        '', '## 2. 每维似然曲线与认票','',
        (OUT/'RECOGNITION_CN.md').read_text().split('\n',1)[1],
        '', '## 3. 逐层时点与匹配度','',
        '| 结果 | 日K上限 | 及时信号 | 及时成交 | 仓位≥10% | 吃到半段 | v4匹配度 | 2024收益 | 2025收益 |', '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for n in all_names:
        c=counts(n);a=e[n]['measured']['annual']
        lines.append('| '+n+' | '+' | '.join(f'{c[k]}/28' for k in ('daily','signal','fill','weight','capture'))+f" | {e[n]['score']['score']:.2f} | {pct(a['2024']['return'])} | {pct(a['2025']['return'])} |")
    lines+=['','| 候选 | 相对v5分差 | 硬线失败 | 可信检查 | 判定 |','|---|---:|---|---|---|']
    for n in names:
        d=result['candidates'][n]['decision'];failed=[f"{r['rule']}:{r.get('year') or '合计'}" for r in d['checks'] if not r['ok']]
        lines.append(f"| {n} | {d['gain']:+.2f} | {','.join(failed) or '无'} | {'原生已执行' if result['candidates'][n]['record'].get('credibility') else '未达原始筛选，未启动'} | {d['status']} |")
    lines+=['','L1/L3预登记目标：及时信号≥14/28且及时成交≥11/28；这些目标是方向审查项，冻结v4接受入口未改。全样本不参与任何转正判断。','']
    for n in all_names:lines += [f'### {n}','',*R.layers.render(e[n]['layers'],None if n=='v5' else e['v5']['layers']),'']
    lines+=['## 4. 偏好重合及实际认票','',
        '偏好诊断固定沿用PREF_BANDS两年本人P25–P75，不参与策略拟合；前五含期权量/历史爆发的前当收重复。本人联合3/33=9.1%，v5=5.9%；池外IE47秩缺失不当0。完整逐维分子、有效数、区间与发生率在evidence.json。',
        '', '| 结果 | 前五联合/全部多头 | 完整n | IE47前夜池内中位分位 | 本人当日名单/33 | 本人当日成交/33 | 首买名单/28 | 首买成交/28 | 34笔名单下–上界 |', '|---|---:|---:|---:|---:|---:|---:|---:|---|']
    for n in all_names:
        p=e[n]['preference'];j=p['joint'];r=e[n]['recognition'];w=r['window']['bounds']['available']
        lines.append(f"| {n} | {j['inside']}/{j['total']}（{j['inside']/j['total']*100:.1f}%） | {j['complete']} | {number(p['ie47_prior_percentile']['p50'])} | {r['buys']['available']}/33 | {r['buys']['same_day_fill']}/33 | {r['legs']['available']}/28 | {r['legs']['same_day_fill']}/28 | {w[0]}–{w[1]}/34 |")
    for offset,label in [(-1,'前收'),(0,'当收')]:
        lines+=['',f'### 逐维中央区间重合：{label}','','| 量 | 本人P25–P75 | v5 | '+' | '.join(names)+' |','|---|---|'+'---:|'*6]
        for row in e['v5']['preference']['dimensions']:
            if row['offset']!=offset:continue
            cells=[]
            for n in ['v5',*names]:
                x=next(r for r in e[n]['preference']['dimensions'] if r['id']==row['id'])
                cells.append(f"{x['inside']}/{x['total']}；有效{x['complete']}")
            lines.append(f"| {row['id']} {row['name']} | {row['low']:.3f}–{row['high']:.3f} | "+' | '.join(cells)+' |')
    for group,label in [('buys','33笔买入'),('legs','28段首买')]:
        lines+=['',f'### {label}：名单/实际同日成交','','| 身份 | 日期/代码 | '+' | '.join(names)+' |','|---|---|'+'---|'*5]
        for row in e['v5']['recognition'][group]['details']:
            cells=[]
            for n in names:
                x=next(r for r in e[n]['recognition'][group]['details'] if r['id']==row['id'])
                cells.append('/'.join('是' if x[k] else '否' for k in ('available','same_day_fill')))
            lines.append(f"| {row['id']} | {row['day']} {row['code']} | "+' | '.join(cells)+' |')
    lines+=['','## 5. 收益结构、集中度与杠杆','',
        '段内/段外按实际现金流与逐日估值分摊，空头归段外，融资/期末费用为残差；跨年按损益发生年。正交易净利润中段外过半才标另一种策略。去最大单笔是账面敏感度，不是删单后重放。',
        '', '| 结果 | 年 | 段内贡献 | 段外贡献 | 残差 | 段外/交易净利润 | 前3笔/账户净利润 | 去最大单笔收益 | 来源 |','|---|---|---:|---:|---:|---:|---:|---:|---|']
    for n in all_names:
        for y,a in e[n]['attribution'].items():
            positive=a['inside']+a['outside']>0;tag='另一种策略' if positive and a['outside_share']>.5 else '段内为主' if positive else '交易净利润为负'
            share=f"{a['outside_share']*100:.2f}%" if positive else '不适用'
            lines.append(f"| {n} | {y} | {pct(a['inside_return'])} | {pct(a['outside_return'])} | {pct(a['residual_return'])} | {share} | {a['top3_share']*100:.2f}% | {pct(a['without_top1_return'])} | {tag} |")
    lines+=['','| 结果 | L1分差 | L2分差 | L2.8分差 | L1收益2024/2025 | L2收益2024/2025 | L2.8收益2024/2025 |','|---|---:|---:|---:|---|---|---|']
    for n in all_names:
        ds=[];rs=[]
        for lev in ('L1','L2','L2.8'):
            row=e[n] if lev=='L2.8' else e[n]['profiles'][lev];base=e['v5'] if lev=='L2.8' else e['v5']['profiles'][lev]
            ds.append(f"{row['score']['score']-base['score']['score']:+.2f}")
            rs.append('/'.join(pct(row['measured']['annual'][y]['return']) for y in ('2024','2025')))
        lines.append('| '+n+' | '+' | '.join(ds+rs)+' |')
    lines+=['','三档分差全量描述；原生可信检查仅在原始增分/硬线达标后运行。去最大增量和最大5笔增量身份在evidence.json。','','| 主结果 | 年 | 笔数/已平 | 胜率 | 投入盈亏比 | 有效覆盖 | 年分 | 收益/覆盖/盈亏比/胜率/多空分 |','|---|---|---:|---:|---:|---:|---:|---|']
    for n in ['v5',*names]:
        for y,a in e[n]['measured']['annual'].items():
            s=e[n]['score']['annual'][y]
            parts='/'.join(number(s['parts'][k]['score']) for k in ('return','coverage','payoff','win','short'))
            lines.append(f"| {n} | {y} | {a['trades']}/{a['closed']} | {a['win']*100:.2f}% | {a['payoff_invested']:.2f} | {a['effective_coverage']*100:.2f}% | {s['score']:.2f} | {parts} |")
    lines+=['','v4胜率≤30%即100分，收益与盈亏比达到本人也封顶；满分不代表保真，2024多空样本不足不计。','','| 月份 | v5 | '+' | '.join(names)+' |','|---|'+'---:|'*6]
    for month in e['v5']['monthly_returns']:lines.append('| '+month+' | '+' | '.join(pct(e[n]['monthly_returns'][month]) for n in ['v5',*names])+' |')
    lines+=['','## 6. 自动逐叶消融','','| 消融 | 去掉叶 | 来源 | v4分 | 2024收益 | 2025收益 |','|---|---|---|---:|---:|---:|']
    cfg=R.profile.load(R.FLOW,selection_only=True)
    for n,a in result['ablations'].items():
        r=a['result']['record'];source='等同v5' if a.get('equivalent_to_reference') else '复用'+a['reused_from'] if a.get('reused_from') else '独立重跑'
        lines.append(f"| {n} | {'.'.join(a['without'])} | {source} | {R.scoring.match_score(r,cfg)['score']:.2f} | {pct(r['annual']['2024']['return'])} | {pct(r['annual']['2025']['return'])} |")
    lines+=['','## 7. 情境因素','','| 因素 | v5 | '+' | '.join(names)+' |','|---|---|'+'---|'*5]
    for f,item in plan['context_factors'].items():
        lines.append('| '+f+' | '+('冻结IE47、原生触发与执行；详见现行画像' if f not in ('F0','F6','F8') else item['basis'])+' | '+' | '.join(item['basis'].replace('|rho|','abs(rho)') for _ in names)+' |')
    lines+=['','## 8. 核对与停止','',
        '单进程、BLAS单线程、MemoryMax=850M，flow/cache/inputs只读。独立核对、原始输入摘要、实际止损、真实截断前缀与名单重建见independent_checks.json；仓库测试与既有错误见TESTS_CN.md。没有修改冻结IE47、v4、已记账历史或启动采集。',
        '', '主结果的及时信号为10–13/28，L1/L3均未达到14/28信号与11/28成交目标；最大损失层全部仍为点名。L2及时成交10/28比v5多1段，但吃到仍为4段；L1/L4/L5吃到6段比v5多2段，匹配度仍低约15分，不能只按覆盖改善把它们称为更好的方向。',
        '', '前五偏好重合从v5的5.9%升至9.4%–12.4%，已接近或超过本人9.1%，实际当日认票仍只有3–5/33；偏好描述更像不等于认出具体股票。选中的曲线多为头部，2024拟合折另偏好五日回撤/ADR的低端；本轮选中维度未见中段峰值，不外推其他未选指标也没有中段偏好。',
        '', '五候选两年段内损益贡献均为正，段外多数亏损；这和v5在2024靠段外利润的结构不同，但总体收益及三档分差没有共同成立。L1/L3的2024、L5的2025仍亏损，L3不加杠杆两年也亏；只否定本轮7维似然、离散分档、固定K与v5执行的组合，不否定本人偏好或方法。',
        '', f"选中候选：{result['selected'] or '无'}；独立G1：{list(result['g1']) or '未启动（无候选达门槛）'}；selection_only不晋升完整版本。无转正按任务停在检查点，不开下一轮。",'', '## 收尾日志','']
    def part(n):
        c=counts(n);return f"{n}及时信号/成交/吃到={c['signal']}/{c['fill']}/{c['capture']}（各/28），匹配度{e[n]['score']['score']:.2f}"
    lines += [part('L1')+'；'+part('L2')+'。',part('L3')+'；'+part('L4')+'。',part('L5')+'。',
        '认票：'+ '、'.join(f"{n} {e[n]['recognition']['buys']['available']}/33、{e[n]['recognition']['legs']['available']}/28" for n in names)+'；A K10=6/33，B1 K10=11/33，v5可用名单5/33。']
    models=plan['preference_likelihood']['crossfit']
    summary=[]
    for y,ms in models.items():
        m=ms['10'];summary.append(y+'账户用'+','.join(f"{c['name']}({'当收' if c['offset']==0 else '前收'})={c['preference']}" for c in m['dimensions']))
    lines+=['；'.join(summary)+'。']
    (OUT/'REPORT_CN.md').write_text('\n'.join(lines)+'\n')
    print('\n'.join(lines[-5:]))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['references','evidence','render'])
    globals()[parser.parse_args().action]()
