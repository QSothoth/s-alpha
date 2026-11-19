# E2E3 复算

复算读 E2E2 冻结的 R-idx 账户和逐笔账，复原长仓的开盘与收盘路径，再按 [预登记](PREREG_CN.md) 重放三个空头预算。原始行情与逐笔结果保存在本机。

从 gap-review 工作树根目录运行。使用新目录保留原运行凭据。

```bash
(
set -e
e2e3_replay="$(mktemp -d /root/replication-jobs/e2e3/replay.XXXXXX)"
e2e3_module=studies.martin_luk.flow.rounds.E2E3
cp studies/martin_luk/flow/rounds/E2E3/PREREG_CN.md "$e2e3_replay/"
for e2e3_step in run report; do
  systemd-run --wait --pipe --collect --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B -m "$e2e3_module.$e2e3_step" --out "$e2e3_replay"
done
)
```

`accounts.jsonl` 保存 104 个账户及同种子合同配对。`ledgers.jsonl.gz` 保存成交、净值与预算读数。`manifest.json` 保存冻结输入和代码指纹。`verification.json` 保存独立逐笔复核的计数与权益误差。

[报告](REPORT_CN.md) · [本机完整产物](/root/replication-jobs/e2e3/)
