# 复算 E2E20

从工作树根目录运行。将已有的 E2E20 结果移到另一目录后再复算。前三步拒绝覆盖已有输出。

```bash
round=studies/martin_luk/flow/rounds
out=/root/replication-jobs/e2e20
install -d -m 700 "$out"
cp "$round/E2E20/PREREG_CN.md" "$out/"
for step in measure preflight run report; do
    bash "$round/E2E19/limited.sh" -m "studies.martin_luk.flow.rounds.E2E20.$step" || break
done
```

`measure` 读取 E2E19 封存账本，`preflight` 测公开段的信号时点及段外名额需求。`run` 先核对两档种子 0 的半段数，再按门禁补齐种子。`report` 校验账本和合同，生成主报告及五笔头部交易自审。

运行研究测试时设置 `RFLOW_SELECTION_ONLY=1` 和 `LC_ALL=C.UTF-8`，并将 `studies/trader_replication/tests/selection_only` 加入 `PYTHONPATH`。
