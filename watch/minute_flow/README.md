# minute_flow：港股分钟数据采集 + 盘中信号推送（只读）

- 入口：`python -m watch.minute_flow.daemon run [--dry-run]`；配置：[config.json](config.json)；systemd 模板：[systemd/](systemd/)。
- 每个港股交易日 09:25（香港时间）由 `minute-flow.timer` 启动；非交易日直接退出，半日市 12:00 收工。
- 盘中：每分钟对期权池 166 只做全日因果扫描（与 `market_watch` 同一内核），推送：
  - `approved`：注册表里已盲测通过的信号；
  - `dev_observation_only`：配置里的观察信号（当前为 W3 A2，只在开发集通过），推送标“观察·未验证”；
  - `cf_stepup` 大单阶跃种子：每轮记录到 `cf_events.jsonl`，默认不推送（12-03 横截面上与基线无差异）。
- 收盘后：正股 / 指数 1 分钟、分钟资金流、期权快照、每只标的成交最大 `option_top_n` 张期权的 1 分钟，写入 `out_root/<日期>/`，再 `rclone copy` 到 `gdrive_remote/<日期>/`。
- 推送：WxPusher，按“标的 | 日期 | 信号”去重，每日上限 `push.max_per_day`；采集严重异常或进程失败也会推送告警。
- 限制：OpenD 订阅上限 300（本进程占约 170 + 期权批次 58），**运行期间不要同时开 `market_watch --scan hk --live`**；分钟资金流只能拿当天；收盘后约 1–1.5 小时内必须拉完分钟 K 线。
- 不下单、不接 custody、不占历史 K 线额度。
