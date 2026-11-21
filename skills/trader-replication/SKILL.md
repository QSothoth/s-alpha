---
name: trader-replication
description: 按公开交易员的流程复刻，用情境画像评估选股、交易、衔接和合并结果。不产生交易许可，不下单，不接 custody。
---

# 复刻公开交易员

**选择期盲区硬线。** 设置 `RFLOW_SELECTION_ONLY=1` 时，接手、设计和汇报均禁止读取 `flow/OVERVIEW_CN.md`、问题梳理页（Martin 的 `flow/REVIEW_20261113_CN.md`）及含留出期结果的资料。改读任务明确允许的选择期封存摘要，例如 `/root/replication-jobs/ft-campaign/SEAL_V2_SUMMARY_CN.md` 和 `/root/replication-jobs/fz2/PACKAGE_CN.md`。`rflow overview`、`status`、`next` 在选择期模式下拒绝执行。选择期实验使用任务指定的守卫和入口。此条优先于下文及 references 的必读清单。

在获准读取完整期资料时，接手或向用户汇报前先读对应交易员 `flow/OVERVIEW_CN.md`，逐项查看覆盖、收益差距、规则出处、上限和未解问题。页面或数据缺失时明确说明未量。接手 Martin 还要先读 `studies/martin_luk/flow/REVIEW_20261113_CN.md` 和 `flow/OBSERVE_20261113_CN.md`。

本 skill 的现行实现只有一个：`study/gap-review-20261030` 分支的 rflow 流程及本文件。main 上的 v2.1 和 `docs/replication-skill-v3-20261104` 分支是历史版本，不再按它们操作。旧流程的 `references/workflow_issues.jsonl` 随旧 workflow 关闭，只作历史资料；rflow 期间发现的流程问题记入该交易员 `flow/backlog.jsonl`，发现即记，不积压。

获准读取完整期资料后，按以下命令接手 Martin 的流程：

```bash
/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow overview martin_luk
/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow status martin_luk
/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow next martin_luk
/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow brief martin_luk
/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow profile martin_luk
```

`rflow overview` 不重跑策略，按现存凭据刷新全景页；当前完整适配只有 Martin。`status` 末尾给出摘要。开策略轮时，全景页及当前版本的分层诊断必须有效。`rflow profile` 在画像缺失、摘要不符或当前版本与组件变化时调用该交易员登记的画像生成器；目前只接入 Martin。开轮前先生成情境画像，按[情境因素清单](references/CONTEXT_FACTORS_CN.md)逐项对照本人、系统与同池同日基准。运行方式、计划字段及已知限制见 [rflow 说明](../../studies/trader_replication/rflow/README_CN.md)；`flow init` 和完整起步命令尚未实现。旧 `WORKFLOW_CN.md` 与 WF 轮次保留为历史记录。

遵守根目录和 `studies/AGENTS.md`，以及[核心规则](references/RULES_CORE_CN.md)：

1. 策略代码不读取交易员的台账、票名、日期、段表或未来标签。喂票只用于评执行。
2. 使用批准的冻结数据与日频信息，不拉新数据。按日的白名单补充数据可用。
3. 选择年用于选择；留出年按预登记评测，不进入下一轮设计。
4. 遵守候选数量与参数范围。预登记先于运行。
5. 权重、硬线和增分门槛由用户档案提供，接受判定调用 `rflow.scoring.accept_by_score`，总账只追加。阶段分布先作为诊断，不改五项打分。
6. 候选比较当前完整系统，其余线使用冻结配置；双方覆盖均用选择期末已完成的同一批段。
7. 统一报告收益、覆盖、盈亏比、胜率和有足够公开样本的多空匹配度；缺少必要凭据时不接受。
8. 历史轮次的数字、判定与报告不回改。
9. 匹配度计分冻结在 v4。新增衡量内容只进报告项和可信检查；改计分须用户授权并记 `standard_change` 事件。
10. 任务书默认不设 `g1_all`：先按匹配度与硬线筛选，只有可能被接受的候选才跑独立 G1。
11. 留出年亏损触发检查点后，停止开新候选轮，先完成 A–G 方向审查并取得用户的方向决定才恢复。
12. 向用户汇报任何版本成绩前自查四项：利润集中度与段内/段外收益来源、分项里有没有口径造成的满分、不加杠杆（L1）的收益、逐层时点表。流程打出的分和页面是输入，不是结论。

## 结果口径、留出与档案（2026-11-18 起，先于上面各条）

依据[复刻架构评审](../../docs/TRADER_REPLICATION_REVIEW_20261118_CN.md)，实现在 `studies/trader_replication/contract/`，规定见 [TRADER_PROTOCOL_CN 第 7–10 节](../../docs/TRADER_PROTOCOL_CN.md)：

- **比较只走一个入口**：汇报和晋升用的分差只能由 `contract.compare` 给出。股票池、喂票或喂日期、数据、区间、时点、费用、种子不一致，或任一边用了事后名单，只列诊断、不写分差，也不说"提高了 x 分"。
- **留出按人记**：打开留出前先查 `studies/<交易员>/notes/HOLDOUT_LEDGER.jsonl`。Martin 的 2026 已看过三次，只能作历史复核；普通策略轮一律设 `selection_only`。
- **档案先于任务书**：每份任务书开头贴 `contract.profile.provenance_table` 的机制出处表（原话 / 台账统计 / 公开汇总 / 用户指令 / 执行假设）。没有出处的机制只能放探索分支；新机制要先在档案里登记。
- **时点**：收盘确认的信号按收盘成交，只能作为声明过的收盘前近似；当日最终的量价不能用于给当天的单子排序。
- **标的匹配**：台账标的只用 `studies/trader_data/symbols.match` 按完整代码匹配。

读[衡量标准与数据契约](references/STANDARD_CN.md)了解记分卡、G1 和数据依赖。按需读 [METHOD_CN](references/METHOD_CN.md) 的原话、三层对照和方向复盘；旧 G0–G6 表见[历史覆盖口径](references/METHOD_LEGACY_COVERAGE_CN.md)。状态报告列出已实现功能和待决事项。

冻结后的系统和看板由 [trader-screens](../trader-screens/SKILL.md) 管理。研究运行前检查内存和磁盘，使用项目虚拟环境，单进程处理，并保留预登记和来源。
