---
name: trader-replication
description: 按公开交易员的流程复刻，用情境画像评估选股、交易、衔接和合并结果。不产生交易许可，不下单，不接 custody。
---

# 复刻公开交易员

接手或向用户汇报前，先读对应交易员 `flow/OVERVIEW_CN.md`，逐项查看覆盖、收益差距、规则出处、上限和未解问题；页面或数据缺失时明确说明未量。

继续 Martin 的研究时，先运行：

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

读[衡量标准与数据契约](references/STANDARD_CN.md)了解记分卡、G1 和数据依赖。按需读 [METHOD_CN](references/METHOD_CN.md) 的原话、三层对照和方向复盘；旧 G0–G6 表见[历史覆盖口径](references/METHOD_LEGACY_COVERAGE_CN.md)。状态报告列出已实现功能和待决事项。

冻结后的系统和看板由 [trader-screens](../trader-screens/SKILL.md) 管理。研究运行前检查内存和磁盘，使用项目虚拟环境，单进程处理，并保留预登记和来源。
