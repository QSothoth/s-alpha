# W36 开发集核验与港股底层周期冻结记录（仅开发集，不含任何盲测结论）

日期：2026-11-22。对应预登记：[W36_MTF_RADAR_PREREG.md](W36_MTF_RADAR_PREREG.md)。

> 声明：以下全部数字仅在隔离开发集 `/var/tmp/watch-mtf-dev-data/` 上计算（严格排除全部用户常盯标的与留出盲测时段）。本文件仅用于记录工程联调核验与预登记允许的港股 `H1 (5m)` vs `H2 (15m)` 二选一冻结，**不代表任何样本外 / 盲测结论**。
>
> **港股开发集时间与隔离边界说明**：港股开发集 1m 数据为 `2025-12-01..2026-04-30`（共 12 只非用户常盯标的 × 100 交易日 = 1,200 stock-days），对应日线预热仅限该 12 只开发标的且截至 `<= 2026-04-30`；因此港股隔离盲测必须同时满足**标的不重叠**与**日期严格晚于 `2026-04-30`**。

## 0. 完全可复现命令（由已提交 `studies/watch_signal/code/w36_mtf_eval.py` 生成）

```bash
# HK H1 (D1 + 30m + 5m)
/opt/opend-us-options/.venv/bin/python studies/watch_signal/code/w36_mtf_eval.py \
  --market hk --hk-low-tf 5 --input-tf 1m \
  --bars-file /var/tmp/watch-mtf-dev-data/hk/bars_1m.csv.gz \
  --daily-file /var/tmp/watch-mtf-dev-data/hk/daily.csv.gz \
  --index-file /var/tmp/watch-mtf-dev-data/hk/index_1m.csv.gz \
  --out /tmp/w36_dev_hk_h1.json

# HK H2 (D1 + 30m + 15m, 冻结默认)
/opt/opend-us-options/.venv/bin/python studies/watch_signal/code/w36_mtf_eval.py \
  --market hk --hk-low-tf 15 --input-tf 1m \
  --bars-file /var/tmp/watch-mtf-dev-data/hk/bars_1m.csv.gz \
  --daily-file /var/tmp/watch-mtf-dev-data/hk/daily.csv.gz \
  --index-file /var/tmp/watch-mtf-dev-data/hk/index_1m.csv.gz \
  --out /tmp/w36_dev_hk_h2.json

# US (D1 + 65m + 15m)
/opt/opend-us-options/.venv/bin/python studies/watch_signal/code/w36_mtf_eval.py \
  --market us --input-tf 1m \
  --bars-dir /var/tmp/watch-mtf-dev-data/us/k1m \
  --daily-dir /var/tmp/watch-mtf-dev-data/us/kday \
  --index-file /var/tmp/watch-mtf-dev-data/us/k1m/SPY.csv.gz \
  --out /tmp/w36_dev_us.json

# CN (D1 + 60m[辅120m] + 15m)
/opt/opend-us-options/.venv/bin/python studies/watch_signal/code/w36_mtf_eval.py \
  --market cn --input-tf 15m \
  --bars-dir /var/tmp/watch-mtf-dev-data/cn \
  --daily-dir /var/tmp/watch-mtf-dev-data/cn \
  --index-file /var/tmp/watch-mtf-dev-data/cn/SH.000300_m15.csv.gz \
  --out /tmp/w36_dev_cn.json
```

> 评测口径要点（与当前 `w36_mtf_eval.py` 完全一致）：独立统计全部触发事件数 `n_emitted`（含收盘棒触发，不因缺少当日后续收益而剔除出降噪分母）；多日收益优先采用真实日线交易日历与官方日收盘价；`2R/1R` 在 1m 对比轨上对新雷达、旧 1m 与安慰剂统一采用同一 1m 路径（含跳空穿止损按 `open` 成交、同棒止损优先、截断/缺日标为 `censored`）；配对 `t` 采用先按共同 `(symbol, trade_date)` 求差、再按日历交易日聚类的配对 `t`（并保留全样本差作辅助诊断）；安慰剂按各口径独立匹配同标的同日合资格 K 线并使用方向无关 `long_ref_stop`。

## 1. 港股底层周期二选一冻结：`H2 (D1 + 30m + 15m)`

开发集：`/var/tmp/watch-mtf-dev-data/hk/bars_1m.csv.gz` + `daily.csv.gz` + `index_1m.csv.gz`（12 只非用户常盯港股 × 100 交易日 = 1,200 stock-days，`2025-12-01..2026-04-30`，双边成本 `10 bp`，随机种子 `20261122`）。

| 指标 | H1 (`D1 + 30m + 5m`) | H2 (`D1 + 30m + 15m`) | 旧 1m `BUY` 全量 |
|---|---:|---:|---:|
| 看多触发 `n_emitted`（每标的日均） | 1,152 (`0.9600/d`) | **388 (`0.3233/d`)** | 8,838 (`7.3650/d`) |
| 相对旧 1m 降噪比 | `13.03%` | **`4.39%`** | `100%` |
| 口径 A `+2h` 命中 / 净均值 (`n`) | `45.42%` / `-12.04 bp` (`612`) | **`50.48%` / `-5.81 bp` (`210`)** | `44.07%` / `-11.79 bp` (`5,437`) |
| 口径 A `至收盘` 命中 / 净均值 (`n`) | `48.20%` / `-8.56 bp` (`1,081`) | **`52.00%` / `-7.06 bp` (`325`)** | `46.60%` / `-7.65 bp` (`8,742`) |
| 日内 `MFE / MAE` | `0.950` | **`1.057`** | `0.933` |
| 口径 B `+1d` 命中 / 净均值 (`n`) | `57.01%` / `+10.03 bp` (`1,105`) | **`59.03%` / `+11.45 bp` (`349`)** | `56.74%` / `+20.02 bp` (`8,722`) |
| 口径 B `+3d` 命中 / 净均值 (`n`) | `57.93%` / `+56.76 bp` (`1,065`) | **`59.76%` / `+63.32 bp` (`338`)** | `58.83%` / `+53.31 bp` (`8,559`) |
| 口径 B `+5d` 命中 / 净均值 (`n`) | `58.73%` / `+91.65 bp` (`1,042`) | **`59.76%` / `+114.33 bp` (`328`)** | `60.45%` / `+103.21 bp` (`8,338`) |
| `2R / 1R` 模拟期望 R (`n` / `censored`) | `-0.4302 R` (`983` / `3`) | **`-0.2883 R` (`321` / `1`)** | `-0.6463 R` (`6,600` / `16`) |
| 相对旧 1m 共同 `(symbol, day)` 配对 `to_close` | `+12.05 bp` (`t=+4.634`, `93d/474sd`) | **`+12.34 bp` (`t=+3.027`, `84d/260sd`)** | — |
| 相对旧 1m 共同 `(symbol, day)` 配对 `+3d` | `+12.26 bp` (`t=+4.703`, `90d/461sd`) | **`+11.87 bp` (`t=+2.876`, `83d/267sd`)** | — |
| 相对旧 1m 共同 `(symbol, day)` 配对 `2R/1R` | `+0.3916 R` (`t=+6.388`, `93d/463sd`) | **`+0.4698 R` (`t=+3.798`, `85d/258sd`)** | — |
| 预警触发 `n_emitted`（每标的日均） | 2,794 (`2.3283/d`) | **1,087 (`0.9058/d`)** | — |

**冻结结论**：
- `H2 (D1 + 30m + 15m)` 在港股开发集上于降噪比（`4.39%` vs `13.03%`）、日内 `+2h` 与至收盘命中率/净均值、`MFE/MAE`（`1.057` vs `0.950`）、`+1d/+3d/+5d` 净收益与命中率、以及统一 1m 路径 `2R/1R` 期望 R（`-0.2883 R` vs `-0.4302 R`，相对旧 1m 配对差 `+0.4698 R`, `t=+3.798`）上**全面优于 `H1 (D1 + 30m + 5m)`**。
- 冻结 `watch/mtf_radar.py` 中 `HK_DEFAULT_LOW_TF = 15`，进入复审与隔离盲测，不再改动。

## 2. 美股与 A 股开发集联调核验摘要（参数按预登记冻结，未调参）

| 市场与配置 | 开发集规模 | 看多 `n_emitted`（日均） | 相对旧 1m 降噪比 | `至收盘` 净均值 / 命中 (`n`) | `+1d` 净均值 (`n`) | `+3d` 净均值 (`n`) | `+5d` 净均值 (`n`) | `2R/1R` 期望 R (`n`/`cens`) | 相对旧 1m 共同 `(sym, day)` 配对 `to_close` / `+3d` / `2R1R` | 预警分离 `warn-bull` (`to_close` / `+1d` / `+3d`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| `US` (`D1+65m+15m`, 5bp) | 5 股 × 374d = 1,870 stock-days (`2024-01-02..2025-06-30`) | 543 (`0.2904/d`) | `3.15%` (vs 17,265) | `-13.94 bp` / `50.24%` (`418`) | `-16.35 bp` (`443`) | `+2.92 bp` (`440`) | `+71.76 bp` (`439`) | `-0.2785 R` (`429`/`0`) | `+9.59 bp (t=+2.620, 206d/317sd)` / `+9.36 bp (t=+2.577, 209d/323sd)` / `+0.2204 R (t=+2.583, 205d/317sd)` | `+7.56 bp` / `+12.57 bp` / `+1.52 bp` |
| `CN` (`D1+60m[辅120m]+15m`, 15bp) | 3 股 × 20d = 60 stock-days (`2026-10-26..2026-11-20`) | 20 (`0.3333/d`) | — | `+36.65 bp` / `76.47%` (`17`) | `+65.52 bp` (`15`) | `+258.32 bp` (`10`) | `+306.30 bp` (`9`) | `-0.1700 R` (`15`/`2`) | — | `+14.52 bp` / `-124.08 bp` / `-269.02 bp` |

### 开发集客观观察（供盲测后对照定位，不作盲测前调参）
1. **降噪与相对旧 1m 的共同 `(symbol, day)` 配对表现**：港股 H2（`4.39%`）与美股（`3.15%`）均远低于 `25%` 降噪门槛；在共同 `(symbol, day)` 配对口径下，港股 H2（`to_close +12.34 bp, t=+3.027`；`+3d +11.87 bp, t=+2.876`；`2R/1R +0.4698 R, t=+3.798`）与美股（`to_close +9.59 bp, t=+2.620`；`+3d +9.36 bp, t=+2.577`；`2R/1R +0.2204 R, t=+2.583`）均优于旧 1m `BUY`（注意美股全样本未配对均值受 `US.INTC` `+3d -192.28 bp` 及信号分布差异影响）。
2. **口径匹配安慰剂对照**：在港股 H2 与美股开发集上，看多事件在底层反弹确认后下一根 15m 收盘入场，相对同日口径匹配的随机 15m 入场（安慰剂）在 `to_close`（HK `-10.82 bp, t=-2.229`；US `-12.92 bp, t=-2.360`）与 `+3d`（HK `-14.94 bp, t=-3.066`；US `-16.55 bp, t=-3.147`）仍存在短线追高回吐；A 股开发集 `+3d/+5d` 相对安慰剂为正（`+14.30 bp` / `+10.55 bp`，样本仅 6–7 日）。
3. **口径 C 预警分离**：`CN` 开发集在 `+1d/-124.08 bp` 与 `+3d/-269.02 bp` 呈现明显预警分离；`HK H2` 与 `US` 开发集在 `BREAKDOWN_RISK` 触发后伴随短线超跌反抽（`warn - bull > 0`），而 `EXTENDED_WARN` 在美股 `+1d/-13.99 bp`、`+3d/-5.07 bp` 与港股 `to_close/-0.29 bp` 更贴近滞涨预警。以上均按预登记冻结原样送入隔离盲测检验，不针对开发集做任何阈值拟合。
