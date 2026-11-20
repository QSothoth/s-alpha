# E2E19 复算

从工作树根目录运行。既有输出先归档到其他目录。回放拒绝覆盖原账户文件。

```bash
e2e19_round=studies/martin_luk/flow/rounds/E2E19
e2e19_module=studies.martin_luk.flow.rounds.E2E19
e2e19_out=/root/replication-jobs/e2e19
install -d -m 700 "$e2e19_out"
cp "$e2e19_round/PREREG_CN.md" "$e2e19_out/"
bash "$e2e19_round/limited.sh" -m "$e2e19_module.preflight"
bash "$e2e19_round/limited.sh" -m "$e2e19_module.run"
bash "$e2e19_round/limited.sh" -m "$e2e19_module.report"
```

预检记录在 `preflight.json`。账户、日净值和逐笔成交见 `accounts.jsonl`、`ledgers.jsonl.gz`。匹配合同见 `comparisons.jsonl`，输入输出校验见 `manifest.json`。最后一步从账本重新核对并生成 [报告](/root/replication-jobs/e2e19/REPORT_CN.md)、[逐笔自审](/root/replication-jobs/e2e19/SELF_REVIEW_CN.md) 与 `verification.json`。

运行按选择期锁定，不使用网络，使用 CPU 1、80% CPU 配额、850 MiB 内存配额、无交换及单进程。参考账户从 E2E8 和 E2E9 归档重用；E2E13 的两档 K-pre 种子 0 逐笔复现。
