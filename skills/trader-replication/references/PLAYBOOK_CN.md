# 交易员高保真复刻极简手册（v5.3）

配合 [SKILL.md](../SKILL.md) 使用。原则：**先筛可复刻性，严格 `open < intraday < close` 分阶段撮合，EP 必带严格正缓冲，开仓上限零越界、不私加强平，档案代码池子三同源**。

---

## 1. 建档与准入定级（`notes/TRADER_PROFILE.json`）

- **准入定级**：`A` / `B-proxy` / `B-rule` / `C`（`Tier C` 证伪归档，严禁进 `systems.board()`）。
- **三同源硬线**：① `active` 机制及参数与 `v5_chosen.json` 双向一致（写清月度限损等是“前收判定停开新仓”而非盘中强平）；② `eras` 使用严格 `YYYY-MM-DD`；③ 看板文案、登记日 `registered` 与 `HOLDOUT_LEDGER.jsonl` 历史复核说明一致。

---

## 2. `twin_kit` 自包含装配五要点（给 Claude）

1. **偏好拟合 + 连续破平局**：`twin_kit fit <id>` 截断于选择期末，排序分用 `pref_score + 0.05 * lag(rs)` 破除 5 箱并列平局。
2. **`open` 绝对优先于 `intraday` 后触价**：
   - 开盘即成交订单（`F.o >= trigger` 触及或越过枢轴、开盘空单 `s_ptop`、`open_first` 下 `F.o >= level` 的空头限价单）排序优先级必须严格排在盘中后触价订单（`F.o < trigger <= F.h`、盘中 `s_pvwap`）之前，覆盖 `F.o == trigger == F.h` 边界；
   - 同日同标的空单（如 `s_ptop` 与 `s_pvwap`）先按时间先后互斥去重再截断 `max_new`，确保修改其他股票或本股盘中高点绝不改变早先已发生的开盘成交。
3. **日 K 因果 EP 正缓冲与 `PRECLOSE` 分流**：禁止 `fill = F.o` 裸买跳空；`EP_ORH` 须满足 `(lag(adr) > 0) & (trigger > F.o)` 且 `F.h >= trigger` 才按 `trigger` 盘中成交。重度依赖全天放量（`RVOL`）确认的突破流派优先用 `PRECLOSE`（`rank_inputs='prior_close'`）；`placebo_rank < 0.60` 的探索版不顶替已验证主版本。
4. **事前筛选进 `kind_pools` + 期权未复权防拆股泄漏**：将一切 `d-1` 准入条件同步交入 `kind_pools[k]`；行权价间距、价差与按张费用一律用未复权报价与事前日历。
5. **呼吸敞口防焊死与开仓上限裁定**：信号加码必设 `add_signal_max=1`；`max_gross` 按**开仓/加码成交当下零越界（`trade_time_breaches == 0`）**核验，持仓浮亏导致的轻微收盘市值漂移不私加每日强平减仓；多面板切换清理 `A['F']._c` 保持 RSS `< 1.0 GB`。

---

## 3. Codex 独立盲审四门禁 + `replicability.py` 全量门禁

1. **门禁 1（跨日与日内双重因果）**：① 同源面板 `08-14` / `10-16` vs `11-20` 截断误差 `0.00e+00`（含防未来拆股改写历史）；② 日内高低点扰动单测（`open` 成交不被后触价挤掉，覆盖 `open == pivot == high` 与 `ADR == 0`）；③ 选择期零 `2026` 拟合样本，全看板 `timing.problems() == []`。
2. **门禁 2（全库契约与 `Tier C` 隔离）**：`python -m studies.trader_replication.replicability` 退出码 `0`（全部 `TRADER_PROFILE.json` 零错误、`Tier C` 绝不进看板、生效机制同源、旧版 `versions=True` 逐位不变）。
3. **门禁 3（敞口呼吸与五维卡）**：开仓/加码成交当下 `0` 越界，中位敞口随行情收放不焊死，五维数据可复算。
4. **门禁 4（离线单测与看板文案）**：`custody/tests`、`watch/test_watch.py`、`trader_data/tests`、`trader_screens/tests`、`v5` 与 `test_replicability.py` 全绿，离线内存渲染 `scan` / `board` 无网络无写盘通过。
