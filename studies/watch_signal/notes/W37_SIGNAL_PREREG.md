# W37 预登记规格：基于纯信号评价体系（`signal-eval-v1`）的多市场特色因子融合与分级信号寻优

- **预登记日期**：2026-11-23
- **评价标准**：[docs/SIGNAL_EVAL_STANDARD_CN.md](../../../docs/SIGNAL_EVAL_STANDARD_CN.md)（`signal-eval-v1`，只评纯信号层，剥离持仓/止损模拟）
- **核心原则**：所有样本切分、因子列表、离散旋钮空间、训练集目标函数与验证集选择规则在跑任何寻优之前冻结；**盲测集（Blind Holdout）在代码审查通过且配置冻结之后仅跑一次、绝不回改。**

---

## 一、三地标的池与严格时间隔离切分（零重叠、无数据泄漏）

> **数据约束**：全程严格 **0 次** `request_history_kline` 调用。仅使用本地既有数据集 + 前台有限 0-历史-K线-额度接口（OpenD `get_capital_flow(DAY)` / `get_option_underlying_his_statistic` / `get_option_underlying_his_volatility` / `get_daily_short_volume`，以及腾讯公开 `m60`/`day` 接口）。

### 1. 美股（US）—— 特色数据最全主力市场
- **标的池（70 只）**：`data/p3-k5-validation-raw/k5` 35 只 ∪ (`data/martin-luk-k5-r8` ∩ `data/p3-option-events-raw`) 35 只，全部同时拥有 5m K 线（无损聚合至 15m & 65m）与逐笔期权大单异动（`p3-option-events-raw`，美东时间），其中 69 只拥有 `trader-options-v1` 每日 IV/HV/Put-Call/OI（`WBD` 缺失日级期权统计以 `0.0` 安全降级）。另用 `US.QQQ`（`data/trullas-qqq-k1/QQQ_k1_raw.csv.gz` + `data/martin-luk-benchmarks-v1/US.QQQ.csv`）作盘中与日线大盘基准。
- **评估轨道**：
  - **主轨（短波段 3 级 `L1..L3`）**：`15m + 65m + D1 + 特色数据`，主验收窗口 `ret_3d`（辅报 `ret_1d`、`ret_close`），单次成本 `5.0 + 2.0 = 7.0 bp`；
  - **副轨（日内 2 级 `L1..L2`）**：`5m + 15m + 65m + D1 + 特色数据`，主验收窗口 `ret_close`，单次成本 `7.0 bp`。
- **严格切分**（期权逐笔异动覆盖全三段）：
  - **训练集（Train，寻优）**：`2025-10-01 .. 2026-03-31`（约 125 个交易日）
  - **验证集（Validation，挑选最终配置）**：`2026-04-01 .. 2026-06-30`（约 63 个交易日）
  - **盲测集（Blind Holdout，仅跑一次终审）**：`2026-07-01 .. 2026-09-25`（约 61 个交易日）

```text
US_70 = [
  ACMR, AEO, AMKR, ANET, APO, ARM, AS, ASML, ASTS, B, BA, BAC, BB, BBWI, BE,
  BEKE, BIDU, BMNR, BTU, BYND, CCJ, COHR, COIN, CRSP, CRWV, DELL, DPRO, EOSE,
  F, FCEL, GME, HOOD, JD, MARA, MRNA, MRVL, MSTR, NBIS, NFLX, NKE, NOK, NVAX,
  NVO, OKTA, ONDS, ONON, ORCL, OSCR, PCG, PDD, PFE, PLTR, RCL, RDDT, RH, RILY,
  RIVN, RKLB, ROKU, S, SCCO, SIG, SMMT, SOFI, TOST, TSM, WBD, WMT, WULF, ZS
]
```

### 2. 港股（HK）
- **标的池（40 只）**：保留用户全部 6 只常盯标的（`HK.00100, HK.00700, HK.01810, HK.02208, HK.02513, HK.09988`）+ 从 `watch-hk1m-holdout-2025h2-v1` / `train-v1` / `valid-v1` 三段交集中按 2026 年成交额中位数选取最活跃的 34 只流动性标的，共 40 只。流式从 1m 聚合为 `15m`、`30m`（附带 `tpb` 价位跨度特征），日线来自 `data/trader-data-v1/hk` + `HK.800000` 恒指日线，特色数据通过 OpenD 0 历史 K 线额度接口拉取 `get_capital_flow(DAY)` 与 `option_his_stat/vol`（缺失个股期权以 `0.0` 安全降级）。
- **评估轨道**：短波段主轨 `15m + 30m + D1 + 特色数据`（3 级 `L1..L3`，若 `S-G3` 显示应收缩则同步对照 2 级），主窗口 `ret_3d`（辅报 `ret_1d`、`ret_close`），单次成本 `10.0 + 2.0 = 12.0 bp`。
- **严格切分**：
  - **训练集（Train）**：`2025-06-02 .. 2026-04-30`（约 225 个交易日）
  - **验证集（Validation）**：`2026-05-01 .. 2026-07-31`（约 63 个交易日）
  - **盲测集（Blind Holdout，仅跑一次终审）**：`2026-08-01 .. 2026-09-23`（约 38 个交易日）

```text
HK_40 = [
  HK.00005, HK.00100, HK.00175, HK.00388, HK.00700, HK.00857, HK.00883, HK.00939,
  HK.00941, HK.00981, HK.00992, HK.01024, HK.01093, HK.01211, HK.01299, HK.01347,
  HK.01378, HK.01398, HK.01801, HK.01810, HK.02208, HK.02259, HK.02269, HK.02318,
  HK.02513, HK.02628, HK.02899, HK.03690, HK.03750, HK.03988, HK.03993, HK.06160,
  HK.06869, HK.09660, HK.09868, HK.09888, HK.09926, HK.09988, HK.09992, HK.09999
]
```

### 3. A 股（CN）
- **标的池（40 只）**：`watch-mtf-{train,test}-v1/cn` 全部 14 只 + 从 `trader-data-v1/cn` 选取 2026 年下半年高成交活跃大盘标的 26 只，共 40 只。通过腾讯公开接口前台一次性拉取 `m60,,320`（2026-07-27 .. 2026-11-23 约 80 个交易日）及同口径不复权日线 `day,,,250`（保证 `>= 80` 日 D1 预热且与 `m60` 同价格基准，若短于 80 日再回退合并 `trader-data-v1/cn`），并拉取 `sh000300`（沪深 300）、`sh000905`（中证 500）、`sz399006`（创业板指）`60m` 同步作相对强弱与市场风格参照。
- **评估轨道**：短波段主轨 `60m + D1 + 指数共振`（决策棒 `10:30, 11:30, 14:00, 15:00`，主窗口 `ret_3d` 辅报 `ret_1d`，单次成本 `15.0 + 2.0 = 17.0 bp`）。
- **严格切分**：
  - **训练集（Train）**：`2026-07-27 .. 2026-09-30`（约 48 个交易日）
  - **验证集（Validation）**：`2026-10-08 .. 2026-10-30`（约 17 个交易日）
  - **盲测集（Blind Holdout，仅跑一次终审）**：`2026-11-02 .. 2026-11-23`（约 16 个交易日；注意盲测段少于 `S-G5` 的 20 日门槛，即使全通过也诚实标注最高 `PROVISIONAL`）

```text
CN_40 = [
  SH.600176, SH.600183, SH.600309, SH.600487, SH.600519, SH.600522, SH.600584, SH.601138,
  SH.601318, SH.601899, SH.603259, SH.603986, SH.688008, SH.688012, SH.688256, SH.688498,
  SH.688825, SH.688981, SZ.000001, SZ.000063, SZ.000333, SZ.000725, SZ.000858, SZ.000938,
  SZ.000977, SZ.001309, SZ.002156, SZ.002281, SZ.002384, SZ.002415, SZ.002475, SZ.002594,
  SZ.300285, SZ.300308, SZ.300394, SZ.300408, SZ.300476, SZ.300502, SZ.300750, SZ.300795
]
```

---

## 二、严格因果特征因子库（全部标准化至 `[-1, +1]`）

**因果铁律**：
- 任何日线及日级特色字段（D1 K 线、IV/HV、P/C 比、OI、卖空量、日资金流）在交易日 `D` 仅可使用 **`date < D`**（前一交易日收盘或更早）。
- 盘中分钟 K 线、基准指数与美股期权逐笔异动在决策棒 `bar_close_time` 仅可使用 **`time <= bar_close_time`**。
- 截面排名因子仅使用同一精确时间戳 `bar_close_time` 已收盘的同池截面，绝不跨时刻前瞻。

### 通用 K 线与跨资产计算因子（16 个）
1. `d1_trend`：昨日日线收盘相对 EMA20/EMA50 位置与斜率
2. `mid_trend`：中周期（65m/30m/60m）EMA20 斜率与价格相对位置
3. `mtf_align`：日线 + 中周期 + 决策周期三层方向一致性
4. `bos_breakout`：放量突破近 8 根决策棒高低区间（由实体与量比确认）
5. `pullback_reclaim`：顺中周期趋势回踩至支撑区后阳线/阴线收回
6. `squeeze_release`：TTM Squeeze（布林带收缩入肯特纳通道）后放量破位/突破释放
7. `atr_compression`：短周期 ATR(5) / 长周期 ATR(20) 收缩并带方向突破
8. `rvol_tod`：当日同时段历史滚动中位成交量比（消除开盘/尾盘 U 型成交量失真，按涨跌赋正负）
9. `vwap_zscore`：价格相对当日盘中 VWAP 的 ATR 标准化偏离度（正=高位延伸，负=深跌偏离，权重为负时抓超跌/超涨回归）
10. `mid_ext_atr`：相对中周期 EMA20 的 ATR 延伸倍数（对应原 `EXTENDED_WARN` 的连续化版本）
11. `clv_absorption`：3 根成交量加权 Close Location Value `(2C-H-L)/(H-L)`（捕捉影线承接与抛压）
12. `cmf_mfi_flow`：14 根决策棒盘中 Chaikin Money Flow 与 MFI 资金流向合成
13. `mom_divergence`：近 10 根价格创新高/低但 RSI/量能未确认的顶底背离
14. `realized_skew`：近 12 根收益率实现偏度（识别单边急杀或脉冲尾端）
15. `rs_vs_index`：相对大盘指数滚动 4 根超额收益（按日线 ATR 标准化）
16. `rs_intraday_rank`：同时点同池截面 4 根涨跌幅 z-score

### 按市场插拔的特色数据因子
- **美股（US）**：
  - `us_opt_sweep_flow`：截至 `bar_close` 滚动 1 日 + 3 日期权大单净方向资金流（`(CALL BUY + PUT SELL) - (PUT BUY + CALL SELL)` ÷ 近 20 日均正股成交额）
  - `us_opt_sweep_burst`：当日实时累计期权异动笔数/金额突增（按净方向赋正负）
  - `us_opt_pc_z`：昨日（`< D`）Put/Call 成交量比值 20 日 z-score
  - `us_opt_iv_hv`：昨日（`< D`）`(IV - HV) / HV` 与 5 日 IV 变化标准化
  - `us_opt_oi_skew`：昨日（`< D`）Call OI 增量减去 Put OI 增量占总 OI 比值
  - `us_opt_vol_surge`：昨日（`< D`）期权总成交量 ÷ 20 日均量（按 Call/Put 倾向赋正负）
  - `us_cap_flow_z`：昨日（`< D`）OpenD 主力日净流入 20 日 z-score（早于约一年可回溯起点的日期安全置 0）
- **港股（HK）**：
  - `hk_cap_flow_z`：昨日（`< D`）OpenD 主力/超大单日净流入 20 日 z-score（注意 `get_capital_flow(DAY)` 约回溯近一年，早于起点自动置 0）
  - `hk_opt_pc_z` & `hk_opt_iv_hv`：昨日（`< D`）OpenD 港股个股期权 P/C 比与 IV-HV 剪刀差（无期权标的置 0）
  - `hk_liquidity_tpb`：因果累计日均每根跨价位数 `tpb` 质量系数（抑制 `< 2` 跳价位噪音）
- **A 股（CN）**：
  - `cn_index_rs`：个股相对沪深 300 与创业板指的 4 根/8 根超额强弱
  - `cn_style_spread`：当日大盘（沪深 300）vs 小盘成长（中证 500/创业板）风格强弱对个股的顺风度
  - `cn_overext_fade`：相对 5 日高点与盘中 VWAP 的过热偏离度（适配 T+1 高抛预警）

---

## 三、旋钮空间、防过拟合约束与选择规则

### 1. 参数化打分模型（`SignalConfig`）
对每个决策时刻：
$$\text{raw\_score} = \sum_{k \in \text{Active}} w_k \cdot f_k(t)$$
归一化至 `score ∈ [-100, +100]`（即 $100 \times \text{raw\_score} / \sum |w_k|$），再由离散门槛 `(th1, th2[, th3])`、方向不对称乘数 `short_thresh_mult`、共振因子数下限 `min_agree_factors` 与日线过滤 `d1_filter` 映射为 `多/空 L1..L_max`（`0` = 观望）。

**旋钮离散集合**：
- 因子权重：$w_k \in \{-2, -1, 0, +1, +2\}$，**稀疏上限：同时启用因子数 `<= 6`**
- 级别阈值：3 级 `(th1, th2, th3)` 取自标准档位组（如 `(15, 32, 52)`、`(18, 38, 58)`、`(22, 42, 62)`、`(25, 45, 65)`）；2 级 `(th1, th2)` 取自 `(18, 42)`、`(22, 48)`、`(26, 54)`、`(30, 60)`
- 多空门槛系数 `short_thresh_mult` $\in \{0.85, 1.0, 1.15\}$
- 共振门槛 `min_agree_factors` $\in \{1, 2, 3\}$（对 `L2+` 要求至少多少个启用因子同向贡献）
- 日线过滤 `d1_filter` $\in \{\text{'none'}, \text{'cap\_l1'}, \text{'strict'}\}$（不限 / 逆 D1 最高只给 L1 / 禁止逆 D1）
- 冷却 `cooldown_bars` $\in \{2, 4, 6\}$；避开开盘棒数 `skip_open_bars` $\in \{0, 1\}$

### 2. 训练集寻优与消融设置
每个市场/轨道在训练集上做：
1. **Stage 0**：用 `signal-eval-v1` 评估现版 `watch/mtf_radar.py` 作为统一基线；
2. **Stage 1**：全量单因子在训练集逐个打分体检（正负双方向），输出单因子排行榜；
3. **Stage 2**：坐标上升 + 确定性多种子探索（`seed = 20261123`），分两组独立寻优以验证特色数据真实贡献：
   - **纯 K 线组**（仅允许通用 K 线与大盘因子）
   - **K 线 + 特色数据组**（允许市场特色数据因子进入）
   - 每组同时搜索 `3 级` 与 `2 级` 候选，目标函数严格要求 **Train 前半段与后半段均为正**、**级别单调（`lift > 0`）**、**净超额 `> 0`**、触发率 `[0.08, 2.5]/股·日`，按 `acc_weighted` 与稳定度惩罚项排序。

### 3. 验证集挑选与盲测终审
- **Stage 3（Validation）**：从训练集挑选最多 12 个多样化候选（涵盖最佳 3 级、2 级、纯 K 线、K 线+特色）在验证集完整评测（含 `S-G1` 审计），按“**通过或最接近 `S-G2/S-G3/S-G4/S-G6` 门禁 → 优先最高 `acc_weighted` 与 `net_excess_bp_weighted`**”确定唯一冻结方案（并保留最佳纯 K 线对照配置用于盲测消融），写入 `W37_FROZEN_CONFIGS.json`。
- **Stage 4（Blind Holdout）**：冻结后在盲测集**一次性运行**并输出终审报告 [W37_SIGNAL_OPT_RESULTS_CN.md](../reports/W37_SIGNAL_OPT_RESULTS_CN.md)。
