# watch：港股 / A 股 / 美股实时盯盘

> 全仓库规则见 [../AGENTS.md](../AGENTS.md)；统一入口见 [market-watch](../skills/market-watch/SKILL.md)，历史 1m 字段说明见 [看板说明](../skills/market-watch/references/BOARD_CN.md)。

## 边界

- 只读、只标注，不下单，不进 custody 注册表。港股、美股走 OpenD 实时订阅（0 历史额度，两段式扫描硬控在 300 订阅上限内），A 股走腾讯公开 K 线，港股期权 T-1 特征走港交所公开日报增量缓存（`.cache/market_watch/`，与离线封存数据隔离）。
- 仅读持仓（`--holdings`）通过 `custody/broker.py` 只读查询，不在 `watch/` 内引用任何交易接口（测试扫描全目录）。
- 非 TTY 或 `--json` 输出严格 JSON，stdout 不混杂日志。

## 港股指数 V5 观察

`--scan hk-index` 对恒指与科指期货各自评估全部 8 条冻结因子，每个标的每条因子每天报告首次触发，同分钟或先后相反方向的信号各自保留。P4 / P3 的成员资格只用于标注。输出统一带 `dev_observation_only`。每轮从当日已收线分钟重算，状态文件只负责观察与推送去重。`--min-grade` 默认为 1，按标的的历史评级筛选显示和推送，日汇总统计全部等级。

OpenD 订阅恒指期货、科指期货、恒指现货 `HK.800000`、科指现货和 3033 的 1m 与日 K，五个标的共 10 个订阅位。HKEX 下载与解析缓存只写 `.cache/market_watch/hk_index/`。现货因子缺输入须逐项提示，换月必须核对交易日历与合约月份。

## 改信号与新增因子

- 任何新增或修改的交易信号先在 `studies/` 预登记并完成零泄漏盲测与独立盲审（盯盘/多周期口径见 [WATCH_EVAL_STANDARD_CN.md](../docs/WATCH_EVAL_STANDARD_CN.md)，Signal Lab 口径见 `studies/signal_lab/SPEC_CN.md`），通过后用 `watch/market_watch.py --publish ...` 写入 [signals_registry.json](signals_registry.json)，不手改实盘逻辑。
- `blind_failed` 信号实盘默认硬拦截；数据源缺失直接跳过，绝不补零。
- 未过收益门禁的结构雷达（W36 `mtf_radar.py`）和旧版 1m 标注（`smc_watch.py`）保留供持仓结构观察以及 A 股、美股无 `approved` 信号时兜底，输出强制带出 `gate_status`，不与盲测通过信号混淆。
- 单独研究港股 `1m` `smc_watch.py` 信号时仍按每根跨几个价位（`tpb`）分层评估并沿用下一根 1m 收盘入场；多周期 `watch-eval-v1` 的 `1m` 对比轨同步输出全量 `portfolio.legacy_1m` 与分桶独立组合 `portfolio.legacy_1m_tpb2`（`tpb>=2`）及 `portfolio.legacy_1m_tpb_lt2`（`tpb<2`），并附 `noise_ratio_vs_legacy_1m_tpb2`。
- 改了研究对照依赖的内核，须跑通 `studies/watch_signal/tests` 与新旧数据等价校验；原研究归档见 [研究归档](../studies/archive/watch_signal/README.md)，不改原文。
