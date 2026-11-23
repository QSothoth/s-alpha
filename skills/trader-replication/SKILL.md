---
name: trader-replication
description: 版本 v5.4（2026-11-22，统一纯正股底座 + 批量接入流水线版）。按公开交易员的真实身份参数、前复权前硬截断的轻量偏好区间（Tier A 单峰拟合 / Tier B-rule 原话区间，单变量消融验收）、严格日内分阶段因果撮合（open 优先、EP 正缓冲、强制买入当天止损）、开仓/加码呼吸式动态敞口与分代档案（@era）构建纯正股数字孪生；统一通过 onboard.py 流水线与 invariants.py / replicability.py 可执行门禁验收，经 Codex 独立盲审后上板 trader-screens。不产生交易许可，不下单，不接 custody。
---

# 复刻公开交易员（trader-replication v5.4）

> **核心定位（必读）**：在 **100% 统一纯正股日 K 底座** 上，用标准化、零旁路、防跑偏的批量流水线构建 `N` 个**忠于交易员本人身份的数字孪生（Digital Twin）**，作为 [trader-screens](../trader-screens/SKILL.md) 多流派看板的风格探针。
> 开工、写任务书、验收与汇报前，必先读 [用户说过的话](../../docs/USER_VIEWS_CN.md)、根 [AGENTS.md](../../AGENTS.md) 与 [TRADER_PROTOCOL_CN 第 7–10 节](../../docs/TRADER_PROTOCOL_CN.md)。实操命令与盲审单见 [PLAYBOOK_CN.md](references/PLAYBOOK_CN.md)。
> **代码强制拦截 vs 流程审查边界**：
> - **代码已自动校验**：架构导入/衍生品字段/私有文件运行时拦截、跨日与日内因果扰动、买入当天止损、开仓当下 `max_gross` 零越界、前复权前截断拟合边界、中央行为硬线与配置双向核对（`studies/trader_replication/invariants.py`、`contract/hard_lines.py`）；全库准入、Tier C 隔离、配置零硬编码票名/日期与看板文档同步（`replicability.py`）；建档/定级/拟合/消融/准入批处理（`onboard.py`）；档案出处与 ISO 代际校验（`contract/profile.py`）、时点契约（`contract/timing.py`）、留出账本（`contract/holdout.py`）。
> - **需人工与 Codex 盲审把关**：一手原话语义是否被忠实翻译、消融取舍是否诚实、五维 Master 差距归因是否客观，以及是否批准冻结/替代旧版。

---

## 一、五条第一性铁律（统一纯正股底座 + 保真优先）

1. **100% 统一纯正股底座，彻底放弃期权线上板**
   - 所有上板交易员必须只读 `studies/trader_data` 统一日 K 面板，只走公共 `system.py` + `runner.py` + `preference.py` + `exposure.py`，严禁 `board_run` 旁路、跨交易员目录 `import`、期权引擎/期权代理上板、以及 `option_volume` / IV / 外部私有 ETF / 大体积 `.npz` 外挂。
   - 纯期权或日内盘口交易员（如 Holguin、Emanuela Elias、Sam Miesse、Karl Domm、David Trullas）仅保留历史研究归档，不进 `systems.board()`。
2. **像他本人，且受中央行为硬线约束（`contract/hard_lines.py`）**
   - 峰值杠杆天花板与仓位风格以本人公开资料为准，逆风期按止损/均线/反馈自然收缩敞口。
   - **架构红（`arch_red`）与因果红（`causal_red`）严禁上板（零例外）**。
   - **行为硬线集中定义在 `contract/hard_lines.py`**：默认动量胜率 `≤ 35%`（含 Qullamaggie），纯正股流派特例仅 `mark_minervini ≤ 55%`、`evan_medeiros ≤ 78%`；单票 `≤ 30%`、同时持仓 `≤ 15`、每年开仓 `≥ 52`、每日开仓有上限、选择期两年不亏。行为红（`behavior_red`）研究版可留研究板并显式标红，**禁止冻结或晋升**。
   - **同池随机入场排位（placebo rank）仅作诊断输出，不设硬淘汰线**。
3. **严格因果撮合与强制买入当天止损**
   - 日内结算顺序严格为 **`open` → `intraday` → `close` → `next_open`**，开盘已触价订单绝对优先于盘中后触价订单，禁止后发生事件挤占先发生名额。
   - 公共引擎强制执行**买入当天止损（`entry_day_stop` 不可在看板关闭）**；盘中入场与止损同日先后未知时按保守止损计并记录 `path_unknown`。
   - 日 K 因果 EP 须加严格正开盘区间缓冲（`trigger > F.o`）；依赖收盘放量确认的流派采用已声明的 `PRECLOSE`（`rank_inputs='prior_close'`），满足 `Timing.problems() == []`。
4. **鼓励轻量偏好/ML 模型，但必须过“前复权前截断 + 单变量消融”两道铁门**
   - 偏好模型（`preference.py`）须保存为仓库跟踪的 `< 50 KB` 纯 JSON：
     - **Tier A（有同期带日期台账）**：用 `UnimodalPreference` 在**前复权之前硬截断于 `fit.end`（`≤ 2025-12-31`）**的原始行情与公司行动（`FolderDataset(..., end=fit.end)`）上拟合，记录 `fit.bounded=true` 与截断数据摘要，确保任何 2026 拆股/分红都无法改变历史分箱边界；同分加连续 `d-1` RS 破平局。
     - **Tier B-rule（0 台账、原话完整）**：可用 `QuotePreference` 声明带一手原话出处的区间权重，与经验拟合共用同一 `preference.score()` 接口。
   - **客观单变量消融（不凭先验盲信也不盲禁）**：任何偏好/ML 改动必须在同一干净引擎上跑 **`onboard fit <id> --ablate`（偏好 ON vs OFF）**，用选择期真实对比决定是否保留。
5. **呼吸式动态敞口 + 三同源透明**
   - `max_gross` 是**开仓/加码成交当下的硬上限（`trade_time_breaches == 0`）**；建仓后因持仓浮亏导致的轻微收盘漂移属真实物理现象，不私加每日收盘强平补丁。
   - `TRADER_PROFILE.json` 生效机制、`v5_chosen.json`、实跑 `Rules` 与看板策略说明保持同源一致；留出期（2026）只在配置冻结后看一次并记入 `HOLDOUT_LEDGER.jsonl`。

---

## 二、标准六步批量接入流水线（`onboard.py`）

单进程、离线、适配 4 GB VPS（`PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"`）：

1. **`init` · 一键建档脚手架**：`$PY -m studies.trader_replication.onboard init <id> --name "..." --tier A|B-rule|C` 生成符合 `contract.profile` 与 `hard_lines` 的目录骨架、`TRADER_PROFILE.json`、`RULES_CN.md`、`PREREG_V5_CN.md`、`v5_chosen.json`、`replicate.py` 与单测模板。
2. **`grade` · 第 0 步可复刻性定级**：`$PY -m studies.trader_replication.onboard grade [<id> ... | --all]` 校验档案、工具纯正股资格、台账覆盖与样本量预警；`Tier C`（秒/分钟盘口、日内 locate、期权/未公开模型）直接证伪归档，严禁上板。
3. **`fit --ablate` · 前复权前截断拟合与单变量消融**：`$PY -m studies.trader_replication.onboard fit <id> --ablate` 在 `FolderDataset(end=fit.end)` 上生成 `< 50 KB` JSON 偏好模型，并在同一干净引擎上对比偏好 ON vs OFF。
4. **`run` · 选择期回放与一次性留出验证**：`$PY -m studies.trader_replication.onboard run <id> --stage select|final-frozen|final-live|prefix|audit|exposure` 统一调度 `twin_kit` / `twin_review`，自动落盘留出账本与逐笔敞口审计。
5. **`gate` · 一键可执行硬门禁 + 五维差距卡**：`$PY -m studies.trader_replication.onboard gate [<id> ... | --all]` 联动运行 `replicability.py` 与 `invariants.py`（静态架构 + 运行时审计 + 真实因果扰动 + 行为硬线），输出五维 Master 差距卡。
6. **`admit` / `batch` · 上板准入清单与批量处理**：`$PY -m studies.trader_replication.onboard admit <id> --with-invariants` 或 `batch <manifest.json>` 逐项核验准入条件（档案、纯正股、`replicate.py` AST 非占位且无硬编码票名/禁导、`v5_chosen.json` 无硬编码、偏好 JSON 严格格式与截断标记；未在 `systems.py` 登记前 `--with-invariants` 明确拦截不放行），输出 `systems.py` 登记片段；登记并交 **Codex 独立盲审（PASS/REJECT）** 后上看板。
