# LK2 复算

从 `gap-review` 仓库根目录运行。回放读取 KN4 合并拟合账户、KN2 的 L0 基线、MS2 段票名单和原冻结行情。报告直接调用同工作树 `../LK1/likeness.py` 的测量与渲染函数。各输入和源码的摘要见产物目录的 `manifest.json`，LK1 脚本摘要见 `results.json`。

首次运行前建立产物目录。复算时先另存已有产物。回放和汇总会拒绝覆盖账户、账本或汇总 JSON。按以下命令依次执行，每次仅用一个进程计算。CPU 0 的配额为 40%，内存硬限 700 MiB。

```bash
jobs=/root/replication-jobs/lk2
mkdir -p "$jobs"
lk2() {
  systemd-run --wait --pipe --collect \
    -p AllowedCPUs=0 -p CPUQuota=40% -p MemoryMax=700M -p MemorySwapMax=0 \
    --working-directory="$PWD" -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 \
    -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    "$PWD/.venv/bin/python" -B "$@"
}
lk2 -m studies.martin_luk.flow.rounds.LK2.run
lk2 -m studies.martin_luk.flow.rounds.LK2.report
```

`accounts.jsonl` 含逐种子得分、约束、配对凭据及现金审计。压缩 JSONL 存成交、净值、加仓及拒单记录。最终报告由 `report.py` 对照两份文件的账户和交易指纹后生成。逐种子分项、持仓与拒单摘要在 `results.json`。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md)
