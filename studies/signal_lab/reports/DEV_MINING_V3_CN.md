# Signal Lab v3 纯训练集挖掘与冻结报告（DEV Only）

> **严格零泄漏声明**：本轮全部挖掘、迭代、精算（`n_perm=5000, seed=42, feature_dtype="float64"`）与去重冻结均在隔离 DEV 包 `dev_bundle_v2_20260630.zip`（SHA-256 `31bbf0f0c8090ac2a77e3851594af68a48840770a574c360617ae07cf4e76028`）上于 Colab High-RAM 实例完成，加载前均通过 `audit_dev_tree_zero_sealed()["zero_sealed_verified"] is True` 机械审计（130 交易日：`2025-12-01..2026-06-15`，零条 `>= 2026-07-01` 数据）。

---

## 1. 总览与冻结锁摘要

- **探索规模**：预登记 120 个全新短线白盒假设（Wave 1：84 个；Wave 2 定向迭代：36 个）+ 2 个受保护 v2 基线，全部记录于 [trial_ledger_v3.jsonl](../trial_ledger_v3.jsonl)（共 136 条试验记录，含终审 14 条 `n_perm=5000` 精算）。
- **去重与冻结结果**：12 个新候选在终审 `n_perm=5000` 下通过至少一条赛道（**0 个与 v2 基线克隆**），经 `deduplicate_signals_v3` 去除 6 个同类克隆后，最终冻结 **6 个彼此独立、全部 100% 参数扰动存活的纯短线（日内不过夜）新信号**，覆盖 `watch_high_freq`（高频盯盘）、`intraday_stock`（日内正股）、`sparse_burst`（稀疏/高爆）全部三赛道以及多空双方向。
- **冻结清单**：[frozen_candidates_v3.json](../frozen_candidates_v3.json)
- **规范锁定校验值（`lock_sha256`）**：`a636b73ce9b01989...`（完整 64 位见冻结 JSON，由 `tests/test_mine_v3.py` 机械校验）。

---

## 2. 冻结新信号与 v2 基线 DEV 双收益标定（`n_perm=5000, seed=42`）

### 2.1 6 个冻结新 v3 候选（全部日内不过夜）

| 信号 ID | 方向 | 主赛道 / 等级 | 频次（笔 / 日 / 股 / 月均） | 正股主载体（+1tk / +2tk / 延迟 / 超额 / PF） | 参数存活 | 爆发 Lift（3% / 5% / MFE÷MAE） | 期权 BS 估算（最优模式） |
|---|---|---|---|---|---|---|---|
| `w1_s1m_call_otm5_orb_long` | 多 | `sparse_burst` **G5 (100.0)** | 17 / 6 / 16 / 0.17 | `120m`: **+103.4** / +95.9 / +85.6 / +105.2bp / **PF 4.96** | 8/8 (100%) | **5.10x** (`p2=0.0004`) / **7.90x** / **3.48x** | `0DTE OTM1% EOD`: **+62.7%**, PF 1.99, 翻倍率 29.4% |
| `w2_s5_laggard_deep_flush_long` | 多 | `intraday_stock` **G4 (74.7)** | 175 / 73 / 63 / 0.45 | `close`: **+61.1** / +54.4 / +62.4 / +46.2bp / **PF 1.95** | 12/12 (100%) | 2.29x (`p2=0.0004`) / 2.47x (`p2=0.0012`) / 1.13x | `15DTE ATM`: -2.3%（正股主导） |
| `w2_s5_vol_thrust_d2_fade_short` | **空** | `sparse_burst` **G3 (60.8)** | 167 / 78 / 75 / 0.36 | `180m`: **+23.3** / +16.7 / +27.9 / +5.5bp / PF 1.27 | 12/12 (100%) | **3.01x** (`p2=0.0004`) / **4.10x** (`p2=0.0004`) / **1.34x** | `15DTE ATM`: -3.1%（高波空头日内爆发） |
| `w2_s5_daily_dn_sweep_sqz_hf_long` | 多 | `intraday_stock` **G2 (54.2)** | 642 / 95 / 109 / 0.95 | `close`: **+40.8** / +32.6 / +39.8 / +21.1bp / **PF 1.61** | 14/14 (100%) | 1.88x (`p2=0.0004`) / 1.90x (`p2=0.0004`) / 1.16x | `15DTE ATM`: -2.6%（正股主导） |
| `w2_s2_flush_bounce_liq_hf_long` | 多 | `watch_high_freq` **G2 (54.1)** | **766 / 122 / 114 / 1.09** | `close`: **+21.2** / +13.3 / +19.9 / +7.0bp / PF 1.20 | 14/14 (100%) | **3.49x** (`p2=0.0004`) / **4.95x** (`p2=0.0004`) / 1.02x | `15DTE ATM`: -3.8%（纯 1m 盯盘正股主导） |
| `w2_s2_pm_amlo_trap_rev_hf_long` | 多 | `sparse_burst` **G2 (48.8)** | **1009 / 121 / 150 / 1.09** | `tp30_sl15_eod`: +3.4 / -6.7 / +2.4 / +12.8bp / PF 1.08 | 10/10 (100%) | 1.92x (`p2=0.0004`) / 2.15x (`p2=0.0132`) / **1.31x** | `15DTE ATM`: -1.3%（高频尾盘诱空反抽） |

### 2.2 2 个受保护 v2 基线 DEV Verify v3 标定

| 基线 ID | 方向 / 频段 | 主赛道 / 等级 | 频次（笔 / 日） | 正股主载体（+1tk / +2tk / 延迟 / PF） | 爆发 Lift（3% / 5%） |
|---|---|---|---|---|---|
| `w2_f1_deep_call_pm_exhaust_sw` | 空 / `swing` | `intraday_stock` G5 (91.9) | 127 / 69 | `7d`: +246.7 / +236.3 / +237.4bp / PF 2.11 | 2.28x / 0.0x |
| `w2_f6_oversold_pm_accel_dd_in` | 多 / `intraday` | `intraday_stock` G3 (68.5) | 196 / 67 | `120m`: +52.0 / +41.3 / +54.4bp / PF 1.75 | 5.57x / 9.41x |

---

## 3. 专题对比与核心发现

### 3.1 交割日前一日虚值期权：周 vs 月 vs 季 vs 全 1DTE 显式对比

1. **仅周期权（`opt_is_weekly_only_1dte >= 1`）**：在 DEV 期 5% 虚值（`otm5`）几乎无成交（`n=0`）；即便降到 IV 归一化虚值（`iv10`），样本仍极稀薄（多头 `n=5`，空头 `n=8`）且均无正向正股边际，说明港股周度 1DTE 流动性集中在平值附近，虚值放量信息量不足。
2. **月度 1DTE（`opt_has_1dte_monthly >= 1`）——绝对主战场**：
   - **做多（Call 虚值异动 + 当日突破）**最强：`w1_s1m_call_otm5_orb_long`（`n=17, d=6`）正股 120m 净赚 **+103.4bp（PF 4.96）**、3%/5% 爆发分别达 **5.10x / 7.90x**、MFE/MAE 中位数比 **3.48x**，0DTE 虚值 1% 持有至收盘 BS 估算均值 **+62.7%（翻倍占比 29.4%）**。
   - **做空（Put 虚值异动 / Call 狂热回落）**有正向苗头但显著性未达 `p2<=0.02`：`w1_s1m_put_otm5_orb_short`（`n=11, +20.3bp, PF 1.97, L3=3.69x, mm=2.17`）与 `w1_s1m_call_mania_fade_short`（`n=20, +32.6bp, PF 3.31, L3=2.24x, mm=2.42`）受限于月度空头触发天数仅 4–6 天且单边样本偏小，未能通过严格的 Bonferroni-2 爆发置换检验。
3. **季度 1DTE（`opt_has_1dte_quarterly >= 1`）**：单次弹性极高（`w1_s1q_call_otm5_long` `n=17, +73.6bp, PF 2.96, L5=15.62x`），但 DEV 窗（2025-12..2026-06-15）仅包含 2 个季度交割日前日（`d=2 < 4`），天然不足独立达标，其信息已被月度 1DTE 完整涵盖。
4. **全 1DTE 合并（`opt_has_1dte_all >= 1`）**：`w2_s1a_call_otm5_conc_long`（`n=21, +87.3bp, PF 3.92, G5 100.0`）同样满格通过，但与月度版有签名的触发交集 Jaccard 达 **0.6522**，去重阶段保留更精纯的 `w1_s1m_call_otm5_orb_long`。

### 3.2 `+1 tick` vs `+2 tick` 滑点敏感性

- **5/6 个冻结候选在 `+2 tick` 压力测试下仍保持显著正收益**（单 tick 成本中位数 `6.2–7.7bp`，因用 `m1_turnover_hkd` / `d1_prev_close` 聚焦高流动性标的，压低了碎股点差摩擦）：
  - `w1_s1m_call_otm5_orb_long`：`+103.4bp -> +95.9bp`（留存 92.7%）
  - `w2_s5_laggard_deep_flush_long`：`+61.1bp -> +54.4bp`（留存 88.9%）
  - `w2_s5_daily_dn_sweep_sqz_hf_long`：`+40.8bp -> +32.6bp`（留存 79.7%）
  - `w2_s5_vol_thrust_d2_fade_short`：`+23.3bp -> +16.7bp`（留存 71.5%）
  - `w2_s2_flush_bounce_liq_hf_long`：`+21.2bp -> +13.3bp`（留存 62.7%）
- 仅超高频 `w2_s2_pm_amlo_trap_rev_hf_long`（`n=1009`）在 `+2 tick` 下转负（`+3.4bp -> -6.7bp`），其价值定位在 `sparse_burst` 的尾盘波动放大与止盈止损结构（`exc=+12.8bp, L3=1.92x, mm=1.31x`），实盘执行对挂单滑点要求更严。

### 3.3 市场结构洞察与三赛道定位

- **高频个股盯盘（`watch_high_freq`）**：Wave 1 实证表明，港股高流动性个股的纯日内顺势突破（ORB15/1m/5m 追涨杀跌）扣除 `12bp + 1 tick` 后普遍为负；真正可稳定盈利的是**急跌放量长阳反抽**（`w2_s2_flush_bounce_liq_hf_long`，纯 `intraday_bars` 零 T-1 依赖，覆盖 94% 交易日、114 只标的、月均 1.09 次/股，前后半段 `+39.4 / +10.9bp` 双正）。
- **日内正股高胜率（`intraday_stock`）**：5 日弱势股早盘 ORB15 砸盘洗盘反转（`w2_s5_laggard_deep_flush_long`，PF 1.95）与日线回调后的 1m 扫低反抽（`w2_s5_daily_dn_sweep_sqz_hf_long`，PF 1.61）均在早盘触发、收盘平仓，与 v2 午盘突破基线零重叠。
- **高赔率爆发（`sparse_burst`）**：多头由月度 1DTE 虚值 Call 突破领衔（正股 + 期权 0DTE 双强）；空头由前日放量长阳次日早盘冲高回落（`w2_s5_vol_thrust_d2_fade_short`，3%/5% 爆发 `3.01x / 4.10x`，前后半段 `+19.1 / +26.4bp` 双正）补齐空头短板。

---

## 4. 严格去重淘汰记录（`dedup_dropped`）

全部 12 个终审通过候选与 2 个受保护 v2 基线联合去重，共淘汰 6 个同类克隆（无一克隆到 v2 基线）：

| 被淘汰信号 ID | 归属克隆母体 | 有符号 Jaccard | 淘汰原因 |
|---|---|---|---|
| `w2_s1a_call_otm5_conc_long` | `w1_s1m_call_otm5_orb_long` | 0.6522 | `high_signed_overlap` |
| `w2_s1m_call_otm5_m5_long` | `w1_s1m_call_otm5_orb_long` | 0.6154 | `high_signed_overlap` |
| `w2_s1m_otm5_orb_both` | `w1_s1m_call_otm5_orb_long` | 0.3778 | `same_family_track_overlap` |
| `w2_s5_leader_orb_deep_short` | `w2_s5_vol_thrust_d2_fade_short` | 0.3093 | `same_family_track_overlap` |
| `w2_s5_laggard_orb_flush_long` | `w2_s5_laggard_deep_flush_long` | 0.4038 | `same_family_track_overlap` |
| `w2_s5_leader_orb_exhaust_short` | `w2_s5_vol_thrust_d2_fade_short` | 0.2641 | `same_family_vehicle_overlap` |
