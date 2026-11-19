# TS1 · 试仓两段式保护预登记

| 档案机制 | 环节 | 状态 | 出处 |
| --- | --- | --- | --- |
| stop | stop | active | quote |
| trail_9ema | exit | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| max_positions | sizing | active | quote,user_directive |
| daily_open_cap | sizing | active | aggregate,user_directive |
| close_fill_proxy | execution | active | exec_assumption |
| slot_priority_rotation | sizing | exploration | — |

Martin 提到用短周期当日或前一根低点止损、仓位顺利才放大。EX15 的公开段样本给出约两日的证实滞后中位数。直接使用入场日低点，以及 5 日、0.5 ADR 和 1.5 ADR，都是任务书指定的日 K 探索值。[用户原话](/opt/opend-us-options/docs/USER_VIEWS_CN.md) · [档案](../../../notes/TRADER_PROFILE.json) · [EX15](/root/replication-jobs/ex15/measurement.json) · [任务书](/root/replication-jobs/task-ts1-two-stage.md)

唯一假设是试仓期用窄日 K 证伪、证实后切回 X3，可以把平均亏损从约 −10% 压到 −4% 至 −6%，降低同时持仓均值，并维持 v4 和两年收益。LK2 硬压名额的结果、CAL7／CAL8 的约 1.3 日未晋级试仓、EX1 对 1 ADR 限宽的检验是不同的处理。TS1 保留 G1 入场与 1.5% 试仓、选股与再试供单、共享名额、空头和费用。[LK2](/root/replication-jobs/lk2/REPORT_CN.md) · [CAL7](/root/replication-jobs/owner-l0/cal7/REPORT_CN.md) · [CAL8](/root/replication-jobs/owner-l0/cal8/REPORT_CN.md) · [EX1](/root/replication-jobs/ex1/REPORT_CN.md) · [G1](/root/replication-jobs/kn4/REPORT_CN.md)

| 方案 | 未证实保护 | 证实与加仓 |
| --- | --- | --- |
| G1 | X3 | A1 |
| TS-a | 收盘严格跌破入场日低点，或五日内从未收高于首仓成本加 0.5 ADR | A1 |
| TS-b | 同 TS-a | 两级收盘分别达到首仓成本加 0.5、1.5 ADR，且严格高于 9EMA，次开尝试加到 15%、30% |
| TS-c | X3，另沿 RT1 T5 在第 5 日收盘未见 A1 证实时清仓 | A1 |

入场日是第 1 日。ADR 用入场前一完整交易日的冻结 ADR20 百分比乘首仓成交价，为整笔的固定金额。成本为首仓成交价。缺有效 ADR 无法满足 ADR 进展证据，五日到期照走。缺收盘不算出现进展，评价窗口按市场交易日推进。新退出在信号后的首个可成交开盘执行。低点证伪优先，合格加仓证实随后，到期判断最后。首次合格收盘即证实，其后收盘用 X3，即使次开加仓被资金、开盘价或风险拦截。X3 的 1R 抬线、2R 切 21EMA、风险、原成本保护和分批沿用 G1。TS-a／b 在试仓期以入场低点执行，X3 账面状态照常演进，供证实后恢复和加仓定仓使用。TS-b 的 0.5 ADR 平价在站上 9EMA 时可证实，未站上时不构成时间条件要求的严格超越。TS-a／b 的开盘再试单仍须通过 G1 事前结构价准入，成交后用入场日低点，取消旧保护价的入场日盘中触发。TS-c 保留 RT1 的 A1 时间判定及缺开等待期间可被证实撤销的语义，和 TS-a／b 的 0.5 ADR 时间判定存在差异。

主尺为 2024–25 合并拟合，全池 3,433 只。两档 L2.8／L1 各用冻结的 11 个相同掩码种子。L0 按 LK2 的 T15n 公开提示供单，N1 按 LK2 的 G1 供单限制在事后 26 只票，两档各种子 0，均为不可比诊断。仅使用截至 2025-12-31 的缓存和既有暖机。全池逐种子核对两年均不亏、各年胜率 ≤35%、每年首开 ≥52、同时持仓 ≤15。另核对 G1 每日首开上限 6 及主动单票 30% 控制，价格漂移单列。

评分、指标差走 `contract.compare`。样本内方向以两档各自的 11 种子均值判断，平均亏落在 −4% 至 −6%、同时持仓均值下降、v4 和两年收益均值不低于 G1、四条硬线均满足，才完整支持假设。绝对分差低于 3 分沿既有口径标为噪声内。神似标尺与 v4 并列，胜率分单列。报告钱在他段上的比例、吃到半段数、试仓从入场至证实或退出的交易日差，单列期末删失。赢家峰值仓位取已平净赢多头逐笔最高收盘权重的中位数，另报最高主动仓位。

时间证伪后走势用实际卖出开盘作分母，列 T+1／5／10 收盘收益、上涨比例与缺价数。公开段损失计同票低点证伪在段峰前出局，在段内已持仓且峰日前无再次入场或其他在仓覆盖的段，附逐种子段标识及 G1 半段对照。自审从全池种子 0 的真实账本按日期和代码确定性抽样，覆盖低点和时间证伪，证实组须加仓、闭合净赢且加仓后至少持有五个交易日。运行单进程，CPU 1、80% 配额、内存硬限 850 MiB。
