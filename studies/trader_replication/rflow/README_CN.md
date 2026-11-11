# Martin 轮次流程

入口是 `/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow`；下面用 `flow` 简称。先用 `flow status martin_luk` 和 `flow next martin_luk` 查看当前状态，再按 `next` 的提示操作。

轮次命令依次为 `open --line <线> [--scope <范围>] [--kind strategy|patch|bootstrap]`、`plan --file <plan.json> [--why <WHY_CN.md>]`、`review --pass` 或 `review --reject <原因>`、`prereg`、`run`、`verify`、`record`。需要停下时用 `abort --reason <原因>`；无进行中轮次时可用 `checkpoint` 生成检查点报告。`open` 默认范围 `common`；联动轮用 `--line joint`，范围可传按线的 JSON 对象。

检查点将待决事项标为阻断或不阻断；只有阻断事项会挡住 `resume`。现有四项待决事项均不阻断，旧事件中的同名事项也按此分类。由用户运行 `flow approve '<事项>' --by user` 记录批准，或 `flow decision '<事项>' --value '<决定>' --by user` 记录其他决定；两者都要求明确声明 `by=user`，决策记录本身不等于批准。其他交易员可加 `--trader <交易员>`。保真接受只有在用户批准 `fidelity thresholds` 且档案中两项阈值与批准时一致时才可用；通常接受不受影响。`--by` 是调用者的声明，不是身份认证。

任务书填写线、范围、轮次类型、机制、原话、档案项、比较版本、可达上限、候选和 `needs_code`。`WHY_CN.md` 写理由和重试差别。当前 `run` 还要求任务书显式指定已审查的 `worker` Python 文件，以及 `selection_rule: "max_primary_then_first"`。评测代码实现 `evaluate(plan, candidate, phase, cfg)`，返回候选凭据；`phase` 分别为 `selection` 和 `holdout`。新增代码需要登记 `code_paths` 和 `timing_tests`；预登记前会实际运行测试。任务书、理由及代码的摘要在预登记后受检查。

运行逐个候选启动独立的冻结数据进程，限制内存、CPU 和线程，运行前检查可用磁盘及内存；满足条件的选择年候选最多触发一次留出。联动轮会从每个候选逐项去掉一个配置值，生成只在选择年计算的消融对照；评测代码通过同一 `plan.candidates` 读取这些生成项，它们不参与候选选择。当前固定配置对应的比较记录由冻结缓存构造，脚本调用既有 `pipeline.accept` 复算判定。未经用户确认，保真方式不会被用来接受版本。版本级别是展示读数，不参与接受判定。

比较记录通过档案的 `flow_adapter` 登记 Martin 适配器，从当前指针对应的冻结缓存重建；不会要求新档案与旧 `config.json` 全文相等。数据锁仍须与缓存身份相符，行为对照使用当前档案的行为卡和容差。联动比较只计选择年末已完成的段，版本总表的完整年度段数另列。更换冻结选股或选择年而缺少对应缓存时会拒绝，不能沿用不相容的基准。

## 当前边界

- 本步骤只接 Martin 和显式评测代码；纯配置候选的内置评测器属于 R5，尚未实现。不能把这里的示例当作已经完成真实策略轮验证。
- 任务书的跨线校验和记录时的组件范围校验已经实现，但还没有强制评测代码的全部计算只读取未修改线的冻结缓存。
- `verify` 检查评测代码返回的 G1 四项结构、截点、数量和状态，但不会独立从交易轨迹和上游输入重做整套 G1；评测代码是否真实完成截断对照，仍需凭据审查。策略运行时对台账读取的限制依赖评测代码使用现有 funnel 上下文，不能覆盖绕过该上下文的调用。
- 选择阶段不传留出年档案并禁止读取对应行为卡，但白名单面板可能同时含有留出年的行；目前没有在数据接口层强制裁掉这些行，须核查评测代码没有将留出信息用于选择。
- 所附 WF03/WF05 回放调用当轮引擎及固定判定规则，核对的是已有候选；轮次状态机的完整进出仅用合成单测验证。本次按要求没有开新策略轮或跑 WF06。

`REFACTOR_STATUS_CN.md` 列出迁移核对、实际输出与未完成事项。旧 `workflow/` 的配置和 WF00–WF06 是历史凭据，不能用新流程覆写。
