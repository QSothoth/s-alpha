# R030 验证记录

## 第1段，只读诊断

H4 的 L1、L2、L2.8 全部完整成交、净值和年度计分输入与 R029 一致，分别1122、1262、1262笔两年交易。v5 读取 R029 已核对的三档诊断原账户。21项冻结选择期输入 SHA256 不变；R030 回放源码和引擎摘要与保存值一致。原账户摘要、输入摘要及逐项检查见 evidence.json。

六账户全部逐日敞口及持仓只数独立重建，对引擎 gross/open 一致；2024 共252日的对照 TSV 有29列，追保信号、margin_call卖出、gross卖出三类逐日计数总和为零。跨年成交只量2024已发生损益，期末end虚拟清算不提前扣费。融资先作残差报告，再用前日多空持仓重算独立核验，六档全部一致；实际已平多头净成交现金流共2520笔逐笔与交易pnl一致。

| 验证 | 结果与日志 |
|---|---|
| 新跨年归因测试及R028/R026时点测试 | 10项通过，/tmp/r030-stage1-final-timing.log |
| custody | 238项通过，/tmp/r030-stage1-custody.log |
| watch | 41项通过，/tmp/r030-stage1-watch.log |
| Martin 全切片 | 496项，493通过、2跳过、1项既有错误，/tmp/r030-final-martin.log |
| 通用复刻 | 1261项退出0，33跳过、1预期失败，/tmp/r030-final-trader.log |

Martin错误与R029一致：test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate 的旧临时画像缺少behaviour_card_files，在profile.load抛KeyError。本轮未改夹具；全切片不能写为全通过。所有研究相关测试开启 RFLOW_SELECTION_ONLY 和 selection_only/sitecustomize，保护器造成的跳过不计通过。新单测证明2024年末按市值计损益，不受2025退出价或end虚拟费用影响。

研究进程均单进程、BLAS单线程、MemoryMax=850M、CPUQuota=60%；最终三次H4重放最高380.80MiB，归因285.50MiB，证据生成254.91MiB。磁盘约5.1GiB，高于2GiB停止线。没有运行修正规则、独立G1、2026账户或数据采集。

安装器因已有绝对core.hooksPath拒绝覆盖，已核对现有pre-commit/pre-push均经git rev-parse定位当前checkout并执行secret_guard.py；继续使用原钩子，没有绕过。最初误写一个不存在的测试模块名，保留失败日志/tmp/r030-stage1-timing.log，更正模块名后10项通过。诊断目录由本轮新建R030移到R030_SCALE，避免未开正式轮时下一次自动R030复用目录覆盖证据；相同三档重新固定来源并完整重放，不属于策略指纹中止或参数重选，未删除任何既有文件。

跨模型只读审查由gpt-6-astra完成，独立复核净差、同票抵消、风险群组、六账户融资和H4已平多头成交。已采纳其意见，报告不把最不利两笔配对差冒称独立损失，也不把融资残差恒等式当独立验证。初稿AFRM同日顺序及第五个拒单未核实，提交前对真实attempt更正为CVNA、MARA、ALT、AFRM，UPST两档均daily_long；没有改变账户。

提交前diff检查发现TSV默认CRLF及末列空字段造成尾空白，已将生成器固定为LF、无卖出票名写none，重新生成后暂存区diff检查与密钥检查通过。没有更改数值或交易。通用测试日志内的临时G1属于测试夹具，不是本轮运行独立G1。

## 第2段，无候选收口

第1段提交9526413之后完成收口报告，没有预登记或运行新策略。六个原账户逐层时点表本次重新计算，全部与R029一致；现行v5检查点按选择期输入重新计算，仍26→11→9→7→4，最大损失点名，与上一检查点没变。close_checks.json保留候选数0、无正式开轮、无G1与无留出账户的状态。

最终custody238项通过（/tmp/r030-final-custody.log）、watch主runner41项通过（/tmp/r030-final-watch.log）。Martin及通用复刻全切片结果见上表；收口只改报告和状态页，没有修改回放或策略代码，无需重复完整账户。跨模型最终复核见[REVIEW_CN.md](REVIEW_CN.md)，不把既有Martin错误、跳过或预期失败写成全绿。

临时收口脚本第一次因放在/tmp而缺少PYTHONPATH未导入项目，补PYTHONPATH=.后六账户逐层重算全部通过；首稿H4 L1仓位层手写7，实际重算为8/28，已在最终表及叙述修正。无账户或规则改变，不属于策略中止重开。
