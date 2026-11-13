# 开轮前流程修正（2026-11-13）

## 0. 白话结论

四项流程改动已经接入。v5 的逐层表为 26、11、9、7、4，与 REVIEW 一致；七项可算发生率也一致，过滤池未点名和原始前三名冷却两项因账户缺逐夜输入明确标为不可算。新轮登记必须说明候选瞄准层，偏离最大损失层须写理由；检查点重算并比较上次最大损失层。v5 完整账户、matching v4 分年及逐段凭据、匹配度分数均逐字段一致，平均分仍为 57.56663942596104。本次未开策略轮。

## 1. v5 逐层表与发生率对账

### 1.1 逐层表

| 层 | 2024 | 2025 | 合计 | REVIEW 2.1 | 核对 |
|---|---:|---:|---:|---:|---|
| 他买入日收盘买，拿到峰值仍剩半段 | 7/9 | 19/19 | 26/28 | 26 | 一致 |
| 我们出信号时还来得及 | 5/9 | 6/19 | 11/28 | 11 | 一致 |
| 我们实际成交时还来得及 | 4/9 | 5/19 | 9/28 | 9 | 一致 |
| 且段内最大仓位 ≥10% | 2/9 | 5/19 | 7/28 | 7 | 一致 |
| 实际吃到半段以上 | 1/9 | 3/19 | 4/28 | 4 | 一致 |

28 段的五项布尔判定逐段与 `/root/replication-jobs/ceil.json` 对照，差异为 0。仓库计算不解析旧 Markdown 中四舍五入的仓位、捕获率，直接调用 `funnel.effective_coverage` 的原始值。信号取段内首个多头尝试，成交取段内首笔多头入场；剩余幅度都按相应日期的收盘价量。段收益分母为段首前收至峰值收盘的对数涨幅。仓位行取段内收盘最大仓位。

五行独立计数，第四行在及时成交上增加仓位条件，不把“实际吃到”改成新的交集口径。v5 的行间差额为 15、2、2、3 段，另有日 K 本身不可达 2 段。最大损失层记为“点名”，含尚未拆开的触发损失。每层未达段完整清单见 [OVERVIEW_CN.md](OVERVIEW_CN.md) 与 [FLOWFIX_20261113.json](FLOWFIX_20261113.json)。

### 1.2 台账发生率

| 机制 | 本次分子 / 分母 | 本次发生率 | REVIEW 8.1 | 核对或缺失原因 |
|---|---:|---:|---:|---|
| 过滤池当晚不在冷却且未点名 | 不可算 | 不可算 | 65% | 完整账户和准备输入没有逐夜过滤池与冷却快照 |
| 点名在 5 日观察后才首次突破 | 354/1491 | 23.7425% | 24% | 一致，原文按整数取整 |
| 原始前三名处于冷却 | 不可算 | 不可算 | 78% | 缺未排冷却的原始前三名及逐夜冷却快照 |
| IE47 尝试被 max_open 挡 | 195/1124 | 17.3488% | 17% | 一致，原文按整数取整 |
| IE47 尝试被每日笔数挡 | 92/1124 | 8.1851% | 8% | 一致，v5 只有 daily_long；函数另识别 daily_all、daily_kind |
| 首笔仓位 <10% | 521/765 | 68.1046% | 68% | 一致，使用该批次定仓权益 |
| 两倍止损距离决定首笔定仓 | 724/765 | 94.6405% | 95% | 一致，实际首笔额与 2R 风险定仓额一致 |
| 止损后剩余冷却期再出信号 | 0/529 | 0% | 0/529 | 一致，后续信号笔数也为 0 |
| 盈利时 rotate 换出 | 78/765 | 10.1961% | 10% | 一致，整笔净 R 为正，分母含所有多头新开交易及 end |

缺失两项的旧明细为 20454/31537、1169/1503，来自已提交的 `measure_20261113/out/m3.json`。本次只引用作对照，未将旧汇总冒充重算。旧研究通过重建冻结 IE47 的逐夜中间结果才取得这些数字；本次不重跑上游选股，也不在账户格式中补字段。诊断函数可接收逐夜 `pool`、`top3`、`cooldown`、`picked` 列表，合成测试覆盖该入口；默认报告明确显示缺失。

突破统计包含完整的五日观察窗，首次突破检查到下次点名当日或样本末，末尾未完成窗口剔除。两倍止损定仓和首笔仓位使用账户已有 `risk_track.long_risks.requested_risk`、交易的 `risk_budget` 与首笔 entry。按引擎的 `risk_budget = 2 × requested_risk × 批次权益` 还原权益，不以收盘权益替代。其他账户若缺这些字段，相应项整体不可算，分母不缩到可算子样本。止损后观察截至点名后第 10 个交易日，退出当日不计，剩余窗口不完整时剔除。

### 1.3 v5 重放与验证

| 核对项 | 结果 |
|---|---|
| 完整账户，包括 baseline、candidate、risk_track 的全部字段 | 差异 0；未忽略任何账户字段 |
| matching v4 的两年凭据与 28 段 capture、score、gain、max_weight | 差异 0 |
| matching v4 匹配度全部字段 | 差异 0，平均 57.56663942596104 |
| R020 原始结果的既有字段 | 差异 0；240 个后增字段单列，不宣称格式相同 |
| ceil 五层逐段判定 | 差异 0 |
| 重放资源 | 1 线程，峰值 RSS 428.39 MiB，单进程 |

240 个后增字段包括 v4 的分年指标、逐段有效覆盖细目在结果各引用处的重复，以及 `merge`、`trading` 中两个后来默认关闭的回调开关，共四个 False 字段。验证脚本只允许这些明确缺失的字段；开关必须严格为 False，其他新增、删除或数值变化均失败。完整列表保存在结果 JSON。v4 值另与已提交 `matching-v4.json` 全字段对账，不豁免数值差异。

| 最终测试 | 项数 | 结果 |
|---|---:|---|
| trader_replication/tests | 1259 | 通过，33 项按选择期保护跳过，1 项既有预期失败 |
| custody/tests | 238 | 全部通过 |
| Martin prework 与 measure 两个文件 | 16 | 全部通过 |

新增合成用例 16 项，全部通过，没有跳过。选择期保护拒绝已知完整期行情和留出文件；依赖这些数据的 33 项旧测试按既有约定跳过，不算通过。每组测试及回放顺序运行，没有并行研究任务。测试日志在本机 `/tmp/flowfix-20261113/`。

开工快照中的 474 个受保护已跟踪文件摘要一致，包含已有 state、events 现场、profile、计分实现、IE47 及已记账报告。检查点原文字节作为完整前缀保留，只追加自动区块。当前重算的逐层表、发生率和账户摘要与本次结果 JSON 一致，`overview.inspect` 返回有效。原工作树中其他未跟踪研究文件未纳入本次提交。

## 2. 文件与事件字段

| 文件 | 改动 |
|---|---|
| `rflow/layers.py` | 五层计算、分年及缺段列表、相对现行版变化、瞄准层校验 |
| `rflow/diagnostics.py` | 九项发生率、分母、缺失原因与报告表 |
| `rflow/rounds.py`、`machine.py` | 新开轮标记与登记校验，检查点重算、比较、保留已有答案 |
| `rflow/overview.py`、`martin_luk/rflow_overview.py` | 首屏逐层表，旧漏斗注明不看早晚 |
| `martin_luk/rflow_adapter.py`、`round_context.py` | 从登记账户及选择期输入重算；每轮报告先列现行与候选表及发生率 |
| `rflow/README_CN.md`、设计与检查点卡片 | 实际字段、口径和缺失边界 |
| `tests/test_rflow_process.py` | 合成边界、逐项发生率、新旧事件、登记拒绝、候选表差额、检查点保留及重算 |
| `tests/test_rflow_overview.py` | 既有“新开轮”测试补齐新必填字段；旧轮夹具不变 |
| `flowfix_20261113.py`、`FLOWFIX_20261113.json` | 离线可复算验证入口和本次证据 |
| `OVERVIEW_CN.md`、`CHECKPOINT_CN.md` | 重新生成全景页，检查点只追加首个自动基线区块 |

表中 `rflow/`、`tests/` 相对 `studies/trader_replication/`，Martin 文件相对 `studies/`。新事件字段如下，本次实际账本没有新增事件。

- `round_opened.data.layer_check_version = 1`、`layer_baseline`。开轮时重算，不信任计划自报。
- `plan_registered.data.current_max_loss_layer`、`layer_targets`、`layer_candidates`。候选目标行保留 `layer` 和需要时的 `off_target_reason`。登记时再次重算并与开轮快照核对。
- `checkpoint.data.timing_layers`。经 `checkpoint` 命令新记的检查点附本次最大层、上次最大层和分年层表。审查失败触发的检查点随后重算报告。重复查看已有检查点时更新自动区块，不追加另一检查点事件。

未修改策略评测器、引擎、冻结 IE47、`scoring.py`、配置参数或账户格式。已记账轮次目录、其他既有报告及本次开始时的 state、events、profile 现场均受摘要核对。

## 3. 任务书勘误与保留意见

- `scoring.py` 消费有效覆盖并计分，实际逐段算法在 `funnel.effective_coverage`。本次直接调用后者，不改计分。
- R020 原始选择期结果早于 matching v4，未包含后来增加的有效覆盖报告字段，也没有后来默认关闭的 `focus_pullback`、`nominated_pullback` 字段。账户必须全字段一致；v4 凭据与分数单独全字段对账。旧结果缺少的上述字段逐项列出，不冒称历史结果 JSON 格式完全相同。
- 五行逐层表没有单独的及时点名行，日 K 上限到及时信号的损失同时含点名与触发。本次将这段合计记为“点名”，注明包含触发，不声称已定位到其中某一个机制。“触发”仍可作为候选瞄准层，但须说明偏离合计最大损失层的理由。
- 完整账户没有逐夜过滤池、原始前三名。标准诊断允许显式补充逐夜凭据；缺失时标不可算，不复用旧发生率冒充重算。
- `CHECKPOINT_CN.md` 已提交。本次按第 3 条的明确要求只更新自动逐层区块，保留已有方向审查及历史文字；其他既有报告不改。
- 工作开始时 state、events 和 OVERVIEW 已有修改，另有未跟踪研究文件。本次保留现场，按文件摘要核对保护范围。
- 密钥保护安装器发现已有 hooksPath 后停止。现有提交与推送钩子均调用仓库 `secret_guard.py`，未改配置或联网安装。

## 4. 复现命令

在仓库根目录顺序运行。`--out` 必须是不存在的新文件。回放脚本拒绝联网、子进程及选择期之外的市场数组读取；只向临时目录和指定结果文件写入。

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.flowfix_20261113 --out /tmp/flowfix-replay-new.json
RFLOW_SELECTION_ONLY=1 PYTHONPATH=studies/trader_replication/tests/selection_only:. /opt/opend-us-options/.venv/bin/python -m unittest discover -s studies/trader_replication/tests
/opt/opend-us-options/.venv/bin/python -m unittest discover -s custody/tests
/opt/opend-us-options/.venv/bin/python -m unittest studies.martin_luk.tests.test_prework_20261113 studies.martin_luk.tests.test_measure_20261113
/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow overview martin_luk
```

只更新检查点自动表，不改变状态或事件，也不覆盖 A–G 答案：

```bash
/opt/opend-us-options/.venv/bin/python - <<'PY'
from pathlib import Path
from studies.martin_luk import rflow_adapter
from studies.trader_replication.rflow import profile, rounds
flow = Path('studies/martin_luk/flow')
state = rounds.state(flow)
cfg = profile.load(flow, selection_only=True)
table = rflow_adapter.process_evidence(flow, state, cfg)['layers']
rounds.checkpoint_layers(flow, table, same_checkpoint=True)
PY
```
