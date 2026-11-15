"""JS1 full ladders and report tables from sealed parameter selections."""
from dataclasses import asdict
import argparse
import gc
import json
import math
import statistics
import warnings

from studies.martin_luk.flow import js1_system as J, js1_search as S, js1_verify as V
from studies.martin_luk.flow.r040_report import table, pct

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


def finalize():
    Q.OUT=OUT;plan=Q.read(OUT/'plan.json');validation=Q.read(OUT/'validation.json')
    assert validation['complete'] and S.source_pins()==plan['source_sha256']
    cases={};independent={};x=J.setup()
    existing=OUT/'results.json'
    if existing.exists():
        saved=Q.read(existing);cases=saved['cases'];independent=saved['independent']
    annual=sorted((c for c in validation['checks'] if c['fold']!='cluster'),key=lambda c:rank_key(c,plan))
    annual=[c for c in annual if c['qualified']]+[c for c in annual if not c['qualified']]
    for candidate in annual:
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
                row['raw_capture_sum']=sum(S.S.raw_captures(A,ac,x['snap']['legs']).values())
                profiles[lev][str(level)]=row
                # All ladder scores already use the independent event-vector check in detailed().
                # Cash and actual truncated replay are added on each complete market L2.8 account.
                if lev=='L2.8' and level==2:
                    audit=V.arithmetic(A,ac,rules,x['snap']['legs'],x['cfg'])
                    audit['prefixes']=[V.prefix(x,t,candidate['fold'],ac,cut) for cut in ('2024-09-30','2025-10-15')]
                    if candidate['qualified']:
                        Q.write('work/'+name+'-L2.8-level2.json',dict(account=ac,rules=asdict(rules)))
                del ac,book;gc.collect()
                print('ladder',name,lev,level,row['score']['score'],flush=True)
        cases[name]=dict(theta=candidate['theta'],qualified=candidate['qualified'],selection=candidate,profiles=profiles)
        independent[name]=audit
        Q.write('results.json',dict(cases=cases,independent=independent,complete=False,g1={},holdout=None))
    Q.write('results.json',dict(cases=cases,independent=independent,complete=True,g1={},holdout=None,
        resources=J.resources(),validation_sha256=Q.sha(OUT/'validation.json')))


def number(v,d=5):return '缺失' if v is None else f'{v:.{d}f}'


def render():
    plan,validation,result=(Q.read(OUT/n) for n in ('plan.json','validation.json','results.json'))
    assert result['complete']
    cases=result['cases'];checks=validation['checks']
    rows=[]
    for c in checks:
        for w in c['objectives']:
            rows.append([c['id'],w,c['fold']+'→'+c['test'],number(c['training']['objectives'][w]),
                number(plan['baseline'][c['fold']]['objectives'][w]),number(c['validation']['objectives'][w]),
                number(plan['baseline'][c['test']]['objectives'][w]),c['passed'][w],
                number(c['training']['capture_sum']),number(c['validation']['capture_sum']),
                number(c['validation']['distance']),number(c['validation']['log_growth'])])
    (OUT/'VALIDATION_CN.md').write_text('# JS1：封存配置的一次验证\n\n'+table(
        ['配置','权重','选择→验证','训练目标','训练RU','验证目标','验证RU','同向改善','训练capture合计','验证capture合计','验证行为距离','验证log增长'],rows)+'\n')
    ladder=[];scores=[];behavior=[];profits=[];segments=[]
    for name,c in cases.items():
        for lev,levels in c['profiles'].items():
            def captures(row):return row['layers']['annual']['all']['counts']['capture']
            ladder.append([name,lev,'通过' if c['qualified'] else '失败诊断']+
                [number(levels[str(k)]['score']['score'])+'/'+str(captures(levels[str(k)])) for k in (0,1,2)]+[
                number(levels['2']['score']['score']-57.56663942596104) if levels['2']['score']['score'] is not None else '缺失',
                number(levels['2']['score']['score']-52.93080271082759) if levels['2']['score']['score'] is not None else '缺失'])
            for level,row in levels.items():
                tag=name+'/'+lev+'/'+level
                for y in YEARS:
                    card=row['score']['annual'][y];b=row['behavior'][y];a=row['attribution'][y]
                    parts=card['parts']
                    scores.append([tag,y,number(card['score'])]+[number(parts.get(k,{}).get('score')) for k in ('return','coverage','payoff','win','short')])
                    behavior.append([tag,y,b['entries'],b['closed'],pct(b['win_rate']),pct(b['mean_win']),pct(b['mean_loss']),
                        pct(b['short_share']),pct(b['single_peak']),pct(b['gross_peak']),number(b['holding_mean']),
                        number(b['holding_win']),number(b['holding_loss']),b['concurrent_peak'],b['adds'],b['confirmed'],b['stopped_day0']])
                    profits.append([tag,y]+[pct(a[k]) for k in ('return','inside_return','outside_return','residual_return','top3_share','without_top1_return')])
                for seg in row['layers']['segments']:
                    segments.append([tag,seg['key'],number(seg['capture']),pct(seg['max_weight']),seg['passed']['capture']])
    (OUT/'LADDERS_CN.md').write_text('# JS1：每个入选配置的三级三档\n\n'+table(
        ['配置','档','身份','第0级分/段','第1级分/段','第2级分/段','较v5同档L2.8基准','较RU L2.8基准'],ladder)+'\n\n'+
        '第0级固定本人票和日期，缺精确日期者沿固定段首代理；再买不使用段峰。第1级只固定本人票名，第2级全市场。\n\n'+
        '只有年度通过项具有本轮接受身份，失败项连续账户只用于定位差距。L1/L2的差值列仍对照指定L2.8基准，三档自身旧基准另见REPORT_CN。\n')
    for file,title,header,values in (
        ('SCORES_CN.md','分年冻结v4分项',['配置/档/级','年','总分','收益','覆盖','投入盈亏比','胜率','空头'],scores),
        ('BEHAVIOR_CN.md','逐配置行为',['配置/档/级','年','新开','已平','胜率','均赚','均亏','空单占比','单票峰值','敞口峰值','平均持有','赢单持有','亏单持有','最大同持','加仓次数','确认笔数','首日止损'],behavior),
        ('PROFIT_CN.md','段内外与集中度',['配置/档/级','年','净收益','段内','段外','融资余项','前三笔/净利','去最大单笔'],profits),
        ('SEGMENTS_CN.md','逐段capture',['配置/档/级','段','capture','段内峰仓','吃到'],segments)):
        (OUT/file).write_text('# JS1：'+title+'\n\n'+table(header,values)+'\n')


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=('finalize','render'))
    globals()[p.parse_args().action]()
