# 匹配度 v4 改码后的 v5 选择期对账

2026-11-12 使用 R020 已固定的选择期输入和 v5 冻结规则重放当前基准，未运行候选或读取留出账户。`reconcile_v4.py` 将结果分别与 R020 的 `selection-account-M2.json` 完整账户及 `overview-account-v5.json` 保存的字段投影比较；原始记录和净值均未修改。

| 对账对象 | 比较字段 | 数值字段 | 最大绝对差 | 结果 |
|---|---:|---:|---:|---|
| R020 完整选择期账户 | 91,398 | 27,376 | 0 | 一致 |
| 全景页保存的账户字段 | 66,122 | 12,966 | 0 | 一致 |

全景账户有意只保存部分成交字段；完整成交身份、全部成交和逐日净值以 R020 账户为准。比较使用既有 `1e-6` 对账函数，本次差异为零。

复现：`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.reconcile_v4`。需要本机已保存的 R020 选择期输入与账户；不获取新数据。
