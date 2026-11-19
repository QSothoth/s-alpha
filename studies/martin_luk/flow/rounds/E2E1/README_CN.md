# E2E1 复算

本轮使用 2024–25 冻结日 K、KN4 和 TS1 的 G1 账本、CY1 的跨年 G1、AD1 恢复的 PF1 分数。执行层复用共享账户，E2E1 的收盘管理适配在本目录内。G1 的旧成交路径由原归档提供。复算从本工作树根目录启动。

```bash
e2e_module=studies.martin_luk.flow.rounds.E2E1
e2e_run() {
  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
    -p MemoryMax=850M -p MemorySwapMax=0 --working-directory="$PWD" \
    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \
    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 "$PWD/.venv/bin/python" -B "$@"
}
e2e_run -m "$e2e_module.diagnose"
e2e_run -m "$e2e_module.run"
e2e_run -m "$e2e_module.report"
e2e_run -m "$e2e_module.self_review"
e2e_run -m unittest "$e2e_module.test_timing"
```

输出目录为 `/root/replication-jobs/e2e1/`。复跑前归档该目录内本轮已有产物，`run` 对已有逐笔账户文件会停止。只重建报告时直接运行 `report` 和 `self_review`。

- `diagnosis.json` 含 28 个公开段锚、G1 实际长仓和单笔次开回放。
- `accounts.jsonl` 含冻结 v4、合同配对、逐年硬线所用原值。 `ledgers.jsonl.gz` 含成交和逐日净值，并保留 E-a 种子 0 的订单及收盘管理轨迹。
- `manifest.json` 含预登记与输入指纹、掩码、观察池和每日触发数。原始回测产物保留在本机研究目录。

[预登记](PREREG_CN.md) · [报告](REPORT_CN.md) · [四段与六笔逐日自审](SELF_REVIEW_CN.md)

112 个账户的参数指纹、掩码、逐笔账摘要和两份报告已复核。Custody、看板、Martin 研究、交易员复刻通用测试和本轮时点测试均运行通过，保留仓库原有跳过项与预期失败项。原始日志保留在本地输出目录。[回放日志](/root/replication-jobs/e2e1/replay.log) · [档案复核](/root/replication-jobs/e2e1/publish-verify.log)
