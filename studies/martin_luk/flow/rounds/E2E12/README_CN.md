# E2E12 复算

在工作树根目录运行下列命令。校验已有结果并重建报告时，只运行函数定义和最后一条命令。完整复算前，将现有本机产物目录移至备份位置，保留前轮封存输入。

```bash
e2e12_dir=/root/replication-jobs/e2e12
e2e12_round=studies/martin_luk/flow/rounds/E2E12
e2e12_module=studies.martin_luk.flow.rounds.E2E12

e2e12_run() {
	systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
		-p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
		-E LC_ALL=C.UTF-8 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
		-E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
		/opt/opend-us-options/.venv/bin/python -B -m "$e2e12_module.$1"
}

install -d -m 700 "$e2e12_dir"
cp "$e2e12_round/PREREG_CN.md" "$e2e12_dir/"
e2e12_run preflight
e2e12_run run
e2e12_run report
```

- `preflight.json` 含 28 段的锚定距离、分组分位数、候选首次可入场日和门禁判定。
- `accounts.jsonl` 含 32 个回放账户及合同配对，`ledgers.jsonl.gz` 保存逐笔成交与净值。
- `manifest.json` 含输入和输出摘要。报告命令核验账本、覆盖、每笔期望、合同配对和硬线，写入 `verification.json`。

[报告](REPORT_CN.md) · [预登记](PREREG_CN.md) · [本机产物](/root/replication-jobs/e2e12/)
