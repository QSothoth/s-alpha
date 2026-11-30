# R037 自我复核

五个固定候选均未达第0级80：C/T/V/CT/TV验收分75.186233/75.115308/74.523976/74.737957/74.108299、吃到19/19/17/19/17段，均低于D25的75.421471、19段。没有追加候选、第1级阶梯、独立G1、2026回放或晋升；原生最后轮R035、完整版本v5不变。

## 顺序与独立代码路径

诊断53684e8先提交，65e03c7再固定五项、生产默认关闭的信号透传与策略源码，然后完整运行一次。执行前后3项源码摘要相同；没有指纹问题中止重开，没有按结果调参。R036的完整池/口径、受限台账读取器和21项冻结输入全部沿用，台账只解码2024/25记录头匹配行，54条/37条有日期和选择摘要不变。

| 核对内容 | 主路径 | 第二路径与实际结果 |
|---|---|---|
| 第0级/全市场总分与分项 | 冻结measured_record、match_score/v4 | r035_values逐笔向量现金/股数差分、独立capture，再由r036_check自写公式算分；36账户逐分项一致 |
| 年度收益、段内外损益 | 逐日标记及冻结attribution | 同36账户自行差分重算年度，段内外金额与年度贡献一致 |
| 吃到段数 | 冻结funnel/layers | 36×28=1008个逐段capture另写公式一致，非只比较合计 |
| D25/H4段外a–e/other拆账 | 日迭代现金流剥离费用，再互斥分组 | r037_check accounting从执行事件数组独立构造gross现金与持股、另算费用/借券，63条交易年分类明细金额/平均R/笔数一致 |
| 费用/融资 | 实际费用与年权益残差；逐日融资另核 | 第二路径逐事件费率、前日股数×收盘价借券与账户差分；外部另自行重建融资及全部现金曲线 |
| D25默认重放 | 新evaluator，新增信号字段为空 | 三档×两级6账户逐字段等于R036；新增布尔面板透传没有改变默认执行 |
| 真实截断 | 候选完整执行 | 5候选×2截断日×0/2两级=20次真实撮合/权益；物理去掉未来行情/管理数组、重建订单与信号，事件和权益前缀相同 |
| 空头与口径 | 候选仅改多头离场 | 36账户管理字典、risk/risk_scale、借券、空头分批/期限、winner_margin等与同档R036 D25一致；空头金额仍随账户权益变化 |

独立值存independent_values.json，段外明细核对存independent_accounting.json，实际截断存prefix_checks.json。新test_r037_strength同时检查新增信号真实前缀，以及信号经evaluator进入真实wf05撮合后按指定收盘价全卖或卖15%；合成价格只在单元测试，研究账户仅真实冻结日K。

## 另一位Codex的工作树外复核

独立代理先封存A阶段口径及摘要，再读取本轮源码与结果，所有写入仅在/root/replication-jobs/r037-audit，不改主树或index。A文档SHA256为78d0ce39bdcd4dac41036352ef2197949328e29649278aa836c7830f60f98301；它从R036实际成交和选择期close自行写现金流/capture/v4公式，诊断232项一致，再复核36账户、22929笔、67234条执行记录（含end），1008个capture和所有分数/分项/年度损益一致。

外部TV/L2.8全市场前缀至2025-10-15包含3814条真实成交事件、53次signal_trim及71次signal全卖；信号使用逐列单调队列独立生成，不调用主候选或信号生成器，权益误差0。外部诊断/全部账户算术峰值68.75/126.93MiB，执行372.33MiB。最终报告见[AUDIT_CN.md](/root/replication-jobs/r037-audit/AUDIT_CN.md)。最终审计已设只读，SHA256为5d0cad3ee08cdc9a581eee6d913bb95626f82bae1fefad20aa913bd690b55451。这些是背靠背复算，不冒充独立原始数据G1或新的样本外验证。

## 发现、勘误与保留意见

1. 原先“只做他的票就不应有段外亏损”的前提不成立：同一笔段内获利、峰后回吐是损益发生日划分。D25回吐占两年段外约93%/91%，再买只0/2笔，段前0。a价格损益与f费用严格分开，未双扣费用；other保留无段且没有明确亏损证据的本人交易。
2. d类原始诊断按负R、明确loss/−10%或stopped备注辨认。stopped本身不保证全笔净亏，RIVN仅能确定触发止损，不能据此声称本金净亏；该原笔在基准没有段外损益，故本轮d数字不受影响。AMC/QUBT同日先亏后赚仍合并，不造两笔日内先后。CLSK日期仍window占位，不能冒充精确日。
3. V/TV的AMC/GME新增半段主要含冻结v4全平日卖出均价的计量差：峰日先按既有3R/5R开盘价各卖15%，收盘清余仓，用全天卖出VWAP计capture；D25仍有仓时该日按收盘标记。真实成交无未来函数、权益可复算，但不能据此称新增信号突破日K时点层上限。不改v4，已记backlog。
4. V/TV净少2段实为救3丢5；回吐减少伴随2025段内贡献533%降到313%/301%、总收益366.84%降到243.16%/232.74%。好结果和坏结果都核对，不只突出a改善。C/T/CT也未让第0级总分进步。
5. R036按年行展示全期敞口的问题只在本轮勘误。当前分年重建v5为2.801401/2.728445，H4为1.088713/2.042950，D25为1.196181/1.963795；下单限制不保证收盘≤2.8。退出事件次数表有全期重复列，已就地标明。融资没有单笔初始风险，平均R缺失不造值。
6. 首次报告渲染误取accept_by_score的decision字段，改为实际status字段后重渲染；失败日志保留于work/report.log，最终work/report-final.log退出0。只改报告工具，不重跑或改变候选。预诊断阶段曾修复Python保留字误作关键字的语法错误，正式预登记和候选未受影响。

## 测试与资源

| 测试 | 结果 | 凭据 |
|---|---|---|
| custody | 238项通过 | work/custody-tests.log |
| watch指定入口 | 11项unittest及41项函数检查通过 | work/watch-tests.log |
| Martin | 521项，1项既有错误、2跳过；新增2项通过 | work/martin-tests.log |
| trader_replication | 1261项，退出0，33跳过、1预期失败 | work/trader_replication-tests.log |

Martin唯一错误仍是test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate，旧夹具缺behaviour_card_files，与R036相同，没有修无关夹具或将它说成全通过。test_results.json保存实际退出码和耗时。通用测试内的G1失败提示来自临时目录单元夹具，不是运行本轮独立G1。

单票绑定补证见[CONSTRAINTS_CN.md](CONSTRAINTS_CN.md)：H4/D25两个实际完整账户重放逐字段复现；D25确认/加仓24/45次受30%单票费用修正上限绑定，但没有总敞口绑定，30%已经在本人原话上端。不能把它当成应放宽至30%以上的低上限；本轮没有据此临时增加候选。调用记录存constraint_checks.json，RSS716.35MiB。

全部研究进程单线程、单数值进程，systemd scope MemoryMax=850M/MemorySwapMax=0；主候选RSS766.05MiB，真实前缀794.30MiB，其他峰值见对应JSON。未构造N×N矩阵、没有全量数据无界加载，原始数据不入Git。初始磁盘3.7GiB，收口仍高于2GiB；没有拉新数据、长期采集、删除旧文件、push或PR。首次secret_guard安装器遇到既有hooksPath拒绝覆盖，已核对当前pre-commit确实运行本checkout的secret_guard.py，正常提交通过。

最小复算使用项目.venv，OPENBLAS_NUM_THREADS=1、OMP_NUM_THREADS=1、MKL_NUM_THREADS=1、PYTHONDONTWRITEBYTECODE=1，并套上述850MiB scope：r037_diagnose → r037_execute → r037_check numbers/accounting/prefixes/constraints → r037_report。执行账户和日志留本地work，预登记、源码、派生汇总与报告提交；不复写R036或旧轮。tests启用RFLOW_SELECTION_ONLY和selection_only/sitecustomize阻止完整期及真实留出输入，跳过不算通过。
