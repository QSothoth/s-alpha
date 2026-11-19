# E2E12 · A 类窄保护距离与 EP 消融预登记

| 档案机制 | 层 | 状态与证据 | 本轮依据 |
| --- | --- | --- | --- |
| pool_liquidity、watchlist_tiers | 池、选股 | active · quote | E8-c 原观察池及前夜资格 |
| setups、entry_trigger | 入场 | active · ledger_stat、quote | 沿用 E8-c A、B 分流。移除 B 时，已有 B 信号不改归 A |
| stop、risk_budget | 止损、定仓 | active · quote | 原话按日内低点和风险定仓。用实际入场代理到信号日低点的距离筛 A，百分位上限是本轮研究取值 |
| confirm_add、gross_cap、max_positions、daily_open_cap | 加仓、组合 | active · aggregate、quote、user_directive | 沿用 E8-c 的证实、指数闸门和组合限制 |
| e2e5_drawdown_exit、close_fill_proxy | 离场、执行 | exploration · exec_assumption、quote、user_directive；active · exec_assumption | T-D 分档缩放，完成日收盘代理，另列次开 |

机制出处按 `contract.profile.provenance_table`。只使用冻结的 2023 暖机与 2024–25 选择期日 K 和已有参考。 [交易员档案](../../../notes/TRADER_PROFILE.json) · [任务书](/root/replication-jobs/task-e2e12-tight.md) · [E2E11 报告](../E2E11/REPORT_CN.md)

## 唯一假设

我们的 A 类买在振幅很大的起跳日，止损距离比他宽一倍，所以亏损太深。只买止损距离落在他偏好区间里的起跳日，并去掉期望为负的 EP 通道，平均亏损会压向 −4%，期望转正。

- **N-noB** 只移除冻结 E8-c 的 B 类信号，独立量 EP 消融。
- **N-tight** 只筛 E8-c 的 A 类。入场价到信号日 Low 的距离大于阈值时拒绝开仓。B 类保留。
- **N-both** 同时移除 B 并筛 A。保护价、定仓、排序、加仓、离场与组合约束沿用 E8-c。

先用公开 28 段的锚定日收盘作为入场价代理，按当日 E8-c 的 EP 识别规则（开盘跳空、量比和收盘位置，独立于观察池）区分 EP 与非 EP。距离按 `(Close[d] − Low[d]) / Close[d]`。取非 EP 序列线性插值 P80，向上取整到 0.5 个百分点。分组统计为日 K 代理，逐笔实盘入场价不可从锚定日推出。

按段首到首尾交易日下标中点（含）复算 E8-c 原观察池、触发与合法价格，账户排序、掩码和资金之前先量首半段可供单数。门槛 22/28 用于引入距离阈值的 N-tight、N-both，不足即停止该取值的账户与参考读数。N-noB 独立消融仍报告同口径覆盖及距门槛的差距。撤掉观察池或仅看距离的覆盖只用于定位损失。

全池每档 11 种子，与 E8-c 同种子配对。L0、N1 各档种子 0。全池每档种子 0 另列完整代码序（撤 PF1）、CY1 对年拟合概率排序、信号次日开盘成交。次开若启用距离筛选，使用开盘价与已知的信号日 Low，不用成交日低点。所有账户比较走 `contract.compare`，事后冻结池保留两侧原值。逐种子核对胜率 ≤35%、每年 ≥52 笔、同时持仓 ≤15、两年不亏，以及原每日和主动单票上限。按档报告并结合期望、回撤、半段和段内用资判读。
