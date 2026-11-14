# R032 验证记录

## 第1段

项目虚拟环境运行 `python -B -m studies.martin_luk.flow.r032_loss`，随后运行 `r032_render`。研究进程由systemd约束MemoryMax=850M、CPUQuota=60%，OPENBLAS_NUM_THREADS=1、OMP_NUM_THREADS=1；耗时50秒，峰值RSS462.73MiB。日志为`/tmp/r032-diagnosis.log`。

H4/v5完整选择期账户与历史账户逐字段一致；1179/765笔多头逐笔FIFO现金流及五项R对账通过，汇总987/584笔亏损多头；H4段外c组961笔身份及净R与R031诊断逐笔一致。21项冻结输入摘要前后不变。没有候选、独立G1、新数据或2026读取。

归因单测2项通过，验证加仓后硬线与跳空不重复归因，以及收盘止损/费用与初始1R对账。custody238通过，watch41通过，日志分别为`/tmp/r032-stage1-tests.log`、`/tmp/r032-stage1-custody.log`、`/tmp/r032-stage1-watch.log`。报告包含按入场年和止损路径分组、每次加仓距管理线与最终成交价、加仓倍数及费用。

首次运行安装器因已有绝对core.hooksPath拒绝覆盖；核对现有pre-commit使用git rev-parse定位本checkout后执行secret_guard.py，沿用现有检查，不绕过钩子。接手五个rflow命令均已执行，当前完整版本仍v5、状态CHECKPOINT。

## 第2段

待按本段预登记完成后追加。
