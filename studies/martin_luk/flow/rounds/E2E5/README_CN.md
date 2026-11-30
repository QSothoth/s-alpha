# E2E5 复算

E2E5 使用 E2E2 冻结的 R-idx，按 [预登记](PREREG_CN.md) 先量信号，再回放对照和三组高位离场取值。使用新目录保存复算产物。从 gap-review 工作树根目录运行。

```bash
(
set -e
e2e5_out="$(mktemp -d /root/replication-jobs/e2e5/replay.XXXXXX)"
cp studies/martin_luk/flow/rounds/E2E5/PREREG_CN.md "$e2e5_out/"
for e2e5_step in measure run report; do
  systemd-run --wait --pipe --collect --working-directory="$PWD" \
    -p AllowedCPUs=1 -p CPUQuota=80% -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -B \
    -m "studies.martin_luk.flow.rounds.E2E5.$e2e5_step" --out "$e2e5_out"
done
)
```

回放读取本机 E2E2 账本、固定面板、指数和前夜偏好文件。报告的独立对账还读取 E2E4 的 `attribution-trades-2025.csv` 和 `segments-by-seed.csv`。每步只用一个 Python 进程，CPU 1 配额 80%，内存上限 850 MiB，禁用交换。

`signals-by-segment.csv` 保存触发次数和最早信号价差。`accounts.jsonl` 和 `ledgers.jsonl.gz` 分别保存逐账户指标和逐笔账。`signal-manifest.json` 与 `manifest.json` 固定源数据和代码。`verification.json` 保存复核计数。

[报告](REPORT_CN.md) · [本机产物](/root/replication-jobs/e2e5/)
