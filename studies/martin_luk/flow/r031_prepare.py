"""Freeze the four post-diagnostic hypotheses; no account replay or return search."""
from copy import deepcopy

from studies.martin_luk.flow import r031_diagnose as R


def main():
    diagnosis = R.P.read(R.OUT / 'diagnosis.json')
    plan = deepcopy(R.P.read(R.P.FLOW / 'rounds/R029/plan.json'))
    names = ('D1', 'D2', 'C1', 'DC')
    h4 = plan['candidates']['H4']
    plan['candidates'] = {n: dict(deepcopy(h4), selection={'likelihood': n}) for n in names}
    plan.update(mechanism=['fold_local_missing_preference', 'same_close_cross_section'],
        quotes=['用户task-r031-lookalikes.md：查实遗漏偏好维度后加入H4，曲线取拟合折本人/市场频率比，不按收益搜索。'],
        profile_items=['user.matching', 'same_name_style', 'substitutes', 'capital.acceptance_profile'],
        needs_code=True, selection_only=True, diagnostic_candidates=[],
        current_max_loss_layer='点名',
        upper_bound=dict(value=26, how='冻结日K上限26/28；新增偏好只重新排列横截面，不承诺达到上限'),
        code_paths=['studies/martin_luk/rflow_likelihood.py', 'studies/martin_luk/rflow_lookalikes.py',
                    'studies/martin_luk/rflow_evaluator.py', 'studies/martin_luk/rflow_g1.py',
                    'studies/trader_replication/rflow/g1_martin.py', 'studies/martin_luk/wf05_engine.py'],
        timing_tests=['studies/martin_luk/tests/test_r31_lookalikes.py', 'studies/martin_luk/tests/test_r28_likelihood.py'])
    plan['lookalike_preferences'] = {y: {} for y in ('2024', '2025')}
    for key, name, offset in (('depth', 'drawdown20_adr', -1), ('close', 'close_pos', 0)):
        dimension = next(r for r in diagnosis['dimensions'] if (r['name'], r['offset']) == (name, offset))
        assert dimension['stable']
        for year in plan['lookalike_preferences']:
            fit = dimension['fits'][year]
            plan['lookalike_preferences'][year][key] = dict(deepcopy(fit['curve']), name=name, offset=offset,
                train=fit['train'], source='R031_LOOKALIKES/diagnosis.json')
    plan['layer_targets'] = {n: dict(layer='点名') for n in names}
    plan['overview_targets'] = {n: dict(issue='A-signal-2025', metric='A:实际认票与段内利润转化',
        expected='对照H4吃到7/28与段外净R -329.83，同时要求相对v5的57.57分至少提高2分') for n in names}
    plan['rule_sources'] = {n: deepcopy(plan['rule_sources']['H4']) for n in names}
    for n in names:
        plan['rule_sources'][n]['selection.likelihood'] = dict(common_practice=
            '用户R031授权在H4固定7维上加入查实的偏好曲线；参数取拟合折本人频率/同日市场频率，硬筛以似然比1为中性点')
    basis = ['33笔日级公开买入，12/21分折；CLSK窗口不拟合，公开样本偏赢家，非完整台账。',
        '前收20日回撤/ADR和当收收盘位置在两折均可区分本人及段外亏损；仅用本人/市场曲线。',
        '2024用2025拟合仅迁移诊断，2025用2024拟合；两年反复使用，不是独立样本外。',
        '固定PREF基本可交易全集及K5，1R定仓/硬保护、30%单票、E8保留。',
        '同收评分同收成交；前收深度与当收位置可因果算，日K无法还原盘中买入。',
        '不增加跨日观察或冷却，只改横截面分数/硬筛；其余H4执行不动。',
        '固定752日×3433静态面板，有幸存偏差；ETF只补拟合，2026不读。',
        '真实历史行业/题材无时点标签；直接相关同伴仅诊断，不用作候选门。',
        '完整报告段内外、净R、年/月、集中度及三档杠杆，原始v5和H4并列。']
    plan['context_factors'] = {f'F{i}': dict(decision='本轮使用' if i != 7 else '证据不足', basis=b) for i, b in enumerate(basis)}
    R.write('draft-plan.json', plan)
    (R.OUT / 'PLAN_CN.md').write_text('''# R031 第2段预登记：H4补入查实的偏好维度

第1段已提交4277035。当前完整版本v5，H4仅为探索对照。正式自动轮号将由rflow分配；任务R031的诊断与本预登记保留在本目录。

| 候选 | H4选股的新增项 | 参数出处 |
|---|---|---|
| D1 | 前收20日高点回撤/ADR的log似然加到原7维 | 两折本人/市场曲线，等权1份 |
| D2 | 同维度似然比≥1硬筛后，按原7维补足前5 | 1为本人频率等于市场频率的中性点；缺失不通过 |
| C1 | 当收收盘位置的log似然加到原7维 | 两折本人/市场曲线，等权1份 |
| DC | D1+C1各1份 | 两条已冻结曲线，等权相加 |

深度是稳定原始指标中两年TV较小值最大的维度，跨折log差0.394/0.394。第二维选收盘位置：排除同一深度家族后，它的两年log差较小值最大（0.151），高于其余稳定原始维度；不是按账户收益选维度。原始曲线与所有拒绝维度见第1段，不对峰值做线性化或收益调参。门槛≥1而不是本人P25/P75，避免把已观察的亏损分布直接变成最优边界。全样本只保留原始描述，不运行全样本候选。

H4的R028 L4原7维、每维10档、+1伪计数、K5、基本资格、并列代码序、同收评分成交及交叉拟合均固定。新增指标沿用相同市场边界和+1伪计数。缺失加分项贡献0；硬筛项缺失拒绝。四候选的1R定仓和1R硬保护、原E8、反馈/阶段、确认加仓、分批、名额、换仓与持有全部固定H4，不新增观察池。

执行和配置审查需证明旧L1/L2/L3/L4逐日名单及v5/H4完整账户不变；新选股在真实截断前缀重算，检查入场只用当前及之前的信息。原始似然特征文件与生成代码摘要不变，只读硬链接复用，不重建全量特征。

主判定仍相对v5：v4匹配度至少增2、每年不亏、总已平胜率≤35%、每年至少52笔，并登记credibility_checks=["positive_all_profiles", "positive_without_top1"]。三档L1/L2/L2.8完整报告；去最大单笔只是配对账敏感度。只有可能接受者才跑独立G1；selection_only=true，无完整版本晋升、不读2026。四候选固定，逐叶消融由原流程生成，不把消融当第5个候选。

每个候选另列段外入场交易数/净R及逐日发生口径段外净R、段内利润变化。不能把a入场组的整笔收益当段内利润；跨年按损益发生年、除各年年初权益。报告同R029并保留共同28段逐层表、匹配度分项、认票、偏好、发生率、月度、集中度和三档结果。

本轮两年均是探索；2024反向拟合不能称当时可部署。不拉数据、不碰2026、不改IE47/v4或旧账、不删除文件，不push或开PR；指纹问题中止重开最多2次，磁盘<2GiB、需要新数据或无法因果计算即停。全部单进程、单线程、MemoryMax=850M。无候选转正即停检查点，不自动续轮。
''')
    (R.OUT / 'WHY_CN.md').write_text('''# R031 设计理由

第1段4277035已先提交，查实了遗漏偏好维度。前收20日回撤/ADR两折本人平均log似然高于c约0.394，原H4两年都没选它；曲线中段偏好不能用“越强越好”概括。收盘位置为排除深度家族后两年log差较小值最大的另一原始量。二者均是同收可知的原始日K量，不读交易标签，不需观察池。

本轮在H4固定似然与执行上，仅加入这两条本人/市场频率曲线。D1/D2拆分软加分和中性点硬筛，C1单测收盘位置，DC联动；四个候选均在运行前固定，不按收益选档位。

## 与既有失败机制的差别

与R028不同的是补入已诊断的遗漏维度，而非用本人相对整个市场的TV重新选7维；与R029不同的是保持1R执行，只修点名。

诊断并没证明赢家的似然都高于亏损，前收深度也会挡住部分原赢家；因此不能把描述性区分直接称收益优势。v5仍是完整接受基准，H4只作机制参照；任何多吃段的收益代价都如实报告。2024反向拟合只作迁移诊断，选择年已反复使用，不是独立样本外。2026不读，未达标不跑G1，无转正停检查点。
''')
    (R.OUT / 'RESUME_CN.md').write_text('''A：v5仍26→11→9→7→4，最大损失点名；新增前收深度/当收位置直接改横截面，不期待执行补上游。
B：H4/L2.8只有45.80分、低于v5的57.57；任务要求补偏好时同时保留收益目标、段内利润和三档可信性。
C：全部1179多头的138视图表明深度两折log差均约0.394；拉伸方向翻转、后排和E8不足以统一解释亏损。
D：task-r031-lookalikes.md授权先诊断后≤5候选，4277035已提交；四候选数值取本人/市场频率比、等权1和中性比1。
E：维持H4的K5/同收/1R执行，仅新增两条查实曲线；不建观察池、不改冻结IE47、v4、名额、反馈或离场。
F：段内外两口径和净R独立核对，全部输入摘要未变；无2026行情、新数据，公开样本小且偏赢单。
G：新时点与配置测试通过；850MiB、单进程和单线程，未达标不跑独立G1，无转正停检查点，不自动加轮。
''')
    print('Four candidates frozen before account replay', flush=True)


if __name__ == '__main__':
    main()
