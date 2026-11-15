# R033 验证记录

## 运行前

第1段bcd45b4先提交，随后固定U/M/P/UP/UMP共五候选；正式R033计划登记和机器审查通过，自动逐叶消融18项，不参与候选选择。

新增观察记忆/资金资格3项、原R032保护线4项、原R028似然3项合计10项通过。独立默认关闭重放v5/H4完整账户逐字段与历史相同；新flag默认为false，没有改旧执行。真实P的L1及新选股前缀留待预登记运行后核对。

| 检查 | 结果 | 日志 |
|---|---|---|
| custody | 238项通过 | /tmp/r033-custody.log |
| watch | 内嵌11项及主runner 41项通过 | /tmp/r033-watch.log |
| Martin | 513项：1项既有错误、2跳过，其余通过 | /tmp/r033-martin.log |
| 通用复刻 | 1261项退出0，33跳过、1预期失败 | /tmp/r033-trader.log |
| 默认关闭 | v5/H4验收档完整重放一致 | /tmp/r033-preflight.log、preflight.json |

Martin既有错误仍是test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate，旧夹具缺behaviour_card_files，栈与R032一致。测试使用RFLOW_SELECTION_ONLY=1和selection_only/sitecustomize守卫；保护器跳过不写成通过。通用测试中的临时合成G1失败日志不代表本轮运行G1。

所有研究/测试由MemoryMax=850M及单线程环境约束，CPUQuota=60%，单进程执行。新特征不重建，R028数组及生成源码摘要不变；cache不原地写入。没有新数据、2026策略评测或采集进程。

第1段RGTI文字概括的勘误在ERRATA_CN.md，已在候选账户运行前补记，不修改旧报告、原账户或历史判定。
