# NX1 · 预登记（2026-11-19）

| 档案机制 | 环节 | 状态 | 证据 |
| --- | --- | --- | --- |
| watchlist_tiers | selection | active | quote |
| entry_trigger | entry | active | quote |
| stop | stop | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| trail_9ema | exit | active | quote |
| single_cap / gross_cap / max_positions / daily_open_cap | sizing | active | quote,user_directive / quote / quote,user_directive / aggregate,user_directive |
| short_first_rally | short | active | quote |
| close_fill_proxy | execution | active | exec_assumption |

[机制档案](../../../notes/TRADER_PROFILE.json) · [Martin 原话⑦](../../../notes/RULES_CN.md) · [用户原话一点五](/opt/opend-us-options/docs/USER_VIEWS_CN.md) · [任务书](/root/replication-jobs/task-nx1-n1-fill.md)

## 拆查和唯一假设

先完成无改动测量。诊断文件 SHA256 为 `4ea3ce90e7ca86e58815877fff81c41dc5bf634937e279d4c4071e07ea6fef05`。按 MS2 锁定的六段，T15n L2.8 在 24 个及时信号日中有 19 天已持有同票多仓（4 段）、5 天已满 15 仓（2 段）。L1 的满仓两段改为毛敞口不足；SMR 在 L1 已有及时首开，另外三段仍已有同票多仓。1 ADR 限宽已关闭。只处理首要拦截原因。

**已有盈利试仓时，把再次出现的合格首开信号用作 A1 的额外一级证实，可以更早给这些段分配资金。** 11-19 用户将加仓证实条件列为日 K 可调项，11-17 要求把资金给已证实的票。Martin ⑦强调正向的新仓反馈。定值 0.5R 沿 EX8 F1 的工程值；EX8 在所有试仓放宽，这里只让被同票规则拦下的新信号进入已有仓的加仓流程。

唯一取值 `S05`。已过候选、结构、队列和当日首开限额的收盘路径多头订单，若因同票已有多仓被拒，且已有多仓为上一日或更早开立、仍在 A1 首级、当收在首仓 +0.5R 至 +1R 之间（含下界）、当收高于 EMA9、无待执行退出，则允许沿 A1 排队一次。R 为原首仓价与原始止损的距离。原 A1 仍可独立在 +1R/+2R 触发。只要两个同票供单在同一收盘都符合，合并为一次加仓证实。次开退出优先、保护位、1% 含费风险、15%/30% 目标、可用毛敞口、成交费用及其他设置沿用 T15n。加仓留在原交易，首开笔数与并发仓数按原口径。该规则对全部多头标的统一生效，交易逻辑不读取段票身份或日期。

## 比对和判定

- 仅用 2024–25 冻结选择期和原 2023 暖机。N1 是 26 只事后名单，种子 0，L2.8 与 L1 各跑一次。U1 为 KN3 合并拟合并集、同样的 T15n 执行，L2.8 跑原 11 个股日掩码。两边用现成对照并各自核对零改动逐笔摘要。合并拟合仍是样本内副作用测量。
- 及时首开仍按 MS2 实际成交价至少剩一半段对数涨幅。另报同口径的及时加仓及首开或加仓联合段数；首仓与加仓分列。目标行为是原六段在两档各至少新增一段及时加仓，且 28 段半段总数均不下降。v4 原值两档同向提高才记为方向一致，任何一档低于 3 分幅度只记噪声内。N1 比较经 `contract.compare` 返回诊断，两端只列原值。
- 全池逐种子调用 `contract.compare` 配对，报告年度收益及 v4 分项、两年复合收益、最大回撤、及时首开、半段与段内资金。每年已平仓胜率 ≤35%、首开 ≥52、同时 ≤15 仓、每天 ≤6 笔、主动单票投入 ≤30%；全池任一种子两年亏损即不可用。全池配对平均回撤加深也记录为采用障碍。最终只判断本轮假设和副作用。
- F0 用 28 段公开锚点及 26 只事后名单诊断。F1 沿既有阶段和名单，未改权重。F2、F8 分年度报笔数、胜率和收益。F3 沿冻结资格与资金档。F4 用收盘确认、次开成交，拒把日内顺序当作已知。F5 是本轮关注的同票资金追加，原再试未调。F6 只用冻结股票池及其既有暖机。F7 既有信号可含跳空，不增设催化门槛。
- 单进程，外层 CPU 0、40% 配额、内存硬上限 700 MiB，单线程数值库，不读留出期。
