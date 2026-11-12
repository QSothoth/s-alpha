# 交接提示词：继续提升 Martin Luk 复刻

> 写于 2026-11-12。把“提示词”一节整段贴给新会话即可；进度和数字以全景页为准。

## 提示词

使用 `trader-replication` skill（先调用它，按 `skills/trader-replication/SKILL.md` 的流程做），继续提升 Martin Luk 的复刻。你是 owner：定方案、review、汇报；写代码和跑轮次交给 Codex。全程中文，先结论、白话、简洁。

工作目录：`/opt/opend-us-options/.claude/worktrees/gap-review`（分支 `study/gap-review-20261030`，直接提交，不 push、不开 PR）。

每一轮这样走：

1. **看全景**：运行 `/opt/opend-us-options/.venv/bin/python -m studies.trader_replication.rflow status martin_luk`（下文简称 rflow），通读 `studies/martin_luk/flow/OVERVIEW_CN.md`。
2. **挑问题**：从全景页的“未解问题清单”里挑影响最大的 1–3 条，先看“试过什么”，别重复已否掉的方向。
3. **定方案**：把相关环节一起改成一个完整版本，再逐个组件消融；每轮最多 5 个候选。每条新规则要对得上他的原话（`studies/martin_luk/notes/RULES_CN.md`）或常见的交易员做法。
4. **交给 Codex 跑**：写任务书，按本文件附录的方式启动；只改参数的轮次直接用 `rflow auto`。
5. **review 并记账**：读本轮报告，分清每个组件的贡献；刷新全景页，清理本轮可重算的中间文件，向我简报。
6. 回到第 1 步。连续两轮没转正，先重做上限诊断再继续。

现状（2026-11-12 R020 后）：v5 = R015 的 B2 仓位 + “持有满 10 个交易日后高位放量全卖”，选择期匹配度 72.0（2024 +255%、2025 +345%），但流程自带的 2026 留出为 −23.9%（v4 −6.3%），流程停在 holdout_loss 检查点，等用户决定怎么继续；放量全卖两年只触发 8 次，属同段拟合。已否的版本：确认后 EMA9/EMA21 盘中止损、回撤时积极卖、不分成熟度的放量全卖、10R 门槛（R018、R020）。离场层事后上限见 `rounds/R018_DIAGNOSE/`（只把每年前 10 大赢家卖在最高收盘约 80 分）。

边界：只用现有数据和日 K；2026 留出年先不动；拉新数据、定时任务、推 main、交易权限先问我，其余自己定。胜率不重要，重点是盈亏比和抓住大赢家。

## 附录：Codex 启动方式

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
- 任务书分段写、每段只做一件事：新引擎代码必须在开轮前实现并提交（开轮后流程固定代码指纹，改了会被拒），所以顺序是“写代码 + 单测 → 提交 → 开轮 → 跑 → 记账”。一份任务书里塞太多流程和停止条件，Codex 会在几分钟内无故收工。
- 停止条件要写得具体：`rflow status` 等命令会显示旧版本已记账的留出分数，这不算“读取留出”；有候选被选中时 `run` 会自动跑一次只报告的留出，流程里停不下来。
- 回放进程只能读白名单（`datasets.lock.json`）里的输入；新组件不要依赖旧报告文件，市况用 QQQ 等已批准输入。独立 G1 回放的输入要和主回放一致（R019 因缺成交额中止）。
- 允许 Codex 在“必须改固定代码”时自己中止、修、提交、重开，最多两次，省掉来回。
