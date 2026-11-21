# 交易员高保真复刻极简手册（v5.1）

配合 [SKILL.md](../SKILL.md) 使用。原则：**先筛可复刻性，只做轻量自包含孪生，档案与代码严格同源，差距诚实归因**。

---

## 1. 一页建档与准入定级卡（`notes/TRADER_PROFILE.json`）

- **可复刻性定级**：`A`（日K高保真） / `B-proxy`（期权代理） / `B-rule`（原话无同期台账） / `C`（日K不可复刻，证伪归档）
- **分代进化（`eras`）**：`[{"id": "...", "period": ["YYYY-MM-DD", "YYYY-MM-DD"], "summary": "...", "evidence": [...]}]`（合法 ISO 日期，可通过 `systems.get('id@era')` 解析）
- **生效机制一致性检查**：只把当前代码真正开启的规则标 `active`（含执行代理参数如 `stale_days`、均线切换阈值、反馈笔数）；未启用通道一律标 `retired` 或 `exploration`；核对视频时间戳与原文逐条对应。

---

## 2. 轻量自包含实现规范（给 Claude，单人冷跑 < 10 秒）

1. **选股偏好（零 `.npz` 外部依赖）**：调用 `preference.UnimodalPreference(liquidity=('to20', floor)).fit(...)` 在选择期 `d-1` 的 `5–8` 列向量化特征上拟合，模型存纯文本 JSON（`<20 KB`）进 `studies/<id>/reports/`。
2. **因果触价/限价挂单（零未来函数）**：
   - 突破单：`trigger = lag(pivot)`，`fill = np.fmax(F.o, trigger)`，**止损只用入场时已知量** `stop = np.clip(lag(low_ref), fill*(1 - stop_cap), fill*(1 - stop_min))`，同根最低触及 `F.l <= stop` 则设 `day_exit = stop`；
   - 均值回归限价单：`limit = lag(F.c) * (1 - k)`，`F.l <= limit` 时按 `min(F.o, limit)` 成交。
3. **呼吸式敞口**：按本人声明的 `max_gross`、单笔风险、反馈减半与赢家加码装配，不套错流派门禁（非动量流派不卡 `win <= 35%`）。
4. **看板与 CLI 闭环**：确保 `python -m studies.trader_replication.runner us frozen <id>`、`scan.run('us', 'frozen')`、`scan.run('us', 'live')` 全部可解析运行，单交易员缺补充数据时优雅降级不崩整板。

---

## 3. Codex 独立盲审验收单（单进程串行，4GB 内存防 swap）

1. **门禁 1（因果前缀）**：同源面板截断至早一截点 vs 全长回放截取前缀，净值与已平仓交易差值 `0.00e+00`；`manifest.timing.problems() == []`。
2. **门禁 2（契约与洁净度）**：`contract.profile.load(id)` 为 `[]`；逐条核对 `active` 机制与代码实际运行参数一致（无幽灵 `active`、无硬编码个股/日期、无未跟踪源码依赖）。
3. **门禁 3（动态杠杆呼吸）**：核验收盘与成交后总敞口分位数（`<1x` / `1x..1.8x` / `>1.8x`）及逆风窗口收缩。
4. **门禁 4（测试与故障隔离）**：单进程依次跑 `custody/tests`、`trader_data/tests`、`trader_screens/tests`、目标交易员单测；验证 `runner` CLI 输出非空及 `scan.run` 单交易员缺数隔离。

---

## 4. 《与 Master 差距五维对照卡》

| 维度 | Master 本人基准（出处） | 旧版表现 | v5 数字孪生表现 | 差距与归因 |
|---|---|---|---|---|
| ① 真票命中（选择期 vs 留出期分列） | 可测实盘票 `M` 笔 | `a / M` | 入池 → 形态触发 → 资金预留 → 实际成交 `b / M`（附随机期望） | 精确到阻塞层 |
| ② 行为神似度 | 笔数/年、胜率、盈亏比、持有期、常驻只数、单票上限 | ... | ... | 是否落入本人区间 |
| ③ 动态杠杆呼吸 | 声明峰值 `max_gross`、加减仓规则 | ... | 最低 / 中位 / P90 / 峰值 / 逆风期敞口 | 呼吸轨迹核验 |
| ④ 多期收益对照 | 2024 / 2025（样本内选择） / 2026（复核与 Live 前瞻）+ L1 对照 | ... | ... | 顺逆风是否同源 |
| ⑤ 残余差距归因 | — | — | — | 分时执行 / 工具差异 / 池边界 / 未披露裁量 |
