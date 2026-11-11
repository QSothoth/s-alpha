# Martin 迁移记录

历史判定和账户数字取原始凭据；WF04、WF06 在新流程标记中止，原目录不改。

旧 `config.components` 为 `{"selection": {"common": {"version": "IE9"}, "by_state": {}}, "trading": {"common": {}, "by_state": {}}, "conversion": {"common": {"version": "master_allocate"}, "by_state": {}}}`，其中选股 IE9 和衔接 master_allocate 已过期；当前指针来自旧 state 和版本账。

WF01/W1E、WF02/W2A 按当轮规则均为 branch；按现行保真规则重判会变为 accepted / fidelity，不回改原判。WF05/J3 按当轮常规条件接受。

WF00 报告 v1 的 2025 漏斗 L0/L1 为 0/5；机器凭据和重算为 1/4，按机器凭据核对，原报告不改。

WF06 的持仓上限和加仓风险方向保留在原任务书，未开启新轮。
