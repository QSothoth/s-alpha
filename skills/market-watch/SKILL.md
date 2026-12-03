---
name: market-watch
description: 使用仓库统一盯盘工具盯港股、A 股和美股的盘中行情与研究信号，兼顾盲测通过的白盒信号、多周期结构雷达（W36）及可选 1m 结构标注。用于“盯这几只”“看看持仓/全市场信号”“看板怎么看”“开启 live 盯盘”；只读，不负责日 K 买点或期权下单。
---

# 盘中盯盘

工程根目录 `/opt/opend-us-options`，先读根规范与 [watch 规范](../../watch/AGENTS.md)。信号评测标准见 [WATCH_EVAL_STANDARD_CN.md](../../docs/WATCH_EVAL_STANDARD_CN.md)（`watch-eval-v1`），历史 1m 字段与验证数字见 [看板说明](references/BOARD_CN.md)。

## 统一入口：`watch/market_watch.py`

所有盯盘与全市场信号扫描统一走 [market_watch.py](../../watch/market_watch.py) 与统一因子注册表 [signals_registry.json](../../watch/signals_registry.json)。港美走本机 OpenD 实时订阅（0 历史额度），A 股走腾讯公开接口，港股期权因子自动增量拉取港交所公开日报 `dqeYYMMDD.htm`（写 `.cache/market_watch/`，与离线封存研究数据完全隔离）。

```bash
cd /opt/opend-us-options
PY="/opt/opend-us-options/.venv/bin/python"

# 1. 看实盘持仓（只读 OpenD 持仓 -> 自动拉对应正股的结构雷达 + 盲测信号）
$PY watch/market_watch.py --holdings --days 3 --once

# 2. 看三地自选标的（港股同时跑盲测信号+结构雷达；A/美股自动跑结构雷达并显式标明未过收益门禁）
$PY watch/market_watch.py HK.02513 US.AAPL SH.600519 --once

# 3. 扫港股全市场 166 只期权池（两段式订阅控在 300 额度内，输出本周触发 + 今日 T-1 待触发名单）
$PY watch/market_watch.py --scan hk --days 3 --once

# 4. 盘中 live 定时巡检（须用户明确授权后启动；状态文件加锁去重，传 --notify 才推微信）
$PY watch/market_watch.py --scan hk --live --interval 60 --state-file /tmp/market_watch_state.json --json

# 港股指数 V5 分级信号（恒指、科指期货）
$PY watch/market_watch.py --scan hk-index --once
$PY watch/market_watch.py --scan hk-index --once --min-grade 4
$PY watch/market_watch.py --scan hk-index --live --interval 60 --state-file /tmp/hk_index_watch_state.json --notify

# 5. 离线研究新增因子发布入表（校验 AST 与数据源白名单，live 代码零改动）
$PY watch/market_watch.py --publish studies/signal_lab/approved_signals.json --markets HK --report-ref studies/signal_lab/reports/FINAL_BLIND_TEST_V3_CN.md
```

## 门禁分级与诚实边界

统一看板显示每个信号的门禁状态。

- **`approved`（盲测通过）**：通过物理零泄漏一次性盲测与独立审计的白盒信号，当前港股 4 个（见 [FINAL_BLIND_TEST_V3_CN.md](../../studies/signal_lab/reports/FINAL_BLIND_TEST_V3_CN.md)），对当天已完成 1 分钟线逐分钟扫描，同时列出今日已过 T-1 门槛的待触发名单。
- **`unverified_radar`（未过收益门禁 · 结构雷达）**：W36 多周期 7 状态雷达（美股 `D1+65m+15m`、A 股 `D1+60m/120m+15m`、港股 `D1+30m+15m`），用于持仓结构展示与破位防守预警（`BREAKDOWN_RISK` 仅作防守灯，不作追空信号）。A 股与美股当前尚无 `approved` 信号，默认自动展示此层并显式标注；后续离线研究产出新因子入表后自动生效。
- **`legacy_unverified`（未过门禁 · 1m 结构）**：旧版 1 分钟 SMC 标注（[smc_watch.py](../../watch/smc_watch.py)），默认关闭，显式传 `--with-legacy-1m` 才附带。
- **`blind_failed`（盲测淘汰）**：实盘默认硬拦截；任何标的数据源缺失直接跳过，绝不补零。

- **`dev_observation_only`（观察期 · 港股指数 V5）**　恒指与科指期货分别扫描全部 8 条冻结因子，每条每天首次触发时给出 B/S 方向、等级、有效周期、历史净收益和胜率。盘前区分已就绪与等待盘中条件的因子。两方向各自显示，日汇总包含全部等级。`--min-grade` 默认为 1，传 4 只显示及推送 G4–G5。恒科仅作期货观察。五个标的共占 10 个订阅位。[指数扫描说明](../../watch/README.md#港股指数-v5-分级信号)

## 解读与纪律

- 启动持续 `--live` 轮询或 `--notify` 微信推送须先获得用户明确授权；未给标的时先确认范围。
- 先核对数据时间戳与 `warnings`；结构参考位 `ref_stop` 不能直接当止损，实盘买卖与风控一律由人结合 [trading-rules](../trading-rules/SKILL.md) 裁决。
- 单股日 K 计划交给 [daily-technical-review](../daily-technical-review/SKILL.md)，期权执行交给 [near-expiry-session](../near-expiry-session/SKILL.md)。
