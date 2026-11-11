# trader-replication 重构状态

日期：2026-11-11。工作分支：`study/gap-review-20261030`。

## 停止原因：历史漏斗数字不一致

本次从 R1 继续，先补查 7A 的 L0–L6。v1（IE47 + C062）的 **2025 年、完整 22 段**出现不能逐位对齐的历史数字：

| 来源 | L0 | L1 | L2 | L3 | L4 | L5 | L6 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 已提交 [WF00 报告第 5 节](../../martin_luk/workflow/rounds/WF00/REPORT_CN.md) | 0 | 5 | 0 | 3 | 8 | 1 | 5 |
| 报告所指的 `rounds/WF00/funnels/C062.json`，本机保存的未跟踪凭据 | 1 | 4 | 0 | 3 | 8 | 1 | 5 |
| 本次用 `adapter.run('C062')` 重算 | 1 | 4 | 0 | 3 | 8 | 1 | 5 |

本机保存凭据中 L0 的唯一一段是 `US.CRCL:2025-07-01:2025-07-18`，原因是 `pool_or_prices`；本次重算只输出了各层合计，没有保存逐段结果。报告只列合计，未提供该表每段的原始归层；不能仅凭合计断言报告当时把哪一段计入 L1，也不能认定为什么两份记录不同。报告后续列出的 E1 候选池 SHA256 与现在的 `selection.npz` 一致：`ec3e001ab54fd9068f626a68e19737a63a61ce3fe8745f5f98a4ee184c63843b`。

核对过：当前 `adapter.py`、`funnel.py`、`mainleg.py` 与 Git `9112fc3` 内容一致；当轮配置与当前配置中的 C062 系统定义、冻结段表、行为卡和行为容差一致。本机保存的 C062 漏斗凭据记录的旧代码 SHA 为 `e3d6eac8f326284420881309632d5c5263722ecfdad29d0f86ac42d5b6fbd9bb`，与当前 `funnel.py` 的 SHA `7335e50ba84d7e334079429307a0ac056f560696024996de60af95ce68905982` 不同；仅凭这两份指纹无法还原报告生成时的完整代码和输入，也不能将现在的数字冒充报告原数字。WF01/WF05 报告的 28 段是截至选择年末已完成段，与本表的 31 段全量口径不同，不可直接比较。

依照“历史数字本身对不上就停”的要求，R1 未通过，未继续实现或进入 R2、R3；没有调整策略、尺子、历史报告或数字以消除差异。此前报告中 WF01/WF02 按现行规则重判发生的差异已有负责人澄清：历史判定应按当轮固定配置和规则重放，WF01–WF03 使用 `9112fc3`；这不解决上述漏斗数字的差异。

本次只读重算的方法：在仓库根目录先检查 `free -m` 和 `df -Pm .`，然后分别以单进程、`CPUQuota=60%`、`MemoryMax=900M` 运行下面的 Python 代码，将 `NAME` 分别设为 `master`、`C062`；设置 `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 TRADER_DATA_MODE=frozen`。只读取既有数据和回放工件，不写历史轮次文件：

```python
from studies.martin_luk.workflow import adapter
from studies.trader_replication import funnel

result = adapter.run(NAME)
print({year: [row['layers'][layer] for layer in funnel.LAYERS]
       for year, row in result['annual'].items()})
```

本次各年 L0–L6 的实测值如下；“过”仅指与 WF00 报告对应行一致。

| 版本 | 年份 | L0–L6 | 对照 |
|---|---|---|---|
| v0 | 2024 | 0、4、0、0、1、1、3 | 过 |
| v0 | 2025 | 0、16、0、1、1、0、4 | 过 |
| v0 | 2026 留出* | 0、8、0、4、1、2、2 | 过 |
| v1 | 2024 | 0、1、1、2、2、1、2 | 过 |
| v1 | 2025 | 1、4、0、3、8、1、5 | 不过，报告为 0、5、0、3、8、1、5 |
| v1 | 2026 留出* | 0、7、0、1、5、4、0 | 过 |

两次实测峰值常驻内存均约 338 MiB，运行前可用磁盘约 4,790 MiB。2026 是多次查看过的留出*，不是独立样本外结果。

## 各步骤及验收

| 步骤 | 验收项 | 实测与状态 |
|---|---|---|
| R1 | 事件重放指针与历史 `state.json.components`、`versions.json`、`current_version` 一致；非法迁移被拒；迁移报告指出过期的 `config.components` | **未完成**。因下方共同验收的历史数字不一致，尚未实现事件日志、状态机、迁移或新 CLI。先前只读确认当前选股为 IE47、合并为 WF05_J3，旧配置仍含 IE9 / master_allocate。 |
| R1–R3 共用 7A | v0/v1/v2、三档、三年收益和最高杠杆、峰前持有；L0–L6；WF01–WF05 当轮 `accept` 判定及接受方式逐位一致 | **不过**：上表 v1 的 2025 年 L0/L1 两个历史数不一致。本次 v0 的三年 L0–L6 均与 WF00 报告相同；v1 的 2024、2026 各层及 2025 的 L2–L6 与报告相同。v2 的漏斗、按当轮固定规则重算历史 `accept` 均未在本次执行。上一次暂停前 27 个版本/档位/年份的账户预检与版本账一致；那不是本次完整 7A 验收。 |
| R2 | 拆配置、摘要与总账查询、规则和卡片拆分、skill 瘦身；WF01–WF05 判定一致；设计输入 ≤30 KB | **未开始**，R1 共同验收未通过。设计输入字节数尚未实测。 |
| R3 | 轮次命令与任务书校验；重放 WF03/WF05 已有候选；预登记后改计划、第二次留出触发被拒 | **未开始**，未运行 WF06，也未删除旧脚本。 |
| 7B 缺口 1 | 对 v1、v2 补跑 G1 数据、截断对比、成交价、胜率，写入版本总表 | **未完成**。此前白名单检查通过，不等于两版本的四项 G1 通过；本次因历史数字不一致停止，尚未执行四项，也未修改版本总表。IE47 上游截断未验证。 |

上一次按现行配置重判的差异仍须在迁移报告中单列，只报告，不改原记录：WF01/W1E 和 WF02/W2A 原判均为 `branch`，现行配置会分别给出 `accepted / fidelity`。对应保真对数差改善分别为 0.3256268455379727 和 0.35360202888724723，最差年份差距变化分别为 -0.04345280666433582 和 0.04368863838181203。原始配置 `9112fc3` 的 SHA256 为 `cdb96b8bbc63e8d78e704d70456db923ad1be2d49d200c70e9de83cf944f9d59`；当时判定代码 SHA256 为 `069d0a3bb7369be21fbc2beef47137a6d3eff76781e4daeec6b48fee47781be8`。这些是前次的现行规则重判结果，不冒充本次的当轮规则重算。

此前发现的其他设计问题已有明确裁定：包名使用 `rflow`，保留 Flanders 的 `flow.py`；日频白名单期权数据可以用于 IE47 上游截断检查；WF05 J3 是按常规条件接受，并非保真接受。前复权后截断无法验证后续公司行动对历史复权价格的影响，仍是待写入版本总表的已知局限。

## 实际 `flow status martin_luk` 输出

执行 `/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow status martin_luk`，退出码 1：

```text
/opt/opend-us-options/.venv/bin/python: No module named studies.trader_replication.rflow.__main__; 'studies.trader_replication.rflow' is a package and cannot be directly executed
```

模型走完“设计”一步需要读入的字节数：**未测**，因为新流程尚未实现。

## 测试与提交钩子

本次串行执行：`custody/tests` 238 项通过；`studies/trader_replication/tests` 1,197 项通过（含 1 项预期失败）；`studies/martin_luk/tests` 377 项通过（含 1 项跳过）。这些测试不代表 7A 验收通过。

现有 `core.hooksPath` 指向主检出区的 `.githooks`，其 pre-commit 通过当前工作区的 `scripts/secret_guard.py` 执行检查。按仓库规范运行安装器时，它因已有不同绝对路径的 `hooksPath` 拒绝覆盖；未绕过或覆盖现有钩子。

未修改策略、选股、引擎、判定代码、阈值或历史轮次；未启动新策略轮、WF06、定时任务或数据采集，也未触碰未跟踪的 `work/` 文件。
