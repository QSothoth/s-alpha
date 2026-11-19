# E2E11 复算

在工作树根目录运行。已有封存结果时可以直接运行最后一条命令验证账本并重新生成两份报告。完整复算前把已有结果移至备份目录并创建空的 `/root/replication-jobs/e2e11/`，以便独立保留两次结果。

```bash
e2e11_dir=/root/replication-jobs/e2e11
e2e11_round=studies/martin_luk/flow/rounds/E2E11
e2e11_module=studies.martin_luk.flow.rounds.E2E11
install -d -m 700 "$e2e11_dir"
e2e11_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E LC_ALL=C.UTF-8 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B "$@"
}
e2e11_run -m "$e2e11_module.measure"
cp "$e2e11_round/PREREG_CN.md" "$e2e11_dir/"
e2e11_run -m "$e2e11_module.run"
e2e11_run -m "$e2e11_module.report"
```

- `measurement.json` 保存冻结 E8-c 分组期望、逐账户亏损拆解、28 段保护与挂单门禁。
- `losses.csv.gz` 保存用于拆解的已平仓亏损单和固定原交易的保护估算。
- `accounts.jsonl` 和 `ledgers.jsonl.gz` 保存过门禁的候选及跨年排序对照。每组记录绑定日 K、股日掩码、费用、排序和成交时点。
- `manifest.json` 固定输入、输出哈希与回放规格。 `verification.json` 保存账本、资金和比较核验。
- 预登记与报告在本目录有同文副本。回放凭据和验证日志保存在本机轮次目录。

[报告](REPORT_CN.md) · [预登记](PREREG_CN.md) · [本机产物](/root/replication-jobs/e2e11/)
