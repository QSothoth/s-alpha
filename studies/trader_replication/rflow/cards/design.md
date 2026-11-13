# 设计

运行 `flow brief` 查看选择年的漏斗、行为差距、既有上限和同线尝试。运行 `flow profile` 查看用户目标、档案约束和情境画像。先核对数据、资格、触发与下游执行，说明选中的方向与用户基线和目标的关系。

阅读该交易员的 `notes/RULES_CN.md`，从中引用与候选相关的原话和出处。

依据原话填写 `plan.json` 和 `WHY_CN.md`。列出线、范围、机制、出处、档案项、比较版本、可达上限和候选。旧机制再次使用时写出区别。只在选股、交易和衔接相互牵连时用联动轮，并为各组件安排消融。

新开的轮次在计划填写 `current_max_loss_layer` 和每个候选的 `layer_targets`。根据重算的逐层表选最大损失层；瞄准其他层时在该候选填写 `off_target_reason`。五行表的“点名”差额包含触发，不能把合计当成细分因果结论。字段定义见 [rflow 说明](../README_CN.md)。

逐项核对[情境因素清单](../../../../skills/trader-replication/references/CONTEXT_FACTORS_CN.md)。在 `context_factors` 中记录每项“本轮使用”“不使用”或“证据不足”及依据；从本人偏离同池同日基准且两个选择年方向一致的维度提出候选。画像使用本人台账，仅供评测和设计。策略侧只用允许的截断日线输入。

目前轮次执行需要显式登记评测代码和选择规则；可用范围与缺口见 [rflow 说明](../README_CN.md)。

选定机制后运行 `flow ledger --line <线> --mechanism <机制>`，核对同类尝试。

候选均在其余线冻结时计算完整账户匹配度。转正覆盖以选择期末已完成段为分子、分母的共同范围，与当前版本逐段核对；待定段另报。任务书用 `max_score_then_first` 选择最高分；旧行情日历继续使用 `max_primary_then_first` 和既有冻结判定。完整年度段表口径只在留出后报告。

记账前在 `REPORT_CN.md` 按清单逐项比较当前版本和每个候选，缺失项写明原因。新阶段属性只作诊断，不改变五项匹配度。

策略侧不读取交易员台账或段表。选择不使用留出年结果。资金和行情修正遵守档案，底线只作比较。需要新代码时写明路径和执行时点测试。候选数和参数遵守仓库研究规范。

需要核对具体尺子时查 [核心规则](../../../../skills/trader-replication/references/RULES_CORE_CN.md) 和 [衡量标准](../../../../skills/trader-replication/references/STANDARD_CN.md)；背景与原话按需查 METHOD 对应章节。
