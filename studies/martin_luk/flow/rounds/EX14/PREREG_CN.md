# EX14 · 2R 前保护线预登记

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

## 唯一假设

X3 在完成收盘达到 1R 后抬高 EMA9−0.5ATR14 的保护线，日 K 波动可能在 2R 前清掉已证实的仓位。重新进场从首仓开始。预设条件是相对 EX13-Q1，第 0 级 L2.8 种子 0 的 v4 原值至少高 3 分，且 2025 年吃到至少半段的公开上涨段增加。ORC3 将事后离场整体换成 X3 后，2025 年半段从 19 到 13，收益从 +581.80% 到 +274.97%，本轮只检验其中的早期保护。 [ORC3](/root/replication-jobs/orc3/REPORT_CN.md) · [EX13](../EX13/REPORT_CN.md)

| 组别 | 2R 前收盘保护 |
| --- | --- |
| Q1 | 初始结构止损。收盘首次达到 1R 后，取已有保护和 EMA9−0.5ATR14 的较高者，从下一根收盘开始使用。 |
| E1 | 初始结构止损。实际加仓后，取初始止损和加仓前一交易日低点的较高者，从加仓日收盘开始使用。 |
| E2 | 沿 EX4-X2 的独立保护线。初始结构止损，沿 Q1 保留加仓价影响和 1R 启动时点，把上移公式改为 EMA9−1.0ATR14，从下一根收盘开始使用。 |
| E3 | 1R 前沿 Q1，首次收盘达到 1R 当日即按当日 EMA21 判断，此后每日继续用 EMA21。 |

Martin 的公开出处为规则⑥的 EMA9 离场和随后留缓冲。结构止损、ATR 系数及 R 切换点是本轮日 K 执行假设，E3 的 1R 和 EMA21 并非 Martin 原话。用户要求日 K 保持容错并拿住赢家。 [规则⑥](../../../notes/RULES_CN.md) · [用户原话](/opt/opend-us-options/docs/USER_VIEWS_CN.md)

收盘跌破保护后在下一可交易开盘退出。收盘达到 2R 后沿 X3 用当日 EMA21。保持预挂 3R 和 5R 分批，P2 首个盈利收盘证实及次开加仓，Q1 的冻结定仓保护价、1% 含费加仓风险算式、首仓、再试、费用、排序、仓位约束和面板。E1 的实际离场线可能低于加仓定仓保护价，另报按实际离场线估算的含费风险。2R 原始单位为每股首仓价减初始止损。本轮规则应用于同一账户的所有多头。 [EX4](../EX4/PREREG_CN.md) · [EX13](../EX13/PREREG_CN.md)

## 运行与判据

- 只读 2024–25 冻结选择期和 28 个公开段。全池沿 EX13 的 3,433 只正股、DK2-a 供单和 2% 股日掩码。L0 带票名和日期提示，标为不可比。
- 每组跑 L0 与全池的 L2.8、L1 种子 0。任一候选在某一杠杆的 L0 原值达到 Q1 加 3 分，就在该档补该候选和 Q1 的种子 1–10。按 L0 L2.8 种子 0 原值选一个候选，平分按 E1、E2、E3 顺序，和 Q1 跑全池 L2.8 的 11 种子配对。
- 比较全部调用 `contract.compare`。L0 契约差值为空，任务指定的扩跑门槛及同掩码敏感度使用契约返回的两侧诊断原值。全池差值使用契约返回的配对值。绝对差不足 3 分记为噪声内。配对列均差、样本标准误和正差对数。
- 全池与 L0 种子 0 并列报两年累计收益和最大回撤。配对另列各年度 v4 分项、实际胜率、年度收益、按段首年份的半段数，以及每个种子的累计收益和回撤。
- 早退指尚无完整收盘达到 2R 时，保护触发且实际全平的多头，按平仓年计数，包含尚未加仓的仓位。另列其中已经加仓、加仓后完全平仓的次数。段内重开指该笔早退的实际清仓日落在同票公开段内，此后同段最早的新首仓且未超过峰日。同段多次重开分别计次，并列段数。
- 逐日自审用 L0 L2.8 种子 0 的 Q1。取 2025 年起涨且峰日前实际发生早退的六个不同公开段。优先取已有实际加仓的早退段，再按清仓日和完整段键排序。六段按同日期对照四组实际仓位、保护线和成交。样本只用于解释，选择规则不反馈进模拟。

CPU 1，外层配额 80%，单进程，数值库单线程，地址空间上限 850 MiB。先运行时点单测，正式数据回放前提交预登记。
