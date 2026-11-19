# E2E11 · 日 K 保护与前夜挂单预登记

| 档案机制 | 层 | 状态与证据 | 本轮取值依据 |
| --- | --- | --- | --- |
| pool_liquidity、watchlist_tiers | 池、选股 | active · quote | E8-c 原池、前夜已知资格 |
| setups、entry_trigger | 入场 | active · quote、ledger_stat | 贴线、收窄、破前高，前夜挂单沿 E2E9 的冻结测量 |
| stop、confirm_add | 止损、加仓 | active · quote、user_directive | Low 用作保护，按任务书改为盘中触价出，1R 次开加仓沿 E8-c |
| gross_cap、max_positions、daily_open_cap | 组合 | active · quote、aggregate、user_directive | 沿 E8-c 的指数闸门和组合限制 |
| e2e5_drawdown_exit、close_fill_proxy | 离场、执行 | exploration · exec_assumption、quote、user_directive；active · exec_assumption | T-D 分档缩放。收盘成交代理只沿用在 K-rest，另列次开 |

档案字段来自 `contract.profile.provenance_table`。触价成交、低开按开盘、弱收盘次开出是任务书指定的日 K 执行假设。 [机制档案](../../../notes/TRADER_PROFILE.json) · [任务书](/root/replication-jobs/task-e2e11-edge.md)

## 唯一假设

亏损来自日 K 的执行方式。收盘确认再次开止损，叠加跳空。使用前一晚能挂好的订单（止损单、买入止损单），可以把平均亏压向 −4%，期望由负转正，并减少对收盘代理成交的依赖。

- **K-rest** 沿 E8-c 两类信号和收盘成交代理。初始保护和定仓用信号日 Low，含原 E8-c 曾使用 ATR 放宽的 B 类。自成交次日起，开盘 ≤ Low 按开盘出，开盘在 Low 上方而日内低点 ≤ Low 按 Low 出。已预约的次开卖单先执行，缺开盘沿引擎无有效成交的处理。完成日 EMA、T-D、分批、时间退出、1R 证实仍走原管理。K-rest 次开参考保留信号日保护价，开盘不高于保护价跳过，从实际开仓后一日挂保护。
- **K-pre** 前夜用 E8-c 原观察池、贴线区间和最近五日收窄／贴线形态，挂前日高点，沿 E2E9 的严格越过和高开按开盘估计。当日 CLoc < 0.6 则次开退出，其他管理沿 E8-c，保护同 K-rest，从成交次日起生效。
- **K-both** 为同一前夜入场与 K-rest 的组合。按任务书已给 K-pre 同样的保护时点，两者共用入场门禁。若过门禁，以 K-pre 与 K-both 共用同一配置和账本，不重复计算相同方案。

使用第 1 步独立重算的挂单覆盖作为前置门禁。28 段各在锚定日至交易日中点（含）至少一次严格越前高才计入，账户前的触发计数须 ≥22。CLoc 是成交后信息，门禁对强弱均计入。低于门槛的取值停止，不用账户覆盖替代或更改时点。

每个过门禁的取值跑冻结全池两档各 11 个种子，2024–25 合并拟合；L0、N1 两档各种子 0。每档全池附撤掉 PF1 的完整代码序、仅换 CY1 对年拟合偏好概率、只换成次开成交三种种子 0 参考。跨年排名使用概率单调等价的 logits，逐年替换分数，账户两年连续，池、价格与阈值保留合并拟合，参考对照同样替换排序。

与 E8-c 按相同档位、种子、供单范围、排序和入场时点先配对；三种参考另与本方案同档主读数对照。所有账户比较经 `contract.compare`，事后冻结名单按 hindsight，保留两侧原值。按档结合每笔期望、回撤、半段、段内资金与两年收益判断，逐种子核对胜率 ≤35%、每年 ≥52 笔、同持 ≤15、两年不亏和主动单票限制。只读冻结的 2023 暖机和 2024–25 日 K。CPU 1、80%、单研究进程、内存 ≤850 MiB。
