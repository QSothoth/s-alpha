"""JS1 full ladders and report tables from sealed parameter selections."""
from dataclasses import asdict
from copy import deepcopy
import argparse
import gc
import statistics
import warnings

from studies.martin_luk.flow import js1_system as J, js1_search as S, js1_verify as V, js_harness as H
from studies.martin_luk.flow.r040_report import table

Q,F,P,R,OUT=J.Q,J.F,J.P,J.R,J.OUT
YEARS=('2024','2025')


def rank_key(c,plan):
    gains=[c['training']['objectives'][w]-plan['baseline'][c['fold']]['objectives'][w] for w in c['objectives']]
    return -max(gains),c['id']


def extra_behavior(ac,b,year):
    own=[t for t in ac['trades'] if t['entry'].startswith(year)]
    closed=[t for t in own if t['why']!='end']
    return dict(b,short_share=sum(t['side']<0 for t in own)/len(own) if own else 0.,
        holding_mean=statistics.fmean(t['days'] for t in closed) if closed else None,
        holding_median=statistics.median(t['days'] for t in closed) if closed else None,
        adds=sum(e['action']=='add' for t in own for e in t['executions']),
        confirmed=sum(t.get('confirmed',False) for t in own),
        stopped_day0=sum(t['why']=='stop_day0' for t in own))


def segment_state_counts(report,segments):
    if report is None:return None
    report=deepcopy(report)
    states={row['key']:str(row['state']) for row in report['segments']}
    assert len(states)==len(report['segments']),'Duplicate regime segment key'
    for row in report['behavior'].values():row.update(segment_count=0,capture_count=0)
    for years in report['annual'].values():
        for row in years.values():row.update(segment_count=0,capture_count=0)
    for segment in segments:
        state=states[segment['key']];year=segment['year']
        targets=(report['behavior'].setdefault(state,dict(segment_count=0,capture_count=0)),
                 report['annual'].setdefault(state,{}).setdefault(year,dict(segment_count=0,capture_count=0)))
        for target in targets:
            target['segment_count']+=1
            target['capture_count']+=int(segment['passed']['capture'])
    assert sum(row['segment_count'] for row in report['behavior'].values())==len(segments)
    assert sum(row['capture_count'] for row in report['behavior'].values())==sum(bool(g['passed']['capture']) for g in segments)
    return report


def finalize():
    Q.OUT=OUT;x=H.load_context()
    plan=Q.read(OUT/S.PLAN);validation=Q.read(OUT/S.VALIDATION)
    assert validation['complete'] and S.source_pins()==plan['source_sha256']
    assert S.input_pins()==plan['input_sha256']
    validation_sha=Q.sha(OUT/S.VALIDATION)
    cases={};independent={}
    existing=OUT/'results-regime.json'
    if existing.exists():
        saved=Q.read(existing)
        assert saved['validation_sha256']==validation_sha,'Results belong to a different validation'
        cases=saved['cases'];independent=saved['independent']
    annual=sorted((c for c in validation['checks'] if c['fold']!='cluster'),key=lambda c:rank_key(c,plan))
    annual=[c for c in annual if c['qualified']]+[c for c in annual if not c['qualified']]
    assert len({c['id'] for c in annual})==len(annual),'Repeated annual selection id'
    for candidate_index,candidate in enumerate(annual):
        name=candidate['id']
        if name in cases:continue
        profiles={};audit={}
        for lev in ('L1','L2','L2.8'):
            profiles[lev]={}
            for level in (0,1,2):
                t=candidate['theta']
                ac,rules,book,elapsed,A=J.run(x,t,lev,level,candidate['fold'])
                # Metadata and the supplied signal book are report inputs only.
                A['_focus_picks']={str(A['days'][d]):[str(A['codes'][e[1]]) for e in row if e[2]>0]
                                   for d,row in enumerate(book)}
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore',RuntimeWarning)
                    row=F.detailed(A,x['snap'],x['cfg'],ac,rules,book)
                row['behavior']={y:extra_behavior(ac,b,y) for y,b in row['behavior'].items()}
                row['replay_seconds']=elapsed
                row['regime_report']=segment_state_counts(ac.get('regime_report'),row['layers']['segments'])
                row['raw_capture_sum']=sum(S.S.raw_captures(A,ac,x['snap']['legs']).values())
                profiles[lev][str(level)]=row
                # All ladder scores already use the independent event-vector check in detailed().
                # Cash and actual truncated replay are added on each complete market L2.8 account.
                if lev=='L2.8' and level==2:
                    audit=V.arithmetic(A,ac,rules,x['snap']['legs'],x['cfg'],x,t,candidate['fold'])
                    audit['prefixes']=[V.prefix(x,t,candidate['fold'],ac,cut) for cut in ('2024-09-30','2025-10-15')]
                    if candidate['qualified'] and candidate_index<3:
                        Q.write('work/regime-'+name+'-L2.8-level2.json',dict(account=ac,rules=asdict(rules)))
                del ac,book;gc.collect()
                print('ladder',name,lev,level,row['score']['score'],flush=True)
        cases[name]=dict(theta=candidate['theta'],qualified=candidate['qualified'],selection=candidate,profiles=profiles)
        independent[name]=audit
        Q.write('results-regime.json',dict(cases=cases,independent=independent,complete=False,g1={},holdout=None,
            validation_sha256=validation_sha))
    Q.write('results-regime.json',dict(cases=cases,independent=independent,complete=True,g1={},holdout=None,
        resources=J.resources(),validation_sha256=validation_sha,
        counts=dict(trials=plan['total_trials'],validation=len(validation['checks']),annual=len(annual),
                    qualified=sum(c['qualified'] for c in annual),ladder_accounts=9*len(annual))))


def number(v,d=5):return '缺失' if v is None else f'{v:.{d}f}'


def render():
    Q.OUT=OUT
    plan,validation,result=(Q.read(OUT/n) for n in (S.PLAN,S.VALIDATION,'results-regime.json'))
    assert result['complete']
    cases=result['cases'];checks=validation['checks']
    order=sorted((c for c in checks if c['fold']!='cluster'),key=lambda c:rank_key(c,plan))
    order=[c for c in order if c['qualified']]+[c for c in order if not c['qualified']]
    top=order[:3]
    qualified=sum(c['qualified'] for c in order)
    headline=('有年度配置通过双向交叉验证。' if qualified else
              '本轮年度配置未通过双向交叉验证；阶梯结果用于定位画像、入场与全市场扩展的差距。')
    text='# JS1：行情适配联合实验\n\n'+headline+'2026 留出未运行。\n\n'
    text+=('试验总数 '+str(plan['total_trials'])+'；验证 unique 配置 '+str(len(checks))+
           '；年度入选 '+str(len(order))+'；年度通过 '+str(qualified)+
           '；完整阶梯账户 '+str(9*len(cases))+'。跨折相同参数独立计数。\n\n')
    selected=[];ladder=[]
    for c in top:
        case=cases[c['id']]
        selected.append([c['id'],c['fold']+'→'+c['test'],'通过' if c['qualified'] else '诊断',
                         ', '.join(c['objectives']),
                         str(c['theta'].get('regime_states',3))+' 态 / 收缩 '+str(c['theta'].get('regime_shrinkage'))+
                         ' / 改动 '+str(sum(v!=J.DEFAULT.get(k) for k,v in c['theta'].items()))+' 项'])
        for lev,levels in case['profiles'].items():
            cells=[]
            for k in ('0','1','2'):
                row=levels[k]
                cells.append(number(row['score']['score'])+'/'+str(row['layers']['annual']['all']['counts']['capture']))
            ladder.append([c['id'],lev,*cells])
    text+='前三配置按冻结的训练相对改善顺序列示，年度通过项优先，不按验证收益重排。\n\n'
    text+=table(['配置','选择→验证','身份','目标','画像与旋钮数'],selected)+'\n\n'
    text+=table(['配置','档位','第0级分/捕获段','第1级分/捕获段','第2级分/捕获段'],ladder)+'\n\n'
    text+='第0级固定本人票和日期，第1级固定本人票名，第2级全市场。全部入选配置的分年 v4 分项、段内外、集中度、去最大单笔、逐段与行情状态行为保留在 results-regime.json。仅通过项保存账户。\n\n'
    timing=OUT/'harness-checks.json'
    if timing.exists():
        bench=Q.read(timing)
        text+='速度口径：'+bench.get('region','以复核文件记录的计时范围为准')+'。\n\n'
        rows=[]
        for level,kinds in bench.get('timings',{}).items():
            for kind,values in kinds.items():
                rows.append([level,kind,number(values.get('median')),number(values.get('min')),number(values.get('max'))])
        text+=table(['级','实现','热计时中位秒','最小秒','最大秒'],rows)+'\n\n'
        text+='这些计时不代表冷进程 CLI（含缓存校验、解压）的耗时。\n'
    else:text+='速度复核尚未生成，未宣称达到热回放时限。\n'
    (OUT/'REPORT_CN.md').write_text(text)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=('finalize','render'))
    globals()[p.parse_args().action]()
