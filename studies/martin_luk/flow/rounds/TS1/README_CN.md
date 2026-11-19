# TS1 复算

从本工作树根目录执行。输入是 KN4 的 2024–25 冻结 G1、LK2 的种子 0 诊断账、RT1 现存的 T5 账和已有日 K 缓存。回放校验输入和预登记摘要。正式运行写到 `/root/replication-jobs/ts1/`。需要重复计算时使用新输出目录，已有账本和 JSON 不覆盖。

```bash
ts1_out=/root/replication-jobs/ts1
ts1_module=studies.martin_luk.flow.rounds.TS1
ts1() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 --working-directory="$PWD" \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 "$PWD/.venv/bin/python" -B "$@"
}
ts1 -m "$ts1_module.run" --output "$ts1_out"
ts1 -m "$ts1_module.report" --output "$ts1_out"
ts1 -m "$ts1_module.self_review" --output "$ts1_out"
cp "$ts1_out"/{REPORT_CN.md,SELF_REVIEW_CN.md} studies/martin_luk/flow/rounds/TS1/
ts1 -m unittest "$ts1_module.test_timing"
```

`accounts.jsonl` 有逐账户硬线、冻结 v4、配对及现金复算结果。
账户的 `proof_policy` 是原 G1 加仓定仓和保护配置。有效证实门槛和试仓保护按 `arm` 查 `results.json` 的 `policies`。`ledgers.jsonl.gz` 有成交、每日净值、证实、保护和卖后价格路径。报告用 LK1 的测量与渲染函数生成行为表。完整股日只从压缩账本逐账户读取。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [十笔逐日账](SELF_REVIEW_CN.md)
