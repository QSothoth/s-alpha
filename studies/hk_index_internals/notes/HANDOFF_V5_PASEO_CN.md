# V5 恒指日内 8 轴全空间因子深挖交接单（Paseo 新 AGY 主控接管）

- **交接时间**：`2026-12-02 05:25 EST`
- **工作目录**：`/opt/opend-us-options`（`main` 分支，全部 V1–V5 研究代码在 `studies/hk_index_internals/`）
- **用户授权与硬约束**：
  1. **只用现有 2026 年对齐数据，绝不拉新数据、绝不扣任何 OpenD 历史额度**。
  2. **Colab 算力预算：100 CU**（当前账号余额 `983.93 CU`），允许并发多台 8 核 High-RAM CPU 实例把速度压到最快（实测单账号 High-RAM CPU 并发上限为 **3 台**，总费率 `0.78 CU/hr`）。**严禁误停非本任务创建的任何在线 Colab 实例**（只管 `v5-*` 前缀会话）。
  3. **默认大白话（Bro 风格）向用户汇报**，带可点击 `file://` 链接；工程底层严格遵守 `AGENTS.md`、全局守卫规则（含 Codex 独立盲审 ≤ 2 轮止损、`lint_research_gates.py`、`custody/tests`）。

## 一、已经完成并验过门禁的 V5 资产

1. **V5 8 轴完整特征面板（346 个对齐 1m 特征，含 69 个全新 V5 硬核指标，0 死特征）**：
   - 构建脚本：`studies/hk_index_internals/v5_eight_axis_panel.py`
   - 本地产物：`.cache/hk_index_internals/panel_v5_8axis_full.npz`（62.2 MB）及 `data/hk-index-intraday-v1/panels/panel_v5_8axis_full.npz`
   - Google Drive 已同步：`gdrive:colab-trader-data/hk-index-intraday-v5-8axis.tar` + `.sha256`（校验 OK）
   - 严格因果单测：`studies/hk_index_internals/tests/test_v5_eight_axis.py`（全部 14/14 单测 PASS + `scripts/lint_research_gates.py` OK）
2. **共享 CPCV / DSR / PBO / 限价回踩撮合引擎**：
   - `studies/hk_index_internals/v5_cpcv_core.py`（15 折 `C(6,2)` 带 3 天 embargo 的 CPCV、精确 `DSR` / `PBO`、保守 1m 限价回踩挂单 `simulate_passive_pullback_1m` 与市价吃单同台对比、`V5_AXES` 8 轴清单，已剔除全部美元/美股宏观因子）
3. **4 个并发 Colab 实验脚本已就绪（全部编译 & lint 通过）**：
   - VM1：`studies/hk_index_internals/v5_vm1_axis_audit.py` -> 输出 `studies/hk_index_internals/reports/v5_vm1_axis_audit.json`
   - VM2：`studies/hk_index_internals/v5_vm2_proto_ridge.py` -> 输出 `studies/hk_index_internals/reports/v5_vm2_proto_ridge.json`
   - VM3：`studies/hk_index_internals/v5_vm3_proto_regime.py` -> 输出 `studies/hk_index_internals/reports/v5_vm3_proto_regime.json`
   - VM4：`studies/hk_index_internals/v5_vm4_proto_signature.py` -> 输出 `studies/hk_index_internals/reports/v5_vm4_proto_signature.json`

## 二、交接瞬间的 Colab 现场状态

- 交接时，前 3 台 8 核 High-RAM CPU 实例 **`v5-vm1-audit`**、**`v5-vm2-ridge`**、**`v5-vm3-regime`** 已在 Colab 上运行各自脚本；第 4 台 **`v5-vm4-sig`** 因 3 台并发上限尚未启动。
- **接管第一步必做检查**：
  1. 先查 `ls -la studies/hk_index_internals/reports/v5_vm*.json` 和 `.venv/bin/python scripts/colab_rep.py status`。
  2. 如果原会话退出导致这 3 台的本地 SSH 包装进程中断：直接用 `scripts/colab_rep.py` 复用同名在线会话（或先 `pull` 检查 `/content/opend-us-options/studies/hk_index_internals/reports/` 是否已经算完！若未算完就直接在该会话续跑并 `--stop`）。
  3. 只要腾出 1 个并发槽位，立即拉起 **`v5-vm4-sig`** 跑 `v5_vm4_proto_signature.py`。

## 三、接管后的完整任务推进路线（用好 100 CU 并发推进，不半途而废）

1. **收齐第一波 4 台机子结果（VM1–VM4）**：
   - 核对 8 条正交轴各自的毛预测力（IC / 扣费前毛收益 / MFE）、市价 3bp vs 限价回踩 1bp 差异、以及 3 套原型（Ridge+Meta-Labeling vs 状态门控跨轴规则 vs 路径签名+HGBT）的 CPCV `PBO` 与 `DSR`。
2. **基于第一波实证，发起第二波并发深挖（最高 3 台 8 核并行，针对真正有货的轴与执行方式）**：
   - 不要把精力浪费在第一波被证伪的纯噪音轴上；对第一波毛利/CPCV 信号最强的轴（如牛熊证杀靶/期权 HVL/Charm/Vanna/杠杆 ETF 尾盘调仓/期现基差与 Roll/路径签名/成分股相关性等），做更深一层的：
     - **精细跨轴组合搜索 + 双向（多空）对称组合**（例如把最佳单轴信号做 2F/3F 跨轴低自由度正交合成、多空等权组合检验）；
     - **执行深化**（对比 `pullback_atr in {0.08, 0.12, 0.20}`、限价超时撤单 vs 追单、`HSImain` vs `HTImain` 各自专属信号）；
     - **阈值邻域抗断崖高原检验 + 时间槽置换 `B>=2000` + 严格 CPCV `PBO < 0.25` & `DSR > 0.95` 筛选**；
     - 若有强信号，顺手测是否值得纳入 `watch/` 只读盯盘用于 **`2026-12+` 真实前向纸面观察**（牢记：2026 下半年已被 V1–V4 看过，2026 年内优胜因子只推荐进入 `2026-12+` 纸面观察，不宣称实盘认证）。
3. **收尾清理与独立盲审**：
   - 全部 `v5-*` Colab 实例跑完后务必 `scripts/colab_rep.py status` 确认已全部释放（只停 `v5-*`，不动其他任务实例）。
   - 对核心代码、CPCV/DSR/PBO 口径和最终结论报告发起 **1~2 轮独立 Codex Astra（High）只读盲审**（通过 Paseo 或独立 Codex 会话，最多 2 轮止损），修完必修项后跑通 `studies/hk_index_internals/tests`、`custody/tests` 与 `scripts/lint_research_gates.py`。
   - 写一份清晰诚实的 `studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md`，并用大白话向用户汇报最终结论、真实能用的因子/原型与留给用户拍板的偏好项。
