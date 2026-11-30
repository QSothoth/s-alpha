# E2E9 复算

从工作树根目录运行。复算目录是 `/root/replication-jobs/e2e9/`。重做回放时先将现有产物移到另一个目录。核验已生成的账本时只执行最后一条命令。

```bash
e2e9_out=/root/replication-jobs/e2e9
e2e9_round=studies/martin_luk/flow/rounds/E2E9
e2e9_module=studies.martin_luk.flow.rounds.E2E9
install -d -m 700 "$e2e9_out"
cp "$e2e9_round/PREREG_CN.md" "$e2e9_out/"
e2e9_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E LC_ALL=C.UTF-8 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B "$@"
}
e2e9_run -m "$e2e9_module.run"
e2e9_run -m "$e2e9_module.report"
```

- `accounts.jsonl` 和 `ledgers.jsonl.gz` 保存 48 个账户的实际配置、成交、净值和冻结分数。
- `prior-orders.csv.gz` 保存每个前夜挂单的估计成交及固定窗表现。
- `rejections.csv.gz` 保存实际队列、引擎原因和归因。 `segments.csv` 按公开段、档位和种子保存首半段漏斗。
- `positions.csv.gz` 保存每笔持仓的权重、损益与首次证实和加仓结果。
- `manifest.json` 固定输入及输出哈希。 `verification.json` 保存核对结果。报告模块写入两份内容相同的报告。

[报告](REPORT_CN.md) · [预登记](PREREG_CN.md) · [本机产物](/root/replication-jobs/e2e9/)
