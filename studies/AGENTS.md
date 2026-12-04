# studies：共享实现、待完成验证与研究归档

> 全仓库规则见 [../AGENTS.md](../AGENTS.md)。用户任务从顶层 [skill 入口](../README.md) 进入；本目录的实现不因提供 skill 入口而自动获得生产或交易资格。本目录下的重计算、重渲染与临时实验任务默认通过 [colab-experiments](../skills/colab-experiments/SKILL.md)（`scripts/colab_rep.py`）提交到 Colab 运行，不抢占本机 4GB VPS。

## 当前保留

| 目录 | 归属与保留理由 |
|---|---|
| [daily_technical/](daily_technical/README.md) | `daily-technical-review` 的日 K 计算实现 |
| [opportunity_events/](opportunity_events/README.md) | `opportunity-research` 的单次 OpenD 盘前发现原型与固定历史描述统计，尚无已验证交易策略 |
| [us_0dte_picks/](us_0dte_picks/README.md) | `near-expiry-session` 的会话及共享计算 |
| [trend_breakout/](trend_breakout/README.md) | `trend-market-scan` 的最终方案、扫描、复算与测试；同段择优、无独立样本外资格 |
| [martin_luk/](martin_luk/README.md) | 复刻 Martin Luk 动量波段的研究及 `trader-replication` 的第一个例子；当前默认看板为统一纯正股底座 v5 版（官方日 K 公共基准 + 6 维 `UnimodalPreference`），历史 R74 + S7 归档为 `martin_luk_r74`，R75–R108 的方向错误见 [复盘](martin_luk/reports/POSTMORTEM_R75_R108_CN.md)；区间内同段择优结论、无样本外，不接 custody、不当生产能力 |
| 其余交易员目录：alfredo_holguin、christian_flanders、clement_ang、dan_zanger、[david_trullas](david_trullas/README.md)、emanuela_elias、evan_medeiros、karl_domm、marios_stamatoudis、mark_minervini、oliver_kell、qullamaggie、sam_miesse、sean_ryan | `trader-replication` 的逐人复刻（台账、原话、轮次与报告）；默认看板仅保留 9 个纯正股系统（由 `trader_replication/systems.py` 引用），期权/日内单品种研究留档不上板；登记不等于交易资格 |
| `trader_options/` | 期权交易员历史研究归档的共用部分（期权统计取数与近似定价）；2026-11-22 起纯正股看板不再依赖或引用期权数据 |
| `watch_signal/` | `market-watch` 信号研究的进行中轮次（W34–W36，W37+ 评测统一采用 [盯盘信号评测标准](../docs/WATCH_EVAL_STANDARD_CN.md) 与 `watch_signal/code/watch_eval.py`）；W1–W33 见 [归档](archive/watch_signal/README.md) |
| [hk_index_internals/](hk_index_internals/README.md) | 恒指/科指日内 8 轴本地衍生品与市场内部结构研究（V1–V5）及冻结多空对称组合（`P4` 恒指 6 腿、`P3` 科指 7 腿，详见 [FROZEN_V5_LS_FACTORS.json](hk_index_internals/notes/FROZEN_V5_LS_FACTORS.json)）；2026 下半年已审阅，仅限 `2026-12+` 前向纸面观察，不接 `custody/`、不当实盘许可 |
| [trader_data/](trader_data/README.md) | `trader-replication` 与 `trader-screens` 共用的统一日 K 股票面板与官方日 K 公共基准 ETF 接口（`benchmarks.py`）：冻结 Release 与 live 增量（frozen / live 开关）、前复权前硬截断 |
| [trader_replication/](trader_replication/README.md) | `trader-replication` 的通用代码：统一纯正股引擎、轻量化偏好建模（`preference.py`）、呼吸式敞口（`exposure.py`）、批量流水线（`onboard.py`）、可执行不变量门禁（`invariants.py` / `replicability.py`） |
| [trader_screens/](trader_screens/README.md) | `trader-screens`（交易员看板）的实现：运行 `trader_replication/systems.py` 登记的各交易员系统（与横向比对同一实现），看板模板与交集；按原话的买点定义（研究模块引用） |
| [auction_strength/](auction_strength/README.md) | 既有竞价例程接口；仅 3 天样本、门槛未校准，不新增独立 skill 或宣传为已验证能力 |

## 交易员资料索引

[trader_registry/README.md](trader_registry/README.md) 提供35份来源档案、风格索引和只读代码注册表。实现状态以 main 的实际代码为准，历史研究分支单独注明；资料覆盖不是策略实现或验证资格。

## 归档与新研究

已结束研究的结论、失败经验与固定版本入口见 [archive/](archive/README.md)。W 系列、P/TS/FD、R27–R30 已归档；历史 TF/PB 已收敛。新研究前先查这些记录，归档不重置数据是否已使用，也不改写预登记、源码指纹或失败结论。

- 使用手册放 `skills/<名称>/references/`，跨 skill 规则放 `docs/`，研究实现可以共享。
- 待完成研究按主题放预登记 `notes/` 与结果 `reports/`；归档前查调用者，保留运行、测试、冻结输入和定时任务所依赖的文件。
- 已结束研究在 `archive/` 保留结论与可恢复的固定 Git 版本；一次性脚本、逐 case 输出与对应研究测试退出当前目录，不保留第二套可误用的运行入口。
- 切片升级为核心能力由用户决定；目录归档与 skill 注册均不改变资格。
