---
name: wxpusher-notify
description: 通过 WxPusher（纯标准库 HTTP 毫秒直达微信）向用户手机发送高辨识度交易/盯盘提醒。用于“发通知给我”“提醒我”“盯盘出信号时推手机”；只负责消息投递与排版，不下单、不读取私钥，凭据仅从环境变量或仓库外私有文件读取。
---

# WxPusher 微信推送提醒

通过 [scripts/wxpusher_notify.py](../../scripts/wxpusher_notify.py) 调用 WxPusher Simple Push（`POST https://wxpusher.zjiecode.com/api/send/message/simple-push`），不经过大模型中转，毫秒级直达微信，支持自定义标题摘要（`--summary`）与 Markdown 正文。

## 边界与前提

- **凭据安全**：`CUSTODY_WXPUSHER_SPT` 只放在环境变量或仓库外的私有文件 `~/.config/opend-us-options/wxpusher.env`（权限 `600`）；**严禁写入仓库代码、严禁提交、严禁作为命令行参数传入、严禁在日志/回复中回显原文**。
- **低噪原则**：仅在用户明确授权、且真正命中交易或风控阈值时推送；无实质变化不打扰手机。本 skill 只负责提醒投递，不构成买入许可、不接 `custody` 下单；实盘操作仍须优先遵守 [trading-rules](../trading-rules/SKILL.md)。

## 排版规范

微信卡片预览优先展示 `--summary`，点开后完整渲染 Markdown 正文。统一采用**红涨绿跌双 Emoji 信号灯 + 全角方括号**：

| 档位 | 前缀 | `--summary` 模板 |
|---|---|---|
| **做多信号** | `🔴📈` | `🔴📈【<市场>做多信号】<代码> <名称> <现价>(<涨跌%>)` |
| **临界盯盘** | `🟡⚡` | `🟡⚡【<市场>临界盯盘】<代码> <名称> <现价>(<涨跌%>)` |
| **破位警示** | `🟢🚨` | `🟢🚨【<市场>破位警示】<代码/指数> <现价> <跌破防线>` |

- 正文（`--content` 或 `--stdin`）使用 Markdown 分段列出：触发条件、关键支撑/阻力位、参考止损位、大盘状态，以及 [trading-rules](../trading-rules/SKILL.md) 核对项。
- 发测试消息时必须在方括号内显式注明 `【样式测试】`，声明非实时信号，避免误操作。

## 发送步骤

### 1. 直接命令行发送（短正文）

```bash
.venv/bin/python scripts/wxpusher_notify.py \
  --summary "🔴📈【港股做多信号】HK.00981 中芯 50.10(+2.8%)" \
  --content $'### 🔴📈【港股做多信号】HK.00981 中芯国际\n\n- **现价**：50.10（+2.8%）\n- **触发**：放量站稳 VWAP 50.03\n- **参考止损**：< 48.50\n- **大盘**：恒指 22250（-0.6%）'
```

### 2. 通过 stdin 发送（推荐用于多行 Markdown）

```bash
.venv/bin/python scripts/wxpusher_notify.py \
  --summary "🟢🚨【美股破位警示】QQQ 跌破关键防线" \
  --stdin <<'EOF'
### 🟢🚨【美股破位警示】QQQ

- **现价**：xxx
- **破位**：跌破前低 / 均线防线
- **风控**：严守止损，绝不接刀
EOF
```

成功返回 `{"ok": true, "code": 1000, "msg": ...}`；若报缺少 SPT，检查环境变量 `CUSTODY_WXPUSHER_SPT` 或 `~/.config/opend-us-options/wxpusher.env` 是否存在且可读。

## 排查

- **未收到微信消息**：确认已在微信关注 WxPusher 服务号并绑定当前 SPT，且服务号未免打扰；检查脚本退出码与 stderr 报错。
- **custody 运行时推送**：[custody/runner.py](../../custody/runner.py) 的 `_push_notify` 共用同一个环境变量 `CUSTODY_WXPUSHER_SPT`，需要时可在启动前 `set -a; source ~/.config/opend-us-options/wxpusher.env; set +a`。
