# R033 验证记录

## 运行前

第1段bcd45b4先提交，随后固定U/M/P/UP/UMP共五候选；正式R033计划登记和机器审查通过，自动逐叶消融18项，不参与候选选择。

新增观察记忆/资金资格3项、原R032保护线4项、原R028似然3项合计10项通过。独立默认关闭重放v5/H4完整账户逐字段与历史相同；新flag默认为false，没有改旧执行。预登记后真实P的L1完整账户与H4逐字段一致。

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

## 运行后

正式R033完成五候选及18个逐叶消融，selected=null、g1={}、holdout=null；没有工程中止、指纹重开或收益调参。均未达到v5验收分57.57，无独立G1；UP/UMP的2024年还触发亏损硬线。日志为`/tmp/r033-run.log`。

| 核对 | 结果 | 凭据 |
|---|---|---|
| 新点名及执行 | 五候选各重算2024-09-30、2025-09-30和完整2025-12-31，共15次，实际名单、成交与净值前缀一致 | independent_checks.json、/tmp/r033-verify.log |
| 资金资格 | P/UP/UMP三截断共9次只读frame观测，所有新开均使用L1容量，所有实际借款加仓当时净浮盈 | independent_checks.json/allocations |
| L1不变 | P的完整L1账户与原H4逐字段一致 | independent_checks.json/P_L1_identical_H4 |
| 输入不变 | 21项冻结输入前后摘要相同；R028特征硬链接及生成代码摘要一致 | preflight.json、independent_checks.json |
| 时点分母 | ranks-daily.tsv的28段首日剩余涨幅与冻结逐层表remaining_daily逐项一致 | 原诊断JSON与TSV交叉核对 |
| 三档与损益 | 分年分项、同一28段、日损益段内外、所有亏损R分布、H4/B两参照≥10R赢家完整并集、FIFO批次金额/R | R033/evidence.json、outside.json、winners.json、capital.json |

三档报告峰值578.63MiB；15次独立重放峰值556.62MiB。全部研究进程受850MiB限制、单进程与BLAS单线程；核验包含5次完整期重放及9次profile观测，耗时约21分钟，没有并行放大资源。当前磁盘余约4.5GiB，高于2GiB停止线；没有删除既有文件。

这些核验在固定交叉拟合常数下检验市场前缀与执行，不能把2024反向拟合称为可部署，也不是从独立原始数据重新构造的G1。只在两个选择年评测；原生开轮按冻结档案清点本地数据包，未将2026行情或台账用于策略、候选设计或账户评测。研究/报告使用选择期副本及只读缓存，没有新数据或采集。

复算入口（项目虚拟环境与相同资源限制）：`r033_verify preflight/prepare/verify`、`r033_report evidence/render`，均为`python -B -m studies.martin_luk.flow.<模块>`。正式策略运行必须沿用已登记计划与代码，不授权另开一轮。

原生verify通过（`/tmp/r033-native-verify.log`），record为branch（`/tmp/r033-record.log`），随后按任务手动checkpoint；state的lifecycle=CHECKPOINT、active_round=null、current_version=v5。原生自动停止原因列表为空，未把人工收口描述为自动保证；A–G及现行v5逐层表已更新。第一段诊断、固定计划与最终结果分阶段提交，不push、不打开PR。
