# 复算 VR1

在工作树根目录运行。先归档已有 VR1 产物，回放拒绝覆盖封存结果。复用 `/root/replication-jobs/` 下 E2E19、E2E20 与 E2E21 的选择期档案。运行单进程，固定 CPU 1、80% CPU 配额、850 MiB 内存和无交换。

```bash
(
    set -e
    rounds=studies/martin_luk/flow/rounds
    module=studies.martin_luk.flow.rounds
    out=/root/replication-jobs/vr1
    guard="$PWD/studies/trader_replication/tests/selection_only"
    install -d -m 700 "$out"
    cp "$rounds/VR1/PREREG_CN.md" "$out/"
    bash "$rounds/E2E19/limited.sh" -m "$module.VR1.run" > "$out/run.log" 2>&1

    for suite in "$module.VR1.test_vr1" "$module.E2E21.test_trail" custody/tests \
        watch.test_watch studies/martin_luk/tests studies/trader_replication/tests; do
        log="${suite%/tests}"
        log="${log##*/}"
        log="${log##*.}"
        systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \
            -p MemoryMax=850M -p MemorySwapMax=0 -p TasksMax=1 --working-directory="$PWD" \
            -E RFLOW_SELECTION_ONLY=1 -E LC_ALL=C.UTF-8 -E PYTHONPATH="$guard:$PWD" \
            -E OPENBLAS_NUM_THREADS=1 -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 \
            /opt/opend-us-options/.venv/bin/python -B \
            -m "$module.E2E21.run_tests" "$suite" > "$out/test-$log.log" 2>&1
    done

    bash "$rounds/E2E19/limited.sh" -m "$module.VR1.report" > "$out/report.log" 2>&1
)
```

测试需要在 `systemd-run` 中传入 `PYTHONPATH`。E2E21 的测试入口启用选择期守卫并跳过依赖额外进程或线程的用例。

产物包括 `REPORT_CN.md`、`SELF_REVIEW_CN.md`、逐种子合同记录、账户、压缩逐笔账本和校验清单。第一张表复用 LK1。配对按两年度覆盖分和 v4 判定，差值是同池选择期诊断。
