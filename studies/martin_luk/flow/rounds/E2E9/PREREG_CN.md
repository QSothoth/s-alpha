# E2E9 · E8-c 成交与仓位诊断

| 档案机制 | 环节 | 档案状态 | 证据类型 |
| --- | --- | --- | --- |
| pool_liquidity | pool | active | quote |
| scans | ranking | active | quote |
| entry_trigger | entry | active | quote |
| stop | stop | active | quote |
| e2e5_drawdown_exit | exit | exploration | exec_assumption,quote,user_directive |
| confirm_add | add | active | quote,user_directive |
| gross_cap | sizing | active | quote |
| max_positions | sizing | active | quote,user_directive |
| daily_open_cap | sizing | active | aggregate,user_directive |
| regime_feedback | regime | active | quote |
| close_fill_proxy | execution | active | exec_assumption |

出处表来自 `contract.profile.provenance_table`。借用前日高挂单是任务指定的日 K 执行诊断。挂单不接账户。指数闸门的具体比例来自 R-idx，T-D 的杠杆缩放来自 E2E8。

本轮参数假设是中间毛敞口档能够在两年仍盈利的条件下，同时满足平均持仓 5–8 只及最大回撤幅度 ≤45%。只跑 L1.8、L2.2，各 11 个冻结种子。报告同时列种子达标数、收益分布和硬线。两档的指数闸门毛敞口为 (2.8, 1.8, 1.0) × (L/2.8)，日开仓仍为 5／5／2。T-D 的回撤和三月涨幅门槛沿 E2E8 用 15%／50% × (L/2.8)。L2.8 与 L1 原样复放封存 E8-c，L1 原闸门为 1／1／1，日开仓仍受闸门影响。

- 种子 0 两档把 A／B 收盘确认改次个交易日开盘首开，沿 E2E1 次开口径。信号日止损和 PF1 不变，入场开盘不高于保护线时跳过。另复放 E8-c 两档种子 0 代码序。二者分别报告冻结 v4、分年收益、两年收益和公开段覆盖。
- 前夜观察池、EMA9 距离和五日收窄沿 R-idx。买入止损单在前一日高点挂一日，开盘越过则按开盘，盘中严格越过则按前高估成交。只触及前高单列。用原强收门槛将成交分组，另列重叠 B 信号。计算净费后 d+5、d+20 收盘标记收益及随后五日收盘跌破挂单前已知 Low[d−1] 的比例。公开段列锚定日、首半段及到峰日三个窗口；用段首前收至峰值收盘的对数涨幅，计算入场时是否还余半段。计股日信号和可达上限，账户时序、日内滑点和资金竞争不在挂单估算内。
- 拒单逐股日对账。主表按 E2E4 步骤 3，取首半段有信号且直到峰日仍无持仓交叠的段种子，分档与全池并列。也保存全部公开段与逐段种子记录。排序只认当天队首有能力成交、轮到该单时已因在它之前的成交耗尽额度的情况。闸门只认实际缩减的预算导致拒单、解除该收紧后同快照可开。每股日保留引擎原始原因；股日掩码、无效价和已有同票放在其他项并展开。一个股日归一个主因；一个段可以遇到多项原因。
- 大仓以单笔存续时曾达到 20% 为准，按成交主动权重及收盘权重分拆。分别统计交易与公开段交叠、首次到 20% 时在段内、段内任一日到过 20%，以及段外仓生命周期的净损益。段内用资以多头权重日计，按交易峰值和持仓日期复算。
- 加仓用首次实际加仓成交，量五个交易日内的真实全平及后续持有收盘达到首仓 +2R。并列证实收盘起算的 EX15 口径、首仓到证实与首仓至加仓的延迟、初始止损宽度和首次加仓后增量股数的含费损益。证实当晚已达 +2R 单列。快速组预定为首开后 1–2 个交易日成交；同账本描述不移植 EX15 的因果结论。样本末端不足五日的存续仓从清出率分母剔除。

仅用 2023 暖机及 2024–25 选择期，沿冻结股名、掩码、PF1 合并拟合及费用。原始分数通过冻结 v4 输出，配对走 `contract.compare`，按合同限制解释。CPU 1 配额 80%，单进程，850 MiB 硬限，禁交换。

[任务书](/root/replication-jobs/task-e2e9-diag.md) · [机制档案](../../../notes/TRADER_PROFILE.json) · [E2E8](../E2E8/REPORT_CN.md) · [EX15](../EX15/REPORT_CN.md)
