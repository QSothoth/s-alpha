# Signal Lab v2 纯训练集深度挖掘报告（2025-12-01 .. 2026-06-15）

> **声明**：本报告及冻结候选严格基于物理截断的纯训练集（DEV：`2025-12-01 .. 2026-06-15`，163 只活跃港股 × 130 个交易日），全程零接触 `>= 2026-07-01` 封存测试集，不产生实盘交易许可。所有独立外部盲测由评估者单次执行。

---

## 1. 物理隔离审计与试验预算

- **数据来源与校验**：
  - Colab 专属会话 `-s sl-v2-mine` 仅拉取 `gdrive:colab-autoresearch/signal-lab-v2-dev/dev_bundle_v2_20260630.zip`；
  - 压缩包 SHA-256 校验通过：`31bbf0f0c8090ac2a77e3851594af68a48840770a574c360617ae07cf4e76028`；
  - 每次运行前均强制通过 `audit_dev_tree_zero_sealed` 逐文件审计：`files_checked=495`、`max_daily_date=2026-06-30`（仅 10 日隔离带收盘价供多日标签）、`max_1m_date=2026-06-15`、`max_option_date=2026-06-15`、`zero_sealed_verified=True`。
- **挖掘纪律与台账**：
  - 全部评测统一在 Verify v2 上执行（`n_perm=10000`、双边成本 `12 bp`、`t+1` 次分钟开盘成交、真全区间净化 CSCV、同槽位不放回置换、按日动态期权池对齐、参数 `±10%` 邻域存活率）。
  - 共执行 3 轮有纪律挖掘：**Wave 1（80 宽谱假设）→ Wave 2（30 结构与周期对齐升级）→ Wave 3（12 稀缺槽位补齐）**，累计 **122 个唯一 `(expr_hash, horizon_band)` 试验**全部如实记入 `studies/signal_lab/trial_ledger_v2.jsonl`，不做无脑网格搜索。
- **冻结指纹**：
  - 冻结文件：`studies/signal_lab/frozen_candidates_v2.json`（`schema_version: signal_lab_frozen_v2`，`frozen_utc: 2026-12-01T16:29:18+00:00`）
  - 机器全量结果：`studies/signal_lab/reports/dev_mining_v2.json`
  - **`lock_sha256`**：`47c69c7a0bca151163ba9d4eff733f8e2a753f35fbba5ca77307801da2ba9932`
  - **两两触发集合 Jaccard 上限**：`0.2698`（远低于 `< 0.50` 硬门槛；除同流派 2 对外其余全 `< 0.04`）。

---

## 2. 六大白盒流派覆盖与成败复盘

| 流派 | 测试数 | 获评 G≥1 | 全局 BH `q≤0.05` | 代表优胜 / 最佳观察 | 开发期核心结论 |
|---|---:|---:|---:|---|---|
| **F1 深虚值 Call 狂热反手空** | 20 | 2 | 5 | `w2_f1_deep_call_pm_exhaust_sw`（双榜 G3）<br>`w1_f1_deep_call_overheat_gapfade_sw`（ABS G1，EXC 终校 G0†） | **空头王牌**：深虚值占比 + OTM10 Call 狂热 + 5 日过热 + 次日高开走弱/午盘衰竭，在 `5d..10d` 跑出 +262~326bp 绝对收益、+154~183bp 超额收益，且在牛市月（1/4 月）超额全正、不被轧空。 |
| **F2 纯月权 1DTE 早盘脉冲** | 20 | 0* | 7 | `w2_f2_mon1dte_strict_orb15_in`（纯月权 6 日）<br>次优：`w3_f2_mon_1dte_prev1_orb15_in`（12 日） | **日内爆发最强**：彻底排除周权（`opt_has_1dte_monthly >= 1`），`180m..close` ABS `+68.8bp`（PF=3.66, CSCV=92%, `p_adj_final=0.0930`）、EXC `120m..close` `+34.5bp`（PF=2.01, CSCV=100%, `p_raw=0.0003`, `p_adj_final=0.0360`）、`TP+2%/SL-1.5% = +42.9bp`、`TP+3%/SL-1.5% = +45.6bp`；*因 6.5 个月 DEV 仅含 6 个月权交割日 `< MIN_ACTIVE_DAYS(8)` 未入 G1+（且 ABS `p_adj_final=0.0930` 高于 G3 上限 `0.050`，仅 EXC 达 G3 显著性）。 |
| **F3 恐慌深虚值 Put 反转** | 19 | 0 | 0 | `w1_f3_panic_put_m15_sweep_in`（次优） | **未达冻结门槛（如实记录）**：多数恐慌 Put 极值抄底在 2/3/6 月下跌期偏早接飞刀；仅 M15 下扫收回在 `1d..5d` 呈温和正收益（+45~95bp，TP2 +18.8bp），但 CSCV（32%~80%）与置换 `p_raw`（0.10~0.31）均不足，不勉强冻结。 |
| **F4 机构 OI 净增仓与换手背离** | 21 | 0 | 1 | `w2_f4_call_liq_overheat_in`（次优） | **ABS 强、EXC 弱（未入前 8）**：高 Call 换手/OI 叠加 Call OI 净减仓（多头获利了结）在日内 `45m..close` ABS 达 `+42.6bp`（PF=2.36, CSCV=78%, TP2 +40.9bp, MFE/MAE 2.17x），但 EXC 仅 `+7.0bp`（CSCV=24%），说明主要吃大盘共振下跌，暂留作研究观察不挤占冻结名额。 |
| **F5 解钉 + 资金流/波动率共振** | 20 | 1 | 5 | `w3_f5_iv_rich_flow_gapfade_sw`（ABS G1, EXC PF=2.36）<br>`w2_f5_iv_rich_overheat_rel_sh`（短线 EXC CS=100%） | **波动率溢价 × 主力流出空头极稳**：高 `IV-HV` 溢价 + 高 20 日 IV 分位 + 主力净流出散户接盘 + 日线过热高开走弱，在 `7d..10d` EXC 达 `+209.9bp`（牛/震/熊三市况均 +186~243bp！）；短线 `2d..3d` EXC 亦达 `+73.2bp`、CSCV=100%。纯解钉（无 IV/流过滤）单用噪声偏大。 |
| **F6 无期权 日K×分钟K 共振** | 22 | 6 | 10 | `w2_f6_pullback_uptrend_vwap_sw`（双榜 G3）<br>`w2_f6_trend_leader_orb15_sw`（双榜 G3）<br>`w2_f6_oversold_pm_accel_dd_in`（双榜 G3） | **全市场最大突破**：打破纯裸分钟 K 失败瓶颈！仅用 `daily_bars + intraday_bars`（覆盖全部 163 只含/不含期权港股）同时产出日内多头（+51.6bp，三市况全正，MFE≥2% 提升 3.35x）与波段多头（+342~457bp，n=443~699），且不同结构之间 Jaccard 均 `< 0.04`。 |

---

## 3. 冻结的 8 个优胜候选总览（4 多 / 4 空 · 覆盖日内 / 短线 / 波段）

| # | signal_id | 方向 | 周期带 | 数据源 | 笔数/天数 | ABS 窗口与指标（0m / PF / CSCV / p_raw / q） | EXC 窗口与指标（0m / PF / CSCV / p_raw / q） | 盘中 MFE≥2% 提升 / TP2 / TP3 |
|---:|---|---|---|---|---:|---|---|---|
| 1 | `w2_f6_pullback_uptrend_vwap_sw` | Long | `swing` | `daily+intra` | 443 / 106 | **G3** `7d..10d` `+457.0bp` / PF 2.35 / CS 94% / p 0.0001 / q 0.0024 | **G3** `7d..10d` `+402.3bp` / PF 2.09 / CS 91% / p 0.0001 / q 0.0020 | 2.04x / -18.7bp / -23.2bp |
| 2 | `w2_f6_trend_leader_orb15_sw` | Long | `swing` | `daily+intra` | 699 / 126 | **G3** `7d..10d` `+341.6bp` / PF 1.97 / CS 93% / p 0.0001 / q 0.0024 | **G3** `7d..10d` `+309.7bp` / PF 1.87 / CS 100% / p 0.0001 / q 0.0020 | 2.20x / -15.7bp / -18.8bp |
| 3 | `w2_f6_oversold_pm_accel_dd_in` | Long | `intraday` | `daily+intra` | 196 / 67 | **G3** `90m..120m` `+51.6bp` / PF 1.90 / CS 94% / p 0.0001 / q 0.0024 | **G3** `90m..120m` `+46.1bp` / PF 1.83 / CS 95% / p 0.0001 / q 0.0020 | **3.35x** / **+5.0bp** / **+15.5bp** |
| 4 | `w2_f1_deep_call_pm_exhaust_sw` | Short | `swing` | `opt+daily+intra` | 127 / 69 | **G3** `7d..10d` `+262.4bp` / PF 2.21 / CS 89% / p 0.0002 / q 0.0035 | **G3** `5d..10d` `+153.9bp` / PF 1.79 / CS 85% / p 0.0001 / q 0.0020 | 1.55x / -28.5bp / -29.4bp |
| 5 | `w1_f1_deep_call_overheat_gapfade_sw` | Short | `swing` | `opt+daily+intra` | 93 / 56 | **G1** `7d..10d` `+326.5bp` / PF 2.61 / CS 98% / p 0.0008 / q 0.0081 | G0† `7d..10d` `+183.4bp` / PF 1.84 / CS 99% / p 0.0009 / q 0.0100 | 1.80x / -9.4bp / -7.3bp |
| 6 | `w3_f5_iv_rich_flow_gapfade_sw` | Short | `swing` | `flow+vol+d1+in` | 150 / 61 | **G1** `5d..10d` `+134.1bp` / PF 1.75 / CS 84% / p 0.0005 / q 0.0068 | G0† `7d..10d` `+209.9bp` / PF 2.36 / CS 98% / p 0.0009 / q 0.0100 | 1.40x / **+9.4bp** / +0.4bp |
| 7 | `w2_f2_mon1dte_strict_orb15_in` | Long | `intraday` | `opt+daily+intra` | 110 / 6* | G0* `180m..close` `+68.8bp` / PF 3.66 / CS 92% / p 0.0008 / q 0.0081 | G0* `120m..close` `+34.5bp` / PF 2.01 / CS 100% / p 0.0003 / q 0.0046 | 1.26x / **+42.9bp** / **+45.6bp** |
| 8 | `w2_f5_iv_rich_overheat_rel_sh` | Short | `short` | `flow+vol+d1+in` | 203 / 70 | G0 `2d..3d` `+47.4bp` / PF 1.33 / CS 65% / p 0.0055 / q 0.0268 | G0 `2d..3d` `+73.2bp` / PF 1.66 / CS 100% / p 0.0053 / q 0.0294 | 0.95x / -23.7bp / -28.4bp |

> 注：所有 8 个候选的参数 `±10%` 邻域存活率均为 **100%**，`+2m` 延迟留存均在 **95%~104%**。
> - `†` `w1_f1_deep_call_overheat_gapfade_sw` 与 `w3_f5_iv_rich_flow_gapfade_sw` 在 122 次全局 Sidak 校正下 EXC `p_adj_final=0.1040`（距 0.100 仅差 0.004，因此终校 EXC 记为 G0），而两者 ABS 均已获 G1 且 EXC BH `q=0.0100`。
> - `*` `w2_f2_mon1dte_strict_orb15_in` 在 6.5 个月 DEV 中仅含 6 个月度交割日 `< MIN_ACTIVE_DAYS(8)`；且按 122 次全局校正，其 EXC `p_adj_final=0.0360` 达 G3 上限（`0.050`），而 ABS `p_adj_final=0.0930` 仅达 G1 上限（`0.100`）；将在独立评估器的 Method A 锁定窗口检验与日内屏障诊断中完整检验。
> - **审前口径订正说明**：Codex 独立预审指出，挖掘期 `sources.py` 先将开盘价转为 `float32` 再算 `intra_gap_pct`，导致平开（`open == prev_close`）因浮点舍入产生约 `1e-8` 虚高开，使上述开发期历史样本中 F1（9/93 笔）与 F5（25/150 笔）纳入了平开日；已在终考前修复为全 `float64` 计算并补齐实盘 `prev_close`，8 个冻结候选规则与 `lock_sha256` 保持原样不变。

---

## 4. 跨牛/震/熊三市况战绩与重叠度检验

### 4.1 训练集分市况均值（bp，牛：1/4 月，震：12/5 月，熊：2/3/6 月）

| signal_id | ABS（牛 / 震 / 熊） | EXC（牛 / 震 / 熊） | 跨市况点评 |
|---|---|---|---|
| `w2_f6_pullback_uptrend_vwap_sw` | **+219.3** / **+567.8** / **+531.4** | -44.2 / **+561.3** / **+555.8** | ABS 三市况全大赚；震荡与熊市超额超 +550bp |
| `w2_f6_trend_leader_orb15_sw` | **+538.1** / -47.9 / **+385.3** | **+325.8** / **+63.8** / **+502.2** | EXC 三市况全正，牛/熊领涨主线极强 |
| `w2_f6_oversold_pm_accel_dd_in` | **+42.9** / **+93.1** / **+27.2** | **+36.1** / **+92.2** / **+19.1** | **双榜牛/震/熊六格全正**，MFE≥3% 提升 5.54x |
| `w2_f1_deep_call_pm_exhaust_sw` | -24.4 / **+545.0** / **+406.3** | **+77.2** / **+292.7** / **+117.7** | EXC 三市况全正，牛市 ABS 仅微亏 -24bp（无轧空） |
| `w1_f1_deep_call_overheat_gapfade_sw` | **+3.1** / **+475.2** / **+568.2** | **+87.3** / **+316.3** / **+195.2** | **双榜牛/震/熊六格全正**，牛市空头防轧空标杆 |
| `w3_f5_iv_rich_flow_gapfade_sw` | -7.4 / **+354.1** / **+272.6** | **+186.0** / **+201.8** / **+243.3** | EXC 牛/震/熊极度均衡（全在 +186~243bp） |
| `w2_f2_mon1dte_strict_orb15_in` | **+75.5** / **+99.7** / -9.2 | **+20.5** / **+54.5** / **+53.4** | EXC 三市况全正，熊市超额仍达 +53.4bp |
| `w2_f5_iv_rich_overheat_rel_sh` | -6.2 / **+180.7** / **+55.1** | **+58.5** / **+126.7** / **+68.5** | 短线 `2d..3d` EXC 三市况全正，填补 `short` 周期带 |

### 4.2 两两 `(symbol, date, dir)` 触发 Jaccard 重叠度

28 对组合中，17 对 Jaccard 为 **0.0000**，全部 11 对非零重叠均远低于 `0.50` 门槛：
- 最高一对：`w3_f5_iv_rich_flow_gapfade_sw` ↔ `w2_f5_iv_rich_overheat_rel_sh` = `0.2698`（一个为高开走弱波段空、一个为 ORB15 破位短线空）；
- 次高一对：`w2_f1_deep_call_pm_exhaust_sw` ↔ `w1_f1_deep_call_overheat_gapfade_sw` = `0.1765`（一个为午盘衰竭、一个为早盘高开走弱）；
- 其余 9 对均在 `0.0011 ~ 0.0386` 之间，组合高度正交。

---

## 5. 逐候选白盒规则速览

1. **`w2_f6_pullback_uptrend_vwap_sw`**（多头波段 · 全市场）：站稳 MA60 上方 `>=5%` 的中期多头，遭遇 3 日急回踩 `<=-3%` 后，次日盘中（09:46–14:00）收回 VWAP 且相对恒指走强 `>=+0.5%`。
2. **`w2_f6_trend_leader_orb15_sw`**（多头波段 · 全市场）：站稳 MA20 上方 `>=4%` 且 5 日跑赢恒指 `>=4%` 的强势龙头，早盘（<=11:50）放量 `>=1.5x` 突破 ORB15 高点、站上 VWAP 且盘中跑赢恒指 `>=1%`。
3. **`w2_f6_oversold_pm_accel_dd_in`**（多头日内 · 全市场）：20 日回撤 `<=-14%` 且 3 日下跌 `<=-2%` 的深跌股，午盘（13:01–14:30）放量加速 `>=1.5x` 突破早盘高点、站上 VWAP 且相对恒指走强 `>=1%`。
4. **`w2_f1_deep_call_pm_exhaust_sw`**（空头波段 · 期权池）：深虚值占比 `>=35%` + 总 Call 占比 `>=65%` + 5 日涨 `>=4%` 的过热票，午盘（13:06–15:00）跌破午盘开盘价 `-0.5%` 且处于 VWAP 下方。
5. **`w1_f1_deep_call_overheat_gapfade_sw`**（空头波段 · 期权池）：深虚值占比 `>=35%` + OTM10 Call 占比 `>=70%` + 5 日涨 `>=4%`，次日高开后在早盘（<=11:50）跌破开盘价 `-0.5%` 且失守 VWAP。
6. **`w3_f5_iv_rich_flow_gapfade_sw`**（空头波段 · 资金流+波动率）：`IV-HV >= 4.0` 且 20 日 IV 分位 `>=65%`、主力与散户资金背离 `<=-4%`、偏离 MA20 `>=3%`，次日高开后跌破开盘价 `-0.4%` 且失守 VWAP。
7. **`w2_f2_mon1dte_strict_orb15_in`**（多头日内 · 纯月权 1DTE）：严格限定纯月度交割 1DTE（`opt_has_1dte_monthly >= 1`，零周权）、月权 1DTE Call 占比 `>=55%`、未深破 MA20（`>=-2%`），早盘（<=11:50）突破 ORB15 高点且站上 VWAP。
8. **`w2_f5_iv_rich_overheat_rel_sh`**（空头短线 · 资金流+波动率）：`IV-HV >= 4.5` 且 20 日 IV 分位 `>=65%`、5 日涨 `>=3%`、主力净流出，早盘/午初（<=13:30）跌破 ORB15 低点、失守 VWAP 且跑输恒指 `<=-0.5%`。
