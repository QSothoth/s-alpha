# minute_flow：港股分钟数据采集 + 盘中信号推送（只读）

- 入口：`python -m watch.minute_flow.daemon run [--dry-run]`；配置：[config.json](config.json)；systemd 模板：[systemd/](systemd/)。
- 每个港股交易日 09:25（香港时间）由 `minute-flow.timer` 启动；非交易日直接退出，半日市 12:00 收工。
- 盘中：每分钟对“T-1 预检通过”的股票（通常 30 只左右）做全日因果扫描（与 `market_watch` 同一内核），**只跑并推送注册表里已盲测通过（`approved`）的信号**。
- 本地共享实时数据：预热完成后通过本机只读 Unix Socket（默认 `/tmp/minute-flow-<uid>/live.sock`，可用 `MINUTE_FLOW_SOCKET` 覆盖）提供当日日 K、1 分钟 K 线与指数数据；`market_watch --scan hk --live` 及池内港股 live 盯盘会自动复用该数据源，不再重复走 OpenD 订阅拉取。
- 收盘后：正股 / 指数 1 分钟、分钟资金流、期权快照、每只标的成交最大 `option_top_n` 张期权的 1 分钟，写入 `out_root/<日期>/`，再 `rclone copy` 到 `gdrive_remote/<日期>/`。
- 日志：`journalctl -u minute-flow.service`，以及每天 `out_root/<日期>/daemon.log`（触发、推送、每 30 分钟心跳含内存峰值），随数据同步到 Drive。
- 推送：WxPusher，按“标的 | 日期 | 信号”去重，每日上限 `push.max_per_day`；采集严重异常或进程失败也会推送告警。
- 限制：OpenD 订阅上限 300（本进程占约 170 + 收盘期权批次 58）；分钟资金流只能拿当天；收盘后约 1–1.5 小时内必须拉完分钟 K 线。
- 不下单、不接 custody、不占历史 K 线额度。
- 实测（12-03）：内存峰值约 115–145 MB；预热约 80 秒；每分钟循环约 6–7 秒（拉 31 只预检股 4.7 秒 + 扫描 1.8 秒）。
