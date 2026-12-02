# trader_data：交易员系统的统一数据接口

复刻研究（`studies/trader_replication`、各交易员的 `replicate.py`、横向比对）和实际运行（`studies/trader_screens` 看板、冻结系统）只通过这个包取日 K。规范见 [TRADER_PROTOCOL_CN](../../docs/TRADER_PROTOCOL_CN.md)。

| 文件 | 内容 |
|---|---|
| `__init__.py` | 入口：`load(market, mode=…)` 返回股票面板，`dataset(market, mode=…)` 返回数据集，`benchmark` / `benchmark_ohlc` / `load_benchmarks` 读取统一日 K 公共基准 ETF；开关 `TRADER_DATA_MODE=frozen\|live`（默认 frozen）、版本 `TRADER_DATA_TAG`（默认 `trader-data-v1`） |
| `benchmarks.py` | 统一纯日 K 公共基准 ETF 接口（`data/trader-benchmarks-v1` 严格 `<= 2026-10-16` + `data/trader-benchmarks-live` 追加行；10 只美股指数与行业 ETF）；frozen 绝不读 live，支持 `end=` 严格因果截断（数组与摘要均不看 `> end`），缺日/盘中临时日返回 `NaN`，无自动拉数 |
| `benchmarks_live.py` | 手动向 `data/trader-benchmarks-live` 追加已收盘日 K 的 CLI（`status` / `refresh`，OpenD `get_cur_kline` 不扣历史额度，校验锚点收盘价），绝不接入任何定时任务 |
| `dataset.py` | `Dataset` 抽象：固定名单与规则、不复权日 K、复权因子、摘要；`FolderDataset` 读 fetch 格式的目录（冻结 Release，支持 `end=` 前复权前硬截断） |
| `live.py` | `LiveDataset`：冻结底座 + `data/trader-live/<版本>/<市场>/` 只追加的增量；`update()` 只补缺的已收盘交易日（缺一天且今天未开盘：一次快照；否则重读历史）；`Provisional`：盘中快照当临时收盘，不写盘 |
| `providers.py` | `Provider` 抽象：交易日历、全名单快照（含交易所昨收价）、历史重读；`OpenDProvider`（美股、港股）、`SinaProvider`（A 股）。新数据源加一个子类 |
| `hourly.py` | 小时线：`HourlyDataset`（冻结 Release `trader-hourly-v1`）、`LiveHourly`（订阅接口只追加，核对重叠）、逐根前复权的面板与 `daily()` 重建日 K、`fetch`（`request_history_kline`，扣历史额度，先问用户）；入口 `TD.load_hourly`，规范见 TRADER_PROTOCOL 第 6 节 |
| `panel.py` | 唯一的面板构建：按复权因子前复权、修正开收盘落在高低之外的坏 K 线；按数据集摘要缓存在 `data/trader-data/cache/` |
| `symbols.py` | 台账标的到数据集代码的唯一匹配：只按完整代码（`U` → `US.U`，港股补足 5 位，A 股必须带 `SH.` / `SZ.`），不按最后一个点切分 |
| `supplemental.py` | 历史研究归档兼容层（旧 `martin-luk-benchmarks-*` 与期权统计），不再供上板纯正股系统使用 |

```bash
PY="nice -n 19 env OPENBLAS_NUM_THREADS=1 PYTHONUTF8=1 /opt/opend-us-options/.venv/bin/python -B"
$PY -c "from studies import trader_data as TD; print(TD.dataset('cn', 'live').update())"   # 补到最新收盘
$PY -m unittest discover -s studies/trader_data/tests -t .
```

live 增量的检查：快照的昨收价要和我们存的最后收盘价对得上（≥ 95% 的股票，否则说明快照不是预期那一天，停止）；重读历史时与已存最后一天的不复权收盘价比较（不一致超过 1% 的股票就停止）。只有上一交易日有该股票的收盘价时，才把对不上的昨收价记为当天的复权比例；中间有缺口且昨收对不上时，隔离该股票，不能把期间涨跌当除权（2026-10-19 A 股 9 个除息，6 个与新浪复权因子相同，3 个差约万分之三，来自交易所参考价取整）。

A 股补一天时，名单快照如果漏掉或给出无效的前一交易日活跃股票，先用已有的新浪历史接口逐只核对上一交易日的原始收盘，再补当天真实日 K；无法核对则停止更新。快照覆盖本来不足 95% 时直接停止，避免全名单回拉。历史接口不提供成交额，补回的成交额沿用该接口已有的估算：收盘价乘成交量；报告分别记录补回和历史也没有当日 K 线的代码。已提交增量中的错误复权可用 `retracted_actions.jsonl` 追加精确的原记录及核对原因，原文件保留；更正参与面板摘要并触发重建。

无效行情按行隔离，包括零价格、非有限值、负成交量和高低价倒置；快照缺少有效昨收价时也隔离。`update()` 在 `rejected_bars` 中记录股票、日期、原因和原始值，不补造价格，也不保留由被隔离行情推算的复权因子。每个补数日仍须覆盖前一已存交易日活跃股票的至少 95%，覆盖不足、重复行或身份错误会停止更新。

读取旧增量缓存时执行相同的行情校验，保留原文件并重建 live 面板缓存。同日再次更新仍返回已隔离记录，并核对当前缓存的覆盖率；缺少完成记录的缓存交易日不能直接标为最新。看板在写日报前检查 `rejected_bars`，若涉及持仓或本期买卖则停止输出，避免把缺失价格用作操作信息。
