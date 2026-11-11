# 设计

运行 `flow brief` 查看选择年的漏斗、行为差距、既有上限和同线尝试。运行 `flow profile` 查看用户目标和档案约束。先核对数据、资格、触发与下游执行，说明选中的方向与用户基线和目标的关系。

阅读该交易员的 `notes/RULES_CN.md`，从中引用与候选相关的原话和出处。

依据原话填写 `plan.json` 和 `WHY_CN.md`。列出线、范围、机制、出处、档案项、比较版本、可达上限和候选。旧机制再次使用时写出区别。只在选股、交易和衔接相互牵连时用联动轮，并为各组件安排消融。

目前轮次执行需要显式登记评测代码和选择规则；可用范围与缺口见 [rflow 说明](../README_CN.md)。

选定机制后运行 `flow ledger --line <线> --mechanism <机制>`，核对同类尝试。

候选均在其余线冻结时计算完整账户匹配度。任务书用 `max_score_then_first` 选择最高分；行情层继续使用 `max_primary_then_first` 和既有冻结判定。选择年完整段的峰前持有仍有未知项时，报告缺口，不把未知当零。

策略侧不读取交易员台账或段表。选择不使用留出年结果。资金和行情修正遵守档案，底线只作比较。需要新代码时写明路径和执行时点测试。候选数和参数遵守仓库研究规范。

需要核对具体尺子时查 [核心规则](../../../../skills/trader-replication/references/RULES_CORE_CN.md) 和 [衡量标准](../../../../skills/trader-replication/references/STANDARD_CN.md)；背景与原话按需查 METHOD 对应章节。
