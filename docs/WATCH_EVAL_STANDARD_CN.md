# 盯盘与多周期信号评测标准（`watch-eval-v1`）

> 适用范围：`watch/` 实时盯盘与多周期雷达信号研究（自 W37 起强制执行）。历史已冻结轮次（W1–W36 及其报告/评测脚本）原样保留，不改写历史结论；新研究与信号迭代必须按本标准预登记并评测。
>
> 代码实现：[studies/watch_signal/code/watch_eval.py](../studies/watch_signal/code/watch_eval.py)（全部冻结常量集中在文件顶部）。本文件与代码必须逐项一致，由 [studies/watch_signal/tests/test_watch_eval.py](../studies/watch_signal/tests/test_watch_eval.py) 自动核对。

```bash
/opt/opend-us-options/.venv/bin/python studies/watch_signal/code/watch_eval.py \
  --market us --pack-dir <数据集目录> --is-oos --out <输出目录>
```

输出 `report.json`（完整机器可读指标、未舍入组合日收益序列与 `watch_eval.py`/`mtf_radar.py`/`smc_watch.py` 源码 SHA-256 指纹）和 `REPORT.md`（中文摘要）。离线、仅标准库、按标的逐只流式处理盘中分钟线（CN 排序多标的 `15m+60m` 走 `O(1 标的)` 双指针流式归并，未排序流先取交集并应用 `--max-symbols` 后仅缓存必要 `60m` 标的；组合文件与目录模式日线在指定时间窗时均裁剪为 `[start-90d, end+30d]`；不构造 N×N 矩阵；在 4GB VPS 上运行超大规模全市场数据集前仍须按需分批或实测峰值 RSS）、同输入两次运行结果逐字节确定。本标准仅评估只读信号质量，不授予 `custody` 下单权；实盘决策一律优先遵守 [trading-rules](../skills/trading-rules/SKILL.md)。

---

## 1. 核心定位与反偏差红线

盯盘信号（1m 结构标注、多周期状态雷达）本质上回答四个不同的业务问题，不能用单一裸胜率或畸形安慰剂一锅炖：

1. **看多入场形态**（如 `PULLBACK_TURN`、`BASE_BREAKOUT`）：按形态拆开评估，是否真的在扣成本后提供**正向同步基准超额期望**与**正向完整交易结构期望 R**？
2. **高位延伸减仓预警**（如 `EXTENDED_WARN`）：发出预警后相对继续持有，是否切实**减少后续回吐 / 显著跑输基准**？
3. **破位防守止损灯**（如 `BREAKDOWN_RISK`）：发出破位后，后续出现**左尾深跌 / 趋势破坏**的概率相对全池基率是否显著提升？
4. **多周期逐层贡献**：在固定同一日线资格与同一退出规则下，叠加 `D1 → 中层(30m/60m/65m) → 底层(15m)` 以及同段等待 15m 确认（相对前瞻 `PULLBACK_WAIT`），到底哪一层在加分、哪一层在拖后腿？

### 明令禁止的三类评测缺陷（W36 复盘固化）

1. **禁止“同标的、同交易日信号条件化安慰剂”**：在 `mtf_bull` 触发的 `(标的, 日)` 内随机抽一根同日 K 线作安慰剂，会引入**事后条件化 / 对撞偏差（Collider Bias）**——既在分子相减中抵消了全部多日选股/择日 Alpha，又让安慰剂以约 50% 概率买在触发之前的盘中低位（偷看未来）。实测在 100% 零漂移纯随机游走（零成本）上即可机械产生 `−17bp ~ −23bp (t = −3.7 ~ −5.8)` 的假失败，并误杀真实 `+48bp/+3d` 的趋势 Alpha。
2. **禁止跨形态/跨策略的“同 `(标的, 日)` 入场价差配对”**：把多周期信号与旧 1m 信号、或把 `BREAKDOWN_RISK` 与 `PULLBACK_TURN` 按同 `(标的, 日)` 配对相减，本质只是比当天谁的入场价更低（在纯零漂移随机游走上即可伪造出 `MTF vs 旧 1m t=+5.0` 和 `warn - bull t=+28.9` 的假显著）。跨版本对比必须走**固定窗口策略级组合日收益曲线**。
3. **禁止不对称 2R/1R 封顶与跨尺度极窄止损**：用 15m 极窄摆动低点扛 5 天隔夜持仓、且向下跳空按 `open` 实亏而向上跳空硬封顶 `+2R`，在零成本纯随机游走上即自带 `−0.11R` 负偏，同时截断趋势策略的右尾大赢家。

---

## 2. 数据前提、交易日历与诚实成交模型（固定，不可调参）

- **真实行情与隔离声明**：评测只用真实行情；合成数据仅用于单元测试与 `W-G0` 评测器零漂移自检。开发集与盲测集须标的与日期严格隔离；`--is-oos` 为调用方隔离声明（须与冻结数据集清单及 SHA-256 核对配套，不自动替代离线数据隔离检查）。
- **严格输入校验与标的规范化**：拒绝非法日历日期（如 `2026-02-30`）、非有限值、非正价格、负成交量、高低倒置、带小数秒时间戳、负数/非有限 `--cost-bp` 覆盖，以及目录或流模式下的重复规范化标的（如 `.csv` 与 `.csv.gz` 并存，或港股 `7.csv` / `HK.7.csv` / `00007.csv` 均统一补零规范为 `HK.00007` 后判重）。港股连续交易与旧 `1m` `smc_watch.py` 对照输入**均**严格过滤至连续时段（`09:31..12:00` 与 `13:01..15:59`，剔除 `09:30` 开盘竞价、`12:01..13:00` 午休填充棒与 `16:00` 收盘竞价）。
- **单一权威分日交易日历（`SessionCalendar`）**：
  - 统一驱动入场解析、三垒模拟、完整交易与大盘基准；支持通过 `--calendar-file`（或数据集包内 `session_calendar.json`）指定完整交易日与合法半日市（美股 `13:00`、港股 `12:00`）；仅在**未提供显式日历**且有大盘指数盘中数据时，自动识别全市场一致的半日市收盘。
  - **严格权威性边界**：`is_authoritative=True` **仅当**由显式 `--calendar-file` / `market_calendar` 或**具有有效对齐交易日的**官方大盘指数支撑（**不因仅有多只个股日线或零对齐日期的失配指数而设为权威**，且指数权威性仅覆盖指数实际有日线/对齐交易日的日期范围）。非权威日期跨过工作日（周一至周五）的缺日（如缺周二直接周一跳周三）一律按缺口拒绝，不跨日顺延；当提供显式日历时，大盘指数的 `forward_returns` / 半日市推断与个股盘中聚合日线均严格服从显式排程（未标为半日市的常规交易日即便在 13:00 断流，也永不晋升为有效收盘价或日线历史）。
- **前缀不变日线合并**：按日期逐日合并官方日线与经 `SessionCalendar` 验证完整覆盖的盘中聚合日线（当日有官方日线用官方、无则仅当符合当日计划交易网格才聚合），确保追加未来日期的官方日线**永不改变**历史日期的日线上下文。
- **分辨率一致的诚实因果入场**：
  - **`1m` 输入流**：信号棒收盘确认后，沿连续 `1m` 计划网格前进 `ENTRY_LATENCY_1M_BARS = 1` 根棒，以该 `1m` 棒的 `close` 成交（1 分钟反应延迟，`MTF` 与旧 `1m` 延迟完全对称）。收盘棒信号仅在确为当日计划收盘棒（含合法半日市收盘）且次一真实市场交易日首根连续棒存在时，于次日首根 `1m` 棒收盘成交。
  - **粗粒度 `5m` / `15m` 输入流**：在严格下一根计划连续路径棒的 `open` 成交，并将 `COARSE_OPEN_SLIPPAGE_BP = 2.0` bp 显式计入总成本（`cost_bp = 0` 的零成本校验模式下滑点同步为 0）；因在开盘成交，该入场棒本身的高低收纳入持仓路径扫描。
  - **次日早盘成交口径**：收盘棒触发并在次日首棒成交的信号属于多日波段入场，不计入当日日内 `intraday_tb` / `intraday_trade`。
- **市场显式双边成本（`MARKET_COST_BP`）**：美股 `5.0 bp`、港股 `10.0 bp`、A 股 `15.0 bp`（粗粒度模式叠加 `2.0 bp` 开盘滑点）。

---

## 3. 同步无偏基准与严格嵌套消融

针对每个入场时刻 $t_e$ 及前向周期 $h \in \{\text{ret\_close}, \text{ret\_1d}, \text{ret\_3d}, \text{ret\_5d}\}$：

1. **留一跨截面同时间戳基准（`cross_section_pool`，主基准）**：直接按全池所有标的在计划入场槽位 `t_e` 的真实成交边（`open`/`close`）与同一目标收盘日 `target_day` 累计 `(entry_tk, target_day)`，剔除标的本身后求留一均值 $\bar{R}_{-s}(t_e, t_{\text{exit}})$；超额 $= (R_s - \bar{R}_{-s}) - \text{cost}$。不因同池其他标的前一根低周期棒缺某 1 分钟而误删合格同侪，也不会跨标的混用不同目标日。
2. **大盘指数同步前向基准（`market_index`，当跨池不可用时的同步主基准回退）**：跟踪指数源分辨率；若指数比股票更细（如 `index_1m` 配 `5m`/`15m` 股票），先按完整子棒无损聚合至股票 `path_tf`，**再严格按目标 `path_tf` 连续交易时段截断**（如港股 `1m → 5m/15m` 剔除 `15:59` 残棒，与个股 `15:55`/`15:45` 收盘网格逐格对齐）后对齐 `open`/`close` 价格。指数趋势阶段 `causal_regime_at` 具备两档严格前缀不变规则：具备 `≥ 20` 根严格早于当日（`< day`）的已完成日线时，按前一日收盘与 `EMA20` 及 5 日斜率判定 `BULL` / `BEAR` / `RANGE`；历史日线不足 `20` 根时，因果回退至当日 `≤ time_key` 最新已对齐盘中指数相对前有效收盘（无则首棒开盘）的涨跌幅，`> +0.25%` 记 `BULL`、`< -0.25%` 记 `BEAR`、其余 `RANGE`（无当日已对齐指数棒记 `UNKNOWN`）。
3. **全池全时段无条件基准（`unconditional_universe`，辅助诊断）**：全窗口全池无条件均收益，保留择日/择行情 Alpha。**`W-G3` 门禁严格要求同步基准（`cross_section_pool` 或 `market_index`）**，无同步基准时记 `NA`，不凭单股无条件漂移通过 `W-G3`。

### 严格嵌套三层消融与同段回踩微择时对照（固定同一日线资格与同一退出规则）

所有消融与回踩状态机在窗口过滤（`--start-date`）**之前**完成预热，避免把窗口起始时已在进行中的形态伪造成新入场：

- **`D1_ONLY`（Layer 1）**：`daily_bias == 'BULL'`（每日首根低周期棒触发）。
- **`D1_MID`（Layer 2）**：`daily_bias == 'BULL'` 且中层支撑区或波动收缩就绪（`not is_extended` 且 `close >= htf_low`，首次进入 + 4 根冷却，不依赖底层触发）。
- **`FULL_MTF_BULL_D1`（Layer 3）**：`daily_bias == 'BULL'` 且触发 `PULLBACK_TURN` / `BASE_BREAKOUT`（另保留全量 `FULL_MTF` 供完整雷达诊断）。三层组合回放**共用完全相同的止损与离场规则**，纯隔离入场层增量。
- **同段回踩微择时双分支（`PULLBACK_WAIT` vs `PULLBACK_TURN_EPISODE_FIRST`）**：由完全同一批预热后在窗口内启动的前瞻回踩段驱动（纯 D1 + 中层支撑条件，**不看未来状态**；离开回踩条件即关闭该段，重新进入新段须满足 `ALERT_COOLDOWN_BARS = 4` 根低周期棒冷却，冷却期内的短时重开不会开启新段）：
  - **`PULLBACK_WAIT`**：回踩段启动即买（每段 1 笔，含从未确认转折的回踩）；
  - **`PULLBACK_TURN_EPISODE_FIRST`**：等待该同一已开启回踩段内首次 `PULLBACK_TURN` 报警确认再买（每段至多 1 笔，同步报告 `pullback_episode_confirm_rate` ∈ `[0, 1]`）。

---

## 4. 四维“成功率”指标体系与口径对齐推断

### 维度 1：统一口径的同步超额期望、影响函数 Newey-West HAC 与块 Bootstrap
- **口径严格对齐**：报告均值（`mean_bp` / `expectancy_r`）、日聚类 Newey-West HAC 与循环块 Bootstrap **全部测试同一个信号等权样本均值** $\hat{\mu} = \sum_d S_d / \sum_d n_d$：
  - 日级影响得分 $u_d = (S_d - n_d \hat{\mu}) / N$，按真实交易日历间隔 $\Delta_{ij} = |t_i - t_j|$ 与完整指定带宽 $L$ 计算正定 Bartlett 核（`NW_LAGS_BY_HORIZON`：`ret_close` / `intraday_tb` / `intraday_trade` = `0`，`ret_1d` / `portfolio` = `1`，`ret_3d` / `tail_3d` = `3`，`ret_5d` / `swing_tb` / `swing_trade` = `5`；不把带宽截断为 `k-1`）。
  - 循环日块 Bootstrap（`BOOTSTRAP_BLOCK_DAYS = 5`、`BOOTSTRAP_DRAWS = 500`、种子 `DEFAULT_SEED = 20261123`）在覆盖**全部已入场日期（含尾日收盘触发的次日入场日）**的完整日历上重抽；当日历总天数 `≤ 5` **或活跃观测日数 `< 2`** 时退化返回 `None`（`boot_degenerate=True`）。
  - 中位数采用线性插值标准中位数（偶数取中间两项均值）；所有门禁比较一律在**未舍入原始浮点数**上执行，并使用冻结浮点容差（`ZERO_EPS_RET = 1e-12`、`ZERO_EPS_BP = 1e-8`、`ZERO_EPS_R = 1e-12`，远低于真实交易差异）剥离 IEEE-754 累加残差，杜绝零超额因浮点舍入误差误判为正。

### 维度 2：对称三垒检验（Symmetric Triple-Barrier）
- **日内三垒与计划网格资格**：`±1.0 × ATR_eff`（`INTRADAY_BARRIER_ATR_MULT = 1.0`，下限 `INTRADAY_MIN_BARRIER_PCT = 0.003` 即 `0.3%`；无 ATR 时默认回退 `2 × INTRADAY_MIN_BARRIER_PCT = 0.6%`）；`ATR_eff` 优先取 `mid_atr14`，缺失回退 `daily_atr14 / 3`。日内资格**严格由当日计划交易网格剩余棒数决定**（需剩余 `≥ INTRADAY_MIN_BARS_LEFT = 2` 根低周期棒折算至 `path_tf`），**绝不看未来数据是否断流**——盘中若发生数据断流，仍保留在分母中并由模拟器诚实记为 `censored=True`。
- **波段三垒**：`±1.5 × ATR_eff`（`SWING_TB_ATR_MULT = 1.5`，下限 `SWING_MIN_RISK_PCT = 0.005` 即 `0.5%`；无 ATR 时默认回退 `2 × SWING_MIN_RISK_PCT = 1.0%`），最长 `SWING_MAX_HOLD_DAYS = 5` 个后续交易日。
- **对称成交与 OHLC 双触精确上下界**：向下跳空穿下轨与向上跳空穿上轨**均按 `bar.open` 成交**；若单根粗粒度 OHLC 同时触及上下轨，直接将 `bar.open` 与 `entry_px` 比较给出中位估计并累计 `ambiguous_dual_touch_count`，同时采用精确 `Decimal` 向外舍入至 4 位小数输出上下界 `[expectancy_r_lower_bound, expectancy_r_upper_bound]`（`ROUND_FLOOR` / `ROUND_CEILING`，绝不预舍入、绝不向内截断，确保恒覆盖全部可行路径与展示均值），并如实累计报告三垒截断数 `censored_count` 与截断率 `censored_rate`。

### 维度 3：尺度匹配的完整交易结构期望（无 2R 硬封顶）
- **完整波段交易（`swing_trade`）**：
  - 止损优先取中层结构低点 `htf_low`（需落在 `[0.5%, 12.0%]`，即 `SWING_MIN_RISK_PCT = 0.005` 至 `SWING_MAX_RISK_PCT = 0.12`），否则取 `SWING_STOP_ATR_MULT = 1.5 × mid_atr14`（无 `mid_atr14` 回退 `0.75 × daily_atr14`，再截断至同一区间）。
  - **精确离场优先级**（因果进入 `BREAKDOWN_RISK` 任意新鲜状态跃迁即触发防守离场，不受 4 根报警冷却压制）：
    - **粗粒度 `5m`/`15m`（开盘成交）**：开盘跳空穿止损（按 `open`）→ 开盘执行已触发的 `BREAKDOWN_RISK` 防守离场（按 `open`）→ 盘中触硬止损（按 `stop`）→ 第 `SWING_MAX_HOLD_DAYS = 5` 个交易日计划收盘平仓；
    - **`1m`（收盘成交）**：开盘跳空穿止损（按 `open`）→ 盘中触硬止损（按 `stop`）→ `1m` 收盘执行 `BREAKDOWN_RISK` 防守离场（按 `close`）→ 第 `SWING_MAX_HOLD_DAYS = 5` 个交易日计划收盘平仓。
  - **严格盯市成本守恒**：退出日盯市收益按 `(exit_px - cost_dec × entry_px) / day_mark_start - 1` 计算，保证各日盯市收益连乘严格等于 `net_ret`。
- **完整日内 T 交易（`intraday_trade`）**：按计划网格资格判定，当日止损 `1.0 × ATR_eff`（无 ATR 回退 `0.6%`）+ `BREAKDOWN_RISK` 提前退出 + 当日计划收盘平仓。

### 维度 4：策略级组合回放与预警角色独立评价
- **策略级组合回放（决策时刻固定等权槽位 `1 / N_symbols`）**：
  - 每标的同一时刻最多持 1 仓；截断/未平仓交易仍保留可观测 MTM，且**因内部数据缺口截断时继续锁定该标的仓位直至完整 `max_end_day`**（若非权威日历因缺工作日无法求 `target_day`，则锁定至自入场日起顺延 `max_hold_days` 个工作日，绝不因缺口永久锁死至 `9999-12-31`）。
  - 同标的同日多笔顺序交易按**复利连乘**合并为当日标的收益；跨标的按**决策时刻预分配固定等权槽位 `1 / N_symbols`**（`fixed_equal_slot_1_over_N`，未持仓槽位计 0% 现金）合成日收益，彻底消除“下午其他标的入场事后摊薄早盘已平仓交易权重”的未来依赖。
  - 固定且与策略无关的组合日历 `fixed_port_days` 延伸至 `end_date` 后 `1 + SWING_MAX_HOLD_DAYS` 个交易日（含仅提供 `--bars-file` 时的全部已观测后续交易日，完整覆盖尾日收盘触发、次日早盘成交及最长 5 日持仓），并导出**未舍入精确浮点 `daily_series`** 供独立复算 `W-G5`。
  - `1m` 对比轨同步输出全量 `portfolio.legacy_1m`、港股 `tpb>=2` 独立组合 `portfolio.legacy_1m_tpb2` 与 `tpb<2` 独立组合 `portfolio.legacy_1m_tpb_lt2`（附双降噪比 `noise_ratio_vs_legacy_1m` 与 `noise_ratio_vs_legacy_1m_tpb2`）。
- **预警角色拆分**：
  - **`EXTENDED_WARN`（高位滞涨减仓/做 T 灯）**：要求有效样本 `≥ MIN_WARN_SIGNALS = 15`、活跃日 `≥ MIN_WARN_DAYS = 5`，在 `ret_close` 或 `ret_3d` 上同步基准超额 `< 0.0 bp`（`GATE_EXTENDED_WARN_MAX_EXCESS_BP = 0.0`）且 **Newey-West `t ≤ -1.0`**（`GATE_EXTENDED_WARN_MAX_NW_T = -1.0`，或零方差恒负）；3 日 MFE/MAE 包含**入场当日剩余盘中路径 + 后续 3 个交易日**。
  - **`BREAKDOWN_RISK`（结构破位防守止损灯）**：要求有效样本 `≥ 15`、同日配对活跃日 `≥ 5`，在波动归一化左尾深跌（`≤ −1.5 × D1_ATR14`，`TAIL_DROP_ATR_MULT = 1.5`）或固定深跌（`≤ −3.0%`，`TAIL_DROP_FIXED_PCT = 0.03`）上相对全池基率 **`Lift ≥ 1.25`**（`GATE_BREAKDOWN_MIN_TAIL_LIFT = 1.25`）且**两样本同日配对率差** `r_warn(d) - r_pool(d)` 的日聚类 **`NW-t ≥ 1.0`**（`GATE_BREAKDOWN_MIN_NW_T = 1.0`，滞后 3 日，或零方差恒正；同时纳入预警与全池基率的抽样不确定性）。Recall **仅计入已成交且自身 `+3d` 结果命中左尾深跌的预警**。

---

## 5. 门禁体系（`W-G0 .. W-G8`）与结论分级

| 门禁 | 名称 | 通过要求（常量冻结，未舍入判定） |
|---|---|---|
| **W-G0** | 评测器零漂移自检 | 单测在零漂移纯随机游走（零成本）上，同步基准超额、对称三垒与 1m 组合差均无系统偏置（`\|NW-t\| ≤ 2.0`，`GATE_NULL_MAX_ABS_T = 2.0`），且植入真实趋势 Alpha 能正向检出。 |
| **W-G1** | 评测器端到端前缀一致性 | 运行时对**全部标的**在严格前缀检查点同时截断盘中（`≤ cut_ts`）、日线（`< cut_day`）、大盘指数（`≤ cut_ts` / `< cut_day`）与交易日历（`≤ cut_day`），逐条比对信号时点、形态、行情阶段、入场时点与**精确入场价**（`1m` 轨含旧 1m 标记）；全池必须**至少比对 1 条已发射信号/入场**（0 发射空审计判 `FAIL`），任意标的任意检查点不匹配即锁定 `FAIL`（与标的顺序无关）；若调用方跳过审计记 `SKIPPED`（按未通过处理，严禁产出 `ACCEPT`/`RADAR_ONLY`）。 |
| **W-G2** | 有效降噪 | 适用性严格由 `input_tf == '1m'` 决定：新雷达看多发射数 / 旧 `1m` `BUY`（未舍入）`≤ 0.25`（`GATE_MAX_NOISE_RATIO = 0.25`）；`1m` 轨缺失旧 1m 基线记 `INSUFFICIENT`（阻断 `ACCEPT`）；粗粒度 `5m`/`15m` 轨记 `NA`。 |
| **W-G3** | 同步基准超额收益 | 对单个主看多形态（`PULLBACK_TURN` / `BASE_BREAKOUT` 独立判定）：`ret_close` / `ret_3d` / `ret_5d` 至少一项同步基准净超额均值 > 0 且 **Newey-West `t ≥ 1.5`**（`GATE_MIN_EXCESS_NW_T = 1.5`，或零方差恒正），且其余核心周期既无 `NW-t ≤ -2.0` 亦无**零方差恒负**（`days ≥ 2, SE == 0, mean_bp < 0` 直接 `FAIL`）。 |
| **W-G4** | 完整交易结构期望 | 同形态 `swing_trade` 或 `intraday_trade`：净期望 **`expectancy_r > 0.0`**（`GATE_MIN_EXPECTANCY_R = 0.0`）、盈利因子 **`profit_factor ≥ 1.05`**（`GATE_MIN_PROFIT_FACTOR = 1.05`）、截断率 **`≤ 20%`**（`GATE_MAX_CENSORED_RATE = 0.20`）。 |
| **W-G5** | 策略级组合对比 | 适用性严格由 `input_tf == '1m'` 决定：要求旧 `1m` 基线具备**至少 1 笔可执行成交与活跃日**（`legacy_executable_fills > 0` 且 `active_days > 0`，否则记 `INSUFFICIENT` 阻断 `ACCEPT`），固定窗口固定等权 `1/N` 组合日收益配对差（`MTF − 旧 1m`）Newey-West **`t > -1.0`**（`GATE_PORTFOLIO_MIN_DIFF_T = -1.0`）；零方差恒负直接 `FAIL`，缺失基线、零方差恒 0 或天数 `< 2` 记 `INSUFFICIENT`；粗粒度 `5m`/`15m` 轨记 `NA`。 |
| **W-G6** | 指标锁定跨时段与去头部稳健性 | 严格锁定该形态的 `W-G3` 胜出周期与 `W-G4` 胜出交易分支：**两者各自**在覆盖全部入场日的前/后半段均为正，且**分别剔除各自最大贡献单股**后仍保持为正（禁止半段与去头部之间切换指标）；任一半段无样本记 `INSUFFICIENT`。 |
| **W-G7** | 预警角色有效性 | `EXTENDED_WARN`（有效 n≥15、活跃日≥5、超额 < 0 且 NW-t ≤ −1.0）与 `BREAKDOWN_RISK`（有效 n≥15、配对活跃日≥5、Lift ≥ 1.25 且两样本配对率差 NW-t ≥ 1.0）各自独立判定。 |
| **W-G8** | 证据充分性 | 同一联合通过 `W-G3/W-G4/W-G6` 的形态，在其**胜出周期与胜出交易分支上的有效样本数均 `≥ 30`**（`MIN_VALID_SIGNALS = 30`，非原始 `n_emitted`），**计划交易日内**评估交易日 `≥ 20`（`MIN_OOS_TRADING_DAYS = 20`，排除显式日历外日期与周末填充），**实际为该胜出周期已计分样本提供或接受同步基准对比的去重标的数 `horizon_sync_symbols ≥ 5`**（`MIN_CROSS_SECTION_SYMBOLS = 5`，汇总口为 `synchronized_symbol_count`，未参与计分槽位的无关重叠标的不计入），且附 `--is-oos` 盲测声明。 |

### 结论分级（`verdict`，按自上而下优先级顺序匹配首个成立规则）

| 优先级 | 结论 | 判定条件 |
|---:|---|---|
| 1 | **`INVALID`** | `W-G1 != PASS`（含 `FAIL` 或跳过审计 `SKIPPED`）。 |
| 2 | **`REJECT`** | `W-G2 == FAIL` 或 `W-G5 == FAIL`。 |
| 3 | **`ACCEPT`** | 存在至少一个相同形态联合通过 `W-G3/W-G4/W-G6`，且 `W-G8 == PASS`，同时 `W-G2` 与 `W-G5` 在 `1m` 轨均为 `PASS`、在粗粒度 `5m`/`15m` 轨均为 `NA`（均无 `FAIL`/`INSUFFICIENT`）。 |
| 4 | **`PROVISIONAL`** | 存在联合通过形态，但 `W-G2`/`W-G5`/`W-G8` 至少一项为 `INSUFFICIENT`。 |
| 5 | **`RADAR_ONLY`** | 无联合通过入场形态，但 `W-G2 == PASS` 或 `W-G7` 预警角色（`EXTENDED_WARN` / `BREAKDOWN_RISK`）至少一项为 `PASS`。明确标定为只读结构/预警雷达，不得作为自动买点。 |
| 6 | **`PROVISIONAL`** | 无联合通过入场形态、`W-G2` 与 `W-G7` 均未为 `PASS`，且所有主看多形态的 `W-G3`/`W-G4`/`W-G6` 均无 `FAIL`（全为 `PASS`/`NA`/`INSUFFICIENT`，证据尚不足以判伪）。 |
| 7 | **`REJECT`** | 以上均不满足（即存在至少一项主看多形态入场门禁为 `FAIL`，且无有效降噪或预警贡献）。 |

---

## 6. 标准变更记录

- **2026-11-23（`watch-eval-v1`）**：基于 W36 评测体系零漂移复核建立本标准并经 Codex 多轮独立审查修订——确立非空且保错的端到端前缀不变审计（含日线/指数/日历截断、精确入场价与旧 1m 标记）、严格权威分日交易日历与显式排程保护、港股指数重采样收盘截断与五位补零判重、留一跨截面精确同目标日池与真实同步标的计数、影响函数口径对齐 Newey-West HAC、双触精确上下界、计划网格日内资格、预热同段回踩微择时双分支、决策时刻固定 `1/N` 等权组合与未舍入日序列导出、两样本配对左尾率差检验 `W-G7b` 及零漂移单测门禁 `W-G0`。
