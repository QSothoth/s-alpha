# R034 验证与边界

诊断先提交41cf3fc，随后代码与五候选固定于53595af；正式R034完成T/W/L/WL/TWL及18个逐叶消融，selected=null、g1={}、holdout=null。没有指纹中止重开、收益调参、新候选、2026账户或数据下载。

## 实际核对

| 检查 | 结果 | 凭据 |
|---|---|---|
| 默认关闭 | v5/H4验收档完整账户与历史逐字段一致 | preflight.json |
| 先知基准 | v5/H4×L1/L2.8四原账户一致；O5完整年度记录及8/28对账 | ../R034_DIAG/diagnosis.json |
| 实际名单与执行 | 五候选×2024-09-30、2025-09-30、2025-12-31共15次，K5名单、真实成交序列和权益前缀一致 | independent_checks.json、independent-verify.txt |
| 试仓额度 | L/WL/TWL逐次入场后未确认仓敞口≤权益、全部仓位≤本档当时额度，费用已计入 | independent_checks.json/allocations |
| 赢家与预算 | 借款加仓前该笔净浮盈为正；W/WL/TWL每次加仓后的止损不降低、按含费现金流计算风险≤原整笔预算 | independent_checks.json/allocations |
| L1不变 | L的完整L1账户与原H4逐字段一致 | independent_checks.json/L_L1_identical_H4 |
| 输入 | 21项选择期文件前后摘要一致，R028特征只读硬链接和生成源码摘要不变 | preflight.json、independent_checks.json |
| 账户与资本 | 24套三档账户年度权益、v4分数、全部FIFO批次净利润独立对账；历史9942批次对R033资本凭据也一致 | report-values-check.json、historical-lots-check.json |
| 候选先知中间层 | 五候选×两档×a/b共20账户，逐段最大仓位、R、洗出及再买保留 | ../R034/oracles.json、oracle-run.txt |
| 成绩报告 | 分年分项、逐层时点、段内外、集中度、去最大、亏损R、H4/B两参照≥10R完整并集、资本去向 | ../R034/REPORT_CN.md、evidence/outside/winners/capital.json |

原生verify与record的凭据分别保留native-verify.txt、record.txt；最终状态由events.jsonl和state.json核对，未以报告中的文字替代机器判定。

## 测试

| 套件 | 结果 | 日志 |
|---|---|---|
| 新赢家约束及相关似然/资金规则 | 9项通过（新增3项） | focused-tests.txt |
| custody | 238项通过 | custody-tests.txt |
| watch | 41项通过 | watch-tests.txt |
| Martin | 516项，1项既有错误、2跳过，其余通过 | martin-tests.txt |
| 通用复刻 | 1261项退出0，33跳过、1预期失败 | trader-tests.txt |

Martin既有错误为test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate：旧夹具缺behaviour_card_files，与R033相同；未在本任务修改。Martin与通用测试使用RFLOW_SELECTION_ONLY=1及selection_only/sitecustomize，跳过的实际留出读取不记成通过。通用测试日志里的临时合成G1失败属于单元测试夹具，本轮候选没有运行独立G1。

## 资源、复算和限制

研究回放、先知、报告及前缀核对均单进程单线程、MemoryMax=850M；报告峰值542.30MiB，独立核对541.70MiB，最后磁盘余量约4.1GiB。没有删除已有文件或启动长期采集，数据缓存只读。密钥检查沿用已核对的本checkout pre-commit/pre-push，提交没有绕过钩子。

复算入口为项目虚拟环境下python -B -m studies.martin_luk.flow.r034_report oracle/evidence/render和r034_verify；需现有选择期副本与work账户。正式策略回放只能沿用已登记计划、代码和原生流程，不授权另开候选。

固定常数下的前缀对账不是从独立原始数据重建的G1，不能排除未来复权影响；2024反向拟合仅迁移诊断，两年均非样本外。T的全局两收确认也作用于Z15空头EMA退出；L的确认仍要求实际成功proof加仓，W仍最多一次后续加仓；报告已注明，未据结果改配置。目标仓位与抬高止损的固定组合洗出旧赢家，本轮失败仅属于这套实现。

原生verify已通过、record为branch；随后手动checkpoint，state为CHECKPOINT、active_round=null、current_version=v5。自动原因reasons=[]，A–G及v5逐层表已更新；未把人工收口描述为自动停止。
