# R032 验证记录

## 第1段

项目虚拟环境运行 `python -B -m studies.martin_luk.flow.r032_loss`，随后运行 `r032_render`。研究进程由systemd约束MemoryMax=850M、CPUQuota=60%，OPENBLAS_NUM_THREADS=1、OMP_NUM_THREADS=1；耗时50秒，峰值RSS462.73MiB。日志为`/tmp/r032-diagnosis.log`。

H4/v5完整选择期账户与历史账户逐字段一致；1179/765笔多头逐笔FIFO现金流及五项R对账通过，汇总987/584笔亏损多头；H4段外c组961笔身份及净R与R031诊断逐笔一致。21项冻结输入摘要前后不变。没有候选、独立G1、新数据或2026读取。

归因单测2项通过，验证加仓后硬线与跳空不重复归因，以及收盘止损/费用与初始1R对账。custody238通过，watch41通过，日志分别为`/tmp/r032-stage1-tests.log`、`/tmp/r032-stage1-custody.log`、`/tmp/r032-stage1-watch.log`。报告包含按入场年和止损路径分组、每次加仓距管理线与最终成交价、加仓倍数及费用。

首次运行安装器因已有绝对core.hooksPath拒绝覆盖；核对现有pre-commit使用git rev-parse定位本checkout后执行secret_guard.py，沿用现有检查，不绕过钩子。接手五个rflow命令均已执行，当前完整版本仍v5、状态CHECKPOINT。

## 第2段

第1段3e5c15d提交后固定I/B/IB三个候选。首次正式R031因未挂接冻结特征缓存，在I产生任何候选结果前失败，随后工程中止；失败数组和文件保留，报告在R031/REPORT_CN.md。核对R028特征文件及生成代码SHA256后，使用只读硬链接复用；新增`r032_verify prepare`在run之前完成这一检查。正式R032承接同一三个候选，两轮plan.json完全一致，没有按失败输出调参。一次工程中止、零次指纹中止；没有删除既有文件。首次abort后开轮因全景身份过期被拒，刷新overview后正常开R032，未放松检查。

原生R032完成3候选、13个逐叶消融，全部branch；result.json的selected=null、g1={}、holdout=null。未达接受条件，没有独立G1或2026账户。新增开关默认关闭，现行v5不采用候选设置。

| 检查 | 结果 | 凭据 |
|---|---|---|
| 默认关闭 | 新引擎完整v5/H4账户逐字段与历史一致 | preflight.json、/tmp/r032-preflight.log |
| 冻结输入和名单 | 21项摘要未变；三个候选的实际逐日名单均等于原H4 | independent_checks.json |
| 执行前缀 | I/B/IB在2024-09-30、2025-09-30共6个前缀，逐笔成交和净值一致 | independent_checks.json、/tmp/r032-verify.log |
| 实际整体风险 | B/IB的667/717次加仓，在实际管理止损线含费用不超首仓1R；加仓后的非跳空终局亏损不超1R | independent_checks.json |
| 真实跳空保留 | B/IB仍各有68/72笔已加仓交易因跳空亏过1R，没有把R强截在−1 | independent_checks.json |
| 三档及损益 | 三档年指标、同一28段、段内外、损益金额与R、全部亏损分布、508行赢家并集对照 | R032/evidence.json、outside.json、winners.json、report_checks.json |
| 原生核对 | verify通过 | /tmp/r032-native-verify.log、flow/events.jsonl |
| 新测试 | 归因2项、止损时点/费用/开盘/未来扰动4项均通过，含在Martin全切片中 | /tmp/r032-stage1-tests.log、/tmp/r032-stops.log |
| custody | 238项通过 | /tmp/r032-final-custody.log |
| watch | 内嵌11单测及主runner41项通过 | /tmp/r032-final-watch.log |
| Martin | 508项：505通过、1项既有错误、2跳过 | /tmp/r032-final-martin.log |
| 通用复刻 | 1261项退出0，33跳过、1预期失败 | /tmp/r032-final-trader.log |

Martin错误为test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate；旧画像夹具缺behaviour_card_files，profile.load抛KeyError。与R031_LOOKALIKES/TESTS_CN.md的错误名称及栈相同；没有将该项或保护器造成的跳过写成通过。完整测试使用RFLOW_SELECTION_ONLY=1及selection_only/sitecustomize守卫；通用测试日志中的“独立G1失败”来自/tmp的合成测试夹具，不是本轮策略运行G1。

前缀是固定选股常数下的真实执行核对，不是独立原始数据重建G1；没有证明未来公司行动不会改变历史前复权，亦不把2024反向拟合称当时可部署。亏损按各笔初始风险归一，不能把R减少直接等同账户收益；大赢家对照包含缺席与新增身份，没有只列存活赢家。

资源：默认重放峰值453.52MiB，三档报告541.01MiB，前缀核对386.98MiB；研究和测试均单进程、单线程、MemoryMax=850M、CPUQuota=60%。完整测试耗时4分4秒，当前磁盘仍余约4.8GiB，高于2GiB停止线。未拉新数据、未启动采集、未读2026行情或留出台账，旧输入和历史记账未改。

运行入口使用项目虚拟环境，并施加相同内存和线程限制：

```bash
python -B -m studies.martin_luk.flow.r032_verify preflight
python -B -m studies.martin_luk.flow.r032_verify prepare
python -B -m studies.martin_luk.flow.r032_report evidence
python -B -m studies.martin_luk.flow.r032_report render
python -B -m studies.martin_luk.flow.r032_verify verify
```

prepare只为本轮挂接已核对摘要的R028特征，不是通用流程已自动修好；流程缺口已记入backlog.jsonl。上述入口用于在固定代码与冻结输入下复算已记录结果，不授权另开候选轮。正式历史以分阶段提交及rflow追加事件为准。
