# R035 诊断核对

独立路径复算两套先知上限、N三档v4总分/分项/capture/段内外损益，以及U三档全部来源笔数、胜率、净R、名额天数和资金天数，均一致；详见independent_values.json。独立来源集合来自原账户全部attempt，与第一路径重建入场book完全一致；现金累计差分及capture/v4公式为另一实现。

custody 238项通过（61.776秒），git diff --check通过。未运行新策略候选、独立G1或2026数据。21项选择期文件摘要一致；诊断峰值517.14MiB，独立复核407.75MiB；均单进程单线程、850MiB限制。密钥安装器检测已有hooksPath未覆盖，已核对现有pre-commit调用本checkout的secret_guard.py，继续使用原保护。

预登记与诊断工具修正边界见PLAN_CN.md；不回改R033/R034。复算需要本机保留的work账户；work文件与日K不进本次提交。
