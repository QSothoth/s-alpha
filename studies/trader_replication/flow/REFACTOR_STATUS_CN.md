# trader-replication 重构状态

日期：2026-11-11。工作分支：`study/gap-review-20261030`。

## 停止原因

R1 的 7A 共同验收未通过，已停止后续实现。用当前未修改的 `workflow/config.json`、当前 `pipeline.accept` 和各轮保存的 `accept_inputs.json` 重算，历史上的两个候选判定发生变化：

| 轮次及候选 | 原始记录 | 当前代码与当前配置重算 | 差异 |
|---|---|---|---|
| WF01 / W1E | `branch` | `accepted`，`mode=fidelity` | 保真对数差改善合计 0.3256268455379727，达到配置的 0.1；最差年份的差距变化为 -0.04345280666433582，未超过配置的 0.1。原有常规检查逐项相同。 |
| WF02 / W2A | `branch` | `accepted`，`mode=fidelity` | 保真对数差改善合计 0.35360202888724723，达到配置的 0.1；最差年份的差距变化为 0.04368863838181203，未超过配置的 0.1。原有常规检查逐项相同。 |

证据：

- 原始判定分别见 [WF01 报告](../../martin_luk/workflow/rounds/WF01/REPORT_CN.md)、[WF02 报告](../../martin_luk/workflow/rounds/WF02/REPORT_CN.md)及各轮 `completion.json`；重算输入为同轮 `accept_inputs.json`。
- 当前实现见 [pipeline.py](../pipeline.py) 的 `accept`；当前配置中的两个保真阈值仍均为 0.1，`hard_lines.max_log_return_gap` 仍为 0.3。
- 四轮原记录固定的配置 SHA256 为 `cdb96b8bbc63e8d78e704d70456db923ad1be2d49d200c70e9de83cf944f9d59`，可从 Git 版本 `9112fc3` 取得。该配置没有保真接受字段；当时固定的判定代码 SHA256 为 `069d0a3bb7369be21fbc2beef47137a6d3eff76781e4daeec6b48fee47781be8`。后续提交 `eb0a348` 增加了保真接受和两个阈值。历史配置与当前配置用于不同时间的规则，不能将用当前规则重判得到的结果冒充原始判定，也不能只摘掉当前阈值后声称当前规则重算一致。
- 本次重算还检查了 WF01 的 W1A–W1D、WF03 的 T1–T3 和 WF05 的 J1–J3：状态与原记录相同，常规检查逐项相同。WF04 未运行，没有 `accept` 判定。WF05 的消融判定尚未重算。

复现上述两项差异，不读行情、不修改文件：

```bash
OPENBLAS_NUM_THREADS=1 TRADER_DATA_MODE=frozen /opt/opend-us-options/.venv/bin/python - <<'PY'
import json
from pathlib import Path
from studies.trader_replication import pipeline

flow = Path('studies/martin_luk/workflow')
cfg = json.loads((flow / 'config.json').read_text())
for round_id, candidate in (('WF01', 'W1E'), ('WF02', 'W2A')):
    folder = flow / 'rounds' / round_id
    inputs = json.loads((folder / 'accept_inputs.json').read_text())
    old = json.loads((folder / 'completion.json').read_text())['candidates'][candidate]
    new = pipeline.accept('merge', inputs['candidates'][candidate], inputs['v1'], cfg)
    print(round_id, candidate, 'old:', old['status'], 'new:', new['status'], new['mode'])
    print('standard checks identical:', old['checks'] == new['checks'])
    print('fidelity checks:', json.dumps(new.get('fidelity_checks'), ensure_ascii=False))
PY
```

## 各步骤验收

| 步骤 | 验收项 | 实测与状态 |
|---|---|---|
| R1 | 事件重放后的指针表与 `state.json.components`、`versions.json`、`current_version` 一致；非法迁移被拒；迁移报告点名过期 `config.components` | **未完成**。尚未实现事件日志、状态机、迁移或新 CLI；因此上述功能验收均未运行。已只读确认当前指针为 IE47 / WF05_J3，旧 `config.components` 仍含 IE9 / master_allocate。 |
| R1–R3 共用 7A | 三版本、三档杠杆、三年收益与最高杠杆，峰前持有和漏斗 L0–L6；WF01–WF05 的 `accept` 判定和接受方式逐位一致 | **不过**：上表两个历史判定在当前规则下变化。迁移前的账户预检中，v0、v1、v2 的 L1、L2、L2.8 在 2024、2025、2026 三年的年度记分卡均与 `versions.json` 对应字段逐位一致，共 27 个版本/档位/年份组合；包括收益、最高杠杆及峰前持有。漏斗 L0–L6 尚未重算，不能将账户结果当成完整 7A 通过。 |
| R2 | 拆配置、摘要与总账查询、规则和卡片拆分、skill 瘦身；WF01–WF05 判定一致；设计输入 ≤30 KB | **未开始**。前置的 R1 共用验收未通过。设计步骤未实现，输入字节数未实测。 |
| R3 | 轮次命令、任务书校验；WF03/WF05 已有候选重放一致；修改已预登记计划及二次留出触发被拒 | **未开始**。前置的 R1 共用验收未通过；没有运行 WF06，也没有删除旧脚本。 |
| 7B 缺口 1 | v1、v2 各自的 G1 数据、截断对比、成交价、胜率四项，写入版本总表 | **未完成**。已对批准白名单进行 `datasets check`，三份数据集和登记的评测/回放文件校验通过；这不能替代各版本完整 G1。发现判定差异后停止，四项均未宣称通过，也未改版本总表。 |

账户预检使用现有冻结回放及逐标的或逐年分块，逐次单进程运行；每次开跑前检查内存和磁盘，进程由 systemd 限制在 900 MiB。实测报告的回放峰值约为 334–467 MiB；最近一次检查磁盘剩余约 4,794 MiB。回放输出只写临时目录，历史轮次文件未被改写。2026 是已反复查看的留出*，不是独立样本外结果。

## 其他设计问题

1. [重构设计](../../../docs/TRADER_REPLICATION_REFACTOR_CN.md) 7A 称 v2 靠保真接受进入，但 WF05 J3 的原始六项常规检查全部通过；当前代码重算返回 `accepted / standard`。原始记录当时尚无 `mode` 字段，因此不能把设计文档的说法当作历史证据。
2. 仓库已存在 [studies/trader_replication/flow.py](../flow.py)，用于 Flanders 研究，现有测试会 `from studies.trader_replication import flow`。设计另要求建立同名 `flow/` 包，直接建立带 `__init__.py` 的包会改变该导入的解析；实现时必须保留原研究接口的行为，并遵守本次不删除其他文件的限制。本次仅创建存放本状态文档的目录，没有创建 Python 包。
3. v1/v2 历史账户回放使用已保存的 IE47 名单。直接截断这些名单只能检查下游执行，不能证明 IE47 选股本身不看未来；IE47 的原始选股实现还读取期权成交量。完整 G1 必须明确如何同时满足本次“只用日 K”的约束和对真实选股上游的截断检查，不能把下游结果冒充完整通过。

## 实际 `flow status` 输出

本次执行 `/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.flow status martin_luk`，退出码 1。当前解析到的是原有 Flanders `flow.py`，新状态机尚未实现：

```text
Traceback (most recent call last):
  File "<frozen runpy>", line 198, in _run_module_as_main
  File "<frozen runpy>", line 88, in _run_code
  File "/opt/opend-us-options/.claude/worktrees/gap-review/studies/trader_replication/flow.py", line 305, in <module>
    cache() if sys.argv[1] == 'cache' else main(sys.argv[1])
                                           ^^^^^^^^^^^^^^^^^
  File "/opt/opend-us-options/.claude/worktrees/gap-review/studies/trader_replication/flow.py", line 245, in main
    D = pickle.load(open(CACHE, 'rb'))
                    ^^^^^^^^^^^^^^^^^
FileNotFoundError: [Errno 2] No such file or directory: '/tmp/flow_cache.pkl'
```

模型走完新流程“设计”一步需要读入的字节数：**未测**，因为新流程尚未实现。现有 `SKILL.md`、`WORKFLOW_CN.md`、`config.json` 的文件大小分别为 8,127、29,049、1,995,168 字节；这只是文件大小，不是设计步骤的实测输入量。

## 报告提交前测试

- `custody/tests`：238 项通过。
- `studies/trader_replication/tests`：1,197 项通过，含 1 项预期失败。
- `studies/martin_luk/tests`：377 项通过，含 1 项跳过。

这些是当前代码和报告的测试结果，不代表 R1 验收通过。

未修改策略、选股、引擎、尺子或历史报告；未改阈值，未开新轮或定时任务，也未提交历史 `work/` 文件。
