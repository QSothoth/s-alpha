# 交易员纯正股批量复刻极简手册（v5.5）

配合 [SKILL.md](../SKILL.md) 使用。原则：**100% 统一纯正股日 K 与官方公共基准底座（零 `board_run`、零期权/私有 `.npz` 外挂），前复权前硬截断偏好建模（`UnimodalPreference` / `QuotePreference` / `RankLogisticPreference`，`< 50 KB` JSON）+ 同引擎单变量消融，严格 `open → intraday → close → next_open` 因果撮合与强制当天止损，可执行门禁过线后再盲审上板**。

---

## 1. 一键批量流水线命令（4 GB VPS 单进程）

```bash
PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"

# 1) 建档脚手架（支持 Tier A / B-rule / C；强制对齐 contract/hard_lines.py）
$PY -m studies.trader_replication.onboard init <id> --name "Name" --tier A --era 2024-26 --max-gross 1.5 --max-open 12 --max-position 0.25

# 2) 第 0 步可复刻性分级与档案核验（支持单人、多人或 --all）
$PY -m studies.trader_replication.onboard grade --all

# 3) 前复权前截断偏好拟合 + 同引擎单变量消融（偏好 ON vs OFF）
$PY -m studies.trader_replication.onboard fit <id> --ablate

# 4) 统一回放（选择期 -> 冻结后一次性 2026 留出 -> 前缀与门禁审计）
$PY -m studies.trader_replication.onboard run <id> --stage select
$PY -m studies.trader_replication.onboard run <id> --stage final-frozen
$PY -m studies.trader_replication.onboard run <id> --stage final-live
$PY -m studies.trader_replication.onboard run <id> --stage prefix
$PY -m studies.trader_replication.onboard run <id> --stage audit

# 5) 一键门禁（replicability + invariants）与上板准入清单
$PY -m studies.trader_replication.onboard gate <id>
$PY -m studies.trader_replication.onboard admit <id> --with-invariants

# 6) 多人批量定级 / 准入（manifest.json 放待接入交易员列表）
$PY -m studies.trader_replication.onboard batch manifest.json --steps grade,admit
```

---

## 2. 装配六要点（写 `studies/<id>/replicate.py` 时逐条核对）

1. **零私有依赖与纯正股边界**：`replicate.py` 只 `import studies.trader_replication`，只读 `trader_data` 日 K 面板（含自动挂载的官方公共基准 `A['benchmarks']` / `RG.benchmark_tier` / `RG.benchmark_close`）与 `< 50 KB` 仓库 JSON 偏好文件；不碰 `.npz`/`.npy`、私有 `martin-luk-*`/`-etf-`、期权字段或 `data/martin-luk-cache`。
2. **前复权前截断偏好建模 + 连续破平局**：Tier A 可用 `UnimodalPreference`（轻量 5 档单峰）或 `RankLogisticPreference`（`mode='rank_logistic'`，紧凑分位节点 + 多维纯日 K 二次秩逻辑回归 + 可选阶段项与单峰 NB 混合覆盖，严格在 `FolderDataset(end=fit.end)` 上拟合、记录 `fit.bounded=true`）；Tier B-rule 无台账时可用 `preference.QuotePreference` 声明带一手出处的区间分。离散/粗分统一叠加 `d-1` RS 微小破平局项（如 `+ 0.05 * lag(rs)`）。
3. **日内分阶段因果 + 强制买入当天止损**：开盘已触价单优先于盘中后触价单；EP 必带严格正开盘区间缓冲（`trigger > F.o`）；禁止关闭公共引擎的 `entry_day_stop`；`d-1` 准入条件同步写入 `kind_pools`。
4. **动态呼吸敞口与成交当下零越界**：优先复用 `exposure.py`（`ExposureEnvelope` + `DrawdownDefence`）；信号加码设明确次数上限；`max_gross` 按开仓/加码当下 0 越界核验，不私加收盘强平。
5. **行为硬线对齐 `contract/hard_lines.py`**：默认胜率 `≤ 35%`（仅 Minervini `≤ 55%`、Evan Medeiros `≤ 78%`），单票 `≤ 30%`，同时持仓 `≤ 15`，每年 `≥ 52` 笔，每日有开仓上限，选择期两年不亏；**同池随机排位仅作诊断，不作硬门槛**。
6. **五维 Master 差距对照卡**：每份 `reports/V5_TWIN_CN.md` 必须诚实列出：① 真票覆盖（或规则保真）、② 行为（胜率/盈亏比/笔数/持有期）、③ 呼吸敞口分布（中位/P90/峰值）、④ 选择期与一次性留出收益、⑤ 最大缺口所在层。

---

## 3. Codex 独立盲审四门禁（`PASS / REJECT`）

1. **架构与依赖红线（`arch_red == 0`）**：零 `board_run`、零跨目录 `import`、零衍生品字段、零未跟踪私有资产读取；离线内存 `scan` / `board` / `--provisional` 通过。
2. **真实因果与拟合边界（`causal_red == 0`）**：前缀截断零偏差；日内 HLCVT 扰动不改已发生早阶段成交；截点后新增未来拆股/公司行动不改变偏好拟合分箱与摘要；`Timing.problems() == []`。
3. **行为与配置自洽**：`TRADER_PROFILE.json`、`v5_chosen.json` 与实跑 `Rules` 双向一致；`replicability.py` 退出码 `0`（`Tier C` 绝不进看板、配置零硬编码票名/日期、文档 ID 与 `systems.py` 一致）。
4. **单测与 4 GB VPS 资源红线**：`custody/tests`、`watch/test_watch.py`、`studies/trader_data/tests`、`studies/trader_screens/tests`、`test_invariants.py`、`test_replicability.py`、`test_onboard.py` 与各人 `test_v5_*.py` 全绿；单交易员冷启动 `≤ 120s`、峰值 RSS `< 1 GB`；`invariants` 全量 CLI `≤ 60s`、RSS `< 500 MiB`。
