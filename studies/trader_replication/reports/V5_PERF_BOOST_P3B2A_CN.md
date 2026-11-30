# P3B-2a 美股三人复刻与港股、A 股准入

选择期为 2024-01-02 至 2025-12-31，冻结对照为 `fb2e1c49`。统一冻结名单取自 2026 年 10 月的名单快照，含美股 3,433 只、港股 505 只、A 股 1,697 只，缺期间退市股。股票日线、公司行动和美股官方基准在前复权前截断。种子 0 为完整账户。收益按各版本实际执行的费率计算，Martin 的 A 股试验沿用了美股费率。

11 种子检验沿用预登记。同一种子屏蔽相同的日期与证券格，种子 1–10 各屏蔽 2%。美股用相对加硬对照的两年收益差，港股和 A 股用相对现金的收益差。LB 为均值减两倍标准误。种子检验和偏好消融均使用选择期，2026 留出期保持封存。

**R1 复核后的默认名单为美股 9 人、港股 3 人、A 股 0 人。** Martin 的 A 股回放按买入、卖出各 5 bp 扣费，共享底座的 A 股费率为 7.6 bp、12.6 bp。另有 16 笔 `stop_day0` 在开仓日卖出了当天买入的股票。表中 +128.3% 与 11/11 保留为原撮合条件下的试验记录。

A 股重新评估前，共享引擎须按市场统一取费，按买入批次计算 T+1 可卖股数（含加码），并在开盘、盘中触价、加码三处拦截涨停买入。修复后应按同一冻结选择期重新核对成交、费用与收益。

## 真票命中与行为神似度｜2024–25 收益、回撤与 11 种子

| 市场与版本 | 真票命中、行为神似度 | 2024 / 2025、两年收益、最大回撤、种子检验 |
|---|---|---|
| US Christian Flanders `tier1`（合规修复） | 旧 3/54 → 4/54，多 / 空 336 / 72 笔，胜率 19.6%，实际投入盈亏比 2.13，多 / 空持有中位 1.0 / 1.0 日 | +20.7% / +84.2%，合计 +122.3%，回撤 39.4%，6/11，LB -131.1 pp |
| US Oliver Kell 加硬对照，保留旧版 | 2/30，最多 12 只，成交后单票峰值 30.002228% | +102.7% / +21.9%，合计 +147.1%，回撤 26.0%，0/11，LB +0.0 pp |
| US Evan Medeiros `cap4__limit15`（增效） | 无当地日期台账，多 / 空 479 / 5 笔，胜率 66.5%，实际投入盈亏比 0.79，多 / 空持有中位 3.0 / 3 日 | +31.0% / +6.4%，合计 +39.4%，回撤 13.8%，11/11，LB +6.4 pp |
| HK Mark Minervini `local`（当地准入） | 无当地日期台账，多 / 空 215 / 0 笔，胜率 26.6%，实际投入盈亏比 1.99 | +17.5% / +30.7%，合计 +53.7%，回撤 17.9%，11/11，LB +44.9 pp |
| HK Marios Stamatoudis `local`（当地准入） | 无当地日期台账，多 / 空 393 / 0 笔，胜率 22.0%，实际投入盈亏比 3.10 | +0.5% / +156.1%，合计 +157.4%，回撤 20.3%，11/11，LB +136.1 pp |
| HK Dan Zanger `original`（既有登记复核） | 无当地日期台账，多 / 空 143 / 0 笔，胜率 24.5%，实际投入盈亏比 4.06 | +15.2% / +32.5%，合计 +52.7%，回撤 27.5%，11/11，LB +49.9 pp |
| CN Martin Luk `panel_index`（R1 撤回，历史试验） | 无当地日期台账，多 / 空 253 / 0 笔，胜率 12.0%，实际投入盈亏比 5.13 | +14.7% / +99.1%，合计 +128.3%，回撤 34.5%，11/11，LB +128.1 pp |

Flanders 从 +105.8% 增至 +122.3%，比旧版多买 1 笔，但仍差 1 笔才到 5/54，配对种子也未过增效线。Kell 的两项单旋钮都多买同一笔，组合仍未达到 4/30。加硬对照的费用后单票峰值超过 30%，按预登记保留旧版及其三项 L8 欠账。Evan 从 +32.4% 增至 +39.4%；479 笔多头、5 笔空头，空头样本很少。

港股新增 Mark 和 Marios，Dan 通过既有资格复核。Flanders 按最终美股配置回放，费用后单票峰值为 30.0089%，改用港股 RS 后为 30.0144%。Kell 的港股 RS 版为 30.0069%。三套均超过 30% 上限，未获准入。R1 撤回 Martin 后，A 股默认账户为零。Dan 的既有配置两年收益 +89.1%，11 个种子全正，但有 19 次涨停价加码，退出默认名单。获准的三个港股账户逐笔核对均无空单。

## 美股漏斗与组合选择

第二轮依次验证 Flanders 5 组、Kell 5 组、Evan 3 组双旋钮。下面的单旋钮与组合共 50 行，双下划线连接同时开启的两项。

Flanders 的 EP 放宽、月度梯度放缓和指数阶段门均买到 F20 AFRM、F35 PLTR、F52 IREN、F55 APP。结构止损缓冲保住其中前三笔，隔夜换仓买到 F14 PLTR、F20 AFRM、F60 PL。第二轮将换仓分别与 EP、阶段门配对，另测 EP 与阶段门、月度梯度及结构止损的交互。

Kell 调整形态顺序与扩大预留都比原版多买 K35 MSTR。回踩通道的账户利润贡献从 +114.2 个百分点分别降到 +85.0 和 +68.4，Wedge Pop 从 +21.2 分别变为 −7.4 和 −14.2。扩大预留把未预留的台账交易从 9 笔降到 4 笔，送到引擎却未成交的从 4 笔升到 6 笔。超配独有 K28 CELH，因此优先检验它与两种 MSTR 改动的交互。

Evan 按合计开仓上限、多头限价和空头最长持有期配对。公开基金汇总胜率 63.76%，持有期约 4 日。逐方向的中位数使用已平仓交易的市场交易日差。

各列在每笔台账的匹配窗口内分别计数。前夜预留和开盘 EP 走不同通道，送到引擎的票数可以超过前夜预留数。

| 交易员 / 版本 | 在池 / 已武装 / 已预留 / 送到 / 实买 | 台账成交 ID 或者多 / 空笔数 | 2024 / 2025、两年收益、最大回撤 |
|---|---|---|---|
| Christian Flanders `original` | 50 / 23 / 10 / 21 / 3 | F20、F52、F55 | +22.0% / +68.7%，合计 +105.8%，回撤 40.9% |
| Christian Flanders `guarded` | 50 / 23 / 10 / 21 / 3 | F20、F52、F55 | +22.0% / +68.8%，合计 +106.0%，回撤 40.8% |
| Christian Flanders `index20` | 50 / 23 / 10 / 21 / 2 | F20、F55 | +202.7% / +137.7%，合计 +619.5%，回撤 31.5% |
| Christian Flanders `tier1` | 50 / 23 / 10 / 19 / 4 | F20、F35、F52、F55 | +20.7% / +84.2%，合计 +122.3%，回撤 39.4% |
| Christian Flanders `orders20` | 50 / 23 / 12 / 25 / 1 | F55 | +116.0% / +14.9%，合计 +148.2%，回撤 35.0% |
| Christian Flanders `orders30` | 50 / 23 / 15 / 29 / 2 | F20、F55 | +66.3% / +18.2%，合计 +96.7%，回撤 35.4% |
| Christian Flanders `release1_half` | 50 / 23 / 10 / 21 / 2 | F20、F51 | +187.7% / +46.4%，合计 +321.3%，回撤 41.4% |
| Christian Flanders `release2_zero` | 50 / 23 / 10 / 21 / 1 | F20 | +130.1% / +15.1%，合计 +164.9%，回撤 41.2% |
| Christian Flanders `overbook15` | 50 / 23 / 5 / 20 / 2 | F20、F60 | +76.2% / +2.5%，合计 +80.5%，回撤 34.9% |
| Christian Flanders `rotate_gap` | 50 / 23 / 10 / 21 / 2 | F52、F55 | +222.7% / +62.8%，合计 +425.4%，回撤 35.3% |
| Christian Flanders `rotate_night` | 50 / 23 / 2 / 17 / 3 | F14、F20、F60 | +133.2% / +35.7%，合计 +216.6%，回撤 35.8% |
| Christian Flanders `stop20` | 50 / 23 / 10 / 21 / 3 | F20、F35、F52 | +106.4% / +134.6%，合计 +384.2%，回撤 29.5% |
| Christian Flanders `ep_wide` | 50 / 23 / 10 / 21 / 4 | F20、F35、F52、F55 | +91.0% / +99.3%，合计 +280.7%，回撤 27.7% |
| Christian Flanders `ep_close2` | 50 / 23 / 10 / 18 / 3 | F19、F35、F52 | +88.2% / +41.6%，合计 +166.4%，回撤 32.9% |
| Christian Flanders `month_soft` | 50 / 23 / 10 / 21 / 4 | F20、F35、F52、F55 | +128.2% / +73.1%，合计 +295.1%，回撤 37.6% |
| Christian Flanders `ep_wide__rotate_night` | 50 / 23 / 5 / 20 / 3 | F14、F20、F51 | +97.1% / -23.8%，合计 +50.2%，回撤 37.3% |
| Christian Flanders `tier1__rotate_night` | 50 / 23 / 1 / 15 / 3 | F20、F35、F60 | +80.1% / +77.5%，合计 +219.6%，回撤 33.8% |
| Christian Flanders `ep_wide__tier1` | 50 / 23 / 10 / 19 / 3 | F35、F52、F55 | +24.2% / +88.8%，合计 +134.5%，回撤 29.7% |
| Christian Flanders `ep_wide__month_soft` | 50 / 23 / 10 / 21 / 4 | F20、F35、F52、F55 | +89.5% / +86.1%，合计 +252.8%，回撤 33.7% |
| Christian Flanders `ep_wide__stop20` | 50 / 23 / 10 / 21 / 3 | F20、F35、F52 | +106.8% / +130.3%，合计 +376.2%，回撤 27.3% |
| Oliver Kell `original` | 24 / 18 / 9 / 6 / 2 | K32、K36 | +102.7% / +21.9%，合计 +147.1%，回撤 26.0% |
| Oliver Kell `guarded` | 24 / 18 / 9 / 6 / 2 | K32、K36 | +102.7% / +21.9%，合计 +147.1%，回撤 26.0% |
| Oliver Kell `kind_cycle` | 24 / 18 / 9 / 6 / 3 | K32、K35、K36 | +59.9% / +16.6%，合计 +86.5%，回撤 26.5% |
| Oliver Kell `orders20` | 24 / 18 / 14 / 9 / 3 | K32、K35、K36 | +28.1% / +17.7%，合计 +50.8%，回撤 24.8% |
| Oliver Kell `orders30` | 24 / 18 / 14 / 9 / 2 | K32、K35 | +41.2% / +1.9%，合计 +43.9%，回撤 29.4% |
| Oliver Kell `release1_half` | 24 / 18 / 9 / 6 / 2 | K32、K36 | +99.0% / +12.7%，合计 +124.3%，回撤 29.8% |
| Oliver Kell `release1_zero` | 24 / 18 / 9 / 6 / 2 | K32、K36 | +99.0% / +13.6%，合计 +125.9%，回撤 29.8% |
| Oliver Kell `overbook15` | 24 / 18 / 3 / 3 / 2 | K28、K32 | +110.4% / -6.5%，合计 +96.8%，回撤 27.4% |
| Oliver Kell `rotate_gap` | 24 / 18 / 9 / 6 / 2 | K32、K36 | +109.5% / +17.6%，合计 +146.5%，回撤 25.9% |
| Oliver Kell `rotate_night` | 24 / 18 / 3 / 3 / 2 | K28、K32 | +77.3% / +12.0%，合计 +98.7%，回撤 27.6% |
| Oliver Kell `stop20` | 24 / 18 / 9 / 6 / 2 | K32、K35 | +81.7% / +15.1%，合计 +109.2%，回撤 25.6% |
| Oliver Kell `stop30` | 24 / 18 / 9 / 6 / 2 | K32、K35 | +67.2% / +13.3%，合计 +89.4%，回撤 25.6% |
| Oliver Kell `kind_cycle__overbook15` | 24 / 18 / 3 / 3 / 1 | K32 | +99.4% / +24.8%，合计 +148.8%，回撤 25.9% |
| Oliver Kell `orders20__overbook15` | 24 / 18 / 3 / 3 / 2 | K28、K32 | +74.2% / -1.0%，合计 +72.6%，回撤 28.0% |
| Oliver Kell `orders20__kind_cycle` | 24 / 18 / 14 / 9 / 3 | K32、K35、K36 | +34.6% / +28.1%，合计 +72.5%，回撤 25.6% |
| Oliver Kell `kind_cycle__release1_half` | 24 / 18 / 9 / 6 / 3 | K32、K35、K36 | +56.0% / +2.9%，合计 +60.5%，回撤 28.7% |
| Oliver Kell `orders20__release1_zero` | 24 / 18 / 14 / 9 / 3 | K32、K35、K36 | +26.6% / +0.8%，合计 +27.6%，回撤 29.6% |
| Evan Medeiros `original` | 无日期台账 | 636 / 5 | +27.2% / +4.1%，合计 +32.4%，回撤 13.9% |
| Evan Medeiros `guarded` | 无日期台账 | 636 / 5 | +27.2% / +4.1%，合计 +32.4%，回撤 13.9% |
| Evan Medeiros `cap4` | 无日期台账 | 617 / 5 | +33.6% / +3.6%，合计 +38.3%，回撤 11.3% |
| Evan Medeiros `cap6` | 无日期台账 | 632 / 5 | +26.6% / +4.3%，合计 +32.1%，回撤 13.9% |
| Evan Medeiros `cap8` | 无日期台账 | 636 / 5 | +27.3% / +4.0%，合计 +32.3%，回撤 13.9% |
| Evan Medeiros `slots10` | 无日期台账 | 579 / 5 | +26.8% / +4.0%，合计 +31.8%，回撤 14.0% |
| Evan Medeiros `size125` | 无日期台账 | 694 / 5 | +21.5% / +7.9%，合计 +31.1%，回撤 13.6% |
| Evan Medeiros `limit15` | 无日期台账 | 492 / 5 | +24.8% / +10.9%，合计 +38.5%，回撤 14.1% |
| Evan Medeiros `long8` | 无日期台账 | 648 / 5 | +28.7% / +2.6%，合计 +32.1%，回撤 11.1% |
| Evan Medeiros `short4` | 无日期台账 | 637 / 5 | +27.2% / +4.2%，合计 +32.5%，回撤 13.9% |
| Evan Medeiros `cap4__limit15` | 无日期台账 | 479 / 5 | +31.0% / +6.4%，合计 +39.4%，回撤 13.8% |
| Evan Medeiros `cap4__short4` | 无日期台账 | 617 / 5 | +33.6% / +3.3%，合计 +38.0%，回撤 11.3% |
| Evan Medeiros `limit15__short4` | 无日期台账 | 493 / 5 | +24.8% / +11.0%，合计 +38.6%，回撤 14.1% |

### 招牌通道与正式候选

下表使用种子 0 的实际开仓数。Flanders 保留 EP 与 S4，Kell 保留回踩、Wedge Pop 与 S5，Evan 分开核对双边短持均值回归。

| 美股正式候选 | 通道与开仓数 | 相对加硬对照的 11 种子 | 逐笔冷回放 |
|---|---|---|---|
| Christian Flanders `tier1` | brk_c 6、ep_c 95、pb_c 225、pp_c 2、s_r200:short 72、vcp_c 8 | 6/11，LB -131.1 pp | 一致，资金复核通过 |
| Oliver Kell `guarded` | brk_c 77、cross_c 3、ib2_c 1、pb_c 483、pop_c 36、s_lim10:short 7、s_lim20:short 26、vcp_c 24 | 0/11，LB +0.0 pp | 最多 12 只，费用后单票峰值 30.0022%，超限 |
| Evan Medeiros `cap4__limit15` | mrl 479、mrs:short 5 | 11/11，LB +6.4 pp | 一致，资金复核通过 |
| Evan Medeiros `limit15__short4` | mrl 493、mrs:short 5 | 11/11，LB +5.7 pp | 一致，资金复核通过 |
| Evan Medeiros `limit15` | mrl 492、mrs:short 5 | 11/11，LB +5.6 pp | 一致，资金复核通过 |
| Evan Medeiros `cap4` | mrl 617、mrs:short 5 | 11/11，LB +4.3 pp | 一致，资金复核通过 |

### 换仓逐笔归因

每笔新仓按平仓时实际投入收益计算。旧仓按卖出价至第 5、10、20 个市场交易日收盘的反事实收益计算。表中每个数为新仓收益减旧仓收益的均值。括号内为同时有两端数据的已完成替换数。

| 交易员 / 候选 | 5 日净差（笔） | 10 日净差（笔） | 20 日净差（笔） | 已完成新仓平均 R | 归因判定 |
|---|---|---|---|---|---|
| Christian Flanders `rotate_gap` | -4.1%（22） | -3.0%（22） | -1.7%（22） | +1.14 | 淘汰 |
| Christian Flanders `rotate_night` | +4.7%（5） | +7.2%（5） | +13.3%（5） | +12.66 | 净差通过，真票另审 |
| Oliver Kell `rotate_gap` | +1.6%（52） | -0.8%（52） | -2.9%（49） | +2.04 | 淘汰 |
| Oliver Kell `rotate_night` | -1.4%（31） | -3.0%（30） | -4.4%（29） | -0.20 | 淘汰 |
| Christian Flanders `ep_wide__rotate_night` | +8.4%（5） | +11.3%（5） | +18.5%（5） | +12.28 | 净差通过，真票另审 |
| Christian Flanders `tier1__rotate_night` | +4.3%（11） | +10.6%（11） | +9.4%（11） | +5.82 | 净差通过，真票另审 |

### 偏好 ON / OFF

ON 使用相同形态、风控与执行下的原偏好。OFF 同时移除偏好模型及其资格阈值，按前一收盘 RS 排序。表中并列两套账户的选择期结果。

| 市场 / 交易员 | 两年收益 ON / OFF | 真票 ON / OFF | 登记状态 |
|---|---|---|---|
| US Christian Flanders | +122.3% / -7.6% | 4/54 / 3/54 | ON |
| US Oliver Kell | +147.1% / -44.1% | 2/30 / 1/30 | 保留旧版 ON，消融只作归因 |
| US Evan Medeiros | 无偏好模型 | — | 不适用 |
| HK Mark Minervini | +24.4% / +53.7% | 无当地台账 | OFF |
| HK Marios Stamatoudis | +130.4% / +157.4% | 无当地台账 | OFF |
| HK Dan Zanger | 无偏好模型 | — | 不适用 |
| CN Martin Luk | +128.3% / -21.9% | 无当地台账 | R1 撤回，两列均为历史试验 |

## 港股和 A 股全量筛选

A 股核查逐笔覆盖开仓和加码。成交价和前收按同一复权因子换回成交日价格，再按分比较涨停价。板块、成交日和冻结名单的证券名称决定涨幅档位；该名单没有逐日 ST 名称沿革。

下表将每笔涨停价买入与引擎记下的成交时点逐一匹配。最后一列只计收盘加码。五人逐人串行重放，七个配置的逐笔和曲线摘要均与原冷回放一致，峰值 RSS 413.05 MiB。

| A 股交易员 | 配置 | 开盘涨停开仓 | 盘中触价涨停开仓 | 收盘涨停加码 |
|---|---|---:|---:|---:|
| Mark Minervini | 原配置 | 3 | 0 | 7 |
| Qullamaggie | 原配置 | 0 | 1 | 10 |
| Qullamaggie | 本地 RS | 0 | 1 | 10 |
| Marios Stamatoudis | 原配置 | 0 | 2 | 68 |
| Marios Stamatoudis | 本地 RS | 0 | 2 | 69 |
| Dan Zanger | 原配置 | 0 | 0 | 19 |
| Martin Luk | 面板指数 | 0 | 0 | 0 |

Martin 的 309 笔开仓或加码均避开了涨停价，但另有 16 笔当日止损违反 T+1。每个版本单独计数，同一交易员的两行可能包含同一笔成交。逐笔复算入口为同机工作目录中的 `cn_limit_phases.py`，分市场数据在 2025-12-31 截断。

每人均保留原口径。Flanders 的 final_us 和 final_local 以本轮美股 tier1 重算。Kell 保留原美股版，另列加硬及本地偏好对照。本地 RS 适配只清除偏好分及其门槛，保留基础价格和流动性筛选。

| 市场 / 交易员 / 配置 | 逐笔与行为检验 | 2024 / 2025、两年收益、最大回撤 | 11 种子、独立资金审计或淘汰原因 |
|---|---|---|---|
| HK Mark Minervini `original` | 年开仓 114 / 72，胜率 28.5% | +0.9% / +23.4%，合计 +24.4%，回撤 19.9% | 11/11，LB +23.5 pp，逐笔及曲线一致，375 次开仓或加码，单票峰值 25.00%，最多 12 只 |
| HK Mark Minervini `local` | 年开仓 117 / 98，胜率 26.6% | +17.5% / +30.7%，合计 +53.7%，回撤 17.9% | 11/11，LB +44.9 pp，逐笔及曲线一致，415 次开仓或加码，单票峰值 25.00%，最多 12 只，登记 |
| HK Christian Flanders `original` | 年开仓 175 / 129，胜率 15.5% | -6.7% / +32.1%，合计 +23.2%，回撤 27.6% | 旧美股基础上的初筛 |
| HK Christian Flanders `guarded` | 年开仓 175 / 129，胜率 15.5% | -6.7% / +32.1%，合计 +23.3%，回撤 27.6% | 旧美股基础上的初筛 |
| HK Christian Flanders `local` | 年开仓 164 / 158，胜率 15.5% | +18.3% / +66.4%，合计 +96.9%，回撤 23.0% | 旧美股基础上的初筛 |
| HK Christian Flanders `final_us` | 年开仓 111 / 128，胜率 18.1% | -7.5% / +20.0%，合计 +11.0%，回撤 31.1% | 11/11，LB +4.5 pp，最多 12 只，费用后单票峰值 30.0089%，超限 |
| HK Christian Flanders `final_local` | 年开仓 117 / 132，胜率 18.1% | +95.7% / +28.8%，合计 +152.1%，回撤 22.1% | 11/11，LB +136.3 pp，最多 12 只，费用后单票峰值 30.0144%，超限 |
| HK Qullamaggie `original` | 年开仓 154 / 113，胜率 30.3% | -13.1% / +37.7%，合计 +19.6%，回撤 29.6% | market_return_or_drawdown |
| HK Qullamaggie `local` | 年开仓 183 / 122，胜率 27.9% | -10.5% / +61.6%，合计 +44.6%，回撤 27.9% | market_return_or_drawdown |
| HK Oliver Kell `original` | 年开仓 345 / 372，胜率 11.2% | -16.9% / -15.0%，合计 -29.4%，回撤 33.5% | two_year_return，daily_entry_cap，gross_guards，explicit_daily_cap，market_return_or_drawdown |
| HK Oliver Kell `guarded` | 年开仓 345 / 372，胜率 11.2% | -16.9% / -15.0%，合计 -29.4%，回撤 33.5% | two_year_return，market_return_or_drawdown |
| HK Oliver Kell `local` | 年开仓 399 / 412，胜率 10.4% | +6.0% / +29.3%，合计 +37.1%，回撤 27.6% | 11/11，LB +33.8 pp，最多 12 只，费用后单票峰值 30.0069%，超限 |
| HK Clement Ang `original` | 年开仓 540 / 532，胜率 17.8% | -19.4% / -14.0%，合计 -30.7%，回撤 30.7% | two_year_return，market_return_or_drawdown |
| HK Clement Ang `local` | 年开仓 564 / 609，胜率 16.6% | -5.8% / -9.7%，合计 -14.9%，回撤 31.0% | two_year_return，market_return_or_drawdown |
| HK Marios Stamatoudis `original` | 年开仓 157 / 214，胜率 23.0% | +2.4% / +124.9%，合计 +130.4%，回撤 13.8% | 11/11，LB +113.4 pp，逐笔及曲线一致，448 次开仓或加码，单票峰值 25.02%，最多 13 只 |
| HK Marios Stamatoudis `local` | 年开仓 173 / 220，胜率 22.0% | +0.5% / +156.1%，合计 +157.4%，回撤 20.3% | 11/11，LB +136.1 pp，逐笔及曲线一致，472 次开仓或加码，单票峰值 25.02%，最多 12 只，登记 |
| HK Martin Luk `original` | 缺官方美股基准 | 无账户 | error: official daily-K benchmarks (US.QQQ, US.IWM) missing from A['benchmarks']; set index_source="panel" explicitly to use panel indexes |
| HK Martin Luk `local` | 缺官方美股基准 | 无账户 | error: official daily-K benchmarks (US.QQQ, US.IWM) missing from A['benchmarks']; set index_source="panel" explicitly to use panel indexes |
| HK Martin Luk `panel_index` | 年开仓 156 / 141，胜率 16.7% | -33.5% / +38.1%，合计 -8.1%，回撤 44.6% | two_year_return，market_return_or_drawdown |
| HK Martin Luk `panel_index_rs` | 年开仓 155 / 140，胜率 19.6% | -8.7% / -8.5%，合计 -16.5%，回撤 37.1% | two_year_return，market_return_or_drawdown |
| HK Dan Zanger `original` | 年开仓 71 / 72，胜率 24.5% | +15.2% / +32.5%，合计 +52.7%，回撤 27.5% | 11/11，LB +49.9 pp，逐笔及曲线一致，173 次开仓或加码，单票峰值 29.99%，最多 6 只，登记 |
| CN Mark Minervini `original` | 年开仓 119 / 117，胜率 27.7% | +10.0% / +19.3%，合计 +31.2%，回撤 21.4% | 11/11，LB +29.8 pp，涨停开仓 3 笔、加码 7 笔，淘汰 |
| CN Mark Minervini `local` | 年开仓 161 / 142，胜率 23.3% | -24.5% / +56.0%，合计 +17.9%，回撤 33.1% | market_return_or_drawdown |
| CN Christian Flanders `original` | 年开仓 160 / 75，胜率 11.1% | -19.7% / +76.4%，合计 +41.6%，回撤 43.5% | 旧美股基础上的初筛 |
| CN Christian Flanders `guarded` | 年开仓 160 / 75，胜率 11.1% | -19.8% / +76.5%，合计 +41.6%，回撤 43.5% | 旧美股基础上的初筛 |
| CN Christian Flanders `local` | 年开仓 126 / 193，胜率 9.9% | -23.0% / +38.8%，合计 +6.9%，回撤 36.9% | 旧美股基础上的初筛 |
| CN Christian Flanders `final_us` | 年开仓 144 / 85，胜率 12.2% | -18.5% / +66.7%，合计 +35.9%，回撤 42.5% | market_return_or_drawdown |
| CN Christian Flanders `final_local` | 年开仓 144 / 154，胜率 12.1% | -6.3% / +13.2%，合计 +6.1%，回撤 38.7% | market_return_or_drawdown |
| CN Qullamaggie `original` | 年开仓 246 / 203，胜率 28.8% | +12.2% / +40.5%，合计 +57.6%，回撤 14.4% | 11/11，LB +55.6 pp，涨停开仓 1 笔、加码 10 笔，淘汰 |
| CN Qullamaggie `local` | 年开仓 243 / 209，胜率 26.4% | +12.9% / +37.9%，合计 +55.7%，回撤 15.3% | 11/11，LB +52.2 pp，涨停开仓 1 笔、加码 10 笔，淘汰 |
| CN Oliver Kell `original` | 年开仓 402 / 385，胜率 11.6% | -10.2% / +52.4%，合计 +36.9%，回撤 29.5% | daily_entry_cap，gross_guards，explicit_daily_cap，market_return_or_drawdown |
| CN Oliver Kell `guarded` | 年开仓 402 / 385，胜率 11.6% | -10.2% / +52.4%，合计 +36.9%，回撤 29.5% | market_return_or_drawdown |
| CN Oliver Kell `local` | 年开仓 439 / 427，胜率 8.7% | -29.4% / +25.9%，合计 -11.2%，回撤 45.2% | two_year_return，market_return_or_drawdown |
| CN Clement Ang `original` | 年开仓 680 / 631，胜率 17.8% | -22.6% / -6.8%，合计 -27.8%，回撤 29.7% | two_year_return，market_return_or_drawdown |
| CN Clement Ang `local` | 年开仓 684 / 693，胜率 16.4% | -25.5% / +0.4%，合计 -25.2%，回撤 31.2% | two_year_return，market_return_or_drawdown |
| CN Marios Stamatoudis `original` | 年开仓 364 / 438，胜率 24.2% | +33.5% / +139.9%，合计 +220.4%，回撤 25.8% | 11/11，LB +216.5 pp，涨停开仓 2 笔、加码 68 笔，淘汰 |
| CN Marios Stamatoudis `local` | 年开仓 363 / 422，胜率 24.5% | +37.0% / +114.9%，合计 +194.4%，回撤 24.0% | 11/11，LB +178.8 pp，涨停开仓 2 笔、加码 69 笔，淘汰 |
| CN Martin Luk `original` | 缺官方美股基准 | 无账户 | error: official daily-K benchmarks (US.QQQ, US.IWM) missing from A['benchmarks']; set index_source="panel" explicitly to use panel indexes |
| CN Martin Luk `local` | 缺官方美股基准 | 无账户 | error: official daily-K benchmarks (US.QQQ, US.IWM) missing from A['benchmarks']; set index_source="panel" explicitly to use panel indexes |
| CN Martin Luk `panel_index` | 年开仓 126 / 127，胜率 12.0% | +14.7% / +99.1%，合计 +128.3%，回撤 34.5% | 11/11，LB +128.1 pp，逐笔及曲线一致，309 次开仓或加码，单票峰值 30.00%，最多 8 只，R1 因费率与 T+1 撤回 |
| CN Martin Luk `panel_index_rs` | 年开仓 162 / 154，胜率 14.8% | -7.3% / -15.8%，合计 -21.9%，回撤 48.6% | two_year_return，market_return_or_drawdown |
| CN Dan Zanger `original` | 年开仓 101 / 148，胜率 20.2% | +36.4% / +38.7%，合计 +89.1%，回撤 34.9% | 11/11，LB +72.9 pp，涨停加码 19 笔，退出 A 股默认名单 |

## 复算与验收

复算入口为工作目录 `/root/replication-jobs/p3b2a/` 内的 `research.py`、`follow_us.py` 与 `confirm.py`。逐笔命中和换仓新旧收益在 `screen_us.jsonl`，每个通过种子阈值的候选在 `confirm_<市场>_<交易员>.json` 留有冷回放及资金审计，11 个种子的完整收益在 `seed_*.json`。逐笔摘要覆盖成交、费用及期末状态，曲线摘要按 float64 字节计算。

### 首次登记与验收（历史提交 `af44236b`）

在 `feat/v5-perf-boost-20261123` 上使用项目虚拟环境，按市场串行重算。预登记 SHA256 为 `a9b116ea421d5413f378b8b0195f6a5bf1bc2781af908e5ac07340c80a5795a4`。所有计算命令共用此前缀：

```bash
PY=(nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /opt/opend-us-options/.venv/bin/python -B)
J=/root/replication-jobs/p3b2a
"${PY[@]}" scripts/lint_trader_base.py --write-debt-shrink
"${PY[@]}" scripts/lint_trader_base.py
for d in custody studies/trader_replication studies/trader_screens; do
  "${PY[@]}" -m unittest discover -s "$d/tests"
done
for m in us hk cn; do "${PY[@]}" "$J/verify_registry.py" "$m"; done
"${PY[@]}" "$J/merge_receipts.py"
"${PY[@]}" -m studies.trader_replication.invariants --markets us --json --evidence "$J/evidence.json"
"${PY[@]}" -m studies.trader_replication.invariants --markets us hk cn --json --evidence "$J/evidence.json"
"${PY[@]}" -m studies.trader_replication.replicability --mode frozen --format json
"${PY[@]}" "$J/smoke.py"
```

首次验收从当时的注册表重放美股 9、港股 3、A 股 1 个账户。每个准入版本的逐笔与净值曲线 SHA256 均与研究冷回放相同，保留的美股旧版与 `fb2e1c49` 基线相同。美股全盘原始规模为 752 个交易日 × 3,433 只股票。首次美股登记复核在主机内存紧张时以状态 143 中断，续跑使用同一有界面板的无损只读磁盘映射；重载时核对面板截止日和官方基准摘要，重复执行仍逐笔一致。

正式候选的选择期冷回放峰值为 811.8 MiB，最终登记重放峰值为 815.7 MiB。美股保留版 Kell 的偏好消融峰值为 623.7 MiB。三个市场的偏好开关、种子、数据和成交明细均可在同机工作目录复核。

| 不变量 CLI | 登记账户 | 用时（秒） | 峰值 RSS（MiB） | 红灯条目 | 相对基线新增 |
|---|---:|---:|---:|---:|---:|
| `fb2e1c49` 全市场 | 11 | 94.4 | 136.8 | 10 | 基线 |
| US | 9 | 83.9 | 140.3 | 4 | 0 |
| ALL | 13 | 127.5 | 140.4 | 4 | 0 |
| HK | 3 | 21.7 | 140.5 | 1 | 0 |
| CN | 1 | 28.4 | 140.5 | 1 | 0 |

补齐涨停成交时点后复跑，美股为 95.2 秒、140.73 MiB，三市场为 120.0 秒、140.70 MiB。两次复核的红灯各为 4 项，与表中的同范围结果一致。

红灯按类别、交易员 / 市场和检查名与同机旧提交比较。三市场最终剩余四项。

- `oliver_kell/us / daily_entry_cap` — max_position=0.15, max_open=12, daily_cap=0
- `oliver_kell/us / real_evidence` — daily_entry_cap
- `shared / data_prefix` — Violation: 2025-01-31: future split already changes open at the shared panel boundary
- `gate / resource_budget` — 127.476 s, 140.41 MiB

`shared/data_prefix` 揭示旧的无界复权路径会被未来拆股改写；本轮使用的 `bounded_data_prefix` 通过。Kell 的账户记录已经补齐，原有合计日开仓限制仍缺失。用时阈值保持 60 秒，完整命令输出和退出状态可在工作目录查阅。真实价格样本按固定顺序扩展，Evan 的见证次数为 2。正式和 provisional 看板分别按美股 9 人、港股 3 人和 A 股 1 人核对预期 ID 并完成渲染，复用了实际入口和离线快照。

| 完整单测目录 | 运行数 | 结果 |
|---|---:|---|
| `custody/tests` | 273 | OK (skipped=1) |
| `studies/trader_replication/tests` | 1249 | OK (skipped=14, expected failures=1) |
| `studies/trader_screens/tests` | 105 | OK (skipped=1) |
| `studies/christian_flanders/tests` | 36 | OK |
| `studies/evan_medeiros/tests` | 16 | OK |
| `studies/martin_luk/tests` | 592 | OK (skipped=5) |
| `studies/marios_stamatoudis/tests` | 35 | OK |
| `studies/mark_minervini/tests` | 21 | OK (skipped=3) |
| `studies/dan_zanger/tests` | 37 | OK |

市场覆盖递归合并嵌套字段，保留未指定的同级参数。L4、L6、L8、L9、L11 和 L12 对各市场的生效配置执行，L10 检查登记字段，L14 检查实际 Python 导入。无本地日期台账时允许移除美股偏好门槛并按前收 RS 排序；带本地日期台账时仍检查当地偏好模型。美港分市场刷新比较表的离线冒烟也已通过。

基础 lint 为 0 项新增违规。欠账棘轮清除 L8 四项（Flanders 三项、Evan 一项）、L12 一项（Flanders）和 L15 六项来源登记。L9 此前已为零。Kell 仍有三项 L8。Mark、Marios、Dan 仍有各自原有 L12 市况机制欠账，报告按原交易员键统计。`replicability --mode frozen` 通过。Martin 的旧 WF03 回放器现在可以接收公共规则中关闭的赢家折扣和换仓字段，启用这两项会明确报错；历史成交规则与数据未改。

### R1 复核与验收

默认登记按交易员和市场计数，共 12 个账户。美股保留原 9 人，港股为 Mark Minervini、Marios Stamatoudis、Dan Zanger。Martin 的 A 股配置、画像中的当地机制声明和默认看板入口均已撤回。A 股默认看板仍提供收盘和盘中临时视图。

横向比对使用 Evan 原生双边系统生成的空头入场、对应股票池和同一套账户规则计算独立空头账户。回归用登记配置在合成日线上产生实际模拟成交，核对空头平仓数、账户收益和安慰剂股票池。单独刷新 Dan 的 A 股比较时，会删除主版本旧行，保留独立登记的 R13 版本。

L11 与不变量门禁按台账行识别交易市场，覆盖未加交易所前缀的港股五位代码和 A 股六位代码。L6 检查选择期起止日期的格式和顺序。画像中的嵌套规则与实际运行规则逐叶核对。置信度回放默认取该市场的登记名单，显式传入空名单时为零人。

L8 的历史豁免按市场生效。若给 Kell 增加港股，合计日开仓上限、费用计入总仓位和批次总仓位检查均会触发 L8。相对 `af44236b`，欠账表只把三名已登记港股交易员原有的 L12 市况欠账拆成独立港股键，原键只覆盖美股。迁移后再清掉任一市场键，其他市场的存量欠账也不能将它恢复。

R1 从最终注册表串行重放全部 12 个账户。每个账户的逐笔成交和净值曲线 SHA256 均与原选择期对照一致。美股 9 户的进程峰值 RSS 为 817.3 MiB，港股 3 户为 202.8 MiB。两次不变量验收按类别、对象、检查名与 `af44236b` 逐项比对。

| R1 不变量门禁 | 登记账户 | 用时 | 峰值 RSS | 原有红灯 | 新增红灯 |
|---|---:|---:|---:|---:|---:|
| 美股 | 9 | 91.0 秒 | 140.97 MiB | 4 | 0 |
| 美、港、A | 12 | 123.3 秒 | 140.86 MiB | 4 | 0 |

两个命令均以状态 1 退出。共同保留的四项为 Kell 的日开仓上限及相应账户证据、共享面板旧复权路径的前缀检查，以及门禁的 60 秒运行预算。

另用撤回前归档的 Martin A 股配置冷回放，成交和净值摘要与原记录一致。16 笔当日止损在 2024、2025 年各 8 笔，首笔为 2024-01-26 的 SH.603099，末笔为 2025-11-26 的 SZ.002639。这次核对峰值 RSS 为 417.0 MiB。

`replicability --mode frozen` 通过。三市场正式与 provisional 看板按 9 / 3 / 0 人渲染，通过名单核查。A 股的回归测试分别检查两个渲染结果均为零行。

在真实美股冻结面板上复核 Evan 的比较列，双边账户多头平仓 476 笔、期末持有 3 笔，空头平仓 5 笔、期末持有 0 笔。独立空头账户也平仓 5 笔，4 胜 1 负，平均持有 3.4 个交易日，两年收益 +0.4024%，最大回撤 0.80%。核对使用原生入场、规则及股票池，峰值 RSS 为 709.8 MiB。

| R1 全量单测目录 | 测试数 | 结果 |
|---|---:|---|
| `custody/tests` | 278 | OK，跳过 1 |
| `studies/trader_replication/tests` | 1,254 | OK，跳过 14，预期失败 1 |
| `studies/trader_screens/tests` | 106 | OK，跳过 1 |
| `studies/martin_luk/tests` | 592 | OK，跳过 5 |

L1–L15 输出 0 项违规，`--write-debt-shrink` 确认欠账无需再缩减。逐户摘要、Martin 成交明细、Evan 双边与独立空头列，以及本轮门禁原始输出保存在同机 `/root/replication-jobs/p3b2a/r1/`。

### R2 结案

按 P3B-1 登记范围复核，Minervini 和 Marios 当时均未获港股准入。两人的美、港 L12 记录已依据各自的一手市况资料、渐进风险机制和既有研究登记显式豁免。P3B-2a 港股 ON/OFF 测的是偏好排序，不能据此估算指数过滤本身的效应。欠账表仅保留 Dan 的美股键和原已登记港股的拆分键。三个市场仍为 9 / 3 / 0 个默认账户。

部分刷新比较表已通过含退役缓存版本的实际 `compare.json` 渲染测试。L11 和不变量门禁统一按台账代码判定市场。
