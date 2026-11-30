"""Freeze R026 constants from the dated public buys before any account replay."""
import csv
import json
import math
from pathlib import Path
import shutil

import numpy as np
from studies.martin_luk import rflow_bands as B, ie47_e1 as IE
from studies.martin_luk.flow import pref_bands as P

OUT = P.FLOW/'rounds/R027'


def main():
    OUT.mkdir(exist_ok=True)
    work = OUT/'work'
    work.mkdir(exist_ok=True)
    manifest = P.read(P.OUT/'manifest.json')
    for name, expected in manifest['inputs'].items():
        if B.sha(P.ROOT/name) != expected:
            raise ValueError('PREF_BANDS source changed: '+name)
    snapshot = P.read(P.INPUTS/'selection-inputs.json')
    days = snapshot['calendar']
    codes = list(map(str, np.load(Path(snapshot['panel'])/'codes.npy')))
    di, ci = {s: i for i, s in enumerate(days)}, {s: j for j, s in enumerate(codes)}
    cube = np.load(P.WORK/'features.npy', mmap_mode='r')
    buys = P.ledger_rows()
    etf_rows = {}
    with P.ETF.open(newline='', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            if row['time_key'][:10] <= snapshot['end']:
                etf_rows[row['time_key'][:10]] = row
    arrays = {k: np.array([float(etf_rows[d][f]) if d in etf_rows else np.nan for d in days])
              for k, f in (('o','open'), ('h','high'), ('l','low'), ('c','close'), ('v','volume'), ('t','turnover'))}
    arrays['raw_c'], arrays['days'] = np.full(len(days), np.nan), days
    etf = P.stock_features(arrays, np.asarray(snapshot['qqq']))
    def value(row, name, offset=-1):
        t = di[row['day']]+offset
        if row['code'] in ci:
            return float(cube[t, ci[row['code']], P.FI[name]])
        return float(etf.get(name, np.full(len(days), np.nan))[t])
    fitted = dict(option_sha256=B.sha(P.FLOW/'selection_support/options.npy'),
                  regimes=IE.regimes(snapshot['qqq']).tolist(), crossfit={}, full={})
    for fit in ('crossfit', 'full'):
        for test in ('2024', '2025'):
            years = B.training_years(test, fit)
            selected = [r for r in buys if r['day'][:4] in years and r['precision'] != 'window']
            model = dict(train_years=years, train_n=len(selected))
            for key, names in [('score', B.SCORE_FIELDS), ('ie', IE.INDICATORS), ('gates', B.GATE_FIELDS)]:
                rows = [dict(year=r['day'][:4], precision=r['precision'],
                             values=[value(r,n) for n in names]) for r in buys]
                model[key] = B.fit_rows(rows, years, names)
            lag = np.array([value(r, 'lag_any', 0) for r in selected])
            lag = lag[np.isfinite(lag) & (lag <= 60)]
            depth = [value(r,'drawdown20_adr') for r in selected]
            model['pool'] = dict(lag=[max(1, math.floor(np.percentile(lag,25))), math.ceil(np.percentile(lag,75))],
                                 depth=np.nanpercentile(depth, [25,75]).tolist())
            fitted[fit][test] = model
    # Compare the independently implemented stock formulas before touching an account.
    panel = {n: np.load(Path(snapshot['panel'])/f'{n}.npy', mmap_mode='r') for n in
             ('days','codes','open','high','low','close','volume','turnover','raw_close')}
    checks = []
    for code in ('US.SMCI', 'US.COIN', 'US.QUBT', 'US.TEM', 'US.CRCL', 'US.AMD', 'US.IONQ'):
        j = ci[code]
        values = B.stock_features(panel, j, np.asarray(snapshot['qqq']))
        for name in set(B.SCORE_FIELDS+IE.INDICATORS+B.GATE_FIELDS)-{'h4_history','option_volume'}:
            np.testing.assert_allclose(values[name], cube[:,j,P.FI[name]], rtol=2e-6, atol=1e-6, equal_nan=True)
        checks.append(code)
    prior = P.read(P.FLOW/'rounds/R025/plan.json')
    plan = {k: prior[k] for k in ('line','scope','kind','compare','selection_rule','context_factors','credibility_checks')}
    modes = dict(P1='cross_section',P2='ie47_bands',P3='roster_bands',P4='cross_section',P5='pullback_pool')
    plan.update(mechanism=['preference_interval_centres','cross_section_vs_pullback'],
        quotes=['用户2026-11-14：不是取最高分，而是找符合他偏好的区间；观察池必须与横截面同口径比较。',
                'PREF_BANDS第8、9节；RULES_CN第8、9、13、15行只支持形态方向，不证明具体中心距离公式。'],
        profile_items=['user.matching','same_name_style','substitutes','capital.acceptance_profile'],
        upper_bound=dict(value=26,how='冻结日K及时性上限26/28；名单识别、原生触发和执行均可能继续损失，不能以26预测收益。'),
        candidates={name:{'selection':{'bands':mode}} for name,mode in modes.items()},
        needs_code=True,selection_only=True,diagnostic_candidates=[],
        preference_bands=fitted,bands_fit='crossfit',
        current_max_loss_layer='点名',
        layer_targets={name:dict(layer='仓位' if name=='P4' else '点名',
            **({'off_target_reason':'PREF_BANDS止损区间与点名联动；其余执行冻结'} if name=='P4' else {})) for name in modes},
        overview_targets={name:dict(issue='A-signal-2025',metric='A:及时信号与及时成交',
            expected='及时信号≥14/28、及时成交≥11/28；P5与P1同口径比较' if name in ('P1','P3','P5')
            else '相对v5及时信号11/28、及时成交9/28报告变化，至少增加1段为描述目标') for name in modes},
        code_paths=['studies/martin_luk/rflow_bands.py','studies/martin_luk/rflow_evaluator.py',
                    'studies/martin_luk/rflow_g1.py','studies/trader_replication/rflow/g1_martin.py'],
        timing_tests=['studies/martin_luk/tests/test_r26_bands_timing.py',
                      'studies/martin_luk/tests/test_r26_equal_weights.py'],
        rule_sources={name:{'selection.bands':dict(common_practice='按用户指定的本人P25–P75区间中心距离构造名单；PREF_BANDS第8、9节固定公式，非收益优化。')} for name in modes})
    plan['candidates']['P4']['selection']['stop_band']=[.02,.035]
    plan['rule_sources']['P4']['selection.stop_band']={'quote_line':15}
    bases = ['34笔公开多头偏赢单；33笔日级用于拟合，CLSK窗口不参与，TQQQ在拟合但不扩股票池。',
             '13维前收中心距离；P2保留IE47原始因子，软四门；不读取当日量作前夜名单。',
             '交叉拟合：2024用2025拟合，2025用2024拟合；全样本只作参照。',
             '前夜价格≥2、20日额≥1000万；P3另用历史爆发≥150%、ADR≥4%、额≥5000万。',
             '名单d−1固定，原生收盘触发；P4初始距离夹到2.0–3.5%，仍用v5两倍硬止损与定仓。',
             'P1/P3/P5逐夜无冷却名单；P2仍冷却10夜、观察5日；实际名额与持有保持v5。',
             '仅冻结选择期面板；IPO暖机与静态代码名单偏差保留；不扩池。',
             'P5涨幅/新高/RS强势事件与间隔、回撤均仅截至前夜；没有真实催化标签。',
             '分年收益、月度、集中度、段内外与L1/L2/L2.8均报告；本人月收益缺失。']
    for i, basis in enumerate(bases):
        plan['context_factors'][f'F{i}']=dict(decision='本轮使用',basis=basis)
    (OUT/'draft-plan.json').write_text(json.dumps(plan,ensure_ascii=False,indent=2,allow_nan=False)+'\n')
    (OUT/'parameters.json').write_text(json.dumps(dict(fitted=fitted,source_manifest_sha256=B.sha(P.OUT/'manifest.json'),
        source_result_sha256=B.sha(P.OUT/'result.json'),source_parameters_sha256=B.sha(P.OUT/'parameters.json'),
        formula_checks=checks, dated_buys=33, all_buys=34),ensure_ascii=False,indent=2)+'\n')
    shutil.copyfile(P.FLOW/'selection_support/options.npy', work/'band-options.npy')
    print('Frozen two fits, five candidates and original option input; seven stock formulas agree.')


if __name__ == '__main__':
    main()
