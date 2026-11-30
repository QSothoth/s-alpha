"""Freeze four hypotheses after committed source diagnosis 7019b31."""
from copy import deepcopy

from studies.martin_luk.flow import r035_diagnose as D

OUT=D.FLOW/'rounds/R035_EXEC'


def main():
    OUT.mkdir(exist_ok=True)
    plan=deepcopy(D.R.P.read(D.FLOW/'rounds/R034/plan.json'))
    modes={'S':'R35S','R':'R35R','M':'R35M','SRM':'R35SRM'}
    plan['candidates']={n:dict(selection=dict(likelihood=m),trade=dict(probe_hard_mult=1)) for n,m in modes.items()}
    plan['preference_likelihood']['entry_p50']={y:s['training_p50'] for y,s in
        D.R.P.read(D.FLOW/'rounds/R034_DIAG/supply.json')['folds'].items()}
    plan.update(mechanism=['likelihood_information','native_trigger_sizing','breakout_memory10'],
        quotes=['RULES_CN第10行分层观察名单，第11/14行突破前高，第17行每笔约0.5%及新仓顺利才加；用户R035明确允许似然只作信息、高分首仓风险放大一档和名单等原生触发。'],
        upper_bound=dict(value=26,how='7019b31只读：a+H4/L2.8=62.04分/15段，a+v5=56.02/14段；a有b无的7段无及时信号。N=56.78/4段，执行不恒等但选股仍为v5；真实入场与段外金额决定改善能否兑现。'),
        needs_code=True,selection_only=True,diagnostic_candidates=[],
        code_paths=['studies/martin_luk/rflow_coverage.py','studies/martin_luk/rflow_evaluator.py',
                    'studies/martin_luk/rflow_g1.py','studies/trader_replication/rflow/g1_martin.py'],
        timing_tests=['studies/martin_luk/tests/test_r35_entry_information.py','studies/martin_luk/tests/test_r33_coverage.py'],
        current_max_loss_layer='点名',likelihood_fit='crossfit')
    plan['layer_targets']={n:dict(layer='点名') if n!='R' else dict(layer='仓位',
        off_target_reason='用户R035允许高似然原生触发首仓风险放大；独立于排序与10日等待，避免再用似然同收直买增加段外负票。') for n in modes}
    plan['layer_targets']['S']=dict(layer='名额',off_target_reason='用户R035允许只用似然排序原生触发；信号集合不变，检验名额先后而非宣称新增及时信号。')
    plan['overview_targets']={n:dict(issue='B-return-2025',metric='B:段外净收益及段内真实吃到',
        expected='对N验收档56.78分/4段，目标至少5段且≥59.57分；三档相对v5都正、去最大增量后仍正') for n in modes}
    plan['rule_sources']={n:{'selection.likelihood':dict(common_practice=
        '固定7维十档交叉拟合；只对原生触发排序/以训练折本人P50决定2倍首仓风险；前10日K5仅观察，收盘严格越前高才入场；用户R035给出的形态，不按收益取值。'),
        'trade.probe_hard_mult':dict(quote_line=15)} for n in modes}
    bases=['33笔日级买入偏公开赢家，28段共同分母；先知只诊断。',
        '固定既有趋势/反馈和7维似然，不新拟合或添加择时因子。',
        '2024用2025拟合只是迁移诊断；2025用2024，两年均非样本外。',
        '原生触发不额外加基本资格门槛；记忆支路当日仍用冻结基本资格，E8取原池宽。',
        '首仓/加仓/离场沿用N的H4执行，日K收盘严格越前高，未用分钟先后。',
        '风险档只在原生触发且分数≥训练折本人P50时乘2，确认预算随实际请求风险变化；新名额共享11只/每日4笔。',
        '冻结752日×3433面板及R028只读特征；不拉数据、不读2026；新IPO暖机不豁免。',
        '无新增新闻/题材；相对量和跳空只沿用既有特征，不称财报事实。',
        '报告三档、分年分项、逐层时点、段内外/来源金额、集中度、去最大单笔和先知a/b；只对选择期评测。']
    plan['context_factors']={f'F{i}':dict(decision='证据不足' if i==7 else '本轮使用',basis=b) for i,b in enumerate(bases)}
    D.R.write(OUT/'draft-plan.json',plan)
    (OUT/'PLAN_CN.md').write_text('''# R035 第2段预登记（四候选）

第1段7019b31先提交，独立算术复算一致。a+H4/L2.8=62.04分，a+v5=56.02，所以“二者都低于57.57”条件不成立；保持v4为验收，不将段外指标替换计分。段外净收益及其来源仍是本轮关键诊断。

底座N=原生选股/触发+H4执行，不将N再作为新候选。它并非完整账户恒等v5：亏损平均R显著缩小、三档评分改变；但选股仍是v5，吃到仍4段、2024标另一种策略，所有结论必须保留这个代价。S/R/M/SRM均对v5/H4/N三套基准比较，不把N的56.78当已达标。

| 候选 | 入场来源与顺序 | 风险 |
|---|---|---|
| S | 只保留冻结原生触发，当收7维似然分降序，同分保留原触发顺序 | N原风险 |
| R | 只保留冻结原生触发及原顺序 | 原生触发分数≥拟合折本人P50，首仓请求风险乘2，其余原值 |
| M | 原生触发原顺序，随后前10交易日曾进原始H4 K5、当收严格越前日高的观察票，代码序 | N原风险 |
| SRM | 原生触发+M观察票，合并按当收似然分降序，同分原生顺序后观察代码序 | 只对高分原生触发用R；纯观察票不加倍 |

四个固定假设，无第五项。似然不再独立同日直买；M/SRM当天新进K5不能因为本次提名直接买，历史记忆严格不含当天，不让观察票自我续期。不做R033 M的回调收复直接入场，也不保留K5直买。N=10是常见观察期、沿用已只读测过的期限；K=5与曲线不动。原生支路的成交价、止损、观察元信息原样保留，顺序改动只改变下单先后；观察支路仍用同收E6c日低/ADR止损和当日基本资格。

先知a注入本人买入日后保留该候选后续段内信号，只有该日原本确有高分原生触发时才带入R的风险倍数，不能将假定入场冒充原生触发；b取各候选自身首个及时信号。无及时信号不造b订单，不豁免名额/资金，不在峰日强平。先知不参与候选排序或参数选择。

R/SRM阈值直接取R034已提交供给表：应用2024为7.6550216435，应用2025为9.2542129584；来源为各自训练折本人P50，含等号。乘2取常见风险一档，不按账户收益搜索，也不称“似然高即已确认赢家”。原0.5%风险仍乘既有E8/反馈/阶段，再乘此2倍；可能超过0.5%，实际风险分布必须报告。首仓股数、K2参考股数及整笔2×请求风险预算会一起改变，不能把结果解释成与加仓无关的纯首仓金额效应。

W原七段中UPST/IONQ已被救回、SOUN/AMPX同时丢失；CRCL/PL在首次确认前已止损，LMND是首日未到10%、SMR/BBAI是时点和洗出。没有查实“再加一次就能补齐”的共同残差，故不重复W或放宽次数，不改多头或空头离场。

总敞口按v5下单时限制、收盘允许涨价超过，报告附v5自身峰值。四候选均不启用试仓余额政策；若未来启用，只计未确认仓+当前累计净浮亏确认仓，不能沿用R034历史确认即永久豁免的解释。空头信号/管理参数均冻结；资金竞争改变空头实际成交时单独说明。段内止损含峰日、峰前洗出另列，逐笔自身初始风险归一R，主类互斥另存重叠标记。

联动候选SRM同时改选股/触发范围、排序与首仓风险，其余三项用于辨别机制，不按结果替换底座、N、阈值或倍数。三档v4分/分项、相对v5/H4/N、逐年收益、逐层时点、段内外/来源拆账、另一种策略标签、集中度、去最大单笔、亏损R、≥10R赢家并集、杠杆去向、各候选先知a/b都报告。

接受规则仍为v4相对v5至少+2分、每年不亏、每年至少52笔、已平胜率≤35%，credibility_checks=["positive_all_profiles","positive_without_top1"]；80分才成功。未达标不独立G1，selection_only=true，2026不碰，不自动晋升完整版本。21项冻结输入与特征摘要不变，默认关重放、真实名单/执行前缀与独立数值路径核对完成后交付SELF_REVIEW_CN.md。

单进程单线程MemoryMax=850M；需新数据、磁盘<2GiB、无法因果计算即停。指纹中止重开≤2。每段提交、不删旧文件、不push、不开PR，无转正停检查点。
''')
    (OUT/'WHY_CN.md').write_text('''# R035 设计理由

U验收档似然独立入场两年段外−0.91735初始权益，原生−0.01610、重合−0.46358；似然是最大净负路但2025原生与重合也拖累。似然段外无越前高入场胜率13.7%、平均−0.050R；原生20.1%、+0.490R；不能将这些描述当独立样本或保证过滤后收益会改善。

N执行不恒等v5，2024去最大单笔表现稍好、亏损R缩小，仍是同一个选股前端且2025明显退步；以N作本轮有限执行底座，不声称它更保真。S/R让似然只作信息，M去掉R033 M仍保留的当日K5直买及回调收复直买，SRM联动排序、触发等待与风险。SOUN/QUBT/SOFI的占位中还有大赢家，故不重试卖老赢家让位。

W并非七个残差都未改善，而是救回两段同时丢两段。固定30%目标、预算止损及次数不在本轮重复；候选收益前一次固定四项，不拿先知结果调参数。
''')
    (OUT/'RESUME_CN.md').write_text('''A：v5仍26→11→9→7→4，最大损失点名；7019b31核实七个a吃到b未吃到段均无及时信号。
B：a+H4=62.04高于v5=57.57但低于80；N=56.78、H4=45.80，所有候选保留原基线及三档、段内外金额。
C：U似然独立路验收档段外−0.91735，原生/重合也可亏；N减小亏损R但2025段内收益退步，不称整体最优。
D：用户R035授权诊断先提交后≤5候选，7019b31已提交，固定S/R/M/SRM四项，参数不按收益搜索。
E：似然只作原生触发信息或10日观察，SRM同时联动排序、观察与首仓风险，不再K5直买/让位/重复W。
F：选择期21项及R028只读特征；真实名单与成交前缀、独立算术复算，未达标不G1、不读2026、不拉数据。
G：850MiB单进程，磁盘2GiB止线、不删除、不push/PR，无转正停检查点，不自动续轮。
''')


if __name__=='__main__':
    main()
