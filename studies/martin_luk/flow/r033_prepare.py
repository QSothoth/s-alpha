"""Freeze five R033 hypotheses after the committed read-only diagnostic."""
from copy import deepcopy

from studies.martin_luk.flow import r033_diagnose as D

OUT = D.FLOW / 'rounds/R033_COVERAGE'


def main():
    OUT.mkdir(exist_ok=True)
    plan = deepcopy(D.R.P.read(D.FLOW / 'rounds/R032/plan.json'))
    h4 = deepcopy(plan['candidates']['B'])
    h4['trade'].pop('added_risk_1r')
    plan['candidates'] = {}
    for name, mode, leverage in [('U', 'R33U', False), ('M', 'R33M', False), ('P', 'L4', True),
                                  ('UP', 'R33U', True), ('UMP', 'R33UM', True)]:
        change = deepcopy(h4)
        change['selection']['likelihood'] = mode
        if leverage:
            change['trade']['winner_only_leverage'] = True
        plan['candidates'][name] = change
    plan.update(mechanism=['native_likelihood_union', 'finite_nomination_memory', 'winner_only_leverage'],
        quotes=['RULES_CN第9–11行三个扫描及分层观察名单；第17行每笔0.5%、最多280%、新仓顺利才继续加。用户R033任务授权在只读诊断后做覆盖与杠杆联动。'],
        upper_bound=dict(value=26, how='日K上限26/28，既有v5/H4第一笔及时信号并集17/28，观察记忆另可及时触发RIVN；实际成交仍共享11名额与每日4笔。'),
        needs_code=True, selection_only=True, diagnostic_candidates=[],
        code_paths=['studies/martin_luk/rflow_coverage.py', 'studies/martin_luk/wf05_engine.py',
                    'studies/martin_luk/rflow_evaluator.py', 'studies/martin_luk/rflow_g1.py',
                    'studies/trader_replication/rflow/g1_martin.py'],
        timing_tests=['studies/martin_luk/tests/test_r33_coverage.py', 'studies/martin_luk/tests/test_r28_likelihood.py'],
        current_max_loss_layer='点名')
    plan['layer_targets'] = {n: dict(layer='仓位', off_target_reason='诊断查实新增容量主要用于首仓，单独隔离杠杆去向；UP/UMP同时修点名。')
                             if n == 'P' else dict(layer='点名') for n in plan['candidates']}
    plan['overview_targets'] = {n: dict(issue='B-return-2025' if n == 'P' else 'A-signal-2025',
        metric='B:盈利仓加仓与收益' if n == 'P' else 'A:及时信号、成交和有效覆盖',
        expected='对照H4的13/28及时信号与7/28吃到，争取新增至少1段；三档相对v5增分且L2.8至少59.57分') for n in plan['candidates']}
    plan['rule_sources'] = {}
    for name, change in plan['candidates'].items():
        plan['rule_sources'][name] = {
            'selection.likelihood': dict(common_practice='固定R028交叉拟合7维十档K5；R033诊断提交bcd45b4后按原生信号并集或前10日曾进K5的日K观察条件扩展，参数不按收益选。'),
            'trade.stop_sizing_1r': dict(quote_line=17), 'trade.probe_hard_mult': dict(quote_line=15)}
        if change['trade'].get('winner_only_leverage'):
            plan['rule_sources'][name]['trade.winner_only_leverage'] = dict(quote_line=17)
    bases = ['33笔日级公开样本及28段分母固定；不读股票名/日期标签作为策略条件。',
        '七维频率比、分档、K5完全固定；并集及观察记忆来自逐段时点诊断，不用全样本/本年曲线交易。',
        '2024反向拟合仅迁移诊断，2025用2024，已反复研究，不是样本外。',
        '三路均沿用R028基本可交易资格，新增名额共享，无名单特例；E8保留原IE47池宽。',
        '同收可知的触发与成交、H4的1R定仓和未确认保护；不用B的加仓整体1R线。',
        'P限制新开仓总敞口余量为L1，额外总敞口只给加仓前净浮盈仓；确认目标、股数预算、上限、退出与反馈固定。',
        '复用摘要核对的752日×3433面板与因果特征；不拉新数据，2026不读。',
        '没有新增催化/题材信息，三个扫描只用已有日K代理。',
        '三档、分年分项、段内外、R亏损分布、大赢家并集、集中度和去最大增量并列，不能以多段抵消收益下降。']
    plan['context_factors'] = {f'F{i}': dict(decision='证据不足' if i == 7 else '本轮使用', basis=b) for i, b in enumerate(bases)}
    D.R.write(OUT / 'draft-plan.json', plan)
    (OUT / 'PLAN_CN.md').write_text('''# R033 第2段固定预登记

第1段已提交bcd45b4。底座H4：B在L1由6降4段且更早洗出ASTS等赢家，不能把B验收档分数较高当作全面优于H4。v5仍为接受基准，H4/B均为报告参照。

| 候选 | 点名增量 | 杠杆增量 |
|---|---|---|
| U | 冻结v5原生触发与H4 K5当日并集 | 原H4 |
| M | 前10日曾进H4 K5，当日回调收复或收盘越前高；保留当日K5 | 原H4 |
| P | 原H4 | 新开仅L1容量，额外容量只给加仓前净浮盈仓 |
| UP | U | P |
| UMP | U+M | P |

U日内优先顺序固定为原生触发的原顺序→H4原K5顺序→观察记忆代码序；同票同日去重。三路均按同收成交及相同E6c日低/ADR止损，基本资格保持R028；所有新开共享原每日4笔、总11名额及30%单票上限，不扩大每路独立名额。原生支路只复用冻结v5触发，不重拟合IE47。M严格只看之前10个交易日的**原始H4** K5（不让观察名单自我续期），条件为EMA9>EMA21、低点触EMA9且阳线收复，或收盘越前日高；N5与N10只读命中已在第1段同时报告，选常见10日是保留RIVN既有及时机会，不按账户收益搜索。

P的“按L1定仓”限定为：新开仓仍按实际1R止损和原0.5%基准风险×E8/B2/阶段公式，**不把风险按杠杆档乘倍**，总敞口余量及买入费计算上限为1倍；不是锁定与另一账户完全相同的股数/金额。风险反馈不改，可能请求超过0.5%，原话与实现差异继续明确报告。确认/后续加仓若当时该笔累计现金流+剩余股数×成交价×(1−卖出费)>0，可使用本档总容量；否则最多L1容量。确认股数4×K2、后续1×K2、次数、30%上限和原整笔风险预算仍固定，不为用满280%强行加仓。新开容量限制也作用于空头，避免额外额度流入新的空仓；空头信号及持有规则不改。L1此开关应完整无效，须真实账户核对。

原始七维、曲线、平滑、交叉拟合及K5固定。L1/L2/L2.8都报告；新增开关默认关。接受调用冻结v4，至少较v5高2分、每年不亏、每年至少52笔、总已平胜率≤35%，credibility_checks=["positive_all_profiles","positive_without_top1"]。未达到者不跑独立G1，只有可接受者才跑；selection_only=true，不读2026、不自动晋升完整版本。

逐叶消融由原流程生成，不参与五候选排序。只保留这五项；不得按结果换底座、曲线、N、顺序、风险或止损。无候选转正则停检查点。指纹中止重开最多2次；磁盘<2GiB、需新数据或无法因果计算即停。不删旧文件，不push，不开PR。
''')
    (OUT / 'WHY_CN.md').write_text('''# R033 设计理由

第1段bcd45b4逐日证据显示，原生独有SOFI/SOUN/QUBT/FUTU，似然独有6段，并集17/28。先用未改变的触发支路补盲，比按这些票逐个拟合缺维更直接；最终仍由共享名额和账户检验。10日记忆只补有限机会，M独立列出代价，不把一个RIVN命中预设成收益优势。SMR首信号后回落再次及时，不能把它当从未被似然看见。

H4/B新增平均敞口偏首仓，v5盈利加仓和持有老赢家才是主要放大来源；P只改资金资格，不改变反馈、止损、加仓目标或离场。R030_SCALE并未实际运行过这一分配形态。UP/UMP至少两项覆盖与杠杆联动，单项U/M/P用于识别代价。底座H4在L1明显优于B，仍保留B逐档对照。

原生优先于无触发的似然提名是确认信息顺序选择，不是收益排序；记忆名单最后、代码升序，取消额外优化自由度。没有新题材标签，不用分钟数据，不改冻结IE47或v4。
''')
    (OUT / 'RESUME_CN.md').write_text('''A：v5仍26→11→9→7→4、最大损失点名；H4的26→13→10→9→7，并集信号上限17段，先补互补触发。
B：B验收档49.38低于v5的57.57，收益贡献差−13.70分，盈亏比补+4.53；按整体目标比较，80分成功线固定。
C：B的L1加仓保护洗出7笔原≥10R赢家，ASTS段捕获由1降0.162；H4保留较好的L1行为，不根据验收档单指标换底座。
D：用户R033任务授权只读提交后≤5候选；诊断bcd45b4已提交，固定U/M/P/UP/UMP，不按收益选参数。
E：P单独瞄准已查实资金去向，UP/UMP与点名联动；M仅有限记忆，不许扩散自我续期，所有名额共享。
F：21项输入与R028特征只读核对；三曲线仅诊断，实际候选只用原交叉拟合；不拉新数据、不碰2026。
G：单进程单线程850MiB，先测默认关闭与L1不变，再登记和运行；未达标不跑G1，无转正停检查点，不自动续轮。
''')


if __name__ == '__main__':
    main()
