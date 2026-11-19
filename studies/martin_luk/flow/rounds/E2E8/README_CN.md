# E2E8 复算

从工作树根目录运行。研究输入为 E2E7 C1、E2E6 R-idx、E2E5 T-D 的封存账本及 2023–25 冻结缓存。重跑前先把本机现有产物保存在另一目录。只复核已出账的结果时，执行最后一条命令。

```bash
e2e8_out=/root/replication-jobs/e2e8
e2e8_module=studies.martin_luk.flow.rounds.E2E8
install -d -m 700 "$e2e8_out"
cp studies/martin_luk/flow/rounds/E2E8/{PREREG_CN.md,README_CN.md} "$e2e8_out/"
e2e8_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E PYTHONUTF8=1 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B "$@"
}
e2e8_run -m unittest "$e2e8_module.test_policy"
e2e8_run -m "$e2e8_module.measure"
e2e8_run -m "$e2e8_module.run"
e2e8_run -m "$e2e8_module.report"
```

- `signals-by-segment.csv` 保存逐段逐种子的峰前、峰日及峰后信号。 `preflight.json` 保存门禁、原阈值与缩放阈值下的有效账户日和文件指纹。
- `accounts.jsonl` 保存新账户和合同配对。 `controls.jsonl` 保存封存对照，种子 0 另逐笔复放核验。 `ledgers.jsonl.gz` 逐行保存新账户的成交与净值。
- `manifest.json` 固定输入及输出哈希。 `verification.json` 保存逐笔、合同和历史复现计数。报告模块同时写本目录与本机产物目录。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [本机产物](/root/replication-jobs/e2e8/)
