# R028 验证记录

研究使用项目虚拟环境、单进程、BLAS单线程、MemoryMax=850M；选择期测试开启RFLOW_SELECTION_ONLY和selection_only/sitecustomize读取保护，跳过不算通过。

| 检查 | 结果 |
|---|---|
| R028时点/曲线及R026兼容 | 共10项通过；R028三项覆盖中段偏好、平滑归一、离散并列、特征前缀、当收成交、未来毒化与同量去重 |
| custody | 238项通过 |
| watch | 41项通过 |
| Martin | 495项，492通过、2跳过、1项既有画像夹具错误 |
| trader_replication | 1261项，退出0；33跳过、1预期失败 |
| 第1段资源 | 峰值555.65 MiB；源缓存只读、7股全公式与PREF_BANDS核对通过 |

Martin唯一错误是test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate：未修改的临时画像缺behaviour_card_files，在rflow/profile.py报KeyError；R027已记录同一错误。本轮不修既有夹具、不解除保护读取留出。完整日志/tmp/r028-{custody,watch,trader_replication}-tests.log与/tmp/r028-{timing,martin}-final.log；最终退出摘要在test_results.json。

初次新增的并列单测发现插值分位生成空档，修复为经验逆CDF并全部重算拟合/认票；旧输出以PRE_BIN_FIX前缀保留。初次特征构建在正式开轮前主动停止以避免重复计算，部分数组原样保留；随后校验摘要复用R027数组，未用账户收益改参数。正式指纹固定前完成这些修复，未消耗策略工程重开。

真实行情前缀、训练折、经验频率、名单与最终实际止损/账户核对见independent_checks.json；第2段回放资源和记账核对在verification.json。未运行独立G1的候选不宣称G1通过。

## 第2段完成核对

五主候选与六个自动消融全部完成；五个全样本参照不参与判定。原生verify通过，独立脚本再次核对21个真实前缀、28条频率曲线、8套交叉/全样本名单及五个实际候选的输出；共同28段、L5实际初始宽度2.0–3.5%、原冻结缓存摘要通过。各候选保存的v5基准与R020原账户逐笔一致，L2.8计分输入重算一致；L1/L2另行完整回放。诊断表另补齐本轮选中的lod_stop_pct、drawdown5_adr等维度，原有偏好诊断逐项保持，未改策略参数或账户。

报告证据主计算峰值494.375MiB，独立核对654.262MiB；原生与参照进程均MemoryMax=850M且正常退出。未达转正增分门槛，g1为空，没有独立G1或2026回放。rflow verify、record后手动checkpoint，完整版本保持v5，停止新轮。

记账前报告F1的绝对值竖线被表格解析为额外列，改写为abs(rho)后记账通过；只修报告表示，不改变预登记配置、参数、账户或判定。
