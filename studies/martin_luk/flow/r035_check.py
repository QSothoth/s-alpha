"""Independent numeric review for R035, using bounded vector cash ledgers."""
import argparse
import math
import resource

import numpy as np

from studies.martin_luk.flow import r035_diagnose as P, r035_values as V

R, FLOW = P.R, P.FLOW


def close(a,b):
    assert math.isclose(a,b,abs_tol=1e-7,rel_tol=1e-7),(a,b)


def validate(value, reference):
    close(value['score'],reference['score']['score'])
    if 'peak_gross' in reference:
        close(value['peak_gross'],reference['peak_gross'])
    for y in ('2024','2025'):
        for k in ('inside','outside','inside_return','outside_return','return'):
            close(value['annual'][y][k],reference['attribution'][y][k])
        for k,v in value['score_annual'][y]['parts'].items():
            close(v,reference['score']['annual'][y]['parts'][k]['score'])
        contributions=sorted((sum(t['annual'][y].values()) for t in value['trades']),reverse=True)
        net=reference['attribution'][y]['inside']+reference['attribution'][y]['outside']+reference['attribution'][y]['financing_residual']
        close(sum(contributions[:3])/net,reference['attribution'][y]['top3_share'])
    for row in reference['layers']['segments']:
        close(value['captures'][row['key']]['capture'],row['capture'])
        close(value['captures'][row['key']]['max_weight'],row['max_weight'])


def diagnosis():
    P.D.OUT = P.OUT
    snap,cfg,pins = P.D.setup()
    A = R.E.market(snap)
    native = R.P.read(FLOW/'rounds/R033/work/selection-account-U.json')['baseline']
    likelihood = P.D.D.load('H4','L2.8')['account']
    maps = V.source_sets(native,likelihood)
    assert maps == P.source_maps(A,snap,cfg)
    evidence = R.P.read(P.OUT/'diagnosis.json')
    checked = {}
    for name in ('H4','v5'):
        saved=R.P.read(FLOW/f'rounds/R034_DIAG/work/{name}-L2.8-a.json')
        v=V.measure(A,saved['account'],saved['rules'],snap['legs'],cfg,maps)
        validate(v,evidence['upper'][name])
        checked['a-'+name]=v['score']
    for lev in P.LEVS:
        saved=R.P.read(P.OUT/f'work/N-{lev}.json')
        policy=saved['rules']
        v=V.measure(A,saved['account'],saved['rules'],snap['legs'],cfg,maps)
        validate(v,evidence['native_H4'][lev])
        checked['N-'+lev]=v['score']
        saved=R.P.read(FLOW/('rounds/R033/work/selection-account-U.json' if lev=='L2.8'
            else f'rounds/R033/work/report-account-U-{lev}.json'))
        ac=saved['candidate' if lev=='L2.8' else 'account']
        v=V.measure(A,ac,policy,snap['legs'],cfg,maps)
        for y,rows in evidence['U'][lev]['groups'].items():
            for arm,row in rows.items():
                for k in ('n','closed','wins','inside','outside','inside_r','outside_r','slot_days','capital_days','equity_days'):
                    close(v['sources'][y][arm][k],row[k])
        checked['U-'+lev] = v['score']
    R.write(P.OUT/'independent_values.json',dict(scores=checked,frozen_inputs=pins,
        source_membership_exact=True,source_cash_r_slots_and_capital_exact=True,holdout_used=False,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    print('independent diagnosis verified',checked,flush=True)


def prefixes():
    from studies.martin_luk.flow import r035_report as T
    from studies.martin_luk.flow.r029_verify import events
    P.D.OUT=T.EXEC
    snap,cfg,pins=P.D.setup()
    plan=R.P.read(T.OUT/'plan.json')
    cube=np.load(P.D.D.FEATURES,mmap_mode='r')
    checked=[]
    for cut in ('2024-09-30','2025-09-30','2025-12-31'):
        stop=snap['calendar'].index(cut)+1
        short=dict(snap,**{k:snap[k][:stop] for k in ('calendar','counts','qqq')},end=cut)
        short['picks']={k:v for k,v in snap['picks'].items() if int(k)<stop}
        short['qqq_ohlcv']={k:v[:stop] if isinstance(v,list) else v for k,v in snap['qqq_ohlcv'].items()}
        A=R.E.market(short)
        for n,change in plan['candidates'].items():
            book,meta,rules,selected=T.build(A,short,cfg,plan,change,'L2.8',cube[:stop])
            original=R.P.read(T.OUT/f'work/selection-picks-{n}.json')['picks']
            assert selected=={k:v for k,v in original.items() if int(k)<stop},(n,cut,'picks')
            ac,_=R.E.simulate(A,book,rules,meta,cut)
            saved=R.P.read(T.OUT/f'work/selection-account-{n}.json')['candidate']
            assert not list(P.D.D.Q.differences(events(ac,cut),events(saved,cut))),(n,cut,'events')
            np.testing.assert_allclose(ac['curve']['equity'],[v for d,v in zip(saved['curve']['days'],saved['curve']['equity']) if d<=cut],rtol=1e-8,atol=1e-9)
            checked.append([n,cut])
            print('real picks and executions prefix',n,cut,flush=True)
    pin=R.P.read(P.D.D.FEATURES.with_suffix('.json'))
    assert R.B.sha(P.D.D.FEATURES)==pin['sha256']
    assert R.B.sha(P.D.D.L.__file__)==pin['code']
    R.write(T.EXEC/'prefix_checks.json',dict(prefixes=checked,frozen_inputs=pins,
        feature_sha256=pin['sha256'],holdout_used=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def values():
    from studies.martin_luk.flow import r035_report as T
    P.D.OUT=T.EXEC
    snap,cfg,pins=P.D.setup()
    A=R.E.market(snap)
    plan=R.P.read(T.OUT/'plan.json')
    evidence=R.P.read(T.OUT/'evidence.json')
    sources=R.P.read(T.OUT/'sources.json')
    native=R.P.read(FLOW/'rounds/R033/work/selection-account-U.json')['baseline']
    maps=V.source_sets(native,P.D.D.load('H4','L2.8')['account'])
    scores,counts,oracle_counts={},{},{}
    for n,change in plan['candidates'].items():
        assert change['trade']=={'probe_hard_mult':1}
        scores[n],counts[n],oracle_counts[n]={},{},{}
        for lev in T.LEVS:
            policy=R.P.read(P.OUT/f'work/N-{lev}.json')['rules']
            policy['stop_sizing_1r']=False  # Redundant at probe_hard_mult=1; matches the registered changes.
            if lev!='L2.8':
                assert policy==R.P.read(T.OUT/f'work/report-account-{n}-{lev}.json')['rules']
            ac=T.account(n,lev)
            value=V.measure(A,ac,policy,snap['legs'],cfg,maps,information=True)
            validate(value,evidence[n][lev])
            for y,rows in sources[n][lev]['groups'].items():
                for arm,row in rows.items():
                    for k in ('n','closed','wins','inside','outside','inside_r','outside_r','slot_days','capital_days','equity_days'):
                        close(value['sources'][y][arm][k],row[k])
            assert len(sources[n][lev]['trades'])==len(value['trades'])
            for reported,independent in zip(sources[n][lev]['trades'],value['trades']):
                assert (reported['code'],reported['entry'],reported['side'],reported['source'])==(
                    independent['code'],independent['entry'],independent['side'],independent['source'])
            scores[n][lev]=float(value['score'])
            counts[n][lev]=sum(v['capture']>=.5 for v in value['captures'].values())
            print('independent score/capture/P&L/sources',n,lev,scores[n][lev],counts[n][lev],flush=True)
        for lev in ('L1','L2.8'):
            oracle_counts[n][lev]={}
            for mode in ('a','b'):
                saved=R.P.read(T.OUT/f'work/oracle-{n}-{lev}-{mode}.json')
                actual=V.captures(A,saved['account'],snap['legs'])
                for row in saved['segments']:
                    close(actual[row['key']]['capture'],row['capture'])
                    _,first,peak=row['key'].split(':')
                    stopped=[t for t in saved['account']['trades'] if t['side']>0 and t['code']==row['key'].split(':')[0]
                        and t['why'] in P.D.STOPS and first<=t['exit']<=peak]
                    assert row['stop_count']==len(stopped)
                    assert row['pre_peak_stop_count']==sum(t['exit']<peak for t in stopped)
                oracle_counts[n][lev][mode]=sum(v['capture']>=.5 for v in actual.values())
    check=dict(scores=scores,captures=counts,oracle_captures=oracle_counts,
        every_source_cash_r_slots_capital_matches=True,per_trade_source_matches=True,
        frozen_inputs=pins,holdout_used=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    R.write(T.EXEC/'independent_values.json',check)
    text=['# R035 自我复核','','数值复核使用r035_values.py，独立实现逐笔累计现金/股数的差分、capture与v4公式；不调用主报告损益、覆盖、评分函数。来源集合由旧v5/H4全部attempt重建，与主报告重建入场book分开；逐笔分类及所有来源的金额/R/占位独立核对。','',
        '## 一致项','',
        '- 四候选×三档的v4总分、五项分数、分年收益、有效覆盖及吃到段数全部一致。',
        '- 同12账户的段内/段外金额、年收益贡献、前3笔利润集中度与主报告一致。',
        '- 每笔来源身份，以及各档/各年/合计的来源笔数、已平胜率、段内外净R、段外净金额、名额天数、资金天数、权益天数全部一致。',
        '- 16组先知a/b的逐段capture及吃到数一致；段内止损包括峰日、峰前洗出另列，均与原始退出逐笔一致。',
        '- 默认关v5/H4账户一致，12次真实名单/成交/权益前缀及完整期对账在prefix_checks.json；21项输入及特征摘要前后不变。','']
    from studies.martin_luk.flow.r033_render import table
    table(text,['候选','独立L1/L2/L2.8分','独立吃到','先知a L1/L2.8','先知b L1/L2.8'],
        [[n,'/'.join(f'{scores[n][l]:.6f}' for l in T.LEVS),'/'.join(str(counts[n][l]) for l in T.LEVS),
          '/'.join(str(oracle_counts[n][l]['a']) for l in ('L1','L2.8')),
          '/'.join(str(oracle_counts[n][l]['b']) for l in ('L1','L2.8'))] for n in plan['candidates']])
    text+=['','## 修正项与限制','',
        '第1段工具首次输出前修复重复held关键字；独立复核首次发现借券费采用未装入空头管理的基础值，改用实际保存规则后一致，详见R035_DIAG/PLAN_CN.md。候选预登记前的风险倍数单测核对真实首仓股数，倍数接入首仓e[9]，没有误接后续加仓倍数；候选正式运行后没有更改策略规则或数值口径。', '',
        '本轮未采用R034两处旧定义：止损改为含峰日并另列峰前；来源中纯观察名单入场记memory，即使当日也进原K5也不冒充似然直买。既有报告和历史数值未回改。', '',
        '前缀测试在固定跨年拟合常数下截断实际行情数组/名单，验证因果计算前缀；不是独立原始G1，不能排除未来复权影响。2024反向拟合仍只迁移诊断，两个选择年均非样本外；无2026账户或新数据。', '',
        f"数值复核峰值RSS {check['peak_rss_mib']:.2f}MiB；单进程单线程850MiB限制。",'']
    (T.EXEC/'SELF_REVIEW_CN.md').write_text('\n'.join(text))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('diagnosis','prefixes','values'))
    args=parser.parse_args()
    {'diagnosis':diagnosis,'prefixes':prefixes,'values':values}[args.action]()
