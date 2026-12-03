# 盯盘实现

使用入口：[market-watch](../skills/market-watch/SKILL.md)。统一 CLI 与测试：`python3 watch/test_watch.py`（或 `python3 -m unittest discover -s watch`）。

- [market_watch.py](market_watch.py)：唯一主入口，统一支持持仓/三地自选（`--holdings` / 指定代码）、港股 166 只全市场两段式扫描（`--scan hk`）、离线回放（`--offline`）、盘中去重轮询（`--live`）以及离线研究新因子发布（`--publish`）。
- [signals_registry.json](signals_registry.json) 与 [registry.py](registry.py)：统一因子注册表与 AST 校验，清晰隔离 `approved`（盲测通过）、`unverified_radar`（W36 结构雷达，覆盖港/美/A）与 `legacy_unverified`（可选 1m 结构），硬拦截 `blind_failed`。
- [feeds.py](feeds.py)：统一行情边界适配器（OpenD 实时订阅 0 历史额度、腾讯公开接口、港交所日报增量缓存与加锁状态文件）。
- [mtf_radar.py](mtf_radar.py)：W36 多周期 7 状态雷达纯计算内核（亦保留供 `studies/watch_signal/` 评测导入）。
- [smc_watch.py](smc_watch.py)：旧版 1m SMC 纯计算内核（零 `futu` 顶层依赖，供 `--with-legacy-1m` 与历史研究对照导入）。

修改规则见 [AGENTS.md](AGENTS.md)，统一评测标准见 [WATCH_EVAL_STANDARD_CN.md](../docs/WATCH_EVAL_STANDARD_CN.md)。

## 恒指 V5 观察卡

`--scan hk-index --once` 输出当日恒指期货 P4 与科指期货 P3 的观察卡。`--live --interval 60 --state-file /tmp/hk_index_watch_state.json --notify` 持续检查并推送新事件。首次运行须从港交所下载月报，之后复用独立缓存。非终端或 `--json` 每轮输出一份 JSON。

- 先读 `as_of`、`t1_date` 和 `warnings`。行情截止上一根整分钟，日线与港交所因子只取前一交易日及更早资料。夜盘先核对起止分钟，日报回退也须核对夜盘所属日期。交易日及半日市按[港交所 2026–2027 年日历](https://www.hkex.com.hk/Services/Trading/Derivatives/Overview/Trading-Calendar-and-Holiday-Schedule?sc_lang=en)。
- OpenD 对恒指期货 `HK.HSImain`、科指期货 `HK.HTImain`、恒指现货 `HK.800000`、科指现货 `HK.800700` 和 ETF `HK.03033` 各订阅 1m 与日 K，共 10 个订阅位，历史 K 线额度为零。两组合合计评估 8 条冻结因子腿，单标的 `evaluated_factors` 列出当时输入齐全的腿，`missing_inputs` 标明缺项。方差比需要 61 根连续收线。公式与组合见[冻结清单](../studies/hk_index_internals/notes/FROZEN_V5_LS_FACTORS.json)。
- 每条腿每天取首次触发。同分钟多空净额为零时取消，已有挂单或持仓时忽略重叠信号。同向混合时采用快进快出模板。每张卡分别列出冻结研究模板 `frozen_research_template` 和观察卡的退出规则 `live_exit_profile`。
- 风控距离取对应现货的 T−1 ATR14，按期货与现货的开盘价之比缩放。现货日线缺源时提示期货 ATR 回退。恒指卡分别列出期货入场价、同分钟恒指现货锚点和牛熊证收回价边界；缺现货锚点时边界留空。恒科仅作期货观察。
- 快进快出从模拟成交当根起计，到第 90 根成交分钟线收盘离场，午休跳过。同根触及止损和止盈时先算止损，限价成交当根只检查止损。波段观察卡有固定止盈、保本与移动止损。全日市 15:55 提醒、15:59 平仓，半日市为 11:55、11:59。缺收市行情时先回放可确认的连续分钟，再标记未知离场价。
- 港交所月报校验交易日期后缓存为 `.json.gz`，成功后清理原始月包。缺报或下载失败后等待 15 分钟再试。状态文件分别记录观察和推送；终端及 JSON 均显示推送错误。`dev_observation_only` 表示纸上观察，真实交易须遵守[交易铁律](../skills/trading-rules/SKILL.md)。
