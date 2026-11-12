# Martin 轮次流程

入口是 `/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow`，下文简称 `flow`。先用 `flow status martin_luk`、`flow next martin_luk` 和 `flow brief martin_luk` 查看版本匹配度、下一步及历史。

轮次命令依次为 `open --line <线> [--scope <范围>] [--kind strategy|patch|bootstrap]`、`plan --file <plan.json> --why <WHY_CN.md>`、`review --pass` 或 `review --reject <原因>`、`prereg`、`run`、`verify`、`record`。需要停下时用 `abort --reason <原因>`；无进行中轮次时可用 `checkpoint` 和 `resume`。`open` 默认范围为 `common`；联动轮使用 `--line joint`。

任务书声明线、范围、机制、原话、档案项、当前完整版本、可达上限、候选和 `needs_code`。`WHY_CN.md` 写设计理由和重试差别。选股、交易、衔接和联动轮的 `selection_rule` 为 `max_score_then_first`；行情层仍用 `max_primary_then_first` 和原冻结规则。

候选在其余线冻结时按完整账户计分；覆盖仅用选择期末已完成的段，候选和当前版本逐段核对并另报待定数。相对当前版本增分并通过三条硬线后，再独立核对 G1。G1 通过后才可接受；多个合格候选取最高分。`run`、`verify` 和 `record` 使用 `rflow.scoring` 复算；`pipeline.accept` 保留给历史重放。接受非行情候选后登记新的完整版本及选择期凭据。留出只测一次，只检查是否亏损，不参与选择。分数公式、权重与成功标准见[衡量标准](../../../skills/trader-replication/references/STANDARD_CN.md)。

检查点只被阻断事项挡住。用户可以通过 `flow decision '<事项>' --value '<决定>' --by user` 记录决定；用户明确授权负责人的标准事项可以用 `--by owner --authority '<授权依据>'` 记录。调用者声明的 `--by` 不提供身份认证。2026-11-11 的四项决定已经记入事件，前向记录暂不开。

未指定 `worker` 时，使用档案登记的配置评测器。Martin 支持交易、衔接和联动轮的 `trade`、`allocate` 配置，Q1/Q2/Q3、C2/M3/P30 开关，以及 `trade.short_mode` 的 `Z15` 和 `F50`。修改原生评测器时，在任务书设置 `needs_code=true` 并登记 `code_paths` 和 `timing_tests`。流程在预登记前运行测试，再固定代码摘要。任务书、理由、评测器、评分实现、评分凭据及登记代码的摘要在轮次中受检查。

已记录组件的缓存由事件中的摘要和数据身份校验，缓存内保留生成时的代码指纹。后续代码变更不会改写旧指纹；新轮次另行固定当前代码，并须核对新实现是否重放当前基准。

原生评测器的已接受轮次若因旧流程缺陷漏存缓存，可在无进行中轮次时运行 `repair-cache <交易员> --round <轮次>`。命令核对原计划、代码、输入、结果和 G1，使用原结果补写缓存并追加修复事件；不重跑评测或改变判定。仅支持该轮接受的版本仍为当前版本的情况。

运行逐候选启动独立的冻结数据进程，限制内存、CPU 和线程，运行前检查磁盘及内存。联动轮逐项去掉一个配置值生成选择年消融，不参与候选选择。独立 G1 核对数据、上下游截断、成交价和已平仓胜率。隔离副本可用 `--directory <flow副本路径>`。

任务书设置 `g1_all=true` 时，流程依次为每个候选运行独立 G1；否则先按匹配度筛选，再检查可能被接受的候选。G1 结果不改变匹配度公式。

## 当前边界

- 2025 完整段表有三段到 2026 年才到峰前。转正用已完成的 19 段，另报 3 段待定；不得用留出数据补选择期缺口。完整 22 段口径只在留出后的版本总表单列。WF05 的 J1、J2 可按截断凭据算转正分，但没有各自的独立 G1 凭据。
- 配置评测器和独立 G1 只接 Martin 冻结 IE47 与现有选择年；自定义评测代码尚无独立 G1 适配。空头 G1 在独立截断面板上重算股票池、行情开关、入场水平和执行账本，并将上游数组纳入截断比较。未开启定时任务。
- 准备层为 E8 数量读取数据锁中已有的快照并核对摘要。选择进程读取截断副本，运行守卫基于 Python 审计钩子，不是操作系统级沙箱，无法证明所有原生代码或内存传递均不可绕过。
- 前复权后的截断不能验证后续公司行动对历史价格的影响；名单快照不覆盖期间退市股。已反复查看的 2026 留出*不是独立样本外。

[状态报告](REFACTOR_STATUS_CN.md)列出历史候选排序和验证结果。旧 `workflow/` 的配置及 WF00–WF06 是历史凭据，不能用新流程覆写。
