# EX15 · 两头测量预登记

| 档案机制 | 环节 | 状态 | 证据类型 |
| --- | --- | --- | --- |
| pool_liquidity | pool | active | quote |
| scans | ranking | active | quote |
| watchlist_tiers | selection | active | quote |
| setups | entry | active | ledger_stat,quote |
| entry_trigger | entry | active | quote |
| stop | stop | active | quote |
| partial_exits | exit | active | quote |
| trail_9ema | exit | active | quote |
| early_exit_ex14 | exit | exploration | exec_assumption |
| climax_sell | exit | active | quote |
| climax_maturity | exit | exploration | - |
| risk_budget | sizing | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| proof_stage2_ema21 | add | exploration | exec_assumption |
| proof_gate_ex15 | add | exploration | exec_assumption |
| single_cap | sizing | active | quote,user_directive |
| gross_cap | sizing | active | quote |
| max_positions | sizing | active | quote,user_directive |
| daily_open_cap | sizing | active | aggregate,user_directive |
| regime_feedback | regime | active | quote |
| short_first_rally | short | active | quote |
| close_fill_proxy | execution | active | exec_assumption |
| same_bar_stop | execution | active | exec_assumption |
| slot_priority_rotation | sizing | exploration | - |
| winner_yield | sizing | retired | - |

## 假设与固定输入

R05 按 0.5% 含费风险定首仓、单票上限 30%，关闭 2% 试仓风险池。P2 在历史账户中同时提前证实并将初次目标提高到 30%，在 R05 上两年平均亏损 5.11%。本轮假设是适度提前首次证实，可以更早参与公开上涨，同时把全池的五日清出率控制在 A1 水平。Martin 的原话是新仓顺利才继续加，阈值与个股阶段是日 K 执行假设。 [EX10b](../EX10b/REPORT_CN.md) · [EX13](../EX13/REPORT_CN.md) · [Martin 原话](../../../notes/RULES_CN.md)

沿 EX10b 冻结的 R05 逐笔账、EX7 个股 JS1 公式及 2024–25 选择期。L0 和全池的首轮测量均用 L2.8 种子 0。全池为 DK2-a 的 3,433 只冻结正股，2026-10 名册可能缺少选择期退市股。公开段使用 ORC1 既有 28 段，含 AMC 和 GME。阶段公式逐票计算，使用证实当晚已完成的日 K。 [EX7](../EX7/REPORT_CN.md)

## 第一步只读测量

| 定义 | 首次证实的完成收盘 |
| --- | --- |
| A1 | 收盘 ≥首仓价 + 1R 且严格高于 EMA9 |
| F1 | 收盘 ≥首仓价 + 0.5R 且严格高于 EMA9 |
| P2 | 收盘严格高于首仓价 |
| P3 | 收盘严格高于首仓价且严格高于 EMA9 |

1R 等于首仓成交价减初始结构止损。每个定义同时检查固定的 JS1 附加条件，三态沿 EX7 的 ±0.5 分界，放行中性和多头，空头及缺值等待后续收盘。三态诊断分别报 0／1／2 与缺值的活仓、清出计数。所有定义以该笔 R05 持仓实际进入收盘管理且当晚未触发清仓的首日为扫描起点；先判断退出再判断证实。初次收盘成交时收盘等于首仓价，次开再试可在开仓当天收盘证实。

公开段各自固定为 R05 L0 该票段首至峰日内的首笔实际多头试仓，后续再试单不替换这笔。逐段报入场至证实的交易日数、证实日期和当时已走比例 ln(证实收盘／段首前收) ÷ ln(峰值收盘／段首前收)，保留负值。证实最晚到峰日。无首仓保留在 28 段分母，排序对各规则采用相同的段长加一。已有首仓而无证实，排序记为入场到峰日交易日数加一。用全 28 段的平均延迟排序，同时报有证实段的中位天数与中位已走比例。

全池纳入 R05 实际成交的所有多头首仓，含再试。每笔每定义取首个证实日。五日清出为证实后第 1–5 个交易日内实际全平，部分减仓和期末估值排除。提前清仓已知结局，期末不足五日且仍持仓的证实事件从五日分母剔除并列数。+2R 取证实后到原账全平前仍持仓的收盘，期末持仓观察至 2025-12-31 并另列计数；当天已经 +2R 单列。证实、五日清出、+2R 使用冻结成交路径，反映 R05 条件下的观察性结果。

筛选线为不带阶段 A1 的精确五日清出率。候选必须同时满足清出率不高于 A1，且 28 段平均延迟严格低于 A1。合格候选按平均延迟、较多证实段、优先无阶段、A1／F1／P2／P3 的固定顺序取唯一一组。没有合格候选就停在第 1 步，保留 R05。全池逐日自审在选中组合上取五日清出与存活各 5 笔，按证实日、完整代码、开仓日排序取各组最前 5 笔。若无候选则用 A1。报告从入场逐日列到清出或证实后第 5 日。

## 第二步账户假设

测量后另提交选择凭据，再启动账户。只在 R05 上测试所选证实定义，可用同定义有无阶段作消融，最多两个候选。首次加仓仍尝试到 15%，第二次仍按 R05 的 +2R 和 EMA9 加到 30%。整笔 1% 含费风险、加仓保护冻结及次开尝试沿 R05。阶段只用于首次加仓。P2／P3 作为首次证实价格条件，账户保留 R05 的分两级加仓机制；这样可测条件本身的作用。开盘未成交沿 R05 允许以后重申。

L0 两档仅种子 0，带票名和日期提示的结果为不可比诊断，只列契约返回的两侧原值。要判前进，两档方向同时向上，绝对读数差不足 3 分写“噪声内”。全池每档 11 种子与 EX10b 已保存的同档 R05 配对，全部调用 `contract.compare` 并保存逐对结果。报告 v4、两年复合收益、最大回撤、分年胜率项和捕获，种子等权，配对差报样本标准误。任何全池杠杆档的 11 种子平均两年亏损直接判该取值不可用，同时列亏损种子数。全部使用选择期，L0 和全池种子 0 并列。

运行用 CPU 1、外层 80%、单进程、数值库单线程，内存上限 850 MiB。冻结行情只读。
