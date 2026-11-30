# R029 验证记录

## 第1段（提交前）

- 12个冻结策略重放：三档年度计分输入与R028 evidence.json逐项一致；L2.8完整交易与净值对历史账户逐项一致。
- 每日持仓/现金重建：敞口逐日对引擎gross，允许1e-8数值误差；每笔日现金流与估值分解还原完整交易pnl。
- R028冻结输入21项SHA256全部不变；结果摘要与本机12个完整原始诊断文件摘要见diagnostic_checks.json。
- custody：238项通过（/tmp/r029-stage1-custody.log）；watch：41项通过（/tmp/r029-stage1-watch.log）。
- R028似然与R026时点兼容：9项通过（/tmp/r029-stage1-timing.log），RFLOW_SELECTION_ONLY保护开启，不读取留出。
- 全部研究单进程、BLAS单线程、MemoryMax=850M；重放最高380.73MiB。报告和分析资源见diagnosis.json。

安装器因已有绝对core.hooksPath而拒绝覆盖；核对既有pre-commit与本checkout脚本相同，均通过git rev-parse定位当前工作树并执行secret_guard.py staged。现有钩子继续生效，手动暂存区检查通过，没有绕过检查。

第一次汇总把同日同票连接到相反方向的已成交尝试，名次解析报错；改为按kind连接、定仓按side连接。原始12个重放未变，全部汇总从头复算，逐日与逐笔对账通过；这不是策略重开。报告明确区分共同触及和双方实际吃到半段。

## 第2段（最终核对）

五个主候选及14个逐叶消融全部完成，无候选达到原始增分门槛；result.json的selected为空、g1为空、holdout为空。正式轮次没有工程中止或重开，没有运行2026账户。

| 检查 | 结果 |
|---|---|
| 冻结输入与模型 | 21项R028输入SHA256不变；特征硬链接SHA256和生成代码摘要相符；preference_likelihood完整等于R028 |
| 实际名单 | 五候选逐日与对应R028 L2/L4完全相同，维度/分档/K未变 |
| 实际账户 | 各候选保存的v5基准逐项等于第1段v5原账户；L2.8年度计分输入重算一致 |
| 三档覆盖与计分 | L1/L2/L2.8完整账户重算，均为同一批28个完成段，2025待定3段另报 |
| 风险与成交 | 全部多头首笔不超过请求风险÷1R宽度及30%单票上限；H2/H4/C2未确认仓真实1R止损成交核对365/542/253笔；C2逐日名额≤4 |
| 真实行情截断 | 五候选×2024-09-30/2025-09-30，10个执行前缀的全部非end成交与净值一致 |
| custody | 238项通过，/tmp/r029-final-custody.log |
| watch | 41项通过，/tmp/r029-final-watch.log |
| Martin | 495项：492通过、2跳过、1项既有画像夹具错误，/tmp/r029-final-martin.log |
| 通用复刻 | 1261项，退出0，33跳过、1预期失败，/tmp/r029-final-trader.log |

Martin错误仍为test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate：旧临时画像没有behaviour_card_files，在profile.load报KeyError，与R028相同；本轮未改该夹具。选择期测试均开启RFLOW_SELECTION_ONLY和selection_only/sitecustomize，保护拦截的跳过不算通过。通用测试日志中的临时G1失败是测试夹具的预期路径，不是R029启动独立G1。

报告证据峰值539.87MiB，真实前缀核对402.54MiB；正式候选/消融由原生worker强制MemoryMax=850M、CPUQuota=60%，BLAS单线程。磁盘最终仍约5.2GiB，高于2GiB停止线；cache输入与原数组只读，无采集、无新数据。

真实前缀辅助脚本第一次只截日历、未截原快照的picks，索引越界；修正为同一截止日截picks后从头核对10个前缀全部通过。没有修改策略参数、候选或原始账户，不属于正式策略重开。probe_hard_mult对确认后收盘止损仓也生效的描述勘误已追加在预登记说明与报告，原plan.json及配置未变。
