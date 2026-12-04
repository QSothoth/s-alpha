# 盯盘实现

使用入口：[market-watch](../skills/market-watch/SKILL.md)。统一 CLI 与测试：`python3 watch/test_watch.py`（或 `python3 -m unittest discover -s watch`）。

- [market_watch.py](market_watch.py)：唯一主入口，统一支持持仓/三地自选（`--holdings` / 指定代码）、港股 166 只全市场两段式扫描（`--scan hk`）、离线回放（`--offline`）、盘中去重轮询（`--live`）以及离线研究新因子发布（`--publish`）。
- [signals_registry.json](signals_registry.json) 与 [registry.py](registry.py)：统一因子模型（FactorModel v2）注册表与 AST/Schema 强校验，覆盖全部港股个股 `approved` 信号、港股指数 V5 `dev_observation_only` 规则、W36 结构雷达（港/美/A）与旧 1m 结构，硬拦截 `blind_failed`。所有交易因子均以统一整数交易分钟（`horizon.unit = "trading_mins"`，港股 1 交易日 = 330m）表达预期有效周期。
- [feeds.py](feeds.py)：统一行情边界适配器（OpenD 实时订阅 0 历史额度、腾讯公开接口、港交所日报增量缓存与加锁状态文件）。
- [mtf_radar.py](mtf_radar.py)：W36 多周期 7 状态雷达纯计算内核（亦保留供 `studies/watch_signal/` 评测导入）。
- [smc_watch.py](smc_watch.py)：旧版 1m SMC 纯计算内核（零 `futu` 顶层依赖，供 `--with-legacy-1m` 与历史研究对照导入）。

修改规则见 [AGENTS.md](AGENTS.md)，统一评测标准见 [WATCH_EVAL_STANDARD_CN.md](../docs/WATCH_EVAL_STANDARD_CN.md)。

## 港股指数 V5 分级信号

`--scan hk-index --once` 按时间列出恒指与科指期货当日触发的 B（多）和 S（空）信号。`--min-grade 4` 显示 G4 和 G5，默认 G1 显示全部等级。非终端或 `--json` 输出 JSON。所有信号均标记为 `dev_observation_only`（观察期 · 港股指数 V5）。

- **盘前**　先看 `t1_date`、`preopen_armed`。其中 `armed_0945` 表示从 09:45 起可观察，`waiting_intraday_gate` 表示只通过了盘前条件。例如，期指展期升水三日扩大至少 5bp 后，还要等最早 10:30 形成的 5m/1m 方差比 ≤ 0.90。
- **盘中**　每个标的独立评估全部 8 个因子，全日扫描 09:45–15:35，半日扫描 09:45–11:30，含端点。每个因子每天记录首根达标且已收线的分钟。相反方向同时或先后触发，分别列出。`in_portfolio` 标明因子是否属于该标的的冻结组合，恒指为 P4，科指为 P3。[冻结因子与组合](../studies/hk_index_internals/notes/FROZEN_V5_LS_FACTORS.json)
- **信号**　`events` 中每条 `SIGNAL` 含触发时的 `feature_values`、期货收盘价 `trigger_px`、最新已收线期货价 `now_px` 及其时间 `now_time`。`now_ret_bp` 按信号方向计算。有效周期、预期净收益（bp）、胜率和触发天数为 2026 年 214 个交易日面板的历史统计。恒指附触发分钟的现货锚点；恒科仅作期货观察。
- **ATR 与日汇总**　`atr14_ref` 取对应现货 T−1 ATR14，有配对开盘价后按期现开盘价比换算。盘前或缺开盘配对时保留现货点数，来源标为 `cash_t1_unscaled`。缺少日线则参考值留空。`summary` 统计全部等级的多空数量、等级分布、各方向最高等级。`has_conflict` 表示当日两个方向均有触发。最低等级筛选适用于盘前名单、信号明细及推送。
- **数据**　先核对 `as_of`、`warnings` 和每个标的的 `missing_inputs`。OpenD 对 `HK.HSImain`、`HK.HTImain`、`HK.800000`、`HK.800700`、`HK.03033` 各订阅 1m 和日 K，共 10 个订阅位，历史 K 线额度为零。方差比需 61 根连续收线。夜盘核对起止分钟，日报回退核对夜盘所属日期。港交所月报校验交易日期后缓存为 `.json.gz`，成功后清理原始月包，失败后等待 15 分钟再试。[港交所交易日历](https://www.hkex.com.hk/Services/Trading/Derivatives/Overview/Trading-Calendar-and-Holiday-Schedule?sc_lang=en)
- **推送**　经用户授权，`--live --interval 60 --state-file /tmp/hk_index_watch_state.json --notify` 可持续推送。每轮从当日已收线行情重新计算首次触发。状态文件分开记录已观察及已成功推送的事件；使用同一文件先运行 `--once`，后启用推送仍可收到已观察的信号。失败时终端与 JSON 均显示 `notify_error`，下轮可重试。
