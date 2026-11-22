# 交易员高保真复刻极简手册（v5.2）

配合 [SKILL.md](../SKILL.md) 使用。原则：**先筛可复刻性，严格 `open < intraday < close` 分阶段撮合，EP 必带缓冲，加仓必设上限，档案代码池子三同源**。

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
3. **日 K 因果 EP 缓冲**：禁止 `fill = F.o` 裸买跳空；用 `trigger = F.o * (1 + k * lag(adr)/100)`（`k ≈ 0.15–0.25`），`F.h >= trigger` 才按 `trigger` 盘中成交，过滤单边高开低走。
4. **事前筛选进 `kind_pools`**：将 `st98`、`pref_min`、均线/ADR/成交额等一切 `d-1` 准入条件同步交入 `kind_pools[k]`，杜绝随机对照池混入弱股。
5. **呼吸敞口防焊死**：信号加码必设 `add_signal_max=1`（或 `2`）；支持确认赢家在手时升温 `warm_gross > 1.0x`。

---

## 3. Codex 独立盲审四门禁（单进程串行，4GB 内存防 swap）

1. **门禁 1（跨日与日内双重因果）**：① 同源面板 `10-16` vs `11-20` 截断净值与平仓记录误差 `0.00e+00`；② **日内高点扰动单测**：固定开盘价与 `d-1` 数据，仅改变盘中高点 `F.h`，已满足开盘成交条件的订单不得被后触价订单挤掉或篡改；③ 选择期零 `2026` 拟合样本，`timing.problems() == []`。
2. **门禁 2（三同源与洁净提交）**：`profile.load(id) == []`；`kind_pools` 精确包含事前强度/偏好门槛且候选 100% 在池内；旧版（`versions=True`）逐位不变；运行资产全部纳入版本控制。
3. **门禁 3（敞口呼吸与五维卡）**：逐笔开仓/加码不越上限，中位敞口真实随行情收放（不长期焊死在上限），五维数据可复算。
4. **门禁 4（离线单测与看板文案）**：`custody/tests`、`trader_screens/tests`、`v5` 单测与离线 `scan` / `runner` 全绿，看板成交时点与 `forward` / 历史复核文案准确无歧义。
