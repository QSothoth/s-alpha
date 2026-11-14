# R031 验证记录

## 第1段

运行：`python -B -m studies.martin_luk.flow.r031_diagnose`，随后 `python -B -m studies.martin_luk.flow.r031_render`。均用项目虚拟环境、单进程、BLAS单线程、systemd MemoryMax=850M和CPUQuota=60%。来源摘要、完整分布、分组及检查在diagnosis.json与stage1_verification.json；仅输出派生诊断，不提交原始行情或大数组。

- 1179笔多头互斥分组完整；138视图全部列出；逐日R与整笔R核对一致。
- 本人有效数、缺失数和分位与原PREF_BANDS逐字段核对，float32误差容限rtol=2e-6、atol=1e-6。曲线每档计数、频率加权均值和有效样本数逐项检查。
- 新分组/缺失/因果同伴3测试及R028时点3测试通过；custody238通过；watch41通过。日志：/tmp/r031-stage1-checks3.log。
- 诊断峰值RSS175.22MiB，期间观察的systemd组内存约595MiB（含文件页缓存），低于850MiB限制；运行前可用内存约2.46GiB、磁盘5.1GiB。2026行情和留出台账未读，无新数据、候选账户或G1。

启动systemd最初缺WorkingDirectory、默认编码latin-1，分别在/tmp/r031-start.log、start2.log保留失败；补工作目录和PYTHONUTF8=1后五个接手命令成功（start3.log）。报告验证最初在测试专用selection_only保护器下对整份台账做摘要被拒，改为报告使用自己的离线守卫、测试才启用测试保护器；没有放开行情读取。首次分位核对用精确相等导致ETF浮点精度差异失败，改为既有时点测试同级容限后通过，未改变分组、曲线或候选。

安装器因已有绝对core.hooksPath拒绝覆盖，已核对现有pre-commit/pre-push均通过git rev-parse定位当前checkout并调用secret_guard.py，沿用原钩子，无绕过。第2段完整切片检查后补记，不能把既有失败或跳过当通过。
