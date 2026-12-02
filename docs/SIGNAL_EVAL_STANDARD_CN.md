# 盯盘纯信号层评测标准（`signal-eval-v1`）

> 适用范围：`watch/` 统一多空分级信号（`多/空 L1–L3` 或日内 `L1–L2`）的纯信号层研究、参数寻优与盲测验收。原 W36 及历史持仓/三垒标准见 [WATCH_EVAL_STANDARD_CN.md](WATCH_EVAL_STANDARD_CN.md)。
>
> 代码实现：[studies/watch_signal/code/signal_eval.py](../studies/watch_signal/code/signal_eval.py)（全部冻结常量集中在文件顶部）。本文件与代码常量必须逐项一致，由 [studies/watch_signal/tests/test_signal_eval.py](../studies/watch_signal/tests/test_signal_eval.py) 自动核对。

---

## 1. 为什么独立设立“纯信号层”标准？

盘中盯盘（多周期 K 线 + 市场特色数据）面向人的核心问题是：**当前方向看多还是看空、把握有几级、发出来之后短期走得准不准？**
在真实盯盘场景里，人不会对每一条 `B` 都机械买入、每一条 `S` 都机械卖出，更不会套用死板的固定止损被短期波动震出。因此本标准**完全剥离持仓模拟、撞仓阻塞与止损退出规则**，专注于衡量两件事：

1. **方向准不准**：信号发出后，在固定短线窗口内相对同期基准是否真的朝信号方向走了；
2. **级别分得清不清**：高 Level（如 `L3`）是不是显著比低 Level（如 `L1`）更准、净超额更高。

---

## 2. 统一信号契约与防刷屏去重

### 对外极简输出契约
每个检查点、每只标的只向用户展示极简结论（连续分 `score ∈ [-100, +100]` 留在内部）：
- **方向（`side`）**：`+1`（`多 LONG`）、`-1`（`空 SHORT`）；`0` 为 `观望`（不发射事件）。
- **强度等级（`level`）**：
  - **短波段主轨（`15m + 中周期 + D1 + 特色数据`）**：默认 `MAX_LEVELS_SWING = 3`（`L1` 单层异动 / `L2` 多周期共振 / `L3` 全维度强共振）。
  - **日内超短轨（`5m / 15m`）**：默认 `MAX_LEVELS_INTRADAY = 2`（`L1` 普通 / `L2` 强共振）。
- **大白话原因（`reason`）**：简短说明贡献最大的 1–2 个因子（如“放量突破 + Call大单流入”）。

- **因果防刷屏去重（`COOLDOWN_BARS_BY_TF`）**
为防止同一波走势连续发多条相同级别信号刷高胜率，按决策周期设定冷却窗口：
`COOLDOWN_BARS_BY_TF` = `{5: 6, 15: 4, 30: 3, 60: 2}` 根决策 K 线（支持显式指定 `cooldown_bars >= 1`，**必须先在含预热期的全量决策序列上完成去重，再截断至评估窗口**，每根决策棒至多发射 1 条信号且 `1 <= level <= max_levels`）：
- 在冷却窗口内收到**同方向**信号：若 `level <= 当前活跃级别` 则抑制；若 `level > 当前活跃级别`（信号升级）则立即发射并重置冷却起点；
- 一旦出现**反方向**信号或冷却期结束：立即发射并切换方向。

---

## 3. 诚实成交与评估时间窗（固定，不可调参）

- **因果入场价**：
  - 粗粒度周期（`5m` / `15m` / `30m` / `60m`）：信号棒收盘确认后，在严格下一根连续计划交易棒的 **`open`** 成交，并将 **`COARSE_OPEN_SLIPPAGE_BP = 2.0`** bp 计入单次交易成本（`cost_bp = 0` 的零成本自检模式下同步为 0）。
  - 兼容历史 `1m` 流对照（如评估现版 `mtf_radar`）：沿连续 `1m` 网格前进 **`ENTRY_LATENCY_1M_BARS = 1`** 根棒，以该 `1m` 棒的 `close` 成交（无粗粒度开盘滑点）。
- **市场固定往返成本（`MARKET_COST_BP`）**：美股 `5.0 bp`、港股 `10.0 bp`、A 股 `15.0 bp`（粗粒度模式另叠加 `2.0 bp` 开盘滑点；若通过 `--cost-bp` 下调成本作零成本诊断，最高只得 `PROVISIONAL`，严禁产出 `ACCEPT`）。
- **评估前向窗口（`HORIZONS`）**：`ret_close`（仅限当日入场且计划网格至少剩余 **`MIN_TO_CLOSE_BARS = 2`** 根决策棒）、`ret_1d`（`+1` 个交易日收盘）、`ret_3d`（`+3` 个交易日收盘）、`ret_5d`（`+5` 个交易日收盘）。
  - 主轨（`15m+mid+D1` / `60m+D1`）：以 **`ret_3d`** 与 **`ret_1d`** 为短波段主窗口（默认锁定其一作主验收）；
  - 日内轨（`5m`）：以 **`ret_close`** 为主窗口。
- **同步无偏基准**：优先使用留一跨截面同时间戳均值（`cross_section_pool`，精确对齐 `(entry_time_key, target_day)` 剔除标的自身；所有标的须同分辨率路径），缺失时回退同步大盘指数（`market_index`）。
- **方向超额与命中判定**：
  - 有向毛超额：$\text{excess\_bp}_i = \text{side}_i \cdot (R_{\text{stock}, i} - R_{\text{bench}, i}) \times 10000$
  - 有向净超额：$\text{net\_excess\_bp}_i = \text{excess\_bp}_i - \text{total\_cost\_bp}$
  - 命中指示器 $h_i$：$\text{excess\_bp}_i > \text{ZERO\_EPS\_BP}$ 记 `1.0`；$< -\text{ZERO\_EPS\_BP}$ 记 `0.0`；绝对零平局（$|\text{excess\_bp}_i| \le \text{ZERO\_EPS\_BP}$）记 `0.5`（其中 `ZERO_EPS_BP = 1e-8`、`ZERO_EPS_RET = 1e-12`、`ZERO_EPS_ACC = 1e-12`）。同时附报**绝对方向胜率**（严格 $\text{side}_i \cdot R_{\text{stock}, i} > \text{ZERO\_EPS\_BP}$ 记 `1.0`，否则 `0.0`）与**过成本胜率**（严格 $\text{net\_excess\_bp}_i > \text{ZERO\_EPS\_BP}$ 记 `1.0`，否则 `0.0`）。

---

## 4. 四项极简核心指标

1. **普通方向超额准确率（`acc_raw`）**：全部已计分信号的平均命中率 $\frac{1}{N}\sum_i h_i$（并拆报 `LONG`、`SHORT` 与 `L1..L_max` 分档）。
2. **强度加权准确率（`acc_weighted`）—— 核心主指标**：以级别直接为权重 $w_i = \text{level}_i$（`L1=1, L2=2, L3=3`）：
   $$\text{acc\_weighted} = \frac{\sum_i w_i h_i}{\sum_i w_i}$$
3. **级别区分度（`weight_lift` & `Rank-IC`）**：
   - `weight_lift = acc_weighted - acc_raw`，直接衡量高 Level 是否真的拉高准确率；
   - 分档准确率表（要求全档位均有有效样本、`L_max > L_1` 且相邻档位不发生显著倒挂）及内部连续分 `score` 对前向超额收益的 Spearman 秩相关系数（`rank_ic_directional` 与 `rank_ic_strength`）。
4. **强度加权平均净超额（`net_excess_bp_weighted`，bp）**：
   $$\text{net\_excess\_bp\_weighted} = \frac{\sum_i w_i \cdot \text{net\_excess\_bp}_i}{\sum_i w_i}$$
   防止出现“小赚多次拉高胜率、大亏几次吞没全部收益”的假高胜率陷阱。

### 日聚类 Newey-West HAC 推断
针对权重均值 $\hat{\mu}_w = \sum_d S_{w,d} / W_{\text{tot}}$，构造日级影响函数得分 $u_d = (S_{w,d} - W_d \hat{\mu}_w) / W_{\text{tot}}$，在真实交易日历整数下标上以 Bartlett 核计算自相关与同日截面聚类稳健标准误（按覆盖多日重叠收益的 Newey-West 滞后规则设定带宽 `NW_LAGS_BY_HORIZON`：`ret_close: 0`、`ret_1d: 3`、`ret_3d: 6`、`ret_5d: 10`）。`acc_weighted` 检验原假设 $H_0 = 0.50$，`net_excess_bp_weighted` 检验原假设 $H_0 = 0.0$；所有门禁的 t 检验均要求**有限非空统计量**（零方差不再豁免 t 门槛）。

---

## 5. 门禁体系（`S-G0 .. S-G6`）与结论分级

| 门禁 | 名称 | 通过要求（未舍入原始浮点数判定） |
|---|---|---|
| **`S-G0`** | 评测器零漂移自检 | 单测在零漂移纯随机游走（`cost=0`）上，`acc_weighted`（相对 `0.50`）与 `net_excess_bp`（相对 `0`）均无系统偏置（`\|NW-t\| <= GATE_NULL_MAX_ABS_T = 2.0`），无虚假 `weight_lift`；植入分级信号可正确检出 `L3 > L2 > L1` 与 `ACCEPT`。 |
| **`S-G1`** | 端到端前缀因果审计 | 在多个前缀检查点同时截断盘中 K 线（`<= cut_ts`）、日线（`< cut_day`）、日级特色数据（`< cut_day`）、盘中期权异动（`<= cut_ts`）、基准指数与交易日历（并剥离任何预计算 `signals`），逐条核对发射信号（`time_key, side, level, score`）与入场价；全池至少比对 1 条已发射信号，跳过记 `SKIPPED` 并判 `INVALID`。 |
| **`S-G2`** | 加权准确率优势 | 主窗口上 `acc_weighted > GATE_MIN_ACC_WEIGHTED`（`0.50`）、`nw_t` 有限且 `>= GATE_MIN_ACC_NW_T`（`1.5`），且 `acc_raw >= GATE_MIN_ACC_RAW`（`0.50`）。 |
| **`S-G3`** | 级别单调性 | `weight_lift > GATE_MIN_WEIGHT_LIFT`（`0.0`），全部分级档位（`L1..L_max`）均有有效样本，顶档准确率 `acc(L_max) > acc(L_1)` 且 `acc(L_max) >= GATE_MIN_TOP_LEVEL_ACC`（`0.52`），相邻档位倒挂幅度 `<= GATE_MAX_LEVEL_INVERSION`（`0.01`；若倒挂超限或高档空缺则建议收缩至 2 级）。 |
| **`S-G4`** | 扣成本净超额 | 主窗口上 `net_excess_bp_weighted > GATE_MIN_NET_EXCESS_BP`（`0.0`）、`nw_t` 有限且 `>= GATE_MIN_EXCESS_NW_T`（`1.0`），且顶档 `net_excess_bp(L_max) > 0.0`。 |
| **`S-G5`** | 覆盖率与样本充分性 | 触发频率在 `[MIN_EVENTS_PER_STOCK_DAY, MAX_EVENTS_PER_STOCK_DAY]`（`[0.05, 3.0]` 次/股·日）内；主窗口有效计分总样本 `>= MIN_VALID_SIGNALS`（`60`）、顶档 `L_max` 样本 `>= MIN_TOP_LEVEL_SIGNALS`（`20`）、主窗口**实际有计分信号的活跃交易日** `>= MIN_ACTIVE_DAYS`（`20`）、同步对比去重标的数 `>= MIN_SYNC_SYMBOLS`（`5`）。 |
| **`S-G6`** | 跨时段与去头部稳健 | 锁定主窗口，按全部评价交易日均分前/后半段（按信号日 `sig_day` 归属确保隔夜成交不落空），**两半段**均满足 `acc_weighted > 0.50` 且 `net_excess_bp_weighted > 0.0`；剔除加权净超额总贡献最大的单一标的并**从同日池基准中同步剔除该标的回报后重算**，剩余样本仍满足 `acc_weighted > 0.50` 且 `net_excess_bp_weighted > 0.0`；任一半段或剔除后无样本记 `INSUFFICIENT`。 |

### 结论分级（`verdict`，自上而下匹配首个成立规则）

| 优先级 | 结论 | 判定条件 |
|---:|---|---|
| 1 | **`INVALID`** | `S-G1 != PASS`（含 `FAIL`、`EMPTY` 或 `SKIPPED`）。 |
| 2 | **`ACCEPT`** | `S-G1 .. S-G6` 全部为 `PASS`、`is_oos == True`，且未使用低于市场标准成本的诊断模式。 |
| 3 | **`PROVISIONAL`** | `S-G1 .. S-G4` 全部为 `PASS` 且 `S-G6 != FAIL`，但 `S-G5 == INSUFFICIENT` 或 `S-G6 == INSUFFICIENT` 或 `is_oos == False` 或使用低于市场标准的成本。 |
| 4 | **`WATCH_ONLY`** | （`S-G2 == PASS` 且 `S-G4 == PASS` 且 `S-G6 != FAIL`，例如级别单调性未过）**或**单侧（`LONG` 或 `SHORT` 独立满足 `n >= MIN_SIDE_SIGNALS_WATCH = 20`、`acc_weighted > 0.50`、`nw_t >= 1.5`、`net_excess_bp_weighted > 0.0`、`nw_t >= 1.0`）。 |
| 5 | **`REJECT`** | 以上均不满足。 |

---

## 6. 变更记录

- **2026-11-23（`signal-eval-v1`）**：基于 W36 复盘与纯信号盯盘需求确立——剥离持仓/止损模拟，聚焦「多/空 + Level` 方向准确率、级别加权准确率、级别单调性、扣成本加权净超额」四项核心指标，配合 `S-G0..S-G6` 防偏差与防过拟合门禁。
