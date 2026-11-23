# gap-review + rep-v5 资产清单（2026-11-23，M3.5-fix2）

范围：`feat/replication-v5-20261121` 上的两批东西。

- **gap-review 带进来的**：契约、口径、留出账本、档案。
- **rep-v5 新做的**：v5 各人、Martin 的 flow / lab。

对照基线是 `05488944` 的差集计划，见 `/root/replication-jobs/unified-base-20261122/PLAN_CN.md`。

分三类：已收进统一正股底座、已退役、M3.5 救回。每项写落点和证据。实现状态以本分支代码为准。

## 一、已收进底座（公共代码，8 + 1 人共用）

| 资产 | 来源 | 落点 | 证据 / 提交 |
|---|---|---|---|
| 口径与留出账本、执行时点声明、交易员档案、红线 | gap-review contract | `trader_replication/contract/`（`holdout`、`timing`、`profile`、`hard_lines`、`manifest`） | M1b / M1-gate-sync；`custody/tests` 结构检查 |
| 分差只走 compare、代码摘要只算公共白名单闭包 | gap-review | `compare.py` | M3-fix 系列（code_digest 绑定磁盘源码） |
| 可执行不变量门禁：静态导入、运行期文件边界、前缀 / 同日扰动、档案参数双向一致 | 本次新建 | `invariants.py` | `1662a15f` 起；M3-gate-sync |
| 账户规则表（`AccountRules`，不再借 Martin 私有 schema） | `martin_luk.wf05_engine.Rules` | `system.py` | M1c-1 |
| 买入当天止损、先后不明标 `path_unknown` | lab 缺失项（C5） | `system.simulate(entry_day_stop=True)` | M1c-2；M2 L2 |
| 计划止损不动 / 证实后移到买入日低点（SK）、持续停滞离场、3R 后分批 | lab `engine.py` | `system.py` | M1c-2 |
| 呼吸仓位 MW-b（反馈带胜率项、指数档、只数 / 日笔数） | lab `ar4.Exposure` | `exposure.ExposureEnvelope`、`DrawdownDefence` | M1c-2；`test_v5_components` 与 lab 逐日对照 |
| 资金前缀预留的前夜挂单、下单意图与成交分离、明日挂单表 | lab replay | `execution.RestingOrder`、`reserve_funded_prefix`、`runner.pending_orders` | M1c-2；M2 L1 逐晚 502 晚 0 差 |
| 开盘 → 盘中 → 收盘 → 次开分期结算 | 各人 OPEN_FIRST 魔数 | `system.py` | M1c-fix2 / fix3 |
| JS1 个股 / 题材阶段（只读面板） | flow `js1_*` | `stage.panel_stages` | 与 lab 缓存逐格相同（M1c）；含阶段计算的看板冷建 < 120 秒（M2、本次） |
| 面板等权 / 成交额加权指数、市场阶段 | `js_regime` | `regime.weighted_index`、`market_stage` | M2 L3 |
| 单峰偏好区间分（五档） | flow `pref_bands` | `preference.UnimodalPreference` | M2 L4b |
| 主升浪标签 | CY1 | `mainleg.legs` | M3.5 C3 / C4 |
| 截断拟合（前复权前硬截断到 2025-12-31） | M2 修复 | `panels.arrays(bounded=True)`、`FolderDataset(end=)` | M2-fix；`invariants.verify_bounded_fit` |
| 统一登记流程 | M3 | `onboard.py`（admit / fit / ablate） | M3；本次 `admit --all` 全部可登记 |
| 官方日 K 基准 QQQ / IWM 等（frozen + 手动 live，不定时采集） | `martin-luk-benchmarks-v1` 的做法 | `trader_data/benchmarks.py`、`A['benchmarks']`、`regime.benchmark_tier` | M3.5-Part1；fix1 起为原始日 K + 公司行动、前复权前截断 |
| 多维日 K 偏好（秩-逻辑 + 阶段交互 + 单峰混合，JSON < 50 KB） | U-nb-11 / LOG+ 的数学 | `preference.RankLogisticPreference` | M3.5-Part1；公共能力保留，Martin 看板未采用（fix2 C3 / C4 未过真票门槛） |

## 二、已退役（git 历史保留，数据与报告不删）

| 资产 | 退役原因 | 去向 / 替代 |
|---|---|---|
| `board_run` 旁路引擎、`twin_v5.py`、`v5_verify.py`、`v5_export.py` | 违反“零旁路” | `systems.System.board_run` 恒为 `None`；`runner` 和 `scan` 不再分发（M2） |
| 期权线：Holguin 期权版、看板 IV / 财报刷新、`martin_candidates` 的期权成交量、Evan 的 `trader_options` 导入 | 用户拍板“弃期权”；全部按正股算 | M1b；门禁静态查衍生字段（`standard_indicators` 的字段名仍报，属既有红项） |
| 11 MB `refs.npz` + 37 列冻结逻辑回归（U-nb-11） | 私有大文件、不进 git | 由 6 项单峰替代（M2，M3.5-fix2 仍用它）；秩-逻辑替代在严格口径下未过门槛（见第三节） |
| lab 私有路径 ETF 文件（`martin-luk-benchmarks-*`） | 私有命名路径、门禁禁读 | 10 只已有纯日 K ETF 已离线统一收编进 `data/trader-benchmarks-v1` / `-live`（`studies/trader_data/benchmarks.py`）；Martin 当前取用 `QQQ/IWM` 档位与 `rs5_vs_qqq_pct`，其余重度特征（`etf_stage`、`beta60`）未迁 |
| lab 买入当天不判止损（`entry_day_stop_off`） | 诚实红线 | 档案中退役；`same_bar_stop` 恢复生效（M2） |
| 面板两条指数替 QQQ / IWM（`panel_index_tier`） | M3.5 有官方基准后改回原话指数 | 档案中退役；`index_source='panel'` 只作 M2 对照 |
| EP 跳空通道、lab 各轮实验开关、私有派生缓存 | 已关闭或非公共 | 不迁（M3 清掉私有看板缓存） |
| R74 + S7 看板版 | 新版上板 | 留作 `martin_luk_r74`（versions=True），哈希不变 |

## 三、M3.5 救回（Martin Luk，2024–25 选择期，种子 0；M3.5-fix1 `429f3d25` 上重跑）

M2 迁移时有两样被简化了：官方指数被换成面板指数，37 维偏好被换成 6 维单峰。M3.5 预登记了 5 个候选，在公共代码里尝试把这两样救回来，并与“无模型”消融对照（`studies/martin_luk/notes/PREREG_M35_BENCHMARK_AND_PREF_CN.md`）。

| 版本 | 救回了什么 | 两年收益 | 2024 | 2025 | 胜率 | 盈亏比 | 最大回撤 | 他的票 | 门槛 |
|---|---|---:|---:|---:|---:|---:|---:|---|---|
| M2 选定（= C0） | — | +112.2% | +39.7% | +51.8% | 17.8% | 3.27 | 37.0% | 2/32 | 全过 |
| **C1（选定）** | 官方 QQQ / IWM 日 K 档 | **+122.7%** | +39.7% | +59.4% | 17.0% | 3.28 | 37.0% | 3/32 | 全过 |
| C2 | + 25 维秩-逻辑，正样本只用他 27 笔 | +119.9% | +148.8% | −11.6% | 15.4% | 3.77 | 49.1% | 4/32 | 全过 |
| C3 | + 主升浪扩展正样本（只用带日期锚点） | +214.1% | +226.2% | −3.7% | 17.8% | 3.69 | 49.0% | 1/32 | 真票不过 |
| C4 | + 阶段交互 + 六项单峰混合 | +207.7% | +158.0% | +19.2% | 17.6% | 3.67 | 45.2% | 1/32 | 真票不过 |
| OFF（消融） | 官方指数档、无偏好模型 | +77.7% | +6.1% | +67.5% | 14.3% | 3.90 | 46.9% | 2/32 | 对照 |
| 参照：lab L2（U-nb-11 + QQQ / IWM + 当天止损） | — | +179.3% | +156.8% | +8.8% | 17.4% | 3.97 | 47.1% | 2/32 | — |

- **救回了官方指数档**（C1 对 C0 +10.6 个百分点），成交与基准重建前逐位相同。
- **没救回多维偏好。**
  - Part2 曾选 C4（+416.3%），但它的正样本含 5 个只有区间、没有确切日期的锚点。
  - 改为只用带日期锚点后，C3 / C4 只买到他 1 只票，未过门槛。
  - 偏好模型对 OFF 的净贡献按 C1 计为 +45 个百分点。
- **2026 历史复核**（C1）：截至 10-16 为 −8.5%，截至 11-20 为 −18.3%；M2 同期为 −4.4% / −14.6%。2026 已被看过多次，不能当验证。详见 `studies/martin_luk/reports/V5_TWIN_CN.md`。
- **门禁遗留：**
  - `panels.arrays` 读官方基准文件，而 `invariants` 运行期边界禁止路径中出现 `benchmark`。
  - 因此 M3.5-Part1 起，所有美股交易员、盘中预览和扫描的门禁回放都报 `runtime_access`。
  - 修法是收窄 `invariants.py` 的边界规则，本轮按要求未改，待 `M3.5-gate-sync` 定。
