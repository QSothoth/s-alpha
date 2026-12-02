# 恒指 / 科指日内市场内部结构与衍生品因子研究（`hk_index_internals`）

研究问题：在恒生指数（`HSImain` / `HK.800000` / `HK.02800`）与恒生科技指数（`HTImain` / `HK.800700` / `HK.03033`）上，系统普查港股本地日内广度、衍生品（期权、牛熊证、窝轮）、期现结构、微观毒流与时钟/调仓等 8 条正交轴因子，经过严格因果特征检验、15 折 purged CPCV、`PBO` / `DSR`、保守 1m 限价/追单撮合与共享日时间槽置换，筛选具备结构优势的多空对称日内组合。

> **合规与资格边界**：当前 V5 冻结多空组合（恒指 6 腿 `P4_ULTRA_ORTHO_3S_3L`、科指 7 腿 `P3_DERIV_PURE_LS`）在 2026 年 214 天窗口内完成抗过拟合严验，但因 2026 下半年已在研究中被审阅，**仅具备 `2026-12+` 前向纸面观察资格，不构成实盘交易许可，不接入 `custody/`**。

## 核心入口与产物

- **V5 终版总报告**：[reports/HK_INDEX_V5_FULL_SPACE_CN.md](reports/HK_INDEX_V5_FULL_SPACE_CN.md)
- **V5 冻结多空有效因子清单**：[notes/FROZEN_V5_LS_FACTORS.json](notes/FROZEN_V5_LS_FACTORS.json)
- **两轮独立 Codex Astra 只读盲审档案**：[reports/codex_blind_review_v5_r1.md](reports/codex_blind_review_v5_r1.md) · [reports/codex_blind_review_v5_r2.md](reports/codex_blind_review_v5_r2.md)
- **V5 核心实现**：
  - 8 轴严格因果特征面板：[v5_eight_axis_panel.py](v5_eight_axis_panel.py)
  - 共享 15 折 CPCV / PBO / DSR / 保守被动限价撮合底座：[v5_cpcv_core.py](v5_cpcv_core.py)
  - 第一波 8 轴审计与 3 套原型：[v5_vm1_axis_audit.py](v5_vm1_axis_audit.py) · [v5_vm2_proto_ridge.py](v5_vm2_proto_ridge.py) · [v5_vm3_proto_regime.py](v5_vm3_proto_regime.py) · [v5_vm4_proto_signature.py](v5_vm4_proto_signature.py)
  - 第二波执行解剖、多空正交组合与抗断崖稳健性严验：[v5_w2_exec_deep.py](v5_w2_exec_deep.py) · [v5_w2_ortho_combo.py](v5_w2_ortho_combo.py) · [v5_w2_robust_verify.py](v5_w2_robust_verify.py)
- **因果、撮合与统计不变量单元测试**：[tests/test_v5_eight_axis.py](tests/test_v5_eight_axis.py)（连同 V1–V4 共 19 个单测：`.venv/bin/python -m unittest discover -s studies/hk_index_internals/tests`）
- **历史演进留档（V1–V4）**：
  - V1 市场内部广度与组合：[reports/HK_INDEX_INTERNALS_V1_CN.md](reports/HK_INDEX_INTERNALS_V1_CN.md)
  - V2 港交所衍生品面板：[reports/HK_INDEX_DERIV_V2_CN.md](reports/HK_INDEX_DERIV_V2_CN.md)
  - V3 多家族集成与美股宏观证伪：[reports/HK_INDEX_ENSEMBLE_V3_CN.md](reports/HK_INDEX_ENSEMBLE_V3_CN.md)
  - V4 纯本地深层机构指标：[reports/HK_INDEX_DEEP_V4_CN.md](reports/HK_INDEX_DEEP_V4_CN.md)
