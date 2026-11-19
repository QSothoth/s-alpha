# E2E6 复算

用 2024–25 冻结缓存、R-idx 账户、E2E4 漏斗、PF0 板块 ETF 和 AUD6 排序参考执行。先把本机输出目录内的旧产物归档，再从工作树根目录运行。

```bash
e2e6_out=/root/replication-jobs/e2e6
e2e6_module=studies.martin_luk.flow.rounds.E2E6
install -d -m 700 "$e2e6_out"
cp studies/martin_luk/flow/rounds/E2E6/PREREG_CN.md "$e2e6_out/"
e2e6_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
    /opt/opend-us-options/.venv/bin/python -B "$@"
}
e2e6_run -m unittest "$e2e6_module.test_pool"
e2e6_run -m "$e2e6_module.run"
e2e6_run -m "$e2e6_module.report"
```

- `pool.json` 保存 28 段前夜样本、分位边界及逐日观察池和信号计数。
- `accounts.jsonl` 保存分数、硬线、LK1、神似指标、逐账户分年漏斗及比较合同。
- `ledgers.jsonl.gz` 保存原始成交与每日权益。报告生成器逐条复核成交和权益哈希。
- `segments.csv` 保存全池逐段逐种子结果及中点前信号日期。
- `manifest.json` 和 `verification.json` 保存输入与输出指纹、覆盖检查及资源记录。

Custody、看板和本轮时点测试通过。首次通用验证未带 `RFLOW_SELECTION_ONLY=1`，在旧的全期指标测试开始后停止，随后加上选择期限制重跑 Martin 与复刻通用测试。Martin 初次验证复现了既有缓存指纹错误，C062 与 WF05_J3 归档记录的 `funnel.py` 和 `system.py` 指纹均与本轮开始前的 HEAD 不一致。 [首轮日志](/root/replication-jobs/e2e6/test-martin-luk-initial.log) · [重跑状态](/root/replication-jobs/e2e6/test-status.log) · [缓存基线检查](/root/replication-jobs/e2e6/test-cache-baseline.log)

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [本机完整产物](/root/replication-jobs/e2e6/)
