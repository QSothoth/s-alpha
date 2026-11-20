# 复算 E2E21

从工作树根目录运行。先归档旧输出。预检与回放拒绝覆盖封存结果。CPU 固定为 1，配额 80%，内存上限 850 MiB，无交换，单进程。

```bash
e21_round=studies/martin_luk/flow/rounds/E2E21
e21_module=studies.martin_luk.flow.rounds.E2E21
e21_out=/root/replication-jobs/e2e21
e21_runner=studies/martin_luk/flow/rounds/E2E19/limited.sh
install -d -m 700 "$e21_out"
cp "$e21_round/PREREG_CN.md" "$e21_out/"
for e21_step in preflight run report; do
    bash "$e21_runner" -m "$e21_module.$e21_step" || break
done
```

预检读 E2E19 的 K-pre 原文账本。回放逐笔对账 E2E19 与 AUD7 的两档种子 0，再执行半段门禁。输出含账户、压缩账本、合同读数、运行清单、主报告和五笔逐日自审。研究期到 2025-12-31。

测试使用选择期守卫。与单任务不兼容的外部进程和线程用例显示为跳过。

```bash
e21_guard="$PWD/studies/trader_replication/tests/selection_only"
for e21_suite in "$e21_module.test_trail" custody/tests watch.test_watch studies/martin_luk/tests studies/trader_replication/tests; do
    systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
        -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
        -E RFLOW_SELECTION_ONLY=1 -E LC_ALL=C.UTF-8 -E PYTHONPATH="$e21_guard:$PWD" \
        -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
        /opt/opend-us-options/.venv/bin/python -B -m "$e21_module.run_tests" "$e21_suite" || break
done
```
