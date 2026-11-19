# AD1 · 偏好概率门控快加仓预登记

| 机制 | 环节 | 档案状态 | 出处 |
| --- | --- | --- | --- |
| watchlist_tiers | selection | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| single_cap | sizing | active | quote,user_directive |
| gross_cap | sizing | active | quote |
| max_positions | sizing | active | quote,user_directive |
| daily_open_cap | sizing | active | aggregate,user_directive |
| regime_feedback | regime | active | quote |
| close_fill_proxy | execution | active | exec_assumption |
| same_bar_stop | execution | active | exec_assumption |

快加仓门控属于探索机制。偏好定义来自 CY1 LOG+，首个盈利收盘的次开执行来自 EX12 P2。门控阈值和单次直接尝试到 30% 都是本轮假设。DD1 与 NX1 发现已有试仓迟迟没加大，EX7 的入场偏好区分度提供了测试依据。

[任务书](/root/replication-jobs/task-ad1-pref-add.md) · [CY1](../CY1/REPORT_CN.md) · [EX12](../EX12/REPORT_CN.md) · [DD1](/root/replication-jobs/dd1/REPORT_CN.md) · [NX1](../NX1/REPORT_CN.md)

1. 只测一个假设。对符合其选股偏好的试仓提早加仓，可以维持公开主升段的收益，同时使全池两年不亏。底座 T15n 固定 1.5% 试仓、无试仓风险池、A1 分两级加仓、X3 离场。CY1 跨年下 T15n 双档 22 个账户均盈利，U1 两档分别有 5、3 个亏损种子。全池入场和供单沿 T15n 的 DK2-a。
2. 每个持仓仅在首个可检查且收盘严格高于试仓成交价的收盘判一次门控，前夜是该收盘日前一交易日。CY1 行号对应决策日，已使用前夜特征。A-p50 和 A-p20 只用对应训练年所有 CY1 可评分股日，按原容量阈值算法锁定前 50% 或 20% 的概率切点，评估用固定切点和严格大于判断。A-list 读当晚原 CY1 K10（其行与收盘证实日相同）。概率缺失或首个盈利收盘未获门控则沿 A1，后续不重判。
3. 放行后复用 EX12 的 P2 一次尝试语义，次开尝试至 30%，保持 1% 含费风险、原保护与敞口约束。快加仓尝试后该持仓结束加仓路径。A1 路径沿原先 1R/2R、9EMA 和 15%/30% 目标；两条路径沿同一排序、成交和离场规则。逐笔核查门控、首个盈利收盘、次开、保护、含费风险和实际投入。
4. 全池用 CY1 原 3,433 只和 11 个同种子股日掩码，两档每年空仓重启，按 CY1 拼接净值、连续高水位算回撤、两年 v4 等权。L0 和 N1 沿 KN2 连续账户，种子 0 两档，门控每年换用另一年 CY1 模型。2025→2024 的反向折、两年合计、L0 和 N1 按比较契约显示诊断原值。2024→2025 全池报告配对差、标准误和正差种子，小于 3 分列噪声内。
5. 任何全池种子两年净亏即判该取值不可用。胜率按开仓年的已平交易 ≤35%，每年首开 ≥52，同持 ≤15，每日首开 ≤6，主动投入单票 ≤30%。方向同时看两档全池和 L0 的段内损益、资金占比、半段与回撤。可转正的分数证据需要前向折两档配对均差均 ≥3 且 >2SE，同时全池两档守硬线及回撤不深于 T15n。本轮两折已用于研究，最终前向记录另计。
6. 全池半段按 CY1 的 27 个年内完成段，另列 28 段中达到 10% 的段数，跨年 SOFI 达标在两折间取并集。L0/N1 用连续账户的 28 段。快加仓后 5 日清出按实际快加仓批次统计，实际全清且距加仓 0–5 个交易日入分子，期末估值不作清仓。距评估边界不足五日且未清出的批次单列。自审优先全池种子 0，按杠杆、种子、年份、成交日、代码及候选固定顺序，首取五笔 5 日存活和五笔 5 日清出，同一股日持仓事件只抽一次。
7. 范围限冻结 2024–25 日 K 和历史暖机。以 CY1 冻结系数重算概率，训练秩摘要和评估/训练 K10、K20 逐日核验。资源约束 CPU1、80%、单进程、850 MiB。复算各阶段串行。
