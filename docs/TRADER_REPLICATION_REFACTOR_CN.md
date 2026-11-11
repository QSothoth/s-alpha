# trader-replication 重构建议（2026-11-11）

> 状态：**建议稿，尚未实现**。本文写给后续负责实现的模型：读完本文即可动手，不需要再翻会话记录。
> 分析对象：分支 `study/gap-review-20261030`（worktree `.claude/worktrees/gap-review`，HEAD `eb0a348`）上的 `skills/trader-replication/`、`.claude/workflows/trader-replication-loop.js`、`studies/trader_replication/`、`studies/martin_luk/workflow/`。
> 本文里的“现状”都核对过代码和文件；“目标”“预期”是设计值，实现后要实测，不能当已有保证。

## 0. 一页结论

1. **根因只有一个：流程的状态存在散文和模型记忆里，不在代码里。**
   现在的“动态 workflow”由 29KB 的规则文件、208 行编排脚本、十几个 JSON 和文件存在与否共同表达。每个新会话都要先读一大堆东西，重新推导“我现在在哪、下一步该干什么”。推导错了就是走偏，推导本身就是 token 的大头。
2. **这套 workflow 从没被 Workflow 工具真正执行过。** 过去两周全部会话里 `Workflow` 工具调用是 0 次；WF01–WF06 都是会话里的模型照着 `loop.js` “手工编排”。也就是说，脚本里那套状态机实际跑在模型的上下文里。
3. **建议：做一个确定性的命令行状态机 `flow`**（`python -m studies.trader_replication.rflow`；包名用 `rflow`，因为 `flow.py` 已被 Flanders 的研究占用，不动它。下文说的 `flow` 命令和 `flow/` 通用目录都指 `rflow`），所有状态迁移由它完成并落盘；模型只在三个需要判断的地方出场：**设计、审查、检查点结论**。量、启动和等待计算、核对、记账、出表全部是脚本。
4. **从零到一和已有复刻的循环用同一台状态机**，只是入口不同：`flow init`（新交易员）和 `flow next`（继续）。
5. **不用 dynamic workflow，做成纯 skill + 脚本**。旧的 `loop.js` 和配套 mock 脚本删除，不留壳。任何会话进来先跑 `flow next`，照着做。
6. **省 token 的主要来源**（按贡献排）：一轮一个短会话（状态在盘上，随时可清上下文）；模型不再读规则全文和大 JSON，只读 `flow` 给的“一屏卡片”；每轮模型调用从 6–11 个 agent 降到 2 个；纯参数类候选不经过 Codex。

## 1. 为什么要改：用户过去两周反复强调的事

以下原话来自 2026-10-28 至 11-10 的会话记录，按问题归类。

| 用户的抱怨 | 原话（日期） | 背后的流程缺陷 |
|---|---|---|
| 走偏、兜圈子 | “不要老是走偏啊”（11-04，同一天说了 4 次）；“我感觉我们在做重复尝试……一直在兜圈子”（11-08）；“上个会话又走偏了”（11-05） | 目标、当前卡点、试过什么，没有一个机器可查的唯一来源；新会话靠读报告和记忆重建 |
| 基线被悄悄换掉 | “搞了半天还是说 Master 最好，这不是扯吗”（11-08）；“IE47 不是基线吗？……怎么 master 变成基线了”（11-09） | “当前底座/主线”有多份副本且互相不一致（见 2.5） |
| 慢、贵 | “别浪费 token 了”（11-04）；“为什么每轮需要 11 个 opus agent”（11-09）；“这个流程有点慢了……不能只优化其中某个环节吗”（11-09）；“没必要每次都跑这么多吧”（11-09）；11-09 17:39 撞到用量上限 | 每一步都由模型执行，每个 agent 都被要求先读规则全文 |
| 步长太小 | “候选的方向感觉步长太小了，你明明可以一次性构建出所有可以优化的方向”（11-06）；“所有可修改的环节你都可以考虑修改，而不是一次只改一个地方”（11-09） | 没有方向清单（backlog），每轮临时想 |
| 不通用 | “我们缺乏对于一个交易员建模设定的必要接口，或者说 facade”（11-08）；“我现在聊的是通用的问题、标准的问题，不是纠结 Martin 这一个人”（11-09） | 通用逻辑写在 `studies/martin_luk/workflow/` 里 |
| 看不懂 | “看不懂，现在这个基线本身都有问题吗”（11-09）；“版本号是不是太复杂了”（11-09） | 状态用组件代号（IE47、C062、W1E、WF05_J3）表达，没有统一视图 |
| 要自主推进 | “你需要自己具备这个自主推进的功能”（11-08） | 会话一断进度就丢（WF-092），接手成本高 |

用户想要的是：**简单、通用、不漂移、可以只练一个环节、便宜**。现在的实现把“不漂移”做成了大量文字规则加模型自查，结果是另外四项都变差了。

### 成本实测（从会话记录的 usage 字段统计）

| 项 | 数字 |
|---|---|
| 11-09 在 gap-review 的 5 个编排会话（WF01–WF05，约 5 轮） | Opus 新输入约 6.2M、缓存读约 191M、输出约 1.2M token |
| 平均每轮 | 缓存读约 40M、新输入约 1.2M（不含 Codex 侧） |
| 每个编排会话的 Bash 调用 | 167–298 次 |
| 每轮产出文档（PLAN + PREREG + REPORT + completion + STATUS，WF01/02/03/05 合计 861KB） | 约 215KB/轮；WF05 的 PLAN 一份 52KB |
| `config.json` | 2.0MB，其中 `datasets.items`（schema 明细）1.3MB、`behaviour_card` 40KB |
| `WORKFLOW_CN.md` | 29KB，脚本要求每个 agent “先读它” |
| `attempts.jsonl` | 130 行、218KB，设计和审查都被要求读 |
| Codex 日志 | rounds 下合计 32MB |
| 流程问题账 | 140 行，92 条 open；每个检查点只处理 3 条 |

缓存读高的原因很具体：一个长会话里每次工具调用都要把累计上下文再读一遍，300 次调用 × 十几万 token 的上下文。所以**缩短会话**比**换便宜模型**有效得多。

## 2. 现有的隐式状态机清单

下面每一台都是“事实上存在、但没有被写成一台状态机”的东西。列出：有哪些状态、状态存在哪、谁推进、有什么问题。

### 2.1 交易员生命周期

- **状态**：没建档 → 起草了任务书和 config → 用户批准 → 起步完成 → 可以开轮 → 迭代中 ⇄ 检查点 → 达到成功标准 → 冻结登记。
- **存在哪**（五处判据）：`rounds/WF00/PLAN_CN.md` 是否存在；`rounds/WF00/APPROVED` 文件是否存在；`state.json.bootstrap_done`；`state.json.can_start_round`（由 `status.py:readiness` 的 7 项算出）；`config.datasets.approved_by_user` 是否有日期；另有 `profile check` 的退出码（WF-027b：它不在 readiness 里）。
- **谁推进**：`loop.js` 第 61–94 行，一个 Sonnet agent 读一段自然语言的 if-else 来判断。
- **问题**：起步（WF00）实际跑成了 WF00、WF00a…WF00h 共 9 次补丁，每次补丁都是一次完整的 Codex 运行加人工核对；没有“起步清单里哪几项已完成”的记录，只能整轮重来。

### 2.2 一次运行（run）

- **状态**：已跑轮数、近几轮历史、规则指纹 PIN、用户目标 GOAL、停止原因。
- **存在哪**：`loop.js` 的内存变量 `history / PIN / GOAL / stop`。`state.json` 里的 `rounds_run`、`recent_rounds`、`checkpoint` 是另一份副本，由记账 agent 手写。
- **问题**：workflow 工具没有运行，这些变量实际只存在于编排会话的上下文里。会话一断就丢（WF-092：会话 eb9fe596 写完 WF06 任务书后退出，没留检查点）。“本次运行是否带 `line`”“合并是否推迟到运行结束”也只在这里。

### 2.3 一轮（round）

- **状态**：量 → 定格设计 → 审查（最多 3 次）→ 预登记 → 跑 → 核对 → 记账。
- **存在哪**：用文件存在与否表示。`measure.json`、`rules_pin.txt`、`PLAN_CN.md`、`PREREG_CN.md`、`completion.json`、`STATUS.json`、`VERIFY.json`、`DECISION_CN.md`、`state_patch.json`。
- **问题**：
  - 目录形态本身成了状态，但没人定义过：WF04 只有 PLAN，意思是“审查否决、没跑、不进总账”；WF06 只有 PLAN 和 measure，意思是“进行中”；WF05b、WF05c 是“补丁轮”，规则里没有这个概念；编号跳号要靠 `state.round_notes` 的一句话解释。
  - 轮次历史有四份：`attempts.jsonl`、`state.recent_rounds`、`loop.js` 的 `history`、记忆文件里的进度流水。

### 2.4 预登记时序与留出年

- **状态**：预登记早于选择、选择早于留出、留出只测一次；留出年是否已被用过（“留出*”）。
- **存在哪**：靠核对 agent 事后看文件修改时间和日志；“留出已用”没有落点，只在文档里写了“2026 已被反复查看”。
- **问题**：事后查 mtime 不可靠，也贵。

### 2.5 线 × 状态的冻结版本与合并

- **状态**：每条线（行情、选股、交易、衔接、合并）当前冻结的是哪个版本；有没有“已接受但未合并”的线；保真接受之后“不得回退段数”的约束。
- **存在哪**：
  - `state.json.components`（selection = IE47，带判定明细）；
  - `config.json.components`（selection = IE9、conversion = master_allocate，**已过期，和上面矛盾**）；
  - `config.json.base`（IE47 + C062）；
  - `state.json.frozen_caches`；
  - `pending_merge` 一个布尔值，由三处各算一次：`pipeline.checkpoint` 的返回、记账 agent 的提示词、`state.json`；外加一段 `pending_merge_note` 文字补充。
  - “保真接受后不得回退”只写在 WORKFLOW 第四节，没有任何字段。
- **问题**：这就是“基线怎么变成 master 了”的直接来源（WF-015、WF-016）。

### 2.6 版本号

- **状态**：v0（底线）、v1（底座）、v2…；“v1 + 选股候选”这种未合并写法；探索分支（如 W1E）可以当“诊断起点”但不是版本。
- **存在哪**：`versions.json`、`state.current_version`、`VERSIONS_CN.md`、各报告正文。
- **问题**：分支、候选、版本、冻结组件四种东西共用一套代号，人看不懂；“诊断起点”是一条规则文字，不是状态。

### 2.7 判定与检查点

- **状态**：accepted / branch，接受方式 standard / fidelity；七种停止原因。
- **存在哪**：`pipeline.accept`、`pipeline.checkpoint`（代码，写得不错）；但 `loop.js` 第 192–198 行又用 JS 重写了一遍停止条件（只覆盖其中几种），审查次数上限也写在 JS 的循环里。
- **问题**：同一条规则两处实现。手工编排时模型两边都要对照。

### 2.8 行情层

- **状态**：candidate → frozen（可带“证据弱”）；`regime.enabled`；冻结前只能改 common、冻结后才解锁 by_state；“量”和“用”分开；没有样本的状态标“未观测”；档案改动后标“待重判”。
- **存在哪**：`state.components.regime.status`、`config.regime.calendar.status`（两份）；“待重判”“未观测”只在文字里。

### 2.9 规则漂移

- **状态**：指纹一致 / 漂移 / 已处理；“现在有没有运行在进行”（决定能不能改规则）。
- **存在哪**：两套口径不同的指纹——`loop.js` 的 `PIN_CMD`（规则文件 + config 的 14 个用户节 + 3 个判定文件 + 段表，各取 16 位）和 `state.rule_fingerprints`（6 个文件的全文 SHA，含**整个** `config.json` 和 `loop.js` 本身）。另有 `state.rule_drift`、`state.rule_changes`、`rounds/WF00/rule_drift.json`。“是否有运行在进行”要靠 `systemctl` 查 Codex 单元。
- **问题**：整文件指纹意味着改 config 里任何非用户节都算漂移；改一句规则文字曾让全部冻结缓存失效（WF-012）；运行中批准的规则改动触发停机（WF-010、WF-019）。防漂移机制自己成了最大的摩擦来源。

### 2.10 数据白名单

- **状态**：草案 → 用户批准；每轮 check、每次改动 scan 是否通过。
- **存在哪**：`config.datasets.approved_by_user`、`rounds/*/datasets_check.json`。schema 明细 1.3MB 放在 config 里。
- **问题**：机制本身是对的，但放错了位置，任何读 config 的模型都可能把 1.3MB 读进上下文。

### 2.11 流程问题账

- **状态**：open → approved → applied / rejected，用追加一行带 `ref` 的方式改状态。
- **存在哪**：`skills/trader-replication/references/workflow_issues.jsonl`。
- **问题**：要重放整份文件才知道某条的当前状态；140 行里 92 条 open，其中一半以上是“规则不清”“工具缺失”，即流程自身的毛病。

### 2.12 旧的 G0–G6 状态机

- `pipeline.allowed_actions`、`validate_round` 仍在代码里，靠 `legacy` 参数切换；SKILL.md 的表格把新旧卡子混排在一起（G2/G3 写着“不再阻断”）。新读者分不清哪台在生效。

### 2.13 Codex 计算单元

- **状态**：没启动 / 运行中 / 结束 / 超时；同一时间只许一个。
- **存在哪**：systemd 单元状态、日志文件。
- **谁推进**：一个模型 agent 负责启动并反复 `tail --pid` 等待；长任务时还挂 Cron 或 ScheduleWakeup 每隔一段时间唤醒整个大会话看一眼。
- **问题**：等待这件事完全不需要模型，却是唤醒次数最多的步骤。

### 2.14 用户授权

- **状态**：某项决定是否经用户同意。
- **存在哪**：`APPROVED` 空文件；`approved_by_user` 日期；`change_log` 和 `rule_changes` 里的 `approved_by: "leader per user 2026-11-09 (lead-dont-ask)"`（模型代签）；检查点报告末尾的“待用户定”文字；`NEXT_SESSION_PROMPT_CN.md`。
- **问题**：哪些必须用户亲自定、哪些可以代签，没有清单；待决事项散在报告正文里，下一个会话不一定看到。

### 2.15 已经显式、不用动的

- 账户引擎里的资金档位、维持线、追保减仓（`capital.py` + 引擎参数）。
- `pipeline.accept` / `freeze_switch` 的判定逻辑。
- 研究版 / 登记版 / 冻结 / 前向记录的生命周期属于 `trader-screens`，本次不碰。

### 2.16 汇总：同一事实的多份副本

| 事实 | 现在的副本数 | 位置 |
|---|---|---|
| 各线当前冻结版本 | 3 | `state.components`、`config.components`、`config.base` |
| 是否待合并 | 3 + 一段文字 | `pipeline.checkpoint`、记账提示词、`state.pending_merge`、`pending_merge_note` |
| 停止条件 | 2 | `pipeline.checkpoint`、`loop.js` |
| 规则指纹 | 2（口径不同） | `PIN_CMD`、`state.rule_fingerprints` |
| 轮次历史 | 4 | `attempts.jsonl`、`state.recent_rounds`、`loop.js history`、记忆文件 |
| 能否开轮 | 5 个判据 | 见 2.1 |
| 行情层是否冻结 | 2 | `state.components.regime`、`config.regime.calendar` |

另一个结构问题：`studies/martin_luk/workflow/` 下的 `bootstrap.py`（58KB）、`status.py`、`frozen_cache.py`、`versions.py`、`version_profile.py`、`history.py`、`capital.py`、`verify.py` 绝大部分是通用逻辑，却写死了 Martin 的路径和系统名。`loop.js` 的默认值也是 `martin_luk` 和 gap-review 的绝对路径。第二位交易员现在无法复用。

## 3. 保留什么、不做什么

**保留不变**（这些是过去两周真正沉淀下来的东西）：

- 尺子和判定：`pipeline.accept`、`freeze_switch`、`funnel.py`、`mainleg.py`，以及 L0–L6 持仓漏斗。
- 架构：一个行情层 + 选股 / 交易 / 衔接三条线 + 合并验收；`common` + `by_state`；联动轮必须做消融。
- 交易员档案九项（WORKFLOW 第九节）和“每项要有来源和衡量列”。
- 数据白名单、总账只追加、阈值只写在配置里、规则由用户掌握。
- `Study` 接口（`arrays / universe / signal / entries / trade / allocate / regime`）。
- 根 `AGENTS.md` 的研究立场和 METHOD_CN。
- 历史轮次的数字和判定一律不回改。

**不做**：

- 不重写任何策略、选股或引擎代码；不动登记版和看板。
- 不新增门禁或尺子。本次重构只改“流程怎么被执行和记录”。
- 不追求把模型判断也自动化：设计和审查仍然由强模型做。

## 4. 方案

### 4.1 五条原则

1. **状态只有一个来源**：每位交易员一份只追加的事件日志 `events.jsonl`。`state.json` 是它的重放结果，属于派生文件，删掉可以重建。
2. **迁移只由代码做**：每个命令先查前置条件，不满足就拒绝并说明原因；满足就写一条事件。模型不直接改状态文件。
3. **模型只在三个点出场**：设计（定格 + 候选）、审查（机器查不了的那几项）、检查点结论（十行白话）。
4. **每个命令的输出不超过一屏**，并且告诉调用者下一步是什么、需要读哪几个文件、各多大。
5. **编排器无关**：`flow` 是唯一的流程实现。终端会话、后台任务、dynamic workflow 都只是调用它的壳。

### 4.2 三台显式状态机

**交易员**

| 状态 | 含义 | 进入它的命令 | 前置条件 |
|---|---|---|---|
| `NEW` | 只有注册表条目 | — | — |
| `DRAFTED` | 目录、档案模板、Study 骨架已生成 | `flow init <trader>` | 注册表里有此人 |
| `APPROVED` | 用户确认了档案和数据白名单 | `flow approve profile`、`flow approve datasets` | `profile check`、`datasets check` 通过 |
| `READY` | 起步清单全部完成 | `flow bootstrap` | `APPROVED` |
| `ITERATING` | 有轮次在进行或可以开新轮 | `flow open` | `READY` 且无未结束的轮 |
| `CHECKPOINT` | 停下等用户 | 由 `flow record` 自动进入 | 任一停止条件 |
| `SUCCESS` | 合并验收达到成功标准 | 由 `flow record` 自动进入 | — |
| `BLOCKED` | 规则漂移、固定卡失败等 | 任何命令的守卫 | 带原因，`flow resolve` 解除 |

`CHECKPOINT → ITERATING` 需要 `flow resume`，它会列出所有未决的用户事项；有“必须用户定”的事项未决时拒绝。

**轮次**

```
OPENED → PLANNED → REVIEWED → PREREGISTERED → RUNNING → RAN → VERIFIED → RECORDED
            │          │                          │        │
            └→ ABORTED ←┴──────────────────────────┴────────┘   （带原因；是否进总账由类型决定）
```

- 轮次有类型 `kind`：`strategy`（策略轮）、`patch`（修工具或补证据，原来的 WF05b/WF05c）、`bootstrap`（起步子步骤）。只有 `strategy` 占用预登记、留出和“同格无进步”计数。
- `REVIEWED` 带结果 pass / rejected；rejected 可以回到 `PLANNED`，次数上限读配置。原来 WF04 的情形就是 `ABORTED(reason=review_rejected)`，照样进总账，避免以后重复同一个想法。
- 预登记时序不再查文件时间：`PREREGISTERED` 事件记下 plan 的 SHA，`flow run` 只接受这个 SHA；留出评测是 `flow run` 内部的最后一步，每个轮次只能触发一次，并写一条 `holdout_used` 事件。

**版本指针**（原 2.5–2.8）

- 一张表：`line × scope → 冻结版本`，加一个合并主线指针和版本号。
- `pending_merge` 不再存储，由“有没有哪条线的冻结版本比合并主线新”算出。
- 保真接受之后的“不得回退段数”记为合并主线上的一个下限字段，`accept` 的输入由 `flow` 组装时带上。
- 行情层的 `candidate / frozen / 证据弱`、`by_state` 是否解锁、“未观测”“待重判”都是这张表里的字段。
- `config.components` 删除；`config.base` 只在起步时读一次，生成 v1 的初始指针。

### 4.3 命令一览

| 命令 | 谁调用 | 用不用模型 | 作用 |
|---|---|---|---|
| `flow status [trader]` | 任何人 | 否 | 一屏：生命周期状态、当前轮次与步骤、版本总表的最新两行、各线离目标多远、未决用户事项 |
| `flow next` | 编排者 | 否 | 输出下一步卡片：该跑哪个命令；若需要模型，给出步骤卡片路径、要读的文件和字节数 |
| `flow init <trader>` | 人或模型 | 否 | 生成脚手架（见 4.4） |
| `flow approve <item>` | **只有用户** | 否 | 批准档案、数据白名单、阈值或规则改动 |
| `flow bootstrap [--step X]` | 编排者 | 否 | 按清单逐项执行起步，幂等，可单步重跑 |
| `flow open --line L [--scope S] [--kind K]` | 设计者 | 否 | 开一轮，分配编号 |
| `flow brief` | 设计者 | 否 | 设计用的摘要：漏斗按层列段、行为卡差距、可达上限、同线同机制的旧尝试、backlog |
| `flow plan --file plan.json` | 设计者 | 否（校验） | 机器校验任务书并登记 |
| `flow review --pass` / `--reject <原因>` | 审查者 | 否（记录） | 记录审查结论 |
| `flow prereg` | 编排者 | 否 | 冻结 plan 的 SHA |
| `flow run` | 编排者 | 否 | 启动计算并**阻塞到结束**；纯配置候选直接跑评测器，需要新代码的才交给 Codex |
| `flow verify` | 编排者 | 否 | 流程与数字核对，全部是脚本 |
| `flow record` | 编排者 | 否 | 调 `pipeline.accept`、写总账、移动指针、编版本号、重出 `VERSIONS_CN.md` |
| `flow checkpoint` | 编排者 | 否 | 生成检查点报告的表格和待决清单，留一个“结论”空位 |
| `flow ledger --line L --mechanism M` | 设计、审查 | 否 | 查询总账，不必读全文 |
| `flow issue add / list / close` | 任何人 | 否 | 流程问题账 |
| `flow adopt <trader>` | 一次性 | 否 | 把现有 `state.json / attempts.jsonl / versions.json` 迁成事件日志 |

需要模型的只有：写 `plan.json` 和一段理由（设计）；看 `flow plan` 校验不了的几项（审查）；在检查点表格下面写十行白话（结论）。

### 4.4 从零到一

`flow init <trader>` 生成：

```
studies/<trader>/
  study.py            # Study 子类骨架，七个接口各带 TODO 和原话引用占位
  notes/RULES_CN.md   # 原话模板（带出处列）
  notes/trades.csv    # 表头
  flow/
    profile.json      # 档案九项模板，每项带 source、measured_by；未填的写 "TODO"
    datasets.lock.json
    events.jsonl
```

起步清单（`flow bootstrap` 逐项执行，每项产出一个小 JSON 凭据，失败只重跑该项）：

| 步骤 | 内容 | 对应旧卡子 |
|---|---|---|
| B1 资料与台账 | 原话带出处、至少 30 笔带日期交易、段表和选择/留出切分冻结并记 SHA | G0 |
| B2 档案 | `profile check` 全过；用户 `flow approve profile` | 第九节 |
| B3 数据 | `datasets check`；用户 `flow approve datasets` | 白名单 |
| B4 原话端到端版 | 每个环节都按原话的最简实现跑通（先整体后局部），dummy 一致性和执行时点单测通过 | METHOD |
| B5 引擎固定卡 | `check_data / check_fills / check_lookahead / check_win` | G1 |
| B6 基线与缓存 | 用 B4 的版本跑漏斗、行为卡、各线可达上限；建冻结缓存；登记 v0（底线）和 v1（底座） | WF00 |
| B7 行情层 | 档案 `regime.enabled` 为真时出候选日历并判冻结；否则跳过 | 行情层 |

说明：

- 没有既有系统的新交易员，v0 = v1 = B4 的原话端到端版；像 Martin 这样有登记版的，v0 = 登记版，v1 由用户在档案 `base` 指定。
- B1–B3 需要模型做资料收集和起草，但每步结束都落到文件，下一个会话从 `flow next` 接着做。
- 起步完成后进入和已有交易员完全相同的循环。

### 4.5 已有复刻的循环

一轮的标准走法（括号里是谁做）：

1. `flow next` → 提示 `open`（脚本）。
2. `flow open --line trading` → `flow brief`（脚本）。
3. 读 brief 和设计卡片，写 `plan.json` + `WHY_CN.md`（**强模型，一次**）。
4. `flow plan` 机器校验 → 不过就按报错改（脚本 + 同一个模型）。
5. 读 plan 和审查卡片，`flow review`（**另一个模型，一次；rejected 最多返工一次**）。
6. `flow prereg` → `flow run`（脚本，后台运行，结束自动通知，不轮询）。
7. `flow verify` → `flow record`（脚本）。
8. 没到停止条件就回到 1；到了就 `flow checkpoint`，再写十行结论（**模型**）。

对应用户提过的三种用法：

- **只练一个环节**：`flow open --line selection`。其余线读冻结缓存，这是 `flow run` 按线强制的计算范围，不靠任务书文字约束。
- **一次改多处**：`--line joint`，plan 里列出涉及的格子；`flow run` 自动追加消融（逐个去掉一个改动），不需要模型安排。
- **一次看清所有方向**：见 4.7 的 backlog。

### 4.6 任务书改成数据

现在一份 PLAN 约 50KB，由 Opus 每轮重写，其中大部分是固定要求。改为：

`plan.json`（模型写，通常 2–5KB）：

```json
{
  "line": "trading", "scope": "common", "kind": "strategy",
  "mechanism": ["close_stop", "slot_release"],
  "quotes": ["RULES_CN ④ ..."],
  "profile_items": ["behaviour_card.hold_days"],
  "compare": "v2",
  "upper_bound": {"value": 4, "how": "..."},
  "candidates": {
    "T1": {"trade": {"stop_on": "close"}},
    "T2": {"trade": {"stop_on": "close"}, "allocate": {"max_open": 9}}
  },
  "needs_code": false
}
```

`WHY_CN.md`（模型写，上限 4KB）：为什么选这一格、和旧尝试差在哪、每个候选的理由。

`flow plan` 的机器校验（把审查清单里能机器查的全部搬过来，多数在 `pipeline.validate_round` 已有雏形）：

- 候选数 ≤ 5；候选只改声明的线，跨线必须是 joint；
- `by_state` 修正在行情层冻结之后才允许，每线每状态不超过档案上限；
- 资金配置不越 `capital`；
- `mechanism` 标签与总账里同线、已失败的轮次重合时，要求 `WHY_CN.md` 里有“差别”一节，否则拒绝；
- `compare` 必须是合并主线或冻结版本，不能是底线 v0；
- 填了 `upper_bound`；`needs_code=true` 时新代码路径在允许目录内、通过 `datasets scan`、有执行时点单测。

留给模型审查的只剩三项：有没有未来函数或读台账的风险；翻译是否贴他的原话（全听 / 听一半 / 看场合）；可达上限的推理站不站得住。

给 Codex 的任务书由模板加 `plan.json` 渲染，固定部分不再经过模型。

**`needs_code=false` 的候选不经过 Codex**：`flow run` 直接用评测器跑配置差异。过去的候选大部分是参数、开关和名额的组合，这一条预计省掉多数 Codex 运行。只有要写新因子、新规则时才启动 Codex，并且任务书里只写“实现这个接口、通过这个单测”，评测仍由 `flow run` 做。

### 4.7 方向清单（backlog）

新增 `studies/<trader>/flow/backlog.jsonl`，每行一个方向：机制标签、对应原话、针对漏斗哪一层、预估可补段数、状态（todo / tried / dead / parked）、关联轮次。

- 起步完成或每个检查点时，由强模型**一次性**把能想到的方向都列出来（回应“步长太小”“一次性构建出所有可优化的方向”）。
- 每轮设计从清单里取，`flow record` 自动回写状态。
- `flow brief` 按“针对的层丢段数 × 预估可补”排序给出前几项。
- “是不是在重复尝试”变成一次查询，不再靠模型读 218KB 总账。

### 4.8 文件布局

```
studies/trader_replication/flow/      # 通用，全部交易员共用
  __main__.py     # 命令入口
  machine.py      # 三台状态机：状态、迁移、守卫（纯函数，易测）
  events.py       # 事件日志读写与重放
  brief.py        # 摘要视图
  planlint.py     # plan.json 校验
  runner.py       # 计算范围、评测器、Codex 单元、阻塞等待
  verify.py       # 核对
  record.py       # 记账、版本、VERSIONS 表
  bootstrap.py    # 起步清单
  scaffold.py     # flow init
  cards/          # 给模型看的步骤卡片：design.md、review.md、checkpoint.md，各 ≤ 2KB
studies/<trader>/
  study.py        # 只放这个人的东西：Study 子类、系统注册
  flow/
    profile.json          # 用户节（目标、底线、接受条件、资金、行情、行为卡）
    datasets.lock.json    # 白名单与 schema，只有脚本读
    events.jsonl          # 唯一事实来源
    state.json            # 派生
    ledger.jsonl          # 总账（由事件派生或与事件同写，二选一，实现时定，只能有一份）
    backlog.jsonl
    VERSIONS_CN.md        # 派生
    rounds/R007/{plan.json, WHY_CN.md, result.json, REPORT_CN.md, work/}
```

从 `studies/martin_luk/workflow/` 上提的通用代码：`status.py`、`frozen_cache.py`、`versions.py`、`version_profile.py`、`history.py`、`capital.py`、`verify.py`，以及 `bootstrap.py` 里与 Martin 无关的部分。留在 Martin 目录的只有 `adapter.py` 里和他的系统、路径有关的内容。

### 4.9 副本合并表

| 事实 | 重构后的唯一来源 |
|---|---|
| 各线冻结版本、合并主线、版本号 | 事件日志 → `state.json` 的指针表 |
| 是否待合并 | 由指针表算出，不存储 |
| 停止条件 | `pipeline.checkpoint`（删掉 JS 里那份） |
| 规则指纹 | 一个函数 `flow.fingerprint()`：只覆盖 `profile.json` 的用户节、`datasets.lock.json`、判定代码、段表、规则核心文件 |
| 轮次历史 | `ledger.jsonl`；记忆文件不再记进度流水，只记“状态看 `flow status`” |
| 能否开轮 | `machine.py` 的一个守卫函数 |
| 用户授权 | `approve` 事件，带 `by` 字段 |
| 流程问题状态 | `flow issue` 维护的当前状态表（历史仍保留） |

规则漂移的处理也简化：规则改动只能通过 `flow approve rules` 进入，它在没有轮次处于 `RUNNING` 时才允许，并同时更新指纹。这样就不会再出现“批准过的改动触发漂移停机”。冻结缓存的身份只含产生缓存内容的代码和数据（WF-012 已这样改，保持）。

### 4.10 用户授权的分级

| 必须用户亲自 `flow approve` | 模型可以自己定并记录 |
|---|---|
| 档案用户节的任何值（目标、底线、接受阈值、资金档位、底座、行情开关上限） | 规则文字的澄清（不改变任何判定结果） |
| 数据白名单的增删改 | 工具修复、补丁轮 |
| 改尺子或判定代码 | 选哪一格、哪些候选 |
| 冻结登记、改看板 | 把分支标为诊断起点 |

代签（`leader per user`）只允许出现在右列。11-09 的保真接受阈值是代签进用户节的，重构后这类改动会被 `flow` 拒绝，改为在检查点列为待决事项。这一条和记忆里的“当 leader、别反复问”不冲突：方向和推进仍由模型负责，只有尺子本身需要用户点头。

### 4.11 skill 文档瘦身

- `SKILL.md` 控制在 60 行以内：什么时候用；两条入口（`flow init <trader>`、`flow next`）；八条不变量（见第 6 节）；指向 references。
- `WORKFLOW_CN.md` 拆成：`RULES_CORE_CN.md`（不变量和各线尺子的含义，目标 ≤ 6KB）和 `flow/cards/` 下的三张步骤卡片。阈值、清单、命令行这些内容搬进代码和 `flow` 的帮助输出。带 `WF-0xx` 编号的补丁条款，能变成校验的变成校验，剩下的并入对应卡片。
- 旧的 G0–G6 表和 `legacy` 说明移到 `METHOD_LEGACY_COVERAGE_CN.md`，SKILL.md 不再混排。
- `METHOD_CN.md`（43KB）保持按需阅读，设计卡片里只引用具体小节。

### 4.12 dynamic workflow 怎么办

决定：**不用，也不留壳**。

- 过去两周它一次也没真正运行；VS Code 扩展会话里没有这个工具。
- 状态下沉以后，它能提供的只剩“循环调用”，而它的每一步都要起一个 agent，量、等待、核对、记账这些不需要判断的步骤也要花模型的钱。
- 留着就是两套流程（脚本一套、JS 一套），这正是现在“同一规则两处实现”的来源。
- 想要“一条命令连跑几轮”：让一个后台会话循环执行 `flow next`，到检查点停下。会话断了，下一个会话从盘上接着跑。
- `.claude/workflows/trader-replication-loop.js`、`tools/mock2.js`、`mock3.js`、`wfcheck.js`、`run_mocks.sh` 全部删除，状态机的测试改为 `machine.py` 的 Python 单测。

## 5. token 预算

| 措施 | 现状 | 重构后 |
|---|---|---|
| 会话形态 | 一个会话跑多轮，170–300 次 Bash | 一轮一个短会话或一个子 agent；状态在盘上，清上下文不丢东西 |
| 每轮模型调用 | 6 个 agent，审查返工时到 11 个 | 设计 1 + 审查 1（返工最多再加 2） |
| 规则阅读 | 每个 agent 读 29KB 规则 | 只读当前步骤的卡片（≤ 2KB）和 `flow` 输出 |
| 配置阅读 | 2MB 的 `config.json` | `profile.json`（行为卡按年和状态分文件后主体约 10KB）；`datasets.lock.json` 模型不读 |
| 总账 | 218KB 全文 | `flow ledger` 查询，返回几行 |
| 现状表 | 87KB 的 `STATUS.json` | `flow brief`，一屏 |
| 轮次产物 | 约 215KB | `plan.json` + `WHY_CN.md` + `result.json` + 报告，目标 ≤ 30KB；明细留在 `work/` |
| 等待计算 | 模型轮询、定时唤醒 | 后台命令，结束才通知 |
| 核对、记账、量 | 3 个模型 agent | 脚本 |
| Codex | 每轮一次，max 推理 | 只有 `needs_code=true` 才启动；任务范围是“实现接口 + 过单测” |
| 进度查询 | 定时唤醒大会话读日志 | `flow status` 一行；需要定时汇报时用便宜模型或直接 shell |

目标值（需实测验证，不是保证）：纯配置轮 Claude 侧缓存读 ≤ 3M、新输入 ≤ 150K，相当于现状的十分之一以下。`flow record` 把每轮的模型步骤数和读入字节数记进事件，检查点报告里列出，超出目标时提示。

## 6. 实现时不能破坏的不变量

1. 策略侧代码不读他的台账、票名、日期、段表；测试台喂他的票只用于评执行。
2. 只用 `datasets.lock.json` 登记的数据；只用日 K；不拉新数据。
3. 选择年只用于选择，留出年每轮只测一次且不进入下一轮设计的输入。
4. 每轮最多 5 个候选，参数取整数或常见值；预登记先于运行。
5. 阈值只在 `profile.json`；判定只由 `pipeline.accept` 给出；总账只追加。
6. 底线参照（v0）只作比较，不作任何一条线的起点。
7. “收益更好但更不像他”只能记为探索分支；行为和持仓覆盖是门槛。
8. 历史轮次的数字、判定、报告不回改；迁移只搬指针和总账。

另外沿用仓库规范：4GB VPS，同一时间一个重计算、`CPUQuota` 限制；文档中文、代码英文；运行时只用标准库（评测部分可用 numpy）；`custody/tests` 每次都跑。

## 7. 实施顺序

每一步单独一个 PR，各自能验收，前一步不依赖后一步。

| 步骤 | 内容 | 验收 |
|---|---|---|
| R1 | `events.py`、`machine.py`（三台状态机和守卫）、`flow status / next`（只读）；`flow adopt martin_luk` | 重放后的指针表与现在的 `state.json.components`、`versions.json`、`current_version` 一致；非法迁移的单测全部被拒；`config.components` 的过期值被迁移报告点名 |
| R2 | 拆 `config.json`；`flow brief / ledger`；规则拆成核心文件和卡片；`SKILL.md` 瘦身 | 判定结果逐位不变（对 WF01–WF05 重算 `accept`）；模型走完“设计”一步需要读入的字节数 ≤ 30KB |
| R3 | 轮次命令：`open / plan / review / prereg / run / verify / record / checkpoint`；`planlint.py` | 用 WF03（交易线）和 WF05（联动轮）的候选重放一遍，判定与原记录一致；预登记后改 plan 被拒；留出第二次触发被拒 |
| R4 | 通用代码从 `martin_luk/workflow/` 上提；`flow init / bootstrap` | 换一位已有台账的交易员（建议 Dan Zanger，R10–R13 的资料现成）从 `flow init` 走到 `READY`，不改通用代码；Martin 的测试全过 |
| R5 | 配置候选评测器（不经 Codex）；`backlog.jsonl`；机制标签的重复检测 | 一个纯配置轮全程不启动 Codex；总账里 130 行补上机制标签（可由模型一次性标注后人工抽查） |
| R6 | 流程问题账一次性分诊 | 92 条 open 逐条标注：已被新设计消解 / 转为校验 / 仍需用户定 |

旧 `loop.js` 和 mock 脚本在 R3 合入时删除，不等 R6。

**分两段做，中间设一个验证点**：

- 第一段 R1–R3：只服务 Martin。做完后用新流程跑一轮真实的 Martin 策略轮，量三件事（见下）。
- 三件事都过了才做第二段 R4–R6。没过就先修第一段，不往上叠通用化。

**重构自身的验收**（不看代码写得多漂亮，只看这三条）：

1. 一个全新的会话只跑 `flow status`，就能说对：当前版本、卡在哪条线、上一轮试了什么、有哪些事在等用户。
2. 一个纯配置的策略轮，Claude 侧缓存读 ≤ 3M token，全程不启动 Codex。
3. 第二位交易员从 `flow init` 走到可以开轮，不改一行通用代码（R4 的验收）。

### 实现中定下的三条澄清（2026-11-11，第一次实现暂停后补）

1. **历史判定按当时的规则重放。** “逐位一致”指：用该轮当时固定的配置和判定规则重算，得到该轮当时记录的判定。迁移时历史判定直接取自原始记录，不用今天的规则重判。WF01 的 W1E、WF02 的 W2A 用今天的配置会变成“保真接受”，这是 11-09 之后新增的规则造成的，不是迁移错误；两者仍记为探索分支，迁移报告里单列“按现行规则会不同”的清单，只报告。
2. **包名用 `rflow`**，不碰已有的 `studies/trader_replication/flow.py`。每位交易员自己的目录仍叫 `flow/`。
3. **“只用日 K”指不用小时线和分钟线。** 白名单里按日的数据（如 `trader-options-v1` 的期权日成交量）可以用。v1、v2 的截断对比要对真实的选股上游（IE47 原始实现）做；只截断已保存的名单只能证明下游执行不看未来，这种情况写成“下游已验证、选股上游未验证”，不算 G1 通过。
4. **对照的基准是机器凭据，不是报告正文。** 逐位一致的对象依次是 `versions.json` / `VERSIONS_CN.md`、各轮保存的 JSON 凭据、当轮判定记录。报告正文里的表和凭据不一致时以凭据为准，差异列进迁移报告，原报告不改。已知一处：WF00 报告第 5 节把 v1 的 2025 年漏斗写成 L0=0、L1=5，凭据和重算都是 L0=1、L1=4（CRCL 这一段，原因是不在池内或无价格）；WF02、WF05 的报告也把它记为 L0，L2–L6 和峰前持有不受影响。
5. **验收差异不挡实现。** 只有 `VERSIONS_CN.md` 的版本数字或当轮判定对不上才停；其余差异记入迁移报告后继续。

## 7A–7C. 衡量标准、硬性要求与数据依赖

已移至 [复刻衡量标准与数据契约](../skills/trader-replication/references/STANDARD_CN.md)。

## 8. 已经定下的事

以下由仓库负责人定，实现时照做，不必再问。

| 事项 | 决定 | 理由 |
|---|---|---|
| Martin 的策略轮 | **暂停**，R1–R3 完成前不再用旧流程开新轮 | 旧流程每轮约 4000 万缓存读，继续跑是在为一套要删的流程付费 |
| WF06（任务书已写、未运行） | 标为中止，方向写进 backlog，不丢 | 不迁移半截轮次；它要验证的想法在新流程里是一个纯配置轮 |
| dynamic workflow | 不用、不留壳（4.12） | 见 4.12 |
| 防漂移 | 从“模型每轮自查指纹”改成“脚本守卫拒绝非法操作” | 防漂移没有错，错在让模型执行；守卫零 token，且不会漏 |
| 用户节代签 | 禁止（4.10），`flow` 直接拒绝 | 尺子是用户的；模型负责方向和推进 |
| 第二位试点交易员 | Dan Zanger | 台账和 R10–R13 资料现成，能最快暴露通用代码里残留的 Martin 假设 |
| 流程问题账 | R6 一次性分诊；之后新问题优先变成脚本校验，不再往规则文件加条款 | 92 条 open 里大半是流程自己造成的 |
| 旧 WF00–WF06 目录 | 原样保留为历史；新轮次用新布局和新编号前缀 `R` | 历史数字和判定不回改 |
| 本次重构不做的事 | 不动策略、选股、引擎、尺子、看板；不新增任何门禁 | 这次只改“流程怎么被执行和记录” |

**要用户点头的四件事**（都是尺子本身，负责人不代定；每条给了建议）：

| # | 事项 | 建议 |
|---|---|---|
| 1 | 11-09 的“保真接受”两个阈值（`accept.merge.fidelity_*`，都取 0.1）是模型代签写进用户节的。v2 不是按它接受的（WF05 走的是常规条件），目前还没有版本用过它 | 补一次确认。确认前不用保真方式接受任何版本 |
| 2 | 账户线：档案写对数差 ≤ 0.3（约 74%），用户原话是“复刻到 80% 以上”（对数差 0.223） | 改成 0.223，和原话一致。现有版本的判定不受影响（2024 年 v2 是 0.12，两条线都过；2025 年两条线都远没到） |
| 3 | 多空比例要不要计入行为达标项 | 计入，但只在他该年公开样本 ≥ 30 笔时计（2025、2026 够，2024 不够） |
| 4 | 要不要给当前主线版本开前向影子记录：每天收盘后用看板已有的数据多跑一个版本、只记不推送 | 开。这是第三层唯一的独立证据，越早开始越值钱；不新增取数。属于定时任务，按规范需要用户同意 |

## 9. 证据索引

- 规则与脚本：`skills/trader-replication/SKILL.md`、`skills/trader-replication/references/WORKFLOW_CN.md`、`.claude/workflows/trader-replication-loop.js`。
- 判定代码：`studies/trader_replication/pipeline.py`（`accept` 330 行起、`checkpoint` 413 行起、`freeze_switch` 444 行起、旧状态机 `allowed_actions` 271 行起）。
- Martin 的流程目录：`studies/martin_luk/workflow/`（`state.json`、`config.json`、`attempts.jsonl`、`versions.json`、`status.py:readiness`、`rounds/WF00…WF06`）。
- 流程问题账：`skills/trader-replication/references/workflow_issues.jsonl`（文中引用 WF-010、012、015、016、019、027b、092）。
- 会话记录：`/root/.claude/projects/-opt-opend-us-options/`（a6aaa465 搭 workflow 与 WF00；541317c8、fd242255、2bf2362e 是“走偏、兜圈”的主要会话）和 `/root/.claude/projects/-opt-opend-us-options--claude-worktrees-gap-review/`（902f9f8b、8e3eb46e、1f90ec92、5d384615、eb9fe596 是 11-09 手工编排的 WF01–WF06）。
