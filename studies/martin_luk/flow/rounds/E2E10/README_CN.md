# E2E10 复算

从工作树根目录运行。输入为 E2E9 封存的 E8-c 队列与账户、E2E8 的冻结输入，以及选股缓存中截至 2025-12-31 的日 K。保留已有本机产物时，复算前将它们移到另一目录。只核验已有产物时执行最后一条命令。

```bash
e2e10_out=/root/replication-jobs/e2e10
e2e10_round=studies/martin_luk/flow/rounds/E2E10
e2e10_module=studies.martin_luk.flow.rounds.E2E10
install -d -m 700 "$e2e10_out"
cp "$e2e10_round/PREREG_CN.md" "$e2e10_out/"
e2e10_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E LC_ALL=C.UTF-8 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B "$@"
}
e2e10_run -m unittest "$e2e10_module.test_queue"
e2e10_run -m "$e2e10_module.preflight"
e2e10_run -m "$e2e10_module.run"
e2e10_run -m "$e2e10_module.report"
```

- `preflight.json` 固定三种排序的门禁读数、偏好中心与样本数。`preflight-segments.csv` 保存逐段逐种子命中。
- `run` 读取门禁结果。仅为入围取值生成账户、账本及拒单明细。本轮门禁列表为空，`manifest.json` 记录候选账户数为 0。
- `verification.json` 记录逐门禁行、封存账户及种子 0 合同参考的核对计数。`report` 同时写出工作树与本机报告。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [本机产物](/root/replication-jobs/e2e10/)
