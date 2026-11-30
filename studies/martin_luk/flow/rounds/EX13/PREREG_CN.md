# EX13 · 快加仓与风险池预登记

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
| climax_sell | exit | active | quote |
| climax_maturity | exit | exploration | - |
| risk_budget | sizing | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| proof_stage2_ema21 | add | exploration | exec_assumption |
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

首个盈利收盘证实沿 EX12-P2，属于 `confirm_add` 的日 K 执行假设。单票 30% 来自用户第 28 条。2% 试仓风险池来自 JS1 工程实现，撤池沿 EX10b-R05，4% 是本轮探索取值。所有组的多头首仓继续按 0.5% 含费风险和结构止损定仓，单票上限 30%。第 28 条的试仓 1–2% 留给用户决策。 [EX12](../EX12/PREREG_CN.md) · [EX10b](../EX10b/PREREG_CN.md)

## 唯一假设和取值

快加仓让已经证实的票更早到位。撤池减少段外未证实仓位挤掉新试仓的机会。两者互补。预设条件是 Q1 的 L0 L2.8 种子 0 原值达到 54.70（P2 的报告值 57.70 减 3），同时全池 L2.8 相对 C1 的 11 种子配对均差为正且严格超过 2 个样本标准误。

| 组别 | 加仓 | 试仓风险池 |
| --- | --- | ---: |
| C1 | A1 两级 15%／30% | 2% |
| P2 | 首个收盘严格高于首仓价，次开尝试到 30%，每笔一次 | 2% |
| R05 | 同 C1 | 无 |
| Q1 | 同 P2 | 无 |
| Q2 | 同 P2 | 4% |

双方的 1% 整笔含费风险上限、保护、费用、再试和离场沿前轮。冻结供单、股票池、2024–25 选择期及全部 28 段沿 EX10／EX10b。L0 喂票和日期，标为不可比，仅跑种子 0。全池两档各 11 种子，种子 0 原供单，种子 1–10 复用 EX10 的 2% 股日掩码并核对指纹。两档分别复用 C1、R05 和已存 P2，仅补缺失的 P2 全池 L1 账户。全池只作执行副作用测量。

比较调用 `contract.compare`，L0 契约差为空。全池每种子计算 Q1 对 P2、Q1 对 R05、P2 对 C1、R05 对 C1，以及 Q1、Q2 对 C1；交互项为同种子（Q1 对 P2）减（R05 对 C1）。报告配对均差、标准误、正差对数。绝对值小于 3 写噪声内；这项描述和预设的 2SE 判据分别列出。L0 交互只列四原值。

全池自审固定 Q1、L2.8、种子 0。按首仓日是否落在同票公开上涨段（含起点及峰日）分组，每组按是否实际加仓再分开，各取按首仓日及代码排序的 25% 和 75% 位置（向下取整），共八笔。从首仓到出仓或期末逐日列账。5 日内清仓沿 EX12，以实际加仓批次为分母，计当日和随后五个交易日的真实清仓。首仓与单笔风险分布按首仓费后权益归一，另列加仓成交时的整笔风险分布。

只用冻结日 K。CPU 1、外层配额 80%、单进程、数值库单线程、地址空间不超过 850 MiB。
