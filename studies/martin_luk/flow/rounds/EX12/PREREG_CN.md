# EX12 · 第 0 级首次收盘证实加仓预登记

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

P1–P3 是档案中 `confirm_add` 的日 K 探索取值。证实后加到单票至多 30% 源自用户第 28 条。用首个盈利收盘作证实是 ORC3 阶梯提示的执行假设。ORC3 修正后的先知上限为 79.93，换入 A1 两级证实减少 7.63 分。EX9 的 1% 含费风险上限截量最多。本轮底座 C1 仍按 0.5% 单笔风险和 2% 试仓风险池定首仓。 [档案](../../../notes/TRADER_PROFILE.json) · [C1](../EX5/PREREG_CN.md) · [用户要求](/opt/opend-us-options/docs/USER_VIEWS_CN.md) · [ORC3](/root/replication-jobs/orc3/REPORT_CN.md) · [EX9](/root/replication-jobs/ex9/REPORT_CN.md)

## 唯一假设

A1 的 +1R 加 9 EMA 首级门槛和 15%／30% 两级加仓，让资金在主升浪初期爬升过慢。RGTI 在试仓六个交易日后加到约 25%，期间股价上涨约 21%。在 L2.8 的 L0 种子 0 诊断中，把加仓改成 O4 的因果版本，最好的取值应较 C1 增至少 3 分且段内收盘权重日增加。

| 取值 | 首次证实条件 | 次开目标 | 整笔含费风险上限 |
| --- | --- | ---: | ---: |
| C1 | 两级分别收盘 ≥ 首仓 +1R／+2R，同时严格高于 9 EMA | 15%／30% | 1% |
| P1 | 收盘严格高于首仓成交价 | 30% | — |
| P2 | 同 P1 | 30% | 1% |
| P3 | 收盘严格高于首仓成交价且严格高于 9 EMA | 30% | — |

候选每笔多头试仓按首个符合条件的已完成收盘提交一次次开加仓。试仓若在开盘或盘中成交，仍持仓时可用该日的收盘证实。收盘价等于首仓价不触发。缺保护计算所需的日 K、次开缺价、开盘穿过保护或均价、先退出、额度不足均可使该机会失效，同笔之后不补挂。R1 再试产生一笔新仓，新仓从自己的成交价重新计。保护沿 C1，为证实收盘时已有保护、持仓成本及 9 EMA − 0.5 ATR14 三者最高值。单票、总敞口及账户限制依旧生效，已有仓位的加仓沿 C1 方式使用原持仓名额。所有取值沿用 C1 的供单、试仓、X3 离场、R1 再试、选股与时点以及费用规则。账户共享资金，后续实际成交与仓位可能随净值和占用变化。

## 回放与取数

先写并运行时点单测。只运行冻结的 2024–25 选择期和同一批 28 段。L0 带股票及日期提示，标为不可比诊断。L0 两档各跑 C1、P1–P3 的种子 0。任一候选达到同档 C1 原值加 3 分，即与同档 C1 补足 11 对种子。排序固定用 L0 L2.8 种子 0 的 v4 原值，同分按 P1、P2、P3。排序第一者无论是否达到 3 分，都与全池 C1 做 L2.8 的 11 种子配对，检查全池副作用。

种子 0 无掩码。种子 1–10 沿 EX10 的同一 752 × 3,433 日期及股票顺序和 `default_rng(1000 + seed)` 的 2% 股日掩码，逐项核对 SHA256。L0 若扩跑则投影同一掩码到 L0 的股票列。所有配对调用 `contract.compare`。L0 诊断用合同返回的两个原值判断扩跑，契约差留空。全池按同种子差报告均值、标准误及正差对数，变动绝对值小于 3 分记噪声内。全池仅发布 11 种子汇总。

列 v4 总分、逐年总分和各分项，胜率分与实际胜率单列。按 EX9 计及时成交、10% 达标、吃到半段及权重日。加仓后清出比例按实际加仓批次计，同一笔有两批则记两次，完整仓位在账本截止日前或截止日实际清零即计入。人工的期末估值排除在清仓分子之外。另列加仓当日或随后五个交易日内清仓比例。最差月先在各账户内按净值计算，再对全池 11 账户等权。附段内及段外资金收益、利润集中度和 L1 收益。自审固定 RGTI 2025-09-09、QBTS 2025-09-08 两笔，对照 C1 与 L0 排名第一者。另取该候选 L0 L2.8 种子 0 在 2024、2025 各按成交时间取首笔、中位笔、末笔实际加仓，排除上述两笔，同日按代码及入场日。六笔按信号日前一日、信号日、成交日与后一日列账，附退出及清仓用时。

CPU 1、外层 CPU 80%、单进程、数值库单线程、地址空间不超过 850 MiB。仅访问已有冻结行情。 [EX10 配对约定](../EX10/PREREG_CN.md)
