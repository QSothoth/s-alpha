# E2E2 复算

诊断只读 E2E1 冻结账本。回放复用 E-a 的信号、偏好、执行、评分和股日掩码。E2E2 在本轮适配层加入每日开仓和毛敞口预算，保留 E2E1 的发布源文件及指纹。

在工作树根目录运行。先把本轮已有 `accounts.jsonl`、`ledgers.jsonl.gz` 和 `manifest.json` 移到归档目录。

```bash
e2e2_out=/root/replication-jobs/e2e2
e2e2_module=studies.martin_luk.flow.rounds.E2E2
mkdir -p "$e2e2_out"
cp studies/martin_luk/flow/rounds/E2E2/PREREG_CN.md "$e2e2_out/"
for e2e2_step in diagnose run report; do
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 --working-directory="$PWD" \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B -m "$e2e2_module.$e2e2_step" || break
done
```

`diagnosis.json` 保留 E-a L2.8 的 11 条 2025 年逐日归因。 `accounts.jsonl` 保存 104 个账户的 v4、硬线、合同配对及公开段覆盖。 `ledgers.jsonl.gz` 保存成交、逐日净值和候选每日闸门取值。 `manifest.json` 保存复算所用的源文件和输入指纹。原始行情及逐笔账留在本机。

两次回放的 104 个账户均逐笔对齐。Custody、看板、Martin 研究、复刻通用和时点测试均通过，保留仓库原有跳过项和预期失败项。[回放复核](/root/replication-jobs/e2e2/repeat-verify.log) · [测试记录](/root/replication-jobs/e2e2/check-status.log)

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [完整产物](/root/replication-jobs/e2e2/)
