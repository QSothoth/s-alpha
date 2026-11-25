---
name: paseo-notify
description: 通过本机 Paseo Daemon 原生推送机制向用户手机 Paseo App 发送高辨识度交易/盯盘提醒。用于“发通知给我”“通过 Paseo 提醒我”“盯盘出信号时推手机”；只负责消息投递与锁屏排版，不下单、不读取私钥或 push token。
---

# Paseo 手机推送提醒

通过本机运行中的 Paseo Daemon，利用 Paseo 托管 Agent 完成任务（`finished`）时的原生推送机制，把高辨识度的盘中交易与风控提醒发送到用户手机 Paseo App。

## 边界与前提

- **依赖环境**：本机需有运行中的 Paseo Daemon（默认 `--home /var/lib/paseo/.paseo`，CLI 路径 `/opt/paseo-app/node_modules/.bin/paseo`），且用户手机 Paseo App 已配对并保持活跃（Push Token 租约 48 小时，打开 App 自动续约）。
- **合规红线**：严禁读取、解析或打印 `/var/lib/paseo/.paseo/push-tokens.json` 及任何凭据/密钥；一律走 Paseo 官方 CLI（`paseo run` / `paseo send`）。
- **低噪原则**：仅在用户明确授权、且真正命中交易或风控阈值时推送；无实质变化不打扰手机。本 skill 只负责提醒投递，不构成买入许可、不接 `custody` 下单；实盘操作仍须优先遵守 [trading-rules](../trading-rules/SKILL.md)。

## 锁屏排版规范（适配 Paseo 220 字折叠）

Paseo 协议层的推送通知有以下固定行为：
- 通知栏主标题写死为 `Agent finished`（`--title` 仅用于 Paseo App 会话列表显示），提示音固定为默认音。
- 通知正文取最后一条回复，**自动剥离 Markdown、把所有换行与连续空白压成单个空格**，最多保留 **220 字符**（锁屏首屏约露出前 40–70 字）。

因此必须把辨识度和关键信息压缩在首段前 35–110 字，统一采用**红涨绿跌双 Emoji 信号灯 + 全角方括号 + 全角竖线 `｜` 分隔**，与普通编码 Agent 通知瞬间区分：

| 档位 | 前缀 | 锁屏首段模板（≤ 110 字） |
|---|---|---|
| **做多信号** | `🔴📈` | `🔴📈【<市场>做多信号】<代码> <名称> <现价>(<涨跌%>)｜<核心触发>｜参考止损<<止损位>｜大盘:<指数状态>` |
| **临界盯盘** | `🟡⚡` | `🟡⚡【<市场>临界盯盘】<代码> <名称> <现价>(<涨跌%>)｜<回踩/逼近关键位>｜<确认位与失效位>｜大盘:<指数状态>` |
| **破位警示** | `🟢🚨` | `🟢🚨【<市场>破位警示】<代码/指数> <现价> <跌破防线>｜<联动风险>｜严守止损 绝不接刀` |

- 首段之后空一行，再补充详细支撑/阻力位与 [trading-rules](../trading-rules/SKILL.md) 核对项（锁屏扫首段，点进 App 看完整详情）。
- 发测试消息时必须在方括号内显式注明 `【样式测试】`，声明非实时信号，避免误操作。

## 发送步骤（复用当日专属通道）

先确认 Paseo Daemon 可用（只读，不泄露凭据）：

```bash
/opt/paseo-app/node_modules/.bin/paseo --home /var/lib/paseo/.paseo ls
```

### 1. 当日首次创建专属警报会话（记下返回的 `agentId`）

通过极简 prompt 禁止子 Agent 调用工具或读文件，原样输出警报正文后秒级结束，原生触发一次 `finished` 推送：

```bash
/opt/paseo-app/node_modules/.bin/paseo --home /var/lib/paseo/.paseo run \
  --provider antigravity \
  --cwd /opt/opend-us-options \
  --title "[行情提醒] YYYY-MM-DD 盘中警报通道" \
  --wait-timeout 45s \
  --json \
  "不要调用任何工具、不要读任何文件。请直接原样输出下面文字后立刻结束（不要增删任何符号）：

🔴📈【港股做多信号】HK.00981 中芯 50.10(+2.8%)｜放量站稳VWAP 50.03｜参考止损<48.50｜大盘:恒指22250(-0.6%)

（点进详情：补充关键位与风控说明）"
```

### 2. 当日后续提醒复用同一会话（避免在 App 列表刷出一堆新会话）

直接向刚才记录的 `<agentId>` 发送新一轮消息；每次完成都会更新 `attentionTimestamp` 并再次推送：

```bash
/opt/paseo-app/node_modules/.bin/paseo --home /var/lib/paseo/.paseo send <agentId> \
  --json \
  --prompt "不要调用任何工具、不要读任何文件。请直接原样输出下面文字后立刻结束（不要增删任何符号）：

<警报正文>"
```

## 排查与替代通道

- **手机未弹窗时依次核对**：① 手机是否正停留在 Paseo 该会话前台（前台已读不弹系统推送）；② 手机系统是否开启免打扰或关闭 Paseo 通知权限；③ 是否超过 48 小时未打开 Paseo App 导致推送租约过期（重新打开 App 即可续约）。
- **需彻底隔离图标 / 标题 / 专属铃声时**：优先使用 WxPusher（配置未跟踪的 `CUSTODY_WXPUSHER_SPT`，参考 [custody/runner.py](../../custody/runner.py) `_push_notify`）或 Bark 等独立推送通道。
