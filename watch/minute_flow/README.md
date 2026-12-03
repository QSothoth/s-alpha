# minute_flow：港股分钟数据采集 + 盘中信号推送（只读）

- 入口：`python -m watch.minute_flow.daemon run [--dry-run]`；配置：[config.json](config.json)；systemd 模板：[systemd/](systemd/)。
- 每个港股交易日 09:25（香港时间）由 `minute-flow.timer` 启动；非交易日直接退出，半日市 12:00 收工。
- 盘中：每分钟对“T-1 预检通过”的股票（通常 30 只左右）做全日因果扫描（与 `market_watch` 同一内核），**只跑并推送注册表里已盲测通过（`approved`）的信号**。
- 盘中期权异动观察（`option_alerts`，**0 订阅 / 0 历史额度**）：独立后台线程并行跑两路只读监控，推送标题和正文均显式标明数据源与“观察·未盲测”，与正股 `approved` 信号独立去重和限额：
  - `futu_option_event`（富途异动接口）：每 60 秒轮询 1 次 `get_option_event(HK_SECURITY)`，过滤池内深虚（10%–45%）大单；
  - `snapshot_otm_block`（深虚快照增量）：盘前期权链预拉完成后，每 120 秒用 `get_market_snapshot` 扫虚值 8%–45% 合约增量，捕捉单轮大宗和成对大宗并粗判偏买/偏卖；所有触发记入 `option_blocks.jsonl` 并自动纳入盘后 `option_1m` 必拉清单。
- 本地共享实时数据：预热完成后通过本机只读 Unix Socket（默认 `/tmp/minute-flow-<uid>/live.sock`，可用 `MINUTE_FLOW_SOCKET` 覆盖）提供当日日 K、1 分钟 K 线与指数数据；`market_watch --scan hk --live` 及池内港股 live 盯盘会自动复用该数据源，不再重复走 OpenD 订阅拉取。
- 收盘后：正股 / 指数 1 分钟、分钟资金流、期权快照、每只标的成交最大 `option_top_n` 张期权的 1 分钟，写入 `out_root/<日期>/`，再 `rclone copy` 到 `gdrive_remote/<日期>/`。
- 日志：`journalctl -u minute-flow.service`，以及每天 `out_root/<日期>/daemon.log`（触发、推送、每 30 分钟心跳含内存峰值），随数据同步到 Drive。
- 推送：WxPusher，按“标的 | 日期 | 信号”去重，每日上限 `push.max_per_day`；采集严重异常或进程失败也会推送告警。
- 限制：OpenD 订阅上限 300（本进程占约 170 + 收盘期权批次 58）；分钟资金流只能拿当天；收盘后约 1–1.5 小时内必须拉完分钟 K 线。
- 不下单、不接 custody、不占历史 K 线额度。
- 实测（12-03）：内存峰值约 115–145 MB；预热约 80 秒；每分钟循环约 6–7 秒（拉 31 只预检股 4.7 秒 + 扫描 1.8 秒）。

## 断点恢复和备份

服务随开机启动。香港时间 09:25 前由当天的 timer 接手，交易日收盘后启动则直接进入采集。OpenD 请求遇到错误会重建连接、恢复当前订阅并重试。服务异常退出 30 秒后由 systemd 重启，15 分钟内最多启动 10 次。排障后可用 `systemctl reset-failed minute-flow.service` 和 `systemctl start minute-flow.service` 继续当天任务。

当天目录的 `.parts/` 保存逐标的或逐批次的 gzip 分片，`checkpoint.json` 保存交易时段类型和已验收数据集的 SHA-256。期权批次在退订冷却前落盘。当天完整的旧版正股或资金流汇总文件通过校验后可直接复用。

`manifest.json` 的 `integrity` 记录各文件的必填列、行数、覆盖率及未达标标的。正股和指数、资金流分别要求至少 90% 的预期标的有 300 个不同的交易时段分钟，上午半日市为 135 分钟。期权链与成交快照须非空，入选期权合约中至少 90% 须有当天交易时段的分钟线。

`sha256sums.txt` 列出五份行情文件、清单、检查点及当天已有的日志和信号文件。程序用 `rclone copy --checksum` 上传清单内文件和校验和文件，再用 `rclone check --one-way` 逐文件核对。成功后本地写入 `done`。文件封存后若同步中断，重启会直接使用已封存文件重试。故障告警受 `push.enabled` 和 `push.notify_failures` 控制，当天首次成功送达后去重。
