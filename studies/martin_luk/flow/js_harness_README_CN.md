# JS1 快速实验工具

复用现有 JS1 引擎，只读取截至 2025-12-31 的冻结选择段；不访问 2026、不拉行情、不接交易接口。台账首次建缓存仍经 R036 受限入口。所有启动命令必须带 `RFLOW_SELECTION_ONLY=1`。

```bash
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.js_harness --build-cache
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.js_harness --config /tmp/config.json --levels 0,1,2 --years 2024,2025
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.js_harness --batch /tmp/configs.jsonl --workers 2
```

单个配置可以是参数对象，或 `{"id":"trial-1","theta":{"initial_risk":0.0025}}`。省略参数继承 JS1 与行情模块默认值；默认启用 JS1，显式 `enabled:false` 运行冻结底座。未知字段、类型错误、非有限数值和超过 15 只持仓会被拒绝。行情适配需显式设 `regime_enabled:true`；例如 `{"initial_cap":0.05,"target":0.30,"regime_enabled":true}`。数值 tuple 接受 JSON 数组。批文件每个非空行一个配置，不一次装入全部试验。

启用 JS1 时，排序和截断使用前一收盘的排名、分数和行情状态。收盘形态仍按当日 K 线确认，收盘成交记为 `preclose` 近似。多头和空头试仓均以成交后 1.5% 权重为目标，并受剩余资金、单票上限及风险预算限制。报告按实际运行的杠杆和费用生成 manifest，台账指纹取自选择期缓存。

每个配置 stdout 输出一行 JSON，包含各杠杆、各级的 v4 总分及年分项、有效段覆盖、捕获数、段数、年度行为、账户摘要哈希和行情报告。`--leverages L1,L2,L2.8` 可比较杠杆；`--model-fold 2024` 默认固定识别模型训练年，不随 `--years` 自动切换。参数搜索目标仍由 search 维护，v4 这里只作验收。

三状态编号0/1/2依次是弱、中性、强；五状态0/1/2/3/4进一步拆出负向过渡和向上伸展。
`regime_0_daily:-1` 等字段是相对修正，不是把日名额直接设为−1。有效值为共同值乘以
`1 + delta × regime_shrinkage × n/(n+regime_strength)`，n只计模型训练期的大盘状态日数。
例如把 `regime_2_initial_risk` 改为0.5，会在强状态提高首仓风险；`daily`、`open`及确认天数会取整，
`long/short`门禁和EMA切换另有离散阈值。具体生效值、训练样本量见输出的`regime_report.parameters`和`train_counts`。

缓存位于 JS1 的 `work/harness`：pickle 保存对象结构和 dataclass，冻结连续数组以只读 mmap 引用，派生数组压缩存为 npz。相同 ndarray 对象在解包后仍复用同一对象。manifest 记录输入、源码的大小与修改时间、缓存 SHA256；装载前验证文件完整性，拒绝越过选择段结束日的缓存。特征构建代码或输入指纹变化时 CLI 自动重建；执行规则与搜索器修改不重建相同特征，执行清单另封存其完整源码指纹。已有常驻进程不会自动热更新：改源码后重新启动。缓存是本机可信研究产物，不接受外部 pickle。

首次建缓存与冷进程装载含解压、校验和初始化，必须单独计时。`cache_load_seconds` 是该进程这次装载耗时，后续同进程复用趋近零；`replay_seconds` 是引擎回放，`seconds` 包含完整 summary 计算。目标为常驻热缓存全市场不超过 10 秒、0 级不超过 1 秒，不能用热回放成绩宣称冷 CLI 达标。CPU 总量和磁盘仍由运行方统一配额；工具检查剩余磁盘至少 2 GiB、JS1 合计产物少于 300 MB，但不自行实施 CPU 限流。

双 worker 在安装禁止 fork 的数据 guard 前创建；首次建缓存由隔离子进程完成，父进程不装 guard。外部配置在数据 guard 前打开，单配置先解析校验；批处理保持流式，实际计算均在已装 guard 的 worker 内。运行期间不要并发重建同一缓存。

轻量检查不接触真实行情或台账：

```bash
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m unittest studies.martin_luk.tests.test_js_harness
```

真实数据复核会运行底座逐字段对照、重复热回放、v4 分项对照、截断和独立算术检查，需统一 CPU 配额后手动执行：

```bash
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.js_harness_check --repeats 5
```

该复核不重建缓存，要求先备妥缓存。结果写 `harness-checks.json`，profile 单列且排除在速度统计之外；进度走 stderr，最终报告为单行 JSON。热计时包含回放、账户哈希和年度行为，完整 summary 另报，均不包含冷装载。

本轮55% CPU配额下，五次含行情适配、2024–2025全市场完整摘要中位8.011秒（7.412–8.507），
第0级中位0.308秒（0.300–0.575），进程峰值550.3MiB。一次冷进程三级调用内部耗时11.914秒，
其中缓存装载3.705秒；这个内部耗时未包含Python启动。双worker返回两行，与单worker的全部摘要字段一致，
各worker峰值约507.6MiB；这项仅验证并行接口，不声称CPU限额下吞吐翻倍。


本轮前三实际配置已导出到rounds/JS1/configs/，可复制后只改一个参数运行。模型训练折必须显式对应配置来源：

~~~bash
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.js_harness --config studies/martin_luk/flow/rounds/JS1/configs/2024-0179.json --model-fold 2024 --levels 0,1,2 --years 2024,2025
RFLOW_SELECTION_ONLY=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.js_harness --batch studies/martin_luk/flow/rounds/JS1/configs/top3-2024.jsonl --model-fold 2024 --workers 2
~~~

2024来源与2025来源分别放入批文件，避免混用识别模型训练折。新参数实验不自动获得本轮年度验证资格。
