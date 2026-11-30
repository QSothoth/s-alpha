"""Freeze R028 feature selection and report recognition before any account replay."""
import csv
import json
import mmap
from pathlib import Path
import resource
import shutil

import numpy as np
from studies.martin_luk import rflow_bands as B, rflow_likelihood as L
from studies.martin_luk.flow import pref_bands as P

OUT=P.FLOW/'rounds/R028'
WORK=OUT/'work'


def write(name,value):
    (OUT/name).write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n')


def recognition(picks,days,codes):
    target=P.read(P.OUT/'result.json'); out={}
    for group,key in [('buys','target_buys'),('legs','targets_legs')]:
        details=[dict(r,hit=r['code'] in picks.get(str(days.index(r['day'])),[])) for r in target[key]]
        out[group]=dict(hits=sum(r['hit'] for r in details),total=len(details),details=details,
            annual={y:dict(hits=sum(r['hit'] for r in details if r['day'].startswith(y)),
                            total=sum(r['day'].startswith(y) for r in details)) for y in ('2024','2025')})
    return out


def main():
    manifest=P.read(P.OUT/'manifest.json')
    for name,expected in manifest['inputs'].items():
        if B.sha(P.ROOT/name)!=expected: raise ValueError('input changed: '+name)
    snapshot=P.read(P.INPUTS/'selection-inputs.json'); days=snapshot['calendar']
    codes=list(map(str,np.load(Path(snapshot['panel'])/'codes.npy')))
    old=P.FLOW/'rounds/R027/work/band-features.npy'
    digest=P.read(old.with_suffix('.json'))['sha256']
    if not (WORK/'band-options.npy').exists():
        shutil.copyfile(P.FLOW/'selection_support/options.npy',WORK/'band-options.npy')
    cube=L.build_features(snapshot,WORK,reuse=(str(old),digest))
    # Independently compare all measured formulas to the previous audit.
    original=np.load(P.WORK/'features.npy',mmap_mode='r')
    for code in ('US.SMCI','US.COIN','US.QUBT','US.TEM','US.CRCL','US.AMD','US.IONQ'):
        j=codes.index(code)
        for n in L.NAMES+('basic',):
            np.testing.assert_allclose(cube[:,j,L.FI[n]],original[:,j,P.FI[n]],rtol=2e-6,atol=1e-6,equal_nan=True)
    original._mmap.madvise(mmap.MADV_DONTNEED); del original
    with P.ETF.open(newline='') as stream:
        etf_rows={r['time_key'][:10]:r for r in csv.DictReader(stream) if r['time_key'][:10]<=snapshot['end']}
    panel={n:np.array([[float(etf_rows[d][f]) if d in etf_rows else np.nan] for d in days])
        for n,f in (('open','open'),('high','high'),('low','low'),('close','close'),('volume','volume'),('turnover','turnover'))}
    panel.update(days=np.array(days),codes=np.array(['US.TQQQ']),raw_close=np.full((len(days),1),np.nan))
    etf=L.stock_features(panel,0,np.asarray(snapshot['qqq']))
    buys=[r for r in P.ledger_rows() if r['precision']!='window']
    di={d:i for i,d in enumerate(days)};ci={c:j for j,c in enumerate(codes)}
    def sample(r):
        d=di[r['day']]
        return [float(cube[d+o,ci[r['code']],L.FI[n]]) if r['code'] in ci else
                float(etf[n][d+o]) if n in etf else np.nan for n,o in L.VIEWS]
    all_models={'crossfit':{},'full':{}}; audit={}
    for fit in ('crossfit','full'):
        for year in ('2024','2025'):
            years=B.training_years(year,fit)
            if fit=='full' and year=='2025':
                all_models[fit][year]=all_models[fit]['2024'];continue
            selected=[r for r in buys if r['day'][:4] in years]
            his=np.array([sample(r) for r in selected])
            market=[]
            for day in sorted({r['day'] for r in selected}):
                d=di[day];ids=np.flatnonzero(cube[d,:,L.FI['basic']]==1)
                market.append(np.stack([cube[d+o,ids,L.FI[n]] for n,o in L.VIEWS],axis=1))
                cube._mmap.madvise(mmap.MADV_DONTNEED)
            market=np.concatenate(market)
            models={str(b):L.fit(market,his,b) for b in (10,5)}
            for m in models.values():m.update(train_years=years,train_n=len(selected),unique_dates=len({r['day'] for r in selected}))
            all_models[fit][year]=models
            audit[f'{fit}/{year}']=dict(market_rows=len(market),his_rows=len(his))
            del market
    write('parameters.json',dict(models=all_models,views=L.VIEWS,audit=audit,
        input_manifest_sha256=B.sha(P.OUT/'manifest.json'),feature_pin=P.read(WORK/'likelihood-features.json')))
    lists={};recognized={}
    for fit in ('crossfit','full'):
        for mode in L.MODES:
            key=f'{fit}/{mode}'
            lists[key]=L.select(cube,days,codes,all_models,mode,fit)
            recognized[key]=recognition(lists[key],days,codes)
            cube._mmap.madvise(mmap.MADV_DONTNEED)
    write('recognition.json',recognized)
    (WORK/'recognition-lists.json').write_text(json.dumps(lists)+'\n')
    prior=P.read(P.FLOW/'rounds/R027/plan.json')
    plan={k:prior[k] for k in ('line','scope','kind','compare','selection_rule','context_factors','credibility_checks')}
    names=['L1','L2','L3','L4','L5']
    plan.update(mechanism=['fold_local_preference_likelihood','same_close_cross_section'],
        quotes=['用户2026-11-14 R028任务：每维本人频率除同日全集频率、等权log似然，允许当日收盘信息及当收成交。'],
        profile_items=['user.matching','same_name_style','substitutes','capital.acceptance_profile'],
        upper_bound=dict(value=26,how='冻结日K及时上限26/28，非实际认票或执行收益承诺'),
        candidates={n:{'selection':{'likelihood':'L1' if n=='L5' else n}} for n in names},
        needs_code=True,selection_only=True,diagnostic_candidates=[],
        preference_likelihood=all_models,likelihood_fit='crossfit',current_max_loss_layer='点名',
        layer_targets={n:dict(layer='仓位' if n=='L5' else '点名',
            **({'off_target_reason':'用户指定止损夹档与点名联动，余下仓位和持有同v5'} if n=='L5' else {})) for n in names},
        overview_targets={n:dict(issue='A-signal-2025',metric='A:及时信号与成交',
            expected='及时信号≥14/28、及时成交≥11/28' if n in ('L1','L3') else '对照v5及时信号11/28、成交9/28，报告至少1段变化') for n in names},
        code_paths=['studies/martin_luk/rflow_likelihood.py','studies/martin_luk/rflow_evaluator.py',
                    'studies/martin_luk/rflow_g1.py','studies/trader_replication/rflow/g1_martin.py'],
        timing_tests=['studies/martin_luk/tests/test_r28_likelihood.py'],
        rule_sources={n:{'selection.likelihood':dict(common_practice='按用户R028固定似然比偏好拟合及当收成交，不优化收益')} for n in names})
    plan['candidates']['L5']['selection']['stop_band']=[.02,.035]
    plan['rule_sources']['L5']['selection.stop_band']={'quote_line':15}
    basis=['33日级拟合，CLSK窗口不拟合，28段首买另计；公开样本偏赢单。',
        '拟合折内TV选7维，前/当收及|rho|≥0.9去重；每维等权log似然。',
        '2024用2025拟合、2025用2024，连续账户；全样本只参照。',
        'PREF基本可交易全集；L3加R027 P3无状态历史爆发硬筛。',
        '当收评分当收成交，无过前高触发；L5初始止损2–3.5%，其余v5。',
        '无IE47点名、5日观察或冷却；K3或K5，同票当天一个信号。',
        '冻结静态股票面板，ETF只用于拟合；保留IPO暖机和幸存偏差。',
        '仅已有日K和期权/历史代理，没有催化标签，不增加数据。',
        '报告分年收益、月度、集中度、段内外、三档分差，未知本人月收益不填。']
    plan['context_factors']={f'F{i}':dict(decision='本轮使用',basis=b) for i,b in enumerate(basis)}
    write('draft-plan.json',plan)
    lines=['# R028 第1段：偏好似然与认票（账户运行前）','','固定方法与边界见PLAN_CN.md；本段没有运行账户。主结果为跨年迁移，全样本仅参照，均非独立样本外。',
        '', '| 拟合 | 配置 | 33笔当日名单命中 | 28段首买命中 | 2024买入/首买 | 2025买入/首买 |', '|---|---|---:|---:|---|---|']
    for fit in ('crossfit','full'):
        for mode in ('L1','L2','L3','L4','L5'):
            r=recognized[f'{fit}/{"L1" if mode=="L5" else mode}']
            vals=[f"{r[g]['annual'][y]['hits']}/{r[g]['annual'][y]['total']}" for y in ('2024','2025') for g in ('buys','legs')]
            lines.append(f"| {fit} | {mode} | {r['buys']['hits']}/33 | {r['legs']['hits']}/28 | {'；'.join(vals[:2])} | {'；'.join(vals[2:])} |")
    lines+=['','同日当收原始名单对照：PREF_BANDS A K10=6/33、4/28，B1 K10=11/33、8/28；K3分别2/33、1/28及7/33、5/28。v5当日可用5日观察名单=5/33、4/28，新点名=1/33、1/28，同日实际成交=3/33、2/28。A/B1的K10比本轮K3/K5宽，v5带观察和触发；此处对齐日期与分母，预算和执行差异显式保留。',
        '', 'L1/L3/L4/L5共用每折10档模型，L2同一TV选维后用5档；下表每行顺序为从低到高的档。边界、本人/市场计数、全部拒绝原因在parameters.json；缺失贡献0，常数和并列值合档。',
        '', '| 拟合方式/检验年（训练年） | 配置 | 维度/时点 | TV | 本人有效n | 全集有效n | 似然比曲线（由低到高） | 峰值偏好 |', '|---|---|---|---:|---:|---:|---|---|']
    for fit in ('crossfit','full'):
        for year,models in all_models[fit].items():
            for bins,model in models.items():
                for c in model['dimensions']:
                    lines.append(f"| {fit}/{year}（{'、'.join(model['train_years'])}） | {'L2' if bins=='5' else 'L1/L3/L4/L5'} | {c['name']}/{'当收' if c['offset']==0 else '前收'} | {c['selection_tv']:.3f} | {c['his_n']} | {c['market_n']} | "+' / '.join(f'{v:.3f}' for v in c['ratio'])+f" | {c['preference']} |")
    lines+=['','偏好标签只按曲线最高档处于前25%、中间50%或后25%描述，不用标签改排序；有效样本只有12/21笔，平滑及档内平台限制可分辨性。第2段照原计划继续，不据认票结果调参。']
    (OUT/'RECOGNITION_CN.md').write_text('\n'.join(lines)+'\n')
    write('stage1_checks.json',dict(inputs_unchanged=True,seven_stock_formulas_match=True,
        no_account_replay=True,holdout_used=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    print({k:(v['buys']['hits'],v['legs']['hits']) for k,v in recognized.items()},flush=True)


if __name__=='__main__': main()
