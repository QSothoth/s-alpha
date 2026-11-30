# 盯盘实现

使用入口：[market-watch](../skills/market-watch/SKILL.md)。用法、字段、信号规则及历史验证统一维护在 [看板说明](../skills/market-watch/references/BOARD_CN.md)。

- 1 分钟看板实现：[smc_watch.py](smc_watch.py)，测试：`python3 watch/test_watch.py`。
- 多周期状态雷达（W36）：[mtf_radar.py](mtf_radar.py)（按美股 `65m+15m` / A 股 `60m[辅120m]+15m` / 港股 `30m+15m` 切分，支持 `--once --json` 定时巡检与状态跃迁去重），测试：`python3 -m unittest watch/test_mtf_radar.py`。

修改规则见 [AGENTS.md](AGENTS.md)，统一评测标准（`watch-eval-v1`，W37+ 强制执行）见 [WATCH_EVAL_STANDARD_CN.md](../docs/WATCH_EVAL_STANDARD_CN.md)（单测：`python3 -m unittest discover -s studies/watch_signal/tests`），W36 历史盲测报告见 [W36_MTF_RADAR_RESULTS_CN.md](../studies/watch_signal/reports/W36_MTF_RADAR_RESULTS_CN.md)。
