# EX3 第 0 级证实加仓预登记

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

## 唯一假设

在 EX2 R1 上，证实后的仓位集中到 15%／30% 可让种子 0 的 L2.8 L0 原始 v4 至少越过 R1 原值 3 分，并增加 28 段中曾达 10% 收盘权重的段数。R1 为 44.30，16 段达到权重线。18 个仍有日 K 机会却未吃到半段的段中，10 个没有达到权重线。R1 的链上限已由两档共 177 笔成交和各自确认记录复核，均最多 3 次，TQQQ 也是 3 次。

| 候选 | 依次触发的收盘条件 | 次开目标 | 整笔风险上限 |
| --- | --- | --- | ---: |
| A1 | +1R、+2R，均高于当日 EMA9 | 15%、30% | 1% |
| A2 | +1R，高于当日 EMA9 | 30% | 1% |
| A3 | +1R、+2R，均高于当日 EMA9 | 15%、30% | 2% |

Martin ⑦说新仓顺利才继续按权益比例加；仓位方向来自用户附录 15、28。精确的阶梯、ATR 参数和整笔风险百分比按任务书作为日 K 执行假设。首仓沿用 R1 的含费 0.5% 风险定仓。每股 R 固定为首仓价与初始保护线的距离。证实收盘冻结保护为当时持仓成本、EMA9 减半个 ATR14、已有保护线三者的最高值。ATR14 为含确认日的 14 根完整真实波幅均值。成本为已有股数的加权买入价。到次开再用开盘价定股数，不能用加仓成交价反推更高的保护线换取风险额度。开盘低于或等于保护、持仓已要退出、缺开盘价或开盘资金不足时，确认单当日失效，可由新的合格收盘再次确认。实际正增仓消耗一阶，两阶须分别证实。能加的额度同时受目标、毛敞口及整笔风险限制，整笔风险为迄今逐笔净现金流加全仓保护价清算的最大净亏额，计入买卖费，分母为加仓扣费后权益。用原账的最小成交额门槛。加仓后原保护退出逻辑仍按收盘确认、次开执行。没有为加仓引入腾挪。

## 回放

只用冻结 2024–25 选择期和 28 个已完成段。种子 0 的 R1、A1–A3 全报 L2.8 和 L1，最高按 L2.8 原值选择，同分取 A1、A2、A3 的原次序。最高者的 L2.8 原值达到约 47.30 的精确门槛时，按 EX2 掩码配对种子 0–10 的 R1 与该臂。全池种子 0 同跑冻结 EX1-A 对照和 A1–A3，使用 EX2 已留的全池入口及冻结 3,433 只票，作为副作用诊断。EX2 的 R1 再试路由和台账空头仅用于 L0。所有比较调用 `contract.compare`。加仓确认使用完整日 K，次开用开盘价和当时的权益；原有时点沿底座。单进程、单线程 BLAS，外层 CPU 80%，最多 850 MiB。

按前夜 QQQ/SPY 的 JS1 结构分均值分三态，低于 −0.5 为空头，高于 +0.5 为多头。最高分臂种子 0 L2.8 的实际加仓交易按首加日期与完整代码排序，从首到尾等距抽 10 笔。F0 公开资料偏向有披露的交易，年度数字、7 笔持有样本和 28 段分母另列。F1 大盘按三态核对，板块与个股沿冻结配置。F2/F8 按两年分别报收益和频率、另存月度，Martin 月度未量。F3 沿冻结股票池。F4 使用原日 K 时点与固有代价核对。F5 核对 R1 再试链与名额。F6 沿 EX2 的正股与池外 ETF。F7 沿原信号与成交量输入。
