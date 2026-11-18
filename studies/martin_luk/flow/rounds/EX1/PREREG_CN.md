# EX1 执行预登记

## 机制出处

| 机制 | 环节 | 状态 | 证据 |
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

## 对账与假设

冻结 PF0 的 L0 逐笔 SHA 和 C2 账户 SHA 已复现。37 个喂入股日中实际成交 14 个。21 个因 1 ADR 上限被拒，其中两段在首日收盘和次日开盘均已不足半段，属日 K 固有代价。CRCL 另有一次在两日低点有效时因缺前日 ADR 被拒。C2 独有成交共 121 笔，其中 88 笔在 PF0 未产生对应重试供单。原始目标资料和重试履历在诊断文件中对齐。选股沿 DK2-a 冻结。

| 方案 | 改动 | 出处与可检验假设 |
| --- | --- | --- |
| EX1-A | 多头保留信号日及前一日低点之较低者。移除 1 ADR 上限及对 ADR 值的依赖。成交价仍为收盘近似，沿现有含费风险定仓，每笔至多 0.5% 风险，入场至多 30% 权重。 | 原话⑥⑦、用户要求第 34 条、DK4 与本轮对账。宽结构可以缩仓参与。取消 ADR 门槛是日 K 执行译法。 |
| EX1-B | A 的保护价与顺序在信号日收盘冻结，统一下一交易日开盘买多。开盘价必须高于保护价并按实际开盘价重算风险，缺价或低开穿线则取消。成交日收盘起评估保护；保留现有 3R/5R 和 9 EMA 管理。 | 用户允许 T+1/T+2，并要求日 K 原生时点。次开代理是工程假设。量化严格时点对 A 的成交损失与账户影响。 |
| EX1-C | B 的首仓增加 1.5% 权重上限。用 DK5 的两次独立收盘证实、+1R/+2R 且收在 9 EMA 之上，依次在次开尝试达到 15%/30%。按 DK5 的当前保护线与成交后成本约束加仓，保护用当前线、确认收盘 9 EMA 减半 ATR、加仓后均价三者中的最高值。沿 DK5 的含费全仓加仓风险上限 1%。 | 用户第 28、34 条、原话⑥⑦和 DK5。把仓位集中在已经证实的交易，查看有仓位的半段捕获能否增加。15% 阶梯和 1% 加仓风险上限沿用 DK5 的日 K 译法。 |

保留底座空头供单、同票重试资格、池和每日名额。L0 仍提示相同 37 个股日与三笔空头台账日期，之后只能走原因果重试。全池冻结在 3,433 只正股，入口、排序特征和种子扰动均沿 DK2-a。收盘拟成交用明示的 preclose 近似。次开交易的顺序取信号日前夜，交易日开盘以后数据只用于当日持仓管理。保护用收盘跌破判定，安排下一有效开盘执行。主动仓位限额 30%，价格和权益变化后可越线。未完成末日订单到期。

## 选择和验证

仅用已用选择段 2024–25、28 个完成段。L2.8 采用固定 v4，每臂跑 L0 和全池种子 0，另复算无杠杆种子 0 作为收益检查。L0 为不可比诊断，列分数、离 80 的距离与行为。明显前进预定义为 L0 种子 0 达到 80，或分数越过基线分数加 3 的门槛且多吃到至少一段非日 K 固有代价的半段。符合者跑全池的种子 1–10，基线复用已冻结的 11 个 DK2-a 路径并复查种子 0 的逐笔 SHA。只看既有数据，2026 留出关闭。

全池明显变差预定义为同口径配对 v4 下降超过 3 分，或时点不同且两年收益任一年降逾 15 个百分点并少吃到至少一段半段。胜率与笔数分别核对 ≤35% 和每年 ≥52 笔，检查单日新开和同时持仓上限。可比的 11 路径另列配对均值与 SE，时点不同者只列两组原值和实测副作用。无全池晋升安排。日 K 固有代价从执行归因中单列，冻结 v4 的 28 段分母保持。

单进程，CPU 80%，内存 850 MiB，关闭 swap，BLAS 单线程。时间截断单测、逐笔及每日权益独立复算、固定规则十笔抽查，均在此选择期完成。
