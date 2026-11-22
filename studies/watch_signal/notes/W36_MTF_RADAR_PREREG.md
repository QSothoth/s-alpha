# W36 预登记：按市场切分的多周期状态雷达（MTF Radar）及与 1m 基线对比

登记日期：2026-11-22。本预登记在代码编写与任何盲测执行之前冻结；跑完后不改写本文件、不回改参数与通过线，最终结果写入 `studies/watch_signal/reports/W36_MTF_RADAR_RESULTS_CN.md`。

## 1. 背景与目标

现行 [watch/smc_watch.py](../../../watch/smc_watch.py) 基于 1 分钟 K 线逐根触发 B/S 结构事件。W1–W35 历史研究证明：1m B/S 在扣双边成本后净期望为负，日均信号条数多、噪声高，不适合直接服务于“中线重点关注个股 + 盘中/波段做 T”的状态观察。

本轮目标：
1. **保留原 1m 模式完全不变**（零回归，原测试全绿）。
2. **新增按市场切分的多周期状态雷达模块 `watch/mtf_radar.py`**，支持 `--once` 单次快照模式（适配盘中定时巡检，含状态跃迁去重）与持续看板模式，输出只读状态卡片与 JSON。
3. **采用趋势动量 + 结构转折双轨融合**：顶层日线定背景（Oliver Kell 简化 Cycle + 均线/ATR），中层大分钟定战场与偏离度（Brian Shannon 5 日折算均线 + EMA20 + 锚定/当日 VWAP + SMC 确认摆动高低点与 FVG），底层小分钟抓结构转折扳机（SWEEP/TURN/CHoCH/BOS）。
4. **在开发会话完全不可见的隔离盲测集上**，将新雷达与旧 1m `smc_watch.py` 基线及同池同期随机基线进行一次性公平配对评测，验证其降噪效果、方向准确率、扣成本收益与预警能力是否真正优于旧 1m 模式。

## 2. 按市场独立切分的周期配置（冻结，不做网格搜索）

| 市场 | 常规交易时段（剔除竞价与午休） | 顶层 | 中层（战场） | 底层（扳机） | 中层 5 日折算 SMA | 大盘指数 | 双边成本 |
|---|---|---|---|---|---:|---|---:|
| `US` | `09:31–16:00 ET`（390m） | `D1` | `65m`（6根/日，由 1m×65 或 5m×13 精确聚合） | `15m`（26根/日） | `30` | `US.SPY` | `5 bp` |
| `CN` | `09:31–11:30` + `13:01–15:00`（240m） | `D1` | `60m`（4根/日）+ 辅助 `120m`（2根/日） | `15m`（16根/日） | `20`（60m） | `SH.000300` | `15 bp` |
| `HK` | `09:31–12:00` + `13:01–15:59/16:00`（剔除 09:30 开盘竞价与 16:00 收盘竞价，330m） | `D1` | `30m`（11根/日，上午5+下午6） | 候选 `H1: 5m` / `H2: 15m`（仅开发集二选一冻结） | `55` | `HK.800000` | `10 bp` |

> 说明：港股 330m 无法被 60m 整除，因此固定以 30m 为中层；开发阶段仅在 `/var/tmp/watch-mtf-dev-data/hk/` 上比较 `H1 (D1+30m+5m)` 与 `H2 (D1+30m+15m)`，冻结唯一默认配置后进入 Code Review 与盲测，不再改动。美股固定唯一配置 `U1 (D1+65m+15m)`；A 股固定 `C1 (D1+60m[辅120m]+15m)`。

## 3. 严格因果性规范（零未来函数红线）

在任意评估时刻 $t$：
1. 日线仅允许使用**严格早于当日（$\le T-1$）**的已完成日 K（至少 20 根才出完整日线背景，不足时优雅降级并标注 `daily_ready=false`）。
2. 中层指标（`SMA_5D`、`EMA20`、`ATR14`、确认摆动点、未填补 FVG）仅允许使用**收盘时间 $\le t$ 的已完成中层 K 线**。当前进行中的中层棒严禁提前用于确认摆动点或偷看未来高低收盘价；仅允许用截至 $t$ 已收盘的最新底层收盘价计算相对已完成中层均线与关键位的当前偏离度。
3. 底层触发仅使用**收盘时间 $\le t$ 的已完成底层 K 线**；左右各 $k$ 根确认的摆动点（中层 $k=2$、底层 $k=2$）必须在右侧第 $k$ 根收盘后才生效，不得回填历史时间戳。
4. 相对成交量（`vol_ratio`）分母严格为当根之前最近 20 根已完成同周期 K 线的均量，不含当根。

## 4. 双轨融合指标与七种互斥雷达状态（参数冻结）

### 4.1 顶层（日线 D1，截至 $T-1$）
- 复用 `studies/daily_technical/assess.py` 相同公式计算 `EMA10`、`EMA20`、`ATR14`（及 `ATR20`）、`PDH/PDL`、简化 Oliver Kell Cycle 阶段：
  - `daily_bias = 'BULL'`：`close > ema20` 且 `ema20 >= ema20[-6]`，或处于 `wedge_pop_candidate / base_break_candidate / ema_crossback_candidate / advancing`；
  - `daily_bias = 'EXTENDED'`：`(close - ema10) / atr14 >= 2.5`；
  - `daily_bias = 'BEAR'`：`close < ema10 < ema20` 且 `ema20 < ema20[-6]`，或 `wedge_drop_candidate`；
  - 其余为 `'NEUTRAL'`。

### 4.2 中层（大分钟，已完成棒）
- **趋势动量轨**：
  - `sma_5d`（按市场折算的 5 日均线）、`ema20_mid` 及其 3 根斜率 `ema20_slope = ema20_mid[-1] - ema20_mid[-4]`、`atr14_mid`（14 根真实波幅 Wilder 平滑）。
  - **偏离度**：`ext_atr = (ltf_close - ema20_mid) / atr14_mid`。
  - **支撑区判定（`in_support_zone`）**：`ext_atr` 落在 `[-0.8, +0.9]`，或价格距 `sma_5d` / 最近未填补多头中层 FVG / 最近中层确认低点（`htf_low`）在 `0.5 * atr14_mid` 之内，且 `ltf_close >= htf_low`（未跌破中层结构低点）。
  - **过度延伸判定（`is_extended`）**：`ext_atr >= 2.0` 或 `daily_bias == 'EXTENDED'` 且 `ext_atr >= 1.2`。
  - **波动收缩（`is_tight`）**：最近 4 根已完成中层棒平均 `(high - low)` $\le 0.75 \times \text{atr14\_mid}$，且 `ext_atr` 在 `[-0.5, +1.2]`。
  - **当日 VWAP 与近 5 日低点锚定 VWAP（`avwap_5d_low`）**：均严格按截至 $t$ 的已完成底层棒累计计算。
- **结构轨（SMC）**：
  - 2-left / 2-right 确认中层摆动高点 `htf_high` 与摆动低点 `htf_low`；
  - 未填补中层 3 根 FVG（宽度 `> 0.25 * atr14_mid`）；
  - `mid_trend = 'UP'`：`ema20_slope > 0` 且（`ltf_close >= sma_5d` 或 `ltf_close >= ema20_mid - 0.5 * atr14_mid`）且未收盘跌破 `htf_low`；
  - `mid_trend = 'DOWN'`：`ema20_slope < 0` 且 `ltf_close < ema20_mid` 且 `ltf_close < sma_5d`；
  - 其余 `'RANGE'`。

### 4.3 底层（小分钟，已完成棒）
- 2-left / 2-right 确认摆动高低点；`ema9_ltf`、`vwap_day`、严格前 20 根均量 `vol_ratio`。
- **多头转折扳机（`ltf_bull_trig`）**（满足其一且 `close >= min(ema9_ltf, vwap_day)`）：
  1. `SWEEP_TURN`：影线刺破最近确认底层低点（或中层 `htf_low`）后收盘收回其上，且后续（或当根）收盘强于该扫低后局部反弹高点/阳线收盘在前半区；
  2. `CHOCH_UP`：底层最近结构偏空或回调时，收盘向上突破最近一个确认高点；
  3. `BOS_VOL`：收盘突破最近确认高点（或最近 6 根高点），且 `vol_ratio >= 1.5`。
- **空头转折/吹哨扳机（`ltf_bear_trig`）**：对称的 `SWEEP_TURN_DOWN`、`CHOCH_DOWN`、`BOS_VOL_DOWN` 且收盘低于 `max(ema9_ltf, vwap_day)`。
- **冷却去重**：同一标的同方向事件在 4 根底层 K 线内不重复置位为新 `alert`（状态字段仍如实反映当前所处状态）。

### 4.4 七种互斥雷达状态（按以下确定优先级判定）

1. **`BREAKDOWN_RISK`**：`htf_low` 被有效跌破（`ltf_close < htf_low`）或（`ltf_close < sma_5d` 且 `ltf_close < ema20_mid`）且触发 `ltf_bear_trig`（或 `mid_trend == 'DOWN'` 且刚出现向下破位）。
2. **`EXTENDED_WARN`**：`is_extended` 为真，且触发 `ltf_bear_trig`（或连续两根底层棒收于 `ema9_ltf` 下方形成高位滞涨吹哨）。
3. **`PULLBACK_TURN`**：`daily_bias != 'BEAR'` 且 `mid_trend == 'UP'`（或 `daily_bias == 'BULL'` 且 `mid_trend == 'RANGE'`）且 `in_support_zone` 为真且 `not is_extended` 且触发 `ltf_bull_trig`。
4. **`BASE_BREAKOUT`**：`daily_bias != 'BEAR'` 且 `is_tight` 为真且 `not is_extended` 且触发 `BOS_VOL`（放量突破整理上沿）。
5. **`PULLBACK_WAIT`**：`daily_bias != 'BEAR'` 且 `mid_trend == 'UP'` 且 `in_support_zone` 为真，但底层未触发 `ltf_bull_trig`。
6. **`TREND_HOLD`**：`daily_bias != 'BEAR'` 且 `mid_trend == 'UP'`，不属于上述 1–5。
7. **`RANGE_CHOP`**：其余所有情况（震荡中段或下行空头趋势）。

> 雷达只输出客观状态、三层结构数值、最近支撑/阻力位及底层摆动低点参考止损，不自动下单；实盘若用于做 T 或加仓，须由人工对照 `skills/trading-rules/SKILL.md` 执行（亏钱绝不补仓）。

## 5. 隔离验证与通过线（冻结，只评测一次）

### 5.1 绝对隔离要求
- 开发会话仅允许读取 `/var/tmp/watch-mtf-dev/`（独立 git worktree）与 `/var/tmp/watch-mtf-dev-data/`（排除全部用户常盯标的与全部留出时段）。
- 隔离测试集仅在开发代码冻结并经 Codex 独立 Review 通过后，由验收会话在 `/root/watch-mtf-holdout-vault/` 中生成并执行**一次性盲测**，测试集包括：
  1. **港股轨道 1（用户实盯 6 股留出段）**：`HK.02513`、`HK.00100`、`HK.01810`、`HK.00700`、`HK.09988`、`HK.02208` 在 `2026-07-01 → 2026-09-23` 的 1m 数据。
  2. **港股轨道 2（随机盲测）**：从其余港股通标的随机抽取 20 只 × 独立未见时段（`2025H2` 及 `2024H1` 随机交易日）。
  3. **美股轨道 1（1m 同数据硬对比，含 `US.AAPL`）**：`AAPL` 及 `sv2/ux1` 其余 13 只未进开发的 1m 标的在 `2025-07-01 → 2026-08-14` 的 1m 数据。
  4. **美股轨道 2（广截面 5m 随机盲测）**：从 `martin-luk-k5-r8`（200 只 5m）随机抽取 25 只标的在 `2025-07-01 → 2026-10-16` 的数据（无损聚合 65m + 15m）。
  5. **A 股盲测轨道（验收现场拉取）**：验收阶段从腾讯免费接口拉取 `SZ.300795` + 随机 10 只中大盘 A 股近期完整 `m15/m60/day` 窗口。

### 5.2 主对比口径与通过门槛
在 **1m 同数据轨道**（港股轨道 1 & 2、美股轨道 1）上，新雷达（看多动作事件 = 首次进入 `PULLBACK_TURN` / `BASE_BREAKOUT`；预警动作事件 = 首次进入 `EXTENDED_WARN` / `BREAKDOWN_RISK`）与旧 1m `smc_watch.py`（全部 `B/S`，并单列 `tpb>=2` 子集）按**下一根已完成底层 K 线收盘价（或旧版下一根 1m 收盘价）入场**同步评测：

- **口径 A（日内 / 做 T）**：持有 `+2 小时` 与 `至当日收盘` 的方向命中率（毛收益 > 0）、扣双边成本净收益均值（按交易日聚类配对 t 值）、MFE/MAE、日均事件数。
- **口径 B（中线波段）**：持有 `+1 交易日 / +3 交易日 / +5 交易日` 收盘净收益，以及基于底层结构参考止损的 `2R/1R` 模拟期望 R 值；同时与**同标的同日随机底层时刻入场（安慰剂）**配对对照。
- **口径 C（预警区分度）**：`EXTENDED_WARN` / `BREAKDOWN_RISK` 触发后 `至收盘 / +1日 / +3日` 收益均值，与做多事件触发后收益均值之差。

**通过判定（港股主测试集与美股 1m 主测试集分别独立判定）**：
1. **降噪**：新雷达日均做多事件数 $\le$ 旧 1m `B` 的 `25%`。
2. **准确性提升**：在口径 A（至收盘）或口径 B（+1日/+3日）至少一项核心波段口径上，新雷达做多事件相对旧 1m `B` 的方向命中率更高、净收益差值按日配对 `t > +1.5`，且其余核心口径不显著恶化（`t > -1.0`）。
3. **优于随机**：在口径 B（+1日/+3日）中，新雷达做多事件净收益优于同池同期随机入场。
4. **预警有效**：预警事件后续（至收盘或 +1日/+3日）平均收益低于做多事件后续平均收益。
5. **工程与审计门禁**：`watch/test_watch.py`、`watch/test_mtf_radar.py`、`custody/tests` 全部通过；Stage 2 工具调用日志审计 0 违规读取；Codex Review 确认无未来函数、无内存风险、无硬编码过拟合。

如任一市场未通过上述门槛，报告必须如实记录为未通过或部分通过，并定位差距落在哪一层，**不得事后修改阈值重刷测试集**。
