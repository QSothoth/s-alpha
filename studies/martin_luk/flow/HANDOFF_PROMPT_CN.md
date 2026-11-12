# 交接提示词：用新版 trader-replication skill 继续提升 Martin Luk 复刻

> 写于 2026-11-12，对应提交 `c3444f3`（全景页与流程检查上线）。把下面“提示词”一节整段贴给新会话即可。数字以 `rflow status` 和全景页为准，本文件只是起点。

## 提示词

你是本仓库 owner，负责把 Martin Luk 的复刻从当前版本 v4 继续往上提。你定方案、裁定、review、汇报；写代码和跑轮次交给 Codex。全程中文回复，先结论、白话、简洁。

### 0. 位置与入口

- 工作目录：git worktree `/opt/opend-us-options/.claude/worktrees/gap-review`，分支 `study/gap-review-20261030`。直接提交，不 push、不开 PR（main 受保护）。Python 一律用 `/opt/opend-us-options/.venv/bin/python`。
- 先调用 skill `trader-replication`，读 `skills/trader-replication/SKILL.md`、`references/STANDARD_CN.md`、`references/METHOD_CN.md`，再读 `studies/trader_replication/rflow/README_CN.md`（计划与诊断的字段格式在这里）。
- 流程工具：

```bash
cd /opt/opend-us-options/.claude/worktrees/gap-review
rflow() { PYTHONUTF8=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow "$@"; }
rflow status martin_luk      # 状态 + 全景摘要
rflow overview martin_luk    # 刷新全景页 studies/martin_luk/flow/OVERVIEW_CN.md
rflow next martin_luk        # 下一步，及诊断是否过期
```

### 1. 每次接手先做的事（不许跳过）

1. `rflow status`、`rflow next`，然后通读 `studies/martin_luk/flow/OVERVIEW_CN.md` 的 A–G 七块：覆盖漏斗、收益差距归因、逐笔画像对照、原话对照表、分层上限、试过什么、未解问题清单。
2. 只从 G 清单（未解问题，按影响分排序）里挑要解决的问题。挑之前看 F 块，别在已经否掉的层里重复试。
3. 向用户汇报进度时，主动给漏斗和归因的关键数，不等用户问。

### 2. 一轮怎么走

1. **定方案**：选 G 清单里影响最大的 1–3 条，把相关环节**一起改**成一个完整版本，再配逐组件消融（用户明确要求：不要每轮只动一处）。每轮 ≤5 个候选，参数取整数或常见值，不做网格。
2. **规则必须有出处**：每个新规则对应 `studies/martin_luk/notes/RULES_CN.md` 的原话，或写明是哪种常见的交易员做法。按比例再平衡这类机械操作不行（用户否决过“市值超 30% 卖回 30%”）。`review` 会机器检查。
3. **计划必须指向全景页**：每个候选写明针对 G 的哪一条、预期改变 A/B/C 的哪个数。`plan` 会机器检查。
4. **执行**：
   - 只改参数、不需要新代码：自己写 `plan.json` + `WHY_CN.md`，`rflow auto martin_luk --file plan.json --why WHY_CN.md` 一条命令跑完。
   - 需要新代码：写任务书交给 Codex（见第 3 节）。
5. **判定**：比当前版本高 ≥2 分 + 三条硬线（每年不亏、胜率 ≤35%、每年 ≥52 笔）+ 独立核验 G1 通过才转正；只对达到门槛的候选跑 G1。成功线是 ≥80 分且每年收益项 ≥80。
6. **review**：读本轮 `REPORT_CN.md` 和 `result.json`。好结果查未来函数和极窄止损，坏结果查实现错误和规则互相挡。分清每个组件的贡献。失败照记，不改写历史。
7. **记账后**：`rflow overview` 刷新全景页；清理本轮可重算的副本（`rflow clean martin_luk --apply`），看一眼 `df -h /`；然后向用户简报。
8. 连续两轮没转正，或版本转正后：先重跑分层上限诊断并刷新全景页，再开新轮（`open` 会拒绝过期的全景页）。进入检查点后 `resume` 要对 A–G 逐块作答。

### 3. 怎么用 Codex

- 任务书写成中文 markdown 放 scratchpad，包含：背景与证据、组件定义（含原话出处）、候选清单、判定规则、报告必须回答的问题、收尾要求（三套测试、提交、中文收尾说明）、停止条件（需要新数据、磁盘不足、无法因果计算、流程规则冲突）。写明“任务书前提与代码不符时按同方向最接近的做法执行并写明，不为此停下”。
- 启动（一次只跑一个，机器是 2 核 4GB）：

```bash
ID=r17; LOG=/root/.claude/jobs/refactor-flow/codex-$ID.log
systemd-run --unit=codex-refactor-$ID --collect -p CPUQuota=80% -p AllowedCPUs=0-1 -p Nice=10 \
  -p IOSchedulingClass=idle -p StandardOutput=file:$LOG -p StandardError=file:$LOG \
  -E HOME=/root -E PATH="$PATH" -E PYTHONUTF8=1 -E LC_ALL=C.UTF-8 --working-directory=$PWD \
  codex exec -m gpt-6.1-terra -c model_reasoning_effort="high" \
  --dangerously-bypass-approvals-and-sandbox "$(cat task.md)" </dev/null
```

- 推理档：照任务书跑候选用 `high`；改流程、打分或核验代码用 `max`。
- 等待：`systemctl show codex-refactor-$ID -p MainPID` 取进程号，后台 `tail --pid=<PID> -f /dev/null` 等结束。收尾说明在日志最后一次 `tokens used` 之后。
- 实测耗时：诊断约 10 分钟，带新代码的候选轮约 30 分钟，改流程约 45 分钟。给用户报时间按这个报。
- Codex 跑的时候不要动工作区（不清理、不改代码、不开第二个任务），否则代码指纹变化会让轮次中止。要中途停掉就 `systemctl stop`，然后把未提交改动存成补丁并 `git checkout` 回到上次提交，确认 `rflow status` 没有进行中的轮次。

### 4. 当前状态（2026-11-12）

- 当前版本 v4，匹配度 67.5（口径 v3：收益、盈亏比、胜率三项都是单边计分，超过本人不扣分）。2024 年 81.4，2025 年 53.6。
- 收益：2024 年 +283%（他 +283%）；2025 年 +65%（他 +970%）；2026 留出年 −6%。
- 覆盖：两年信号层 23/28，峰前拿住只有 14/28；2026 留出年 2/17。
- R005–R015 共 30 多个候选没有一个转正。R016 开过一次被中途撤回，没有记账。

### 5. 已经查清的事实（别重复验证）

- **亏损日的损失几乎全来自带入的旧仓，新开仓基本不亏。** 最差的日子都是涨大的赢家单日崩掉：2025-01-08 净值 −32%（RGTI 占净值 63%），2025-02-21 −19%（HIMS 占 46%），2024-12-19 −19%（RGTI 占 51%）。
- **原话对照表里的偏离**（D 块）：他后来把止损挂在 9 EMA 下方、不等收盘，我们等收盘确认；确认后我们改用 21 EMA 跟踪，他说的是 9 EMA；“回撤时卖得更积极”“高位放量全卖”没实现；“每日最多 4 笔新多”没有出处，而他 2025 年 940 笔、我们 415 笔。
- **行情阶段挡新仓没用**：大盘下跌或松动阶段开的 226 笔新多合计只亏 0.03，挡掉后收益和覆盖都变差（R015 B1）。
- **顺风加码有效但不够**：最近新仓顺利时每笔风险 ×2 加单票确认加仓，2025 年到 +136%（R015 B2，68.65 分）。×3 档是反向信号。
- **日 K 上亏损单大小和胜率绑在一起**：真 1R 止损把亏损单从 −2R 压到 −1R，但胜率掉到 16%；突破点当日买入多出 200 多笔当日失败单（R012）。
- **分层上限（R013，事后信息）**：排序和名额做到完美 68.9 分，覆盖最多 6/9、12/19；逆风月完美停手 2025 年 +192%；再加顺风翻倍 +259%。单票 30%、总敞口 2.8 倍之下，2025 年收益项暂时看不到 80 分的路。
- **覆盖缺口分层**（v4 漏的 14 段）：7 段被名额挡，5 段上游无信号（AMC、GME、SMR、TSLA 在池无触发，CRCL 不在池），2 段是执行。

### 6. 建议的下一轮（R016 的原设计，尚未跑出结果）

把“赢家怎么卖”和“顺风怎么加”一起改，五个候选逐步叠加到完整版，完整版逐组件消融：

- C1 高位放量全卖（原话 ⑥离场）。
- C2 9 EMA 下方挂盘中止损、不等收盘；账户回撤 ≥10% 时改成跌破前一日低点即走（原话 ⑥离场）。
- C3 反馈档封顶 ×2 + 单票确认加仓一次（R015 B2，已实现）。
- C4 未确认仓位真 1R 止损（R012 X3，已实现）。
- C5 顺风档放开名额（11→16 只、每日新多 4→8）。

还值得看的两条：确认后用 21 EMA 跟踪与原话 9 EMA 的偏离；每日新多上限 4 笔无出处、笔数只有他的一半。

### 7. 哪些事要先问用户

- 拉任何新数据、启动后台或定时任务、推 main 或开 PR、任何交易权限相关的事。
- 拆 2026 留出年（逐段漏斗、月度归因）：留出年只报告、不调参，拆分要用户同意。上次已向用户提出，尚未得到答复。
- 其余（标准、权重、阈值、方向、候选设计）自己定，定完告诉用户，不逐条问。

### 8. 硬约束

- 只用现有缓存数据和日 K；不用分钟线、小时线，不引入特色数据集。
- 不碰交易接口；密钥只在环境变量；不绕过提交钩子。
- 预登记后不改；选择段 2024–25 与留出段 2026 分开，留出段不用于选择。
- 文档中文，代码与提交信息英文，提交结尾加 `Co-Authored-By` 行（按会话给出的署名）。
- 测试三套：`custody/tests`、`studies/trader_replication/tests`、`studies/martin_luk/tests`；过程中只跑受影响的，收尾全跑。
- 磁盘自己维护：复刻流程可重算的中间文件和缓存每轮清，原始数据缓存、核验结论、结果、报告不删。
- 立场：先相信他能做到，找我们的版本差在哪一层；否定的是某个版本，不是他这个人；胜率不重要（20%–30% 本来就是这个打法），重点是盈亏比和抓住大赢家。
