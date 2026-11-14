# R026任务（流程R027）验证与资源

全部研究和验证使用项目虚拟环境、UTF-8、`OPENBLAS_NUM_THREADS=1`，按候选/账户顺序单进程运行；正式候选/消融、全样本参照、报告证据、真实前缀与仓库测试均设置 `MemoryMax=850M`。没有新数据、2026回放或实际交易。

| 检查 | 结果 |
|---|---|
| 预登记时点与等权反例 | 7项通过；合成时点测试先写，原适配缺失时失败；等权反例另先复现P2错误，再修复通过 |
| 特征公式 | 7只股票完整序列与PREF_BANDS一致；21个真实截断前缀与完整特征一致 |
| 名单重建 | 交叉拟合/全样本各5套，10套逐日名单完整重建一致，均最多10只且只用前夜特征 |
| 共同分母与执行 | 同一28段；33笔日级/1笔窗口；P4实际新多的初始止损宽度均为2.0–3.5%；保存账户均截止2025-12-31 |
| 修复范围 | 五候选配置和全部拟合常数未改；P1/P3/P4/P5两种拟合的完整交易账户均与工程中止前逐笔一致 |
| 原基准与输入 | 各候选保存的v5基准与R020原账户逐笔核对一致；各账户L2.8计分输入另行重算；PREF_BANDS登记的全部输入SHA256未变 |
| `unittest discover -s custody/tests` | 238项通过 |
| `watch/test_watch.py` | 41项通过 |
| `unittest discover -s studies/martin_luk/tests` | 492项：489通过、2跳过、1项既有错误 |
| `unittest discover -s studies/trader_replication/tests` | 1261项，退出0；33跳过、1项预期失败 |

两个研究测试集均启用 `RFLOW_SELECTION_ONLY=1` 和 `PYTHONPATH=studies/trader_replication/tests/selection_only:.`。保护器阻止完整期/留出数据读取；跳过项不视为通过，因此不把本次受保护测试的项目数与未启用保护器的旧报告混算。测试日志里的模拟G1失败及拒绝审批消息来自既有负向测试；本轮真实策略结果的 `g1` 为空，没有候选达到独立G1启动门槛。

Martin唯一错误是 `test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate`：临时测试画像缺少 `behaviour_card_files`，在未修改的 `rflow/profile.py` 报 `KeyError`。同一错误已在PREF_BANDS/TESTS_CN.md登记；本任务未修改该测试、加载器或画像结构。按任务边界保留，不为读取留出或修旧夹具扩大范围。

原始日志位于 `/tmp/r027-{custody,watch,martin,trader_replication}-tests.log`，退出码及读取保护设置在 `test_results.json`。全部核对凭据另见 `independent_checks.json`、`verification.json`、`feature_reuse.json`。

R026初次构建及原生回放峰值RSS为519.87 MiB；修复轮复用不可变特征后原生回放峰值385.09 MiB；完整报告证据（包括逐账户L1/L2重放）峰值520.74 MiB。所有计算低于850 MiB，磁盘始终高于2 GiB。`feature_reuse.json`证明排序之外整个特征源码AST未变，数组内容SHA256未变，复用不改写旧数组或flow/cache/inputs。

## 复核现存凭据

```bash
env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.r026_verify
env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.r026_render
```

这些命令只重建核对和报告，不开轮、不改参数、不重放留出。原生轮次按pre-register→run→verify→record顺序执行；正式记账轮次是R027，任务指定报告入口保留在R026/REPORT_CN.md，工程中止原文保存在R026/ENGINEERING_ABORT_CN.md。
