# DK1 账户预登记

| 机制 | 环节 | 档案状态 | 出处 |
|---|---|---|---|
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

上游规则与账户之前已完成的定义见 [适配表](ADAPTATION_CN.md) 和 [上游预登记](UPSTREAM_CN.md)。

这次冻结的选股／信号／排序开关为 **000**。每位 0 表示回退 DN-b，1 表示采用 DK1 对应适配。
- 选股，000→100：(27, 12, 11)→(25, 12, 11)，回退原值
- 信号，000→010：(27, 12, 11)→(22, 7, 5)，回退原值
- 排序，000→001：(27, 12, 11)→(27, 0, 0)，回退原值

上游原始记录 SHA256 为 `f1895ddee109a66dc40c458678ff5d6da61ce6feb536f45b9baf9e6f8296e402`。

| 版本 | 上游 | 资金与保护 |
|---|---|---|
| DK0 | DN-b，000 | DN-b |
| DK-a | 000 | DN-b |
| DK-b | 000 | 1.5% 首仓、0.5% 整笔止损预算、试仓池 1%、11 仓、每日共 4 笔、毛敞口 1.2；收盘确认和 DN-b 保护 |

- 所有组使用相同冻结行情、时点代理与交易费率。策略敞口写入独立 settings，比较契约的 costs 仅登记相同买卖、融资、融券费率。
- 11 种子与 DN1 相同。种子 0 无扰动，其余 `default_rng(1000+seed)` 各丢弃 2% 日×股票候选。每个种子的去票均从 DK0 各入场年最高盈利的非台账代码取一只，三组共用。去票数据仅用于集中度压力诊断。种子 0 在 L1 下重放作融资参照。
- DK0 原版 11 种子与 DN1 的 DN-b 原版逐笔校验 SHA256。L1 校验种子 0。上游回退全部三层时 DK-a 仍按相同规则、相同种子运行并检查逐笔相等。
- 方向按上游 K=4、段内权重日、吃到半段和本人行为距离报告。行为中本人未公开的项只报绝对数。仓数距离用 3–4，峰值用 11，年笔数/胜率用 423/940 和 24.6%/22.2%，持有天数 7 仅作精选样本定位。DK1 得分门槛为配对 Δ>3 且 Δ>2SE。
- 日 K 代价单列同根路径未知、收盘近似、入场止损过宽拒单及收盘破线跳空。分数、持仓和交易行为以原版种子等权，2024–25 均已用于研究。
- 十笔审查看种子 0 原版，固定取 DK0 最早两笔不同多头形态、DK-a 最早另两种/或首两笔、DK-b 最早的多头止损、证实加仓、减仓、段内多头、早期止损空头及其他最早空头。冲突时顺序递补。按实际订单对应的决策记录、K 线与成交列表核对。
