# EX11 · 第 0 级空头反抽预登记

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

本轮只检验档案的 `short_first_rally`。9 和 21 EMA 转弱以及周线过滤取 Martin ⑧。0.5% 风险取 ⑦。ATR 带宽、10 周均线、次开卖空、均分回补和 20% 与 50% 空头上限属于任务指定的日 K 执行假设。S2 与 S3 为探索。 [交易员档案](../../../notes/TRADER_PROFILE.json) · [原话⑦、⑧](../../../notes/RULES_CN.md) · [DN1 翻译](../DN1/DAILY_TRANSLATION_CN.md)

## 唯一假设

在 EX5 C1 的第 0 级账户上增加符合 ⑧ 的日 K 空头，至少一档候选的 v4 读数达到同档 C1 加 3 分，且 2025 年空头开仓占比距 11/41 更近。11/41 是公开复盘样本的比例。保留 C1 的三笔日期提示空单，也沿用全部多头规则、输入和优先级。新空单与多头共用权益、总敞口和名额，成交和金额可能随账户路径变化。

| 取值 | 周线门槛 | 信号日止损 |
| --- | --- | --- |
| C1 | 原底座 | 原底座 |
| S1 | 上一完整周的周收盘低于含该周的 10 周收盘简单均线 | 当日高点 |
| S2 | 取消 | 当日高点 |
| S3 | 同 S1 | 当日高点 + 0.5 ATR14 |

从上一日收盘在 50 EMA 上方或线上、当日收盘在线下开始一个跌破周期。第一个后续交易日高点达到 50 EMA − 0.5 ATR14 时消耗机会，即使其高点超过上沿、斜率或周线不合格。新周期需要再出现一次收盘穿越。突破日与反抽日分两根 K 线。反抽日高点须在 50 EMA ± 0.5 ATR14 内，9 和 21 EMA 分别低于前一日。按任务给定条件保留两线距离读数。ATR14 为截至该日的 14 日真实振幅均值，沿用共享账户定义。缺 K 线时跨越无法确认，清空该票的跌破状态。周线使用上一完整 ISO 周的末根交易所日 K。

L0 股票名单沿用 C1，TQQQ 已在 C1 台账名单。冻结的关联 ETF 只补半导体 SMH（AMD、SMCI 等）和比特币 IBIT（COIN），取项目已有日 K。量子、航天、核电和金融科技没有本轮冻结输入中的直接题材 ETF。两个 ETF 同时进入四组诊断的机会池，只有新空头规则会调用。股票和 ETF 使用同一条信号、执行及风险规则。

收盘确认后只向下一交易日开盘提交。停牌、缺开盘或开盘已到止损直接取消。原 C1 次开再试优先，同批新空单按完整代码处理。单笔含双边交易费的止损风险最多为入场前权益的 0.5%，新增后单票空头和全部空头市值分别受成交后权益的 20% 和 50% 限制。继续使用 C1 账户总敞口、每日新仓、同票互斥及总持仓约束。市值会随报价漂移。买卖各 5 个基点，借券费年化 3%，沿用 C1 融资。无法观察历史券源。日 K 同根触损用保护价，持仓跳空穿止损在开盘全回补。

入场日为第 1 个交易日，第 2、3 日开盘各回补初始股数的一半。开盘穿止损优先于定时回补。缺开盘的到期回补顺延至可成交开盘，截止日余仓按冻结净值估值。期末不取下一年的报价。

## 运行与报告口径

先跑时点测试，再运行两档各四个账户。只用 2024–25 选择期。种子 0 读数触及同档 C1 加 3 分的候选补种子 1–10，与同档 C1 共用 EX5 的 2% 缺报掩码。新增 ETF 的缺报独立使用同一个种子的随机流。扩跑触发只看 v4，假设判定另看 2025 空头比例。分差仅由 `contract.compare` 判定，L0 的契约差留空，扩跑按两侧原值触发。3 分内的变化视为噪声内。

三态取入场前已完成交易日的 QQQ、SPY 结构分均值，按 EX5 的 −0.5 与 +0.5 切分。报告每年 v4 分项、空头开仓数、闭合胜率、含借券费损益和空头占比。自审按成交时间顺序在四个半年里各取最早初始止损和最早完成计划回补各一笔，类别缺席时补取最早未取成交，按 S1、S2、S3 顺序择取且相同信号/成交键只取一次。报告多头资金与覆盖差异。EX11 的执行范围仅为 L0。附上历史全池 C1 读数作背景。

进程约束为 CPU 0、CPUQuota=40%、MemoryMax=700M、单进程且数值库单线程。使用冻结选择面板、已有指数日 K 和已有 ETF 日 K。第 0 级输入用事后股票名单和 C1 日期提示，结果只作不可比诊断。
