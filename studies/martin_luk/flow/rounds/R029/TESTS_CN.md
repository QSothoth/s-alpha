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
