# 盯盘实现

使用入口：[market-watch](../skills/market-watch/SKILL.md)。统一 CLI 与测试：`python3 watch/test_watch.py`（或 `python3 -m unittest discover -s watch`）。

- [market_watch.py](market_watch.py)：唯一主入口，统一支持持仓/三地自选（`--holdings` / 指定代码）、港股 166 只全市场两段式扫描（`--scan hk`）、离线回放（`--offline`）、盘中去重轮询（`--live`）以及离线研究新因子发布（`--publish`）。
- [signals_registry.json](signals_registry.json) 与 [registry.py](registry.py)：统一因子注册表与 AST 校验，清晰隔离 `approved`（盲测通过）、`unverified_radar`（W36 结构雷达，覆盖港/美/A）与 `legacy_unverified`（可选 1m 结构），硬拦截 `blind_failed`。
- [feeds.py](feeds.py)：统一行情边界适配器（OpenD 实时订阅 0 历史额度、腾讯公开接口、港交所日报增量缓存与加锁状态文件）。
- [mtf_radar.py](mtf_radar.py)：W36 多周期 7 状态雷达纯计算内核（亦保留供 `studies/watch_signal/` 评测导入）。
- [smc_watch.py](smc_watch.py)：旧版 1m SMC 纯计算内核（零 `futu` 顶层依赖，供 `--with-legacy-1m` 与历史研究对照导入）。

修改规则见 [AGENTS.md](AGENTS.md)，统一评测标准见 [WATCH_EVAL_STANDARD_CN.md](../docs/WATCH_EVAL_STANDARD_CN.md)。
