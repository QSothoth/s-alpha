# KN3 · 偏好名单并集

| 档案机制 | 环节 | 状态 | 证据 |
| --- | --- | --- | --- |
| watchlist_tiers | selection | active | quote |
| regime_feedback | regime | active | quote |
| setups / entry_trigger | entry | active | ledger_stat,quote / quote |
| stop | stop | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| partial_exits / trail_9ema | exit | active | quote |
| single_cap / gross_cap / max_positions / daily_open_cap | sizing | active | quote,user_directive / quote / quote,user_directive / aggregate,user_directive |
| short_first_rally | short | active | quote |
| close_fill_proxy / same_bar_stop | execution | active | exec_assumption |

[任务书](/root/replication-jobs/task-kn3-union.md) · [机制档案](../../../notes/TRADER_PROFILE.json) · [KN1](../KN1/REPORT_CN.md) · [KN2](../KN2/REPORT_CN.md)

唯一假设是用 PF1 偏好名单补充 DK2-a 结构名单并共用名额，能保住原名单的段外利润，同时把段内资金占比维持在 KN1 K10 的水平。

| 取值 | 多头名单 | 执行 |
| --- | --- | --- |
| U0 | K10 | T15n |
| U1 | DK2-a ∪ K10 | T15n |
| U2 | DK2-a ∪ K20 | T15n |

- 直接使用 KN1 已冻结的 K10、K20 股日名单及其前夜对数赔率。DK2-a 名单为既有四项结构区间同时满足的股日。先在同一资格入口求并集，再走 T15n 既有可交易资格、形态、预置及再试。两路共用预置与收盘供单容量、每日最多首开 6 笔和最多同时 15 仓。同票同日重复资格合并。容量不足时按名单内前夜偏好概率降序，名单外与同值沿原优先顺序。原 H 形态仍按既有定义识别。
- 首仓固定 1.5%、风险池关闭、A1 证实加仓、X3 离场、空头、成交费用与时点均沿 KN2。单票下单限额为 30%，价格造成的权重漂移另记。日 K 收盘成交沿收盘前代理。
- 主尺合并拟合与评估期为 2024–25。跨年用各自冻结的 KN1 名单，自评估年首日空仓起跑。2025 拟合评 2024 为反向迁移。结构区间仍为原选择期拟合。只用截至 2025-12-31 的冻结行情，2023 暖机。
- 两档杠杆与 11 种子逐一按 EX10、MS1、KN1 现有股日掩码核验。合并 T15n 复用 KN2，种子 0 两档复现逐笔摘要以核对接线。跨年同口径 T15n 补跑。R05 与 DK2-a 各区间复用 KN1 的对照。每个候选经 `contract.compare` 与三份对照配对，并对 U0 量名单补充的作用。契约返回诊断时列双方原值。绝对分差小于 3 分沿夜间记录为噪声内。
- 用 T15n 的逐日段外多头净损益、KN1 K10 的同档段内资金占比分别判断假设的两半。逐种子列两年亏损，任一种子亏损的取值在该档不可用，同时列胜率、笔数、仓数硬线。年度 v4 分项单列胜率。
- 名单来源按首笔成交对应股日资格归属，分 DK2-a 独有、偏好独有、两边都有。后续加仓、分批与退出随首仓归属，每笔净盈亏计费并以账户期初净值为分母。空头与融资另计。另沿 MS1 逐日计算在公开主升段上的多头占比、半段数量、段内收盘权重日与段内外损益。
- 单进程、CPU 1、80% 配额、850 MiB 硬上限。保留输入及源码指纹、逐账户摘要与逐笔对账材料。
