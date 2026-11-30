# E2E7 复算

从工作树根目录运行，使用 2023–25 冻结选择缓存、E2E2／E2E6 账户及 AUD6 代码序复核。已有产物可直接执行最后一条命令复核和生成报告。若要从头重跑，先在本机另存旧产物。

```bash
e2e7_out=/root/replication-jobs/e2e7
e2e7_module=studies.martin_luk.flow.rounds.E2E7
install -d -m 700 "$e2e7_out"
cp studies/martin_luk/flow/rounds/E2E7/PREREG_CN.md "$e2e7_out/"
e2e7_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B "$@"
}
e2e7_run -m unittest "$e2e7_module.test_pool"
e2e7_run -m "$e2e7_module.run" --preflight-only
e2e7_run -m "$e2e7_module.run"
e2e7_run -m "$e2e7_module.report"
```

- `preflight.json` 保存首半段覆盖、门禁处置、偏好中心和逐日池与信号计数。账户入口复算门禁并核对已封存读数。
- `accounts.jsonl` 保存新账户指标和比较合同。L0 和对照账本从 E2E6 复核，主跑 R-idx 再对 E2E2 账本指纹。
- `ledgers.jsonl.gz` 保存新增账户的逐笔及净值，`segments.csv` 保存逐段逐种子漏斗。
- `manifest.json` 和 `verification.json` 保存输入输出指纹、资源峰值、配对和逐笔核验计数。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [本机产物](/root/replication-jobs/e2e7/)
