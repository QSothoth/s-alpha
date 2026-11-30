# E2E17 复算

从研究工作树根目录执行。前置门禁读取 E8-c 封存原账，检查其指纹后才运行候选。另需已有的冻结 2023–25 行情、E8-c 继承的指数行情和 PF1。复算前另存已有结果。回放遇到同名现有产物会停止。

```bash
e2e17_out=/root/replication-jobs/e2e17
e2e17_module=studies.martin_luk.flow.rounds.E2E17
install -d -m 700 "$e2e17_out"
install -m 644 studies/martin_luk/flow/rounds/E2E17/PREREG_CN.md "$e2e17_out/"
e2e17() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E LC_ALL=C.UTF-8 -E RFLOW_SELECTION_ONLY=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 "$PWD/.venv/bin/python" -B "$@"
}
e2e17 -m unittest "$e2e17_module.test_policy"
e2e17 -m "$e2e17_module.run"
e2e17 -m "$e2e17_module.report"
```

`preflight.json` 保存逐段供单及冻结原账压力。逐账户分项、LK1、硬线和合同对照在 `accounts.jsonl`。压缩账本记录逐笔执行和每日净值。报告程序校验输入输出指纹，再复算 LK1 和合同配对，将同一报告写入两处。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [本机产物](/root/replication-jobs/e2e17/)
