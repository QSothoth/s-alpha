# 统计机会研究与发现原型

归属 [opportunity-research](../../skills/opportunity-research/SKILL.md)，遵守 [studies 规范](../AGENTS.md)。当前是一次性发现原型和描述性复算，不接交易执行。统计结论、OpenD 实测与数据路线见[研究报告](reports/FEASIBILITY_20261027_CN.md)，EP0 定义见[预登记](notes/EP0_PLAN_CN.md)。

整体目标覆盖公司消息、资金供需、异常行情、价差收敛及经济联系，见[机制与实证初筛](reports/OPPORTUNITY_MAP_20261027_CN.md)。下面两个命令是已有的盘前实施例，未实现其他类别的自动发现或验证；解禁不作默认研究重点。

```bash
# 仅在美股盘前运行。上下各取十条、最多两只补新闻，不订阅或启动定时任务。
/opt/opend-us-options/.venv/bin/python -m studies.opportunity_events.research discover --count 10 --news 2 --output data/opportunity-events/discovery-new.json

# 固定历史诊断，使用已有本地数据，不联网。输出路径必须不存在。
python3 -m studies.opportunity_events.research pilot --output data/opportunity-events/ep0-new.json

# 按需单次并发拉取 8 路免费公开源（华尔街见闻、证监会、美联储、Bloomberg 6 频道、Reuters、Polymarket、Telegram 3 频道、Hacker News），统一按 score >= 3 过滤，不启定时任务。
/opt/opend-us-options/.venv/bin/python -m studies.opportunity_events.wscn_flash --hours 24

# 简报流程：原料 -> Agent 1-5 打分与跨源合并（写 brief.json）-> WxPusher HTML / QQ 分页 PNG。
# 线上班次：按源游标拉到当前，成功的源才推进游标。
/opt/opend-us-options/.venv/bin/python -m studies.opportunity_events.wscn_flash --for-agent --state-file data/opportunity-events/flash_state.json > raw.json
# 历史回放：半开区间 [since, until)，跳过 Polymarket，默认不读写状态文件（加 --commit-state 才写回）。
/opt/opend-us-options/.venv/bin/python -m studies.opportunity_events.wscn_flash --for-agent --since-bjt "2026-11-27 08:30" --until-bjt "2026-11-27 12:40" > raw.json
# 出图：1–4 张卡输出 brief.png，更多卡或超高时输出 brief_p1.png、brief_p2.png ……（路径按顺序打印到 stdout）。
/opt/opend-us-options/.venv/bin/python -m studies.opportunity_events.brief_card --input brief.json --html-out brief.html --png-out brief.png
# 仅在用户明确要推送时追加 --send-wxpusher（0 张卡自动静音；is_test=true 自动加【样式测试】）。

python3 -m unittest discover -s studies/opportunity_events/tests
```

`--data` 可指定本地数据根目录。`discover` 输出原始榜单、快照、新闻和质量标记，候选方向为空。`pilot` 输出全部两项政策、日块区间及输入哈希。两种命令只创建一次新输出，不覆盖旧文件。盘前榜没有历史日期参数，离开盘前时段会拒绝把旧榜当当前观察。

`wscn_flash` 默认保持 `score >= 3` 和海外热度名次限制；`--for-agent` 只剔除脚本判为 score=1 的格式垃圾（华尔街见闻原生 1 分的普通快讯也不进原料），输出带 `prefilter_score` 的候选原料，最终打分与跨源合并由 Agent 做。脚本自己只做这些机械步骤：
- 时间窗统一为半开区间 `[since, until)`；各源先按时间窗和 `seen` 过滤，再排序截断。
- 单个响应最多 2 MiB；Bloomberg 和 Telegram 的失败按频道记录，例如 `errors["bloomberg:politics"]`。
- 按规范化 URL 或完全相同的标题做机械去重。
- 状态文件 `{"cursors", "seen", "polymarket_snapshots"}` 兼容读取旧版 `last_run_ts` / `seen_keys`。

`brief_card` 只用标准库，入口先执行 `validate_brief` 强校验：0–10 张卡，`score` 为 1–5 的整数（不收布尔值），`is_test` 为布尔值，每张卡有标题和正文。两路输出：
- **微信**：HTML 全部内联样式、无外部资源，标题和正文窄屏自动折行。同一片段直接作 WxPusher HTML 正文，超过 32 KiB 时告警。
- **QQ 频道**：PNG 用本机 `/usr/bin/chromium` 无头渲染，先量高度再截图，宽 500px、2 倍像素。每页最多 4 张卡、不超过 1500px，超出时自动分页为 `_p1`、`_p2` ……；每页校验尺寸后原子替换。

两者都是按需单次命令，不建定时任务。
