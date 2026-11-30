# 选择期实验台

实验台使用固定的 2023 年暖机和 2024–2025 年选择期输入。台账只用选择期加载器。禁止对台账或数据目录执行宽范围 grep、rg、cat，也不要打开完整 `trades.csv`。指数 CSV 由无缓冲读取器在 2025-12-31 截止。

## 启动

在仓库根目录运行。任务包装器使用 CPU 1、80% CPU 配额、850 MiB 内存、零 swap 和单任务限制。默认关闭 Paseo 通知。它记录退出状态与 cgroup 峰值，服务输出可按结果中的 unit 从 journal 查询。

```bash
job=/root/replication-jobs/bin/run-job.sh
out=/root/replication-jobs/infra-v1
"$job" --out "$out" -- "$PWD/.venv/bin/python" -m studies.martin_luk.flow.lab verify-parity --out "$out"
```

`cache-l1` 校验现有特征缓存，或在指定的新目录重建。 `cache-l2` 重建或校验 21 张打分矩阵。两级缓存均为只读文件。PF1 正向矩阵保留用于完整 AD1 核验的两个年份，回放只执行对应折的评估年。

## 规格示例

快轨三种子先核对拟合与执行，完整轨十一种子按同样配置封存。每份规格最多五个候选。已缓存模型沿用固定列和系数。新增拟合使用新模型名，显式给 `columns`，另带三个阶段列。

```json
{
  "name": "proof-study",
  "reference": "baseline",
  "leverages": ["L2.8", "L1"],
  "fast_seeds": [0, 1, 2],
  "full_seeds": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
  "candidates": [
    {
      "name": "baseline",
      "model": "PF1",
      "fold": "pooled"
    },
    {
      "name": "entry-proof",
      "model": "PF1",
      "gate": {"mode": "R-idx"},
      "universe": {"liquidity_floor": 0},
      "ranker": {"mode": "score"},
      "queue": {
        "mode": "funded_prefix",
        "trial_weight": 0.15,
        "open_then_intraday": true
      },
      "manager": {
        "weak_close": "C-50",
        "proof_targets": [0.25],
        "allow_entry_day_proof": true,
        "freeze_proof_stop": true
      }
    }
  ]
}
```

```bash
"$job" --out "$out" -- "$PWD/.venv/bin/python" -m studies.martin_luk.flow.lab run --out "$out" --spec spec.json --track fast
"$job" --out "$out" -- "$PWD/.venv/bin/python" -m studies.martin_luk.flow.lab run --out "$out" --spec spec.json --track full
```

`fit`、`replay` 和 `report` 可分别执行。回放输出 `experiment.json`、`REPORT_CN.md` 和 `SELF_REVIEW_CN.md`。合同配对保存 `kind`、`reasons`、原值和适用的差值。固定归档的股票池带事后成分，合同将其标为诊断。

`test --tier fast` 用 lab 包装器运行。全仓 `test --tier full` 用 `--mode codex`，顺序启动六套子进程并分别安装选择期守卫。读真实混合数据的历史用例按选择期守卫跳过，报告保留用例名。

`verify-parity` 核对全部 104 个硬验收账户与 30 个有历史归档的扩展账户（另 6 个 SL2 预检止步 `8/28` 无历史档项标为 `not_applicable` 并留存指纹）。任意可比账户出现差异或时点验证失败都会使命令退出非零。AUD7 reconciled 用独立归档的原始账本科目和运算顺序计算摘要。

注：`lab/` 内部零 `exec` / `eval` / `getsource` / `patch`；`replay.py` 复用既有 `js_harness.manifest` 计算代码指纹时，外部函数内部仅只读调用 `inspect.getsource` 算哈希，不涉及任何动态执行。
