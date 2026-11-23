# watch：港股 / A 股 / 美股实时盯盘

> 全仓库规则见 [../AGENTS.md](../AGENTS.md)；用法、信号定义和实测数字见 [看板说明](../skills/market-watch/references/BOARD_CN.md)。

## 边界

- 只读、只标注，不下单，不进 custody 注册表。港股、美股走 OpenD（只占订阅额度），A 股走腾讯公开 K 线。
- 无状态：每次轮询按当天已完成的 1m 整段重算，重启结果一致。
- 非 TTY 输出每行一个 JSON，stdout 不混别的东西。

## 改信号

- 任何信号改动（触发、标记、阈值、加粗）先在 `studies/watch_signal/` 预登记并通过验证；自 W37 起所有盯盘与多周期组合信号评测一律遵守 [盯盘信号评测标准](../docs/WATCH_EVAL_STANDARD_CN.md)（`watch-eval-v1`，实现于 `studies/watch_signal/code/watch_eval.py`），禁止再使用存在对撞偏差的同日安慰剂或同日跨形态价差配对；看板上的每个标记都要能在看板说明找到验证数字。
- 单独研究港股 `1m` `smc_watch.py` 信号时仍按每根跨几个价位（`tpb`）分层评估并沿用下一根 1m 收盘入场；多周期 `watch-eval-v1` 的 `1m` 对比轨同步输出全量 `portfolio.legacy_1m` 与分桶独立组合 `portfolio.legacy_1m_tpb2`（`tpb>=2`）及 `portfolio.legacy_1m_tpb_lt2`（`tpb<2`），并附 `noise_ratio_vs_legacy_1m_tpb2`。
- 不隐藏标注：只降级（暗色、`~`）或加标记（`D+`/`D-`）。
- 2026-10-14 用户要求普通 B/S 保留，组合验证有效后以强 B/S 突出显示。组合的入场、持有和退出用途分开预登记，固定期限事件收益不能代替持仓策略评价；原失败结论不改写。后续方法见 [统一版本与组合评价](../docs/STRATEGY_MODES_AND_SIGNALS.md)，当前未启用强 B/S。
- 回测不了的数据（资金流、盘口、逐笔）只能做可选评分，取不到时标注照出。
- 改了规则，从 [研究归档](../studies/archive/watch_signal/README.md) 恢复复刻核对脚本，确认实现与研究逐条一致；新研究另行预登记，不改归档原文。
