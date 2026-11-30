# E2E13 复算

在工作树根目录执行。完整复算前先将现有本机输出目录备份并创建空目录，保留封存前轮输入。重建报告只需最后一个阶段及原产物目录。

```bash
e2e13_round=studies/martin_luk/flow/rounds/E2E13
e2e13_dir=/root/replication-jobs/e2e13
install -d -m 700 "$e2e13_dir"
cp "$e2e13_round/PREREG_CN.md" "$e2e13_dir/"

e2e13_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E LC_ALL=C.UTF-8 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B -m "studies.martin_luk.flow.rounds.E2E13.$1"
}

e2e13_run preflight
e2e13_run run
e2e13_run report
```

- `preflight.json` 保存 28 段逐股日原条件值、放宽阈值、各组供单门禁和市场日统计。`public-days.csv` 可逐日筛选挡项。
- `accounts.jsonl` 含回放账户及合同配对，`ledgers.jsonl.gz` 保存逐笔与净值。L0 的日期提示会绕过 A 门槛，报告使用封存底座账户并在主跑种子 0 中存入合同结果。
- `manifest.json` 含输入和输出指纹，`verification.json` 含核验统计。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [本机产物](/root/replication-jobs/e2e13/)
