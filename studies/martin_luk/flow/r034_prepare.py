"""Freeze five R034 execution hypotheses after diagnosis commit 41cf3fc."""
from copy import deepcopy

from studies.martin_luk.flow import r034_diagnose as D

OUT=D.FLOW/'rounds/R034_EXEC'


def main():
    OUT.mkdir(exist_ok=True)
    plan=deepcopy(D.R.P.read(D.FLOW/'rounds/R033/plan.json'))
    options={'T':dict(trail_confirm_days=2),
             'W':dict(winner_target_weight=.30),
             'L':dict(winner_margin=True),
             'WL':dict(winner_target_weight=.30,winner_margin=True),
             'TWL':dict(trail_confirm_days=2,winner_target_weight=.30,winner_margin=True)}
    plan['candidates']={n:dict(selection=dict(likelihood='L4'),trade=dict(probe_hard_mult=1,**v))
                        for n,v in options.items()}
    plan.update(mechanism=['winner_equity_target','unconfirmed_trial_headroom','two_close_trail'],
        quotes=['RULES_CN第16行分批及均线离场；第17行单票25–30%、0.5%风险、最大280%及新仓顺利才加；用户R034授权先诊断后修中间层。'],
        upper_bound=dict(value=26,how='R034_DIAG提交41cf3fc：H4直接喂买入日L1/L2.8吃到13/15，首及时信号9/9；原v5 O5核对8/28。7段仓位不足/达标晚、3段EMA/放量早退、1段再买晚，不预设下游必能救回。'),
        needs_code=True,selection_only=True,diagnostic_candidates=[],
        code_paths=['studies/martin_luk/wf05_engine.py','studies/martin_luk/rflow_evaluator.py'],
        timing_tests=['studies/martin_luk/tests/test_r34_winner_margin.py','studies/martin_luk/tests/test_r33_coverage.py'],
        current_max_loss_layer='点名')
    plan['layer_targets']={n:dict(layer='持有' if n=='T' else '仓位',
        off_target_reason='用户R034明确授权中间层：并集及时信号增加但capture下降，O5未解决入场/仓位/持有；先修诊断确认的执行约束。') for n in options}
    plan['overview_targets']={n:dict(issue='B-return-2025',metric='B:段内赢家实际仓位及收益/有效覆盖',
        expected='H4原7/28吃到及45.80分，争取吃到至少8/28且验收分≥59.57；L1/L2/L2.8相对v5都增分') for n in options}
    plan['rule_sources']={}
    for n,values in options.items():
        sources={'selection.likelihood':dict(common_practice='R028固定7维十档K5，不改曲线、触发或选择；本轮仅测试执行。'),
                 'trade.probe_hard_mult':dict(quote_line=15)}
        for key in values:
            sources['trade.'+key]=(dict(common_practice='常见的连续两次收盘跌破均线才确认离场；固定2，不按收益搜索；保持原均线与分批。')
                if key=='trail_confirm_days' else dict(quote_line=17))
        plan['rule_sources'][n]=sources
    bases=['33笔日级公开买入与共同28段固定；先知段表仅诊断，不进入策略。',
        '固定H4交叉拟合7维十档K5，不增加因子、条件或按票规则。',
        '2024反向拟合仅迁移诊断，2025用2024；两年均已重复使用，非样本外。',
        '基本全集、K5、原IE47池宽/E8与多空供给都不改；P25每日中位22/7，不能当稳定缩量。',
        '首仓1R硬保护，T仅两收确认EMA退出；W仅完成盈利收盘后加仓并抬高次日有效止损。',
        '确认仓目标30%权益；首仓试单独占最多1倍未确认仓敞口，全部仓位仍受本档上限与费用限制。',
        '752日×3433固定副本及R028只读特征摘要；没有新数据或2026读取。',
        '没有日内/催化/时点行业信息，仍只用既有日K。',
        '三档匹配度、收益分项、时点、集中度、段内外、亏损R及资本批次并列；先知每候选同样核对。']
    plan['context_factors']={f'F{i}':dict(decision='证据不足' if i==7 else '本轮使用',basis=b) for i,b in enumerate(bases)}
    D.R.write(OUT/'draft-plan.json',plan)
    (OUT/'PLAN_CN.md').write_text('''# R034 第2段预登记

第1段先提交41cf3fc。本轮底座H4；B在L1丢赢家，原生选股+H4执行虽56.78分却仅吃到4段，H4有13个及时信号与7段实际吃到，喂买入日后15段优于v5的14段；分数仍对照v5/L2.8=57.57，80分成功，不能以诊断替换验收。

| 候选 | 修正 |
|---|---|
| T | 原EMA收盘退出改连续2次收盘确认 |
| W | 盈利确认/原后续加仓信号，目标单票30%，用抬高的整笔预算止损控制风险 |
| L | 新开试仓余额只计未确认仓，额外总容量承接已确认仓；总敞口不超过档位 |
| WL | W+L |
| TWL | T+W+L |

W在原有确认条件（首仓后、收盘高于首仓价）和原后续proof_a信号上额外要求该笔加仓前累计净现金流+市值−卖出费为正。将确认4×K2/后续1×K2目标替换为30%当时权益；最多一次后续加仓、不得同日后续加仓、名额与全部单票上限保持原样。股数受30%费用修正与本档总敞口限制；整笔预算仍为首仓2×请求风险（含E8/B2/阶段），不把风险按杠杆档乘倍。加仓前依据累计现金流、股数与卖出费求保留该预算的止损，再取原止损与原管理线的最大值，不降低止损；不再用原固定结构线先限掉目标股数。成功后该线上收盘与次日开盘/盘中都有效，不能倒用本日低点，跳空仍可能超预算。W未改变首仓大小、分批比例与日K信息边界，也不强行补到25%的下限。

L与R033 P区别：新开可用额=min(本档总敞口余量，1倍权益−未确认仓敞口)，各自计入买入/卖出费用；已确认仓不占试仓余额，但仍占总敞口。未确认空仓也占试仓余额，额外容量不供未浮盈加仓；盈利确认/加仓前判定与R033相同。这个资格不是规定必须借满2.8倍，也不使L1的结果改变。保持保证金、融资、反馈、总11只、每天4笔、30%单票等原边界。

T只用常见两日确认，不换EMA长度、不删原高位放量退出、不删3R/5R分批。诊断去trim后那4段仍不达标，因此不登记削减分批候选。CRCL/PL首仓止损未再买确有发生，但主类峰仓<10%；本轮先修七段仓位损失，不增加单票补买。P25资格全年中位22/7只，2024大幅宽于K5，故不作为缩量候选；已测分布照实保留。

五项及顺序固定，不按结果替换底座或参数。全都固定原K5与曲线（2024反向拟合只是迁移诊断）；不改IE47、v4、历史账。stop_sizing_1r在H4硬保护1倍时冗余，不再显式增加该叶。消融由原流程生成、不得参与五候选择；credibility_checks=["positive_all_profiles","positive_without_top1"]。验收相对v5至少+2分且每年不亏、至少52笔、已平胜率≤35%，随后才核对可信性与独立G1；未达标不跑G1。selection_only=true，2026不读，不自动晋升完整版本。

每候选另做先知a/b中间层（两档）：只诊断，不作选股或接受依据。报告同R033三档成绩、时点与实际资本流向；所有代码、数据与名单截断核对在正式预登记前完成默认关重放，在运行后核对实际候选两截断与完整期。单进程单线程850MiB；需新数据、磁盘<2GiB或无法因果计算即停。指纹中止重开≤2；不删除历史，无转正停检查点，不push、不PR。
''')
    (OUT/'WHY_CN.md').write_text('''# R034 设计理由

41cf3fc已提交的只读中间层定位7段仓位损失、3段提前卖和1段再买晚。H4原账户赢家SMR/BBAI/UPST的峰仓约15%/4%/12%，目标股数、整笔预算及后续次数先约束，不是总敞口。W直接用原话30%权益目标与预算止损联动，避免只扩额度却没有可买股数；L只修P的全部总敞口占试仓余额，单项用于识别该改动是否本身有益。WL检验能否让额外额度流向已确认赢家，TWL再与两日EMA确认联动，参数均在候选收益前固定。

这不是B的“原固定股数+实际首仓1R线”：W把目标改为权益30%、预算保留原2×请求风险、并要求净浮盈，可能因更紧保护再被洗出，因此亏损R与大赢家完整并集必须同时报告。T不将EMA9改成新的长周期，也不为TEM/FUTU设例外。H4选择有整体代价：在L2.8低于原生+H4和v5，最终三档验收仍以v5为基准，不预称更好。
''')
    (OUT/'RESUME_CN.md').write_text('''A：v5冻结逐层26→11→9→7→4；用户R034将方向明确转到中间层，H4喂买入日15/28、首及时信号9/28，保持原点名不再扩大名单。
B：v5/L2.8=57.57、80成功不变，H4=45.80、B=49.38、原生+H4=56.78均独立比较；不以行为增益掩盖收益退步。
C：a+H4的11漏段中7个仓位、3个早退、1个再买晚；实际赢家SMR/BBAI/UPST受目标/预算/次数约束，优先修目标及未确认仓资金形态。
D：诊断41cf3fc已先提交；固定T/W/L/WL/TWL共5候选，原话或常见值，K5及交叉拟合完全不变，不按收益搜参数。
E：W以30%权益目标与预算保护联动，L将赢家从试仓余额剥离，WL/TWL至少一项执行与杠杆联动；不重试让位、不删分批、不做单票再买例外。
F：21项选择期输入及R028特征只读；默认关v5/H4完整重放，再验候选真实前缀、L1不变与风险/资本流水；未达标不G1、不2026。
G：单进程850MiB、先查内存磁盘，需新数据/磁盘<2GiB/不能因果计算即停；每段提交、不删除旧文件、不push或PR，无转正停检查点。
''')


if __name__=='__main__':
    main()
