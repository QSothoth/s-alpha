# DK3 预登记

| 档案机制 | 环节 | 状态 | 证据类别 |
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

| 本轮机制 | 出处 | 规则 |
| --- | --- | --- |
| EP 信号 | [原话④](../../../notes/RULES_CN.md)、[DK1 适配](../DK1/ADAPTATION_CN.md)、任务书 | 开盘相对昨收跳空 ≥1.5 前夜 ATR14，昨收距前 20 日高 ≤1 前夜 ATR14，收盘不低于开盘且从日低起至少走完当日振幅的 2/3。沿用 DK1 的 3 日均量 ≥ 此前三天之外的 20 日均量，信号日完整量只供下一个交易日执行。 |
| EP 止损 | [原话⑥](../../../notes/RULES_CN.md)、用户第 34–36 条及任务书 | d 收盘锁定 d 低点和 d−1 ADR20。d+1 仅用开盘成交价核宽度；开盘缺失、等于或跌穿结构低点时撤单；不顺延。成交日低点触线按最坏路径先止损。其后使用 DN-b 收盘保护、EMA、分批和加仓。 |
| 仓位 | [DN1](../DN1/REPORT_CN.md)、任务书 | 首笔含费止损预算至多为权益的 0.5%，含费市值 ≤30%，仍受全账户和试仓池约束；开盘用开盘权益和敞口。 |
| EP 供单 | [DK2-a](../DK2/REPORT_CN.md)、任务书 | 沿用 R、原候选路径、前夜 likelihood、原同分规则与收盘供单上限。将收盘供单中的 EP 候选复制到次开队列。旧供单照常处理。EP 使用已知名次、共用账户额度，开盘批次先于旧空头候选的日内解析批次。成交日禁入名单以当年为准。 |

DK3-0 是 DK2-a，EP 专用路由关闭。DK3-a 按 `(次开−信号日低)/次开 ≤ 2 × d−1 ADR`。DK3-b 仅要求开盘严格高于止损。两组均使用同一结构低点与次开执行规则。共同执行协议按订单类型定义时点，原单继续使用旧路径，EP 专用路径在 DK3-0 空置。原版用比较契约按同一种子比冻结 v4。去单票属事后压力诊断，沿用 DK2-a 的逐种子逐年排除表。

先用无账户回放，列 DK1 合资格与通过 R 的总股日，逐方案列排序前可成交 EP 股日以及截断后进入次开队列、通过开盘与风险宽度的股日。候选占比和前四按去重多头成交日计，空头候选另列并报告多空占比。段窗沿用 DK2 的起涨日至段内时间中点，及时按信号日，后两层按拟成交日。每日前四按执行先后，EP 开盘、旧预置多头收盘、普通多头收盘，批次内部照原排序。报告各层新增、丢失和总段数，另列仅由 EP 频道触及的段。

三组均跑 11 种子 L2.8 原版和去单票。基线 22 个账户及种子 0 L1 对照 DK2-a 的逐笔成交与净值 SHA256。各改版另跑原版种子 0 的 L1。仅加载 2024–25 选择期及暖机，冻结全池、费用、随机掩码和段表不变。单进程，CPU 80%，磁盘余量下限 2 GiB。

分数门槛为配对均值 Δ>+3 且 Δ>2SE。行为门槛为实际 EP 开仓占多空开仓的比例更靠近任务书约 15%，且多头段内收盘权重日占比不低于 DK3-0。两条分别判定。胜率、R 与持有期仅用已闭合 EP，期末估值单另列。十笔复核先取原版种子 0 两组各最早五笔不同日期×股票的实际 EP，缺额按种子递增从原版组补，直至十笔。

时点更正。初版在信号日用完整日量判断 EP 后还撤销了同票旧收盘供单。收盘供单与次开信号应各自按既定时点执行。中止初版，改成只读取旧收盘供单以准备次开的 EP 订单，旧供单规则和排序照原样执行。两组宽度、风控、种子和判据沿用本页登记。所有上游和账户正式结果均从更正后重算。 [中止记录](/root/replication-jobs/dk3/initial-same-close-routing/)
