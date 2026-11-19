# E2E8 · C1 与高位离场预登记

| 档案机制 | 环节 | 档案状态 | 证据类型 |
| --- | --- | --- | --- |
| pool_liquidity | pool | active | quote |
| scans | ranking | active | quote |
| watchlist_tiers | selection | active | quote |
| e2e5_extension_exit | exit | exploration | exec_assumption,quote,user_directive |
| e2e5_drawdown_exit | exit | exploration | exec_assumption,quote,user_directive |

出处表来自 `contract.profile.provenance_table`。观察池沿 E2E7 C1，成交额下限 70M 美元，前夜 60／126 日收益取较强分位且至少 P70，撤量能旁路与副池。退出依据访谈⑥及 E2E5，按杠杆缩放由本轮任务指定。阈值是日 K 实验取值。 [机制档案](../../../notes/TRADER_PROFILE.json) · [原话⑥](../../../notes/RULES_CN.md) · [任务书](/root/replication-jobs/task-e2e8-combo.md)

唯一假设是干净的观察池让入场更像他、不再依赖 PF1 排序；按杠杆缩放的高位离场减少段后回吐。两者一起，PF1 口径和代码序口径的 v4 都上升，回撤下降。

- E8-a 用 C1 与 T-D。
- E8-b 用 C1 与 T-D、T-E。
- E8-c 用 R-idx 与 T-D。
- T-D 沿 E2E5。完成日权益距此前最高收盘权益回撤 ≥15%×(L/2.8)，截至前一收盘的三个月收益 ≥50%×(L/2.8)。对曾达 2R 仓位改用 9EMA，暂停当收新增加仓队列。L 为账户档位，指数闸门不改变阈值。
- T-E 沿 E2E5。完成日仍盈利 ≥2R 且收盘距 9EMA ≥3 ATR14 时，次个有效开盘卖当时剩余股数的三分之一，每笔最多一次，成交后余仓沿 9EMA。原清仓条件优先，T-D 对清仓原因的标记优先。

先从 E2E7 封存 C1 全池 PF1 账本量两档峰前、峰日和峰后十个交易日的触发股日。T-D 按存续仓曾达 2R，T-E 按当收仍达 2R。价和账户状态用完成日，公开段只用于划窗。各离场机制至少需有峰后触发，T-E 若只在峰前触发则 E8-b 停在门禁。E8-c 另核 R-idx 自身的同样门禁。按档列账户日，并在同一冻结曲线上对照 E2E5 固定门槛，正式运行另报实际触发日。

合资格取值全池 L2.8／L1 各 11 种子，同种子同掩码与 C1、R-idx 配对，并各跑两档种子 0 的代码序、L0、N1。L0 日期提示直接供单，绕过观察池；N1 先算全池资格再限公开票名。2024–25 合并拟合，2023 暖机。使用已有缓存，不打开 2026。买点为当日收盘代理，排序仅用前夜或代码，离场及排队加仓用次个有效开盘。跨轮沿 AUD6 的冻结事后股票名单标记，所有配对走 `contract.compare`，诊断只列原值。收益、回撤、半段、段后净损益分档判读，小于 3 分的配对变化记为噪声内。四条任务硬线逐种子检查，另核主动单票 ≤30%、单日首开 ≤5。CPU 1／80%，单进程，内存 850 MiB，禁交换。

[前轮观察池](../E2E7/REPORT_CN.md) · [前轮离场](../E2E5/REPORT_CN.md)
