# R031 验证记录

## 第1段

运行：`python -B -m studies.martin_luk.flow.r031_diagnose`，随后 `python -B -m studies.martin_luk.flow.r031_render`。均用项目虚拟环境、单进程、BLAS单线程、systemd MemoryMax=850M和CPUQuota=60%。来源摘要、完整分布、分组及检查在diagnosis.json与stage1_verification.json；仅输出派生诊断，不提交原始行情或大数组。

- 1179笔多头互斥分组完整；138视图全部列出；逐日R与整笔R核对一致。
- 本人有效数、缺失数和分位与原PREF_BANDS逐字段核对，float32误差容限rtol=2e-6、atol=1e-6。曲线每档计数、频率加权均值和有效样本数逐项检查。
- 新分组/缺失/因果同伴3测试及R028时点3测试通过；custody238通过；watch41通过。日志：/tmp/r031-stage1-checks3.log。
- 诊断峰值RSS175.22MiB，期间观察的systemd组内存约595MiB（含文件页缓存），低于850MiB限制；运行前可用内存约2.46GiB、磁盘5.1GiB。2026行情和留出台账未读，无新数据、候选账户或G1。

启动systemd最初缺WorkingDirectory、默认编码latin-1，分别在/tmp/r031-start.log、start2.log保留失败；补工作目录和PYTHONUTF8=1后五个接手命令成功（start3.log）。报告验证最初在测试专用selection_only保护器下对整份台账做摘要被拒，改为报告使用自己的离线守卫、测试才启用测试保护器；没有放开行情读取。首次分位核对用精确相等导致ETF浮点精度差异失败，改为既有时点测试同级容限后通过，未改变分组、曲线或候选。

安装器因已有绝对core.hooksPath拒绝覆盖，已核对现有pre-commit/pre-push均通过git rev-parse定位当前checkout并调用secret_guard.py，沿用原钩子，无绕过。第2段完整切片检查后补记，不能把既有失败或跳过当通过。

## 第2段（正式流程R030）

第1段4277035提交后冻结D1/D2/C1/DC四候选，原生流程完成12个逐叶消融，全部记账为branch。`result.json`的selected为null、g1为空、holdout为null；无转正、无独立G1、无2026回放，已按任务手动停在检查点。自动轮号从R029接续为R030；R030_SCALE仍为上一任务的历史只读诊断目录。

| 检查 | 实际结果 | 凭据 |
|---|---|---|
| 旧名单与完整基准 | R028四套名单全部一致；完整v5/H4验收档逐笔/净值一致 | preflight.json、/tmp/r031-preflight.log |
| 新增原始特征 | drawdown20_adr与close_pos逐日核对全部2581616个股票日，与PREF_BANDS一致 | preflight.json |
| 选择期输入 | 21项SHA256未变；原L似然生成代码与特征文件摘要不变，硬链接只读复用 | preflight.json、independent_checks.json、正式轮输入事件 |
| 新名单与执行 | 四候选全部名单重建，2024-09-30及2025-09-30共8前缀的名单/成交/净值一致 | independent_checks.json、/tmp/r031-verify.log |
| 年度、覆盖与损益 | 三档年度计分输入重算，所有账户共同28段，双口径段内外及R对账 | R030/evidence.json、outside.json、report_checks.json |
| 原生核对与记账 | verify通过；四候选+12消融均branch，完整版本v5 | flow/events.jsonl、R030/result.json |
| 新及相关测试 | 15项通过，含分组/缺失/同伴、偏好得分/硬筛/时点、原似然及配置边界 | /tmp/r031-final-timing.log |
| custody | 238项通过 | /tmp/r031-final-custody.log |
| watch | 内嵌11单测及主runner41项通过 | /tmp/r031-final-watch.log |
| Martin全切片 | 502项：499通过、1项既有错误、2跳过 | /tmp/r031-final-martin.log |
| 通用复刻 | 1261项退出0，33跳过、1预期失败 | /tmp/r031-final-trader.log |

机器可读测试摘要在tests.json。Martin错误仍是test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate：旧临时画像缺behaviour_card_files，profile.load抛KeyError；与R030_SCALE/TESTS_CN.md已经登记的错误一致，不是新增失败，不称全绿。通用测试中打印的“独立G1失败”来自/tmp下的测试夹具，不是本轮策略运行独立G1。选择期测试启用RFLOW_SELECTION_ONLY及selection_only/sitecustomize，保护器造成的跳过不当通过。

8个前缀使用已审计缓存特征和行情的日期切片，固定拟合常数后重算选股及执行；没有独立重建原始数据G1，不证明后续公司行动不会改变历史复权，也不把2024反向拟合称可部署。两个新增字段与原审计全量对齐，旧指标已有R028/PREF_BANDS真实前缀核对；本轮没有用2026填缺口。

资源：preflight峰值462.83MiB，三档报告544.31MiB，8前缀核对580.57MiB，研究/测试单进程、BLAS单线程，systemd MemoryMax=850M、CPUQuota=60%；磁盘始终高于2GiB停止线。没有新数据、大矩阵、后台采集或既有文件删除。

执行勘误：首次plan因WHY缺少字面“差别”标题在登记前被拒，补标题，候选/参数不变；首次prereg的混合测试文件导入flow诊断代码被既有隔离守卫拒绝，拆成test_r31_diagnosis.py和只测策略的test_r31_lookalikes.py后全部通过，未放松守卫。首次前缀核对脚本漏截断原picks映射而报IndexError，补prefix['picks']=chosen后8项通过，未改策略或参数；失败日志保留/tmp/r031-prereg.log、prereg2.log、r031-report.log，成功日志为prereg3.log及r031-verify.log。正式轮仅R030一次，没有指纹中止或重开。

报告脚本复用R029已验证的三档测量，只加本任务双口径R和原H4入场保留率；原入场被去掉的R始终标为旧路径描述，不当因果收益。报告生成后补充了R与资金收益区别、百分点单位及收口解释，未重算或改写候选成绩。脚本固定正式R030路径，记账后仍可从本地冻结凭据复算，不依赖存在进行中轮次。

复算入口（项目虚拟环境，需同样内存/线程限制）：

```bash
python -B -m studies.martin_luk.flow.r031_diagnose
python -B -m studies.martin_luk.flow.r031_render
python -B -m studies.martin_luk.flow.r031_verify preflight
python -B -m studies.martin_luk.flow.r031_report evidence
python -B -m studies.martin_luk.flow.r031_report render
python -B -m studies.martin_luk.flow.r031_verify verify
```

这些入口用于在固定代码和输入下核对本轮，不授权自动开新轮或覆盖历史新解释；正式历史以两个阶段的提交和rflow追加事件为准。
