# 运行时（RUNTIME）

实现：`custody/service.py`（状态机）、`custody/controller.py`（单步推进）、`custody/runner.py`（常驻进程与命令行）、
`custody/broker.py`（OpenD 下单）、`custody/opend.py`（只读行情）。

四种用法的行情来源和订单去向完全不同：

| 命令 | 行情 | 订单 | 用途 |
|---|---|---|---|
| `custody evaluate` | 已冻结的历史数据集 | 离线成交模型 | 评测策略，见 [STANDARD](STANDARD.md) |
| `custody dryrun` | OpenD 实时，只读 | 不发单，本地模拟成交 | 盘中观察信号 |
| `custody run --mode paper` | OpenD 实时 | 发到 OpenD 模拟账户（SIMULATE） | 演练真实下单流程 |
| `custody run --mode live` | OpenD 实时 | 发到真实账户（REAL），只接受 `accepted` 策略或带上限的智能单（1b） | 实盘 |

## 1. 一个任务（job）

`dryrun` / `run` 启动时用命令行参数建任务：`--symbol`、`--direction`、`--contract` 必填，`--strategy` 缺省为默认策略，`--max-qty` 缺省 1，交易日是美东今天。

可选 `--max-entry-premium <美元>` 限制本任务买入权利金：`ask × 合约乘数 × max_qty` 超过上限时不产生买入意图，标记 `ENTRY_PREMIUM_LIMIT`，以后新的入场帧仍须满足同一上限。上限随任务保存，重启不能删除或提高，退出不受此限制；未设上限的既有任务行为和身份不变。此参数**不含手续费，也不合并其他任务的预算**；例如总预算 300 美元时，可先为两笔各设 140 美元权利金上限，剩余 20 美元作费用预留，费用是否足够仍需按账户收费表核实。不得把 `--max-qty 1` 当成美元预算限制。

可选 `--max-loss-usd <美元>` 为 `round_trip` 增加真实期权报价亏损触发器，默认关闭，目前仅支持 dryrun / paper；live 在连接前拒绝，不能继承策略的实盘资格。必须同时显式传 `--estimated-round-trip-fee-per-contract-usd <美元>`，表示每张合约买入加卖出的合计费用估计，可明确填 0，不能省略。亏损阈值必须为正数，费用必须非负且有限；`buy_only` / `sell_only` 不接受这两个参数。

有仓且尚未请求退出时，每轮用已记录买入成交的加权成本计算：`估算净盈亏 = (有效 bid − 买入均价) × 实际持仓张数 × 合约乘数 − 每张往返费用估计 × 实际持仓张数`。dryrun 的成本来自本地模拟成交，paper 的成本来自券商模拟账户成交；不用模型期权价值或下单限价替代成交成本。估算值小于等于负的亏损阈值时，持久记录 `option_max_loss` 并进入已有退出流程，先等待买单余量撤销确认，再只卖实际持仓。触发后即使价格反弹、卖单部分成交或进程重启，也继续退出；卖单超时仍按原流程撤单、重报价并管理剩余数量。

`status` 的 `loss_guard` 显示最近检查状态、报价时间、持仓、成本、费用估计和净盈亏估值；触发后保留触发时快照，并非后续已实现收益。缺失、过期、倒序或无效报价标记 `LOSS_GUARD_WAITING_VALID_QUOTE`，缺失成交成本标记 `LOSS_GUARD_WAITING_ENTRY_COST`；此时不能计算触发条件，原策略、人工和尾盘退出仍有效。报价沿用退出校验，允许宽价差但要求正 bid、ask ≥ bid 且时间有效。参数随 job 固定，重启不能删除或提高阈值。它不是保证亏损上限：轮询延迟、报价缺失、撤单确认、滑点、卖单未成交及费用估计误差都可能使实际亏损更大；不合并其他 job 或跨日账户损失。

- 合约与标的一致，LONG 对应 CALL / SHORT 对应 PUT。默认 `--expiry-policy 0_1dte` 保留 0–1 日到期兼容范围；显式 `--expiry-policy nearest` 时查询 OpenD，必须等于该标的最近未到期日。后者是 2026-09-29 用户授权的运行扩展，不改变 0DTE 数据集、评测或策略参数。
- 同一账户 + 同一合约 + 同一交易日只能有一个任务：这张合约当天只买一次、卖一次。重跑同一条命令会接着处理同一个任务；同一合约换参数（数量、策略）会被拒绝。
- 同一标的可以同时有多个任务，例如一张 CALL 做多、一张 PUT 做空，各开一个进程，各自独立计时、各自一笔。
- 到达强平时刻就不能再建入场任务或买入；只卖接管可在当天收盘前创建。
- 任务、订单和模式（`dryrun` / `paper` / `live`，按账户绑定）保存在 SQLite，缺省为当前目录的 `custody-<模式>.sqlite`。放在持久目录，当天不要删除或换库，否则会丢失这张合约已经下过单的记录。数据库 schema 为 v4，旧库被拒绝，不自动迁移。

## 1a. 当日买卖权限

2026-09-30 新增 `--trade-action`，与 `--mode dryrun/paper/live` 的订单去向独立：

| 参数 | 买入 | 卖出 | 完成状态 |
|---|---|---|---|
| `round_trip`（默认） | 原策略择时 | 原策略退出、人工 stop 或尾盘退出 | 平仓确认后 `DONE` |
| `buy_only` | 原策略择时，沿用入场截止与预算 | 禁止；策略 EXIT、尾盘、stop 均不卖出 | 买单终态确认后有仓为 `HELD`，无仓为 `DONE` |
| `sell_only` | 禁止 | 接管已有多头后，按持仓毛收益规则自动退出，兼容 stop 与尾盘退出 | 卖出确认后 `DONE` |

`buy_only` 不等于策略自动管理隔夜仓位。`HELD` 时 worker 正常结束，日志为 `mandate_finished`，保留数量与原始成交；部分成交但挂单仍待撤销时继续轮询，不能提前结束。即使当日到期，程序也不会擅自卖出；这不阻止券商按账户规则处理到期合约，也不保证合约可留到次日。

`sell_only` 的 `--max-qty` 是本次接管并最多卖出的数量。paper/live 启动新任务前刷新券商订单和可卖多头，存在该合约未决委托、数量不足或证据超过 30 秒则拒绝。已有持仓合约只要求未到期且元数据匹配，不强制它仍是最近到期合约；不伪造买入成交或成本，也不套用今天的模拟入场来计算锁盈。不读取择时 K 线；`position_pnl_v1` 按经核实的平均成本与实时 bid 自动择时，未提前退出则沿用策略配置的尾盘截止；在截止后、收盘前也能创建只卖任务并立即进入退出流程。重启已有任务不重新导入账户数量。

跨日处理必须沿用原数据库。前一天 `HELD` 的整份持仓移交给次日 `sell_only`，原记录成为 `TRANSFERRED`，保留移交数量与目标 job；同库有其他未完成任务则拒绝接管。dryrun 只允许接管同库已有的模拟持仓，不接受手填虚构仓位。数据库外的其他程序不在本地去重范围内，不得同时控制该份仓位；每次真实卖单仍会核对账户可卖数量。相同合约当天已有任务时仍禁止换参数重新创建，不提供热切换模式。

示例（执行前替换真实合约／账户，先使用已授权的模式）：

```bash
# 当日只买；使用真实行情本地模拟，不发券商订单
/opt/opend-us-options/.venv/bin/python -m custody dryrun --strategy open_hold_v3 \
  --symbol US.AAPL --direction LONG --contract '<最近到期CALL>' \
  --expiry-policy nearest --trade-action buy_only --max-qty 1 \
  --max-entry-premium 280 --stream-only --db data/retained-dryrun.sqlite

# 后续交易日仅管理上面保留的同一合约，不重复导入或再买
/opt/opend-us-options/.venv/bin/python -m custody dryrun --strategy open_hold_v3 \
  --symbol US.AAPL --direction LONG --contract '<原持仓CALL>' \
  --trade-action sell_only --max-qty 1 --db data/retained-dryrun.sqlite

# 在另一终端请求该只卖任务退出；worker 继续执行直到确认
python3 -m custody stop --db data/retained-dryrun.sqlite --job '<只卖任务ID>'
```

买卖／只买模式可按授权使用 `run --mode live|paper --acc-id ...`；只卖候选目前仅支持 dryrun／paper，live 在连接交易账户前拒绝，不能继承 open_hold_v3 的 accepted 状态。只卖模式不接受 `--entry-valid-until` 或 `--max-entry-premium`。只卖使用独立的实验规则 position_pnl_v1，尚无收益认证；原日内策略参数、哈希与离线报告均未修改。

只卖规则固定为毛亏损 30% 止损、毛收益 100% 止盈、毛收益达到 50% 后回落至接管后最高毛收益的一半退出。规则副本与峰值存入 job，重启沿用；重复、倒序、过期报价不更新峰值。不追溯接管前的峰值，不把毛收益称为扣费净收益。已有本库仓位的成本取原买单成交加权价；外部仓位只接受券商 `average_cost`，缺失或非正则拒绝，不用 `cost_price` 或现价替代。预登记见 [POSITION_EXIT_V1_PREREG](../studies/us_0dte_picks/notes/POSITION_EXIT_V1_PREREG.md)，本轮只完成工程测试，后续须独立真实报价验证。

## 1b. 智能买 / 智能卖（`--manual`）

2026-10-26 用户把人工下单票重新定义为代替盯盘的**原子单**，只有两种：

- **智能买**（`--trade-action buy_only`）：在时间段内买入指定合约、指定张数，买完保留仓位（`HELD`）。
- **智能卖**（`--trade-action sell_only`）：在时间段内卖出指定张数，只能卖已持有的仓位（禁止裸卖）；止盈、止损都是挂一张智能卖。

每张单在时间段结束时必须成交；同一合约一天可以挂多张，彼此独立。选股、方向、何时挂、时间段多长由用户决定。任务不读策略，`--symbol` / `--direction` 从合约代码推出；去重、先落库再发单、客户单号、重启对账、只卖持有数量、权利金上限与策略任务相同。旧版票面的止盈止损、追踪、`--entry-at` / `--exit-at` 与当日买卖（`round_trip`）已删除。

| 参数 | 默认 | 含义 |
|---|---|---|
| `--trade-action` | 必填 | `buy_only` = 智能买，`sell_only` = 智能卖 |
| `--start-at` / `--end-at` | 立即 / 必填 | 时间段（合约所在市场时间：美股美东、港股香港，`HH:MM` 表示当天）。`--end-at` 是必须成交的时刻：当天到期合约最晚 15:45，其余最晚收盘前 2 分钟 |
| `--playbook` | `off` | `off`：时间段一开始就动手；`v2`：按场景剧本二版决定何时动手（见下）。二版在 EXEC8 未通过，只作可选项 |
| `--start-price` | `mid` | 挂价起点 `bid` / `mid` / `ask` |
| `--chase-step` | 0.25 | 第 k 次改价位于起点到对手价之间 k × 该比例处，0.25 时第 4 次改价到达对手价；美股价格按 0.01（3 美元以下）/ 0.05、港股按 OpenD 合约的 `price_spread` 向不利于成交的一侧取整，挂单不超过对手价 |
| `--reprice-seconds` | 30 | 挂单多久未成交就撤单、按新报价改价（5–120 秒） |
| `--name` | 自动 | 票名；只有同一合约、同一天挂两张参数完全相同的单时才需要。同一条命令重跑会接着执行同一张票（重启恢复） |
| `--max-qty` | 1 | 张数 |
| `--max-entry-premium` | 必填（智能买） | 这张票全部张数的权利金上限（合约币种：美元 / 港币），已成交金额加当次挂单价一起检查；它优先于“必须成交”，超限时不挂单、标记 `ENTRY_PREMIUM_LIMIT` |
| `--daily-premium-cap-usd`（别名 `--daily-premium-cap`） | 必填（智能买） | 账户当天权利金总上限（合约币种，美元与港币分开计）：已买到的按成交金额计，未买完的票按其 `--max-entry-premium` 预留，加上新票超过上限就拒绝建票 |

何时动手（`--playbook v2`，可选）：

- 每根正股 1m K 线收盘后，用当天已完成的正股 1m 和这张合约的 1m（只算有成交的分钟）重放剧本，规则见 [EXEC8 预登记](../studies/us_0dte_picks/notes/EXEC8_PREREG.md)，实现 `custody/playbook.py`（与研究评测代码逐分钟一致，有测试）。买：不追急涨、回调到 EMA9 附近再买、急跌后等止跌；卖：急涨时等第一根不再走高就卖（卖进强势），跌破当日低点、急跌、深跌、逆势、失守 VWAP 直接卖。
- 保护：时间段开始时记下第一笔新鲜报价（到达价）；之后智能买的 ask 比到达 ask 高 10%、智能卖的 bid 比到达 bid 低 10%，立即动手。
- 截止：到 `--end-at` 前 1 分钟仍未动手就立即动手；`--end-at` 之后所有挂单直接挂对手价，智能卖一直挂到成交，智能买在 `--end-at` 后 2 分钟（不晚于收盘）停止并保留已买到的部分。
- 挂价：一旦动手，从 `--start-price` 起步逐步靠向对手价；保护、截止、人工 `stop`，以及卖单的“转弱直接卖”（跌破当日低点、急跌、深跌、逆势、失守）直接挂对手价。部分成交后自动继续买 / 卖剩余张数，直到够数或截止。
- 剧本二版在 EXEC8 未通过（[EXEC_RESULTS](../studies/us_0dte_picks/reports/EXEC_RESULTS_CN.md)：买单最坏 5% 超过 −20%，卖单“转弱直接卖”常卖在局部低点），所以默认 `off`；没有正股或期权 1m 时剧本照常读能读到的部分，保护和截止不依赖 K 线。

卖单预留：智能卖建票时就从本库已持有的仓位（智能买或只买任务留下的 `HELD`）里划走自己的张数，成本按原买单成交价加权；划空的来源任务记为 `TRANSFERRED`。所以多张卖单加起来不会超过持有数量。paper / live 另外核对券商持仓：券商持有数量必须 ≥ 本单 + 其他未完成智能卖的剩余张数，本库没有的部分按券商 `average_cost` 记成本；dryrun 只认本库持仓，不虚构仓位。

每笔订单落库时额外记录：提交时的 bid / ask（`quote_bid` / `quote_ask`）、时间段开始时的到达价（`arrival`）、动手时刻与场景（`decided_at` / `scene`）、首次成交时刻（`first_fill_at`）、终态时刻（`finished_at`）与成交均价。以后用这些记录量挂价效果，并在新数据上检验剧本。

- 合约到期日不限；当天到期合约也能智能买，但工具不会替你卖：持有到期前要自己挂智能卖。
- live：智能单不受“策略必须 accepted”的限制（用户 2026-10-25 决定），但智能买必须带 `--max-entry-premium` 与 `--daily-premium-cap-usd`，账户号、交易密码环境变量要求与策略任务相同；仍须用户在场确认。paper 冒烟需要用户提供模拟账户并在交易日进行。
- dryrun 模拟成交只在挂单价能和当时报价成交（买价 ≥ ask、卖价 ≤ bid）时才算成交，按挂单价记；挂在中间价的单如果报价没有越过，就等到超时改价，所以 dryrun 偏保守。
- 港股期权（`HK.*`，2026-11-25 起）：只支持智能买 / 智能卖，原美股择时策略（含 `round_trip`）不能用于港股合约，建票即拒绝。
  - 时间：香港时间 09:30–16:00，午休 12:00–13:00 不产生 1m K 线（12:00 是上午最后一根）；OpenD 标为半日市的交易日 12:00 收盘，不产生下午的 K 线。`--end-at` 的上限规则同上（当天到期收盘前 15 分钟，其余收盘前 2 分钟），且不能落在午休里（12:00 之后、13:00 及以前拒绝建票）。午休期间（12:00:00–12:59:59）不新挂、不发送、不模拟成交限价单（标记 `LUNCH_BREAK`），撤单和券商订单核对照常；13:00 起用新报价继续。
  - 合约：只支持股票期权。代码里的字母是期权类别（如 `TCH`），正股以 OpenD 快照的 `stock_owner` 为准（5 位港股代码，如 `HK.00700`），`--symbol` 自动取得；指数期权（`index_option_type` 非空或正股为 6 位指数代码如 `HK.800000`）在连交易账户前拒绝。每张股数（20 / 100 / 500 / 1000 / 2500 等，公司行动调整后可为小数，如 1500.1936）与最小价位 `price_spread` 只读 OpenD，缺失直接报错，不按 100 股猜、不退回美股价位。币种 HKD。重跑已有的票时若 OpenD 快照暂不可用，按本库里同账户、同合约、当天任务记录的正股恢复。
  - 报价：快照 `update_time` 只在成交时更新，港股优先用盘口（`ORDER_BOOK` 订阅）两侧接收时间中较早者作报价时刻；任一侧没有接收时间或盘口不可用就回退快照。
  - 下单：连 `TrdMarket.HK` 交易账户（账户须有港股权限），限价 DAY 单、不带 `fill_outside_rth`；`inspect_hk_accounts` 只读查港股真实账户（HKD 资金、持仓、订单），不解锁、不下单。美港共用一个账户和数据库时，每个进程只发送自己这张票、自己市场的订单，券商适配器也拒绝其他市场的合约。成交时取不到正股价不影响记账（智能单的 `entry_underlying` 记为空）。
  - 剧本二版未在港股数据上研究，只按午休跳过分钟重放，仍是可选项。
- 每张票一个进程；同一数据库可以同时跑多张（SQLite 事务隔离）。数据库结构为第 5 版（`jobs.slot`），第 4 版的库在第一次打开时原地升级，原有任务身份不变。

```bash
# 10:30–11:30 之间按剧本二版买 2 张 0DTE，11:30 前一定买到；单票 300 美元、当天 600 美元上限
/opt/opend-us-options/.venv/bin/python -m custody run --mode paper --acc-id <模拟账户> --manual --trade-action buy_only \
  --contract '<合约>' --max-qty 2 --start-at 10:30 --end-at 11:30 --playbook v2 \
  --max-entry-premium 300 --daily-premium-cap-usd 600 --db data/smart-paper.sqlite

# 同一合约挂两张卖单：1 张 13:00 前卖（止盈），1 张到 15:45 前卖；两张都从上面买到的 2 张里预留
/opt/opend-us-options/.venv/bin/python -m custody run --mode paper --acc-id <模拟账户> --manual --trade-action sell_only \
  --contract '<合约>' --max-qty 1 --end-at 13:00 --name tp --db data/smart-paper.sqlite
/opt/opend-us-options/.venv/bin/python -m custody run --mode paper --acc-id <模拟账户> --manual --trade-action sell_only \
  --contract '<合约>' --max-qty 1 --end-at 15:45 --name rest --db data/smart-paper.sqlite

# 默认（不用剧本）：一开始就从中间价追价买入
/opt/opend-us-options/.venv/bin/python -m custody run --mode paper --acc-id <模拟账户> --manual --trade-action buy_only \
  --contract '<周权>' --end-at 15:30 \
  --max-entry-premium 300 --daily-premium-cap-usd 600 --db data/smart-paper.sqlite
```

## 2. 状态机（默认 round_trip）

`IDLE → WATCH → ENTRY → IN → EXIT → DONE`

| 事件 | 处理 |
|---|---|
| 策略帧 `ENTER` | 报价新鲜且点差 ≤ 30% 时生成买入限价意图（价格 = ask） |
| 全天没有入场信号 | 保持空仓；强平时刻结束任务并标记 `NO_ENTRY_SIGNAL`，不兜底买入 |
| 买单 30 秒未成交 | 未发出的本地撤销；已发出的发撤单，等券商终态；无成交则回到 WATCH 重试（`ENTRY_RETRY_PENDING`） |
| 买单被拒 / 撤销且无成交 | 强平时刻之前回到 WATCH 重试；之后结束并标记 `ENTRY_NOT_FILLED` |
| 部分成交 | 仍是当天唯一一笔，不会再开新的完整买单 |
| 策略帧 `EXIT` / 到强平时刻 / 人工停止 | 先撤掉仍在挂的买单并等待终态，再按持仓数量卖出（价格 = bid，只减仓） |
| 卖单 30 秒未成交 | 发撤单改价，撤单确认后只对剩余数量重新卖出 |
| 没有有效报价 | 停在 EXIT 并标记 `EXIT_WAITING_VALID_QUOTE`，不会假装已平仓 |

其他保证：意图先落库再做券商 I/O；提交结果不明记为 `UNKNOWN`，不会盲目重发；重启后任务和待发意图都保留；
策略帧必须是当天已完成的整分钟 K 线，普通任务最长 15 秒，带审视卡入场截止时间的任务最长 60 秒，不能倒序。

默认执行参数（`ExecutionPolicy`）：报价最长 30 秒、帧最长 15 秒、入场 / 出场超时 30 秒、最大相对点差 30%。
这些是工程默认值，没有用历史买卖价校准过。带 `--entry-valid-until` 的 CLI 任务改用帧最长 60 秒、入场价差最多 10%，报价仍最长 30 秒。

可选 `--entry-valid-until <带时区时间>` 将审视卡有效期随任务持久保存：新任务不能在截止后创建，截止后不再买入，未成交买单请求撤销；已成交持仓继续由策略管理。既有同任务可在截止后恢复管理，不能修改该截止时间重新抢入。`--stream-only` 禁止分钟缺口触发历史 K 线回补，缺口会明确报错并等待。人工候选的统一交接与跨任务预算限制见 [操作流程](../skills/near-expiry-session/references/WORKFLOW_CN.md)。

## 3. 策略帧从哪来

`StrategyFrameSource` 在每个整分钟：取当天开盘到现在的全部正股 1m K 线 → 从头重建策略引擎 →
在第一根收盘时间 ≥ 实际入场成交时间的 K 线之前通知入场成交 → 取最后一根 K 线的决策作为帧。
因此重启后结果不变，并且和 `custody evaluate` 的离线回放是同一段代码。

## 4. dryrun

先按 [OpenD 环境](OPEND_SETUP.md) 配置行情。将 `contract` 替换成上游选好的实际合约代码；下面展示默认的 0–1 DTE 路径，最近到期路径另加 `--expiry-policy nearest`：

```bash
contract='<今天到期的 CALL 合约代码>'
python3 -m custody dryrun --symbol US.QQQ --direction LONG --contract "$contract"
```

可选参数：`--strategy <id>`、`--db <路径>`、`--intent-only`、`--once`。推送凭据用环境变量 `CUSTODY_WXPUSHER_SPT`。

- 没有券商对象：服务处于 `dryrun` 模式时 `dispatch_next` 直接拒绝。日志、推送、自动退出和 Ctrl-C 行为与 run 相同（见下节）。
- 默认把每个意图在本地按当时报价标记为**模拟成交**（日志事件 `simulated_fill`，`submitted=false`），这样能看到完整的入场、止损 / 跟踪、强平过程；`--intent-only` 则意图永远不会成交：未成交的买入意图按状态机超时撤销并重试，便于只看信号时点。

## 5. run

先在 OpenD 登录有美股期权交易权限的账户，并用 `--mode paper` 在模拟账户上完整跑通一天：

```bash
python3 -m custody run --mode paper --acc-id <模拟账户 acc_id> \
  --symbol US.QQQ --direction LONG --contract "$contract"
```

- `--acc-id` 必须是 OpenD 里对应环境（paper = SIMULATE，live = REAL）的美股账户，不匹配时报错并列出可用账户。券商主体用 `--security-firm`，缺省 `FUTUSECURITIES`（moomoo 美国为 `FUTUINC`）。
- live **必须**设置环境变量 `FUTU_TRADE_PASSWORD` 或 `FUTU_TRADE_PASSWORD_MD5`（缺省直接拒绝启动）。不要用 `env -u` 剥掉密码后依赖 GUI 解锁：GUI 解锁会过期，`place_order` 随后失败。密码不走命令行参数。
- 订单是美股限价单（`NORMAL`、当日有效、只在常规时段），买入价 = ask，卖出价 = bid。每单的 `remark` 写入客户端订单号；订单号由账户、合约和交易日确定，提交前先在 OpenD 订单列表里查找，已有就沿用，所以超时、重启或换库后同一订单号都不会重复下单。
- 卖出前查询持仓，只卖账户实际持有的多头数量，不会卖出开仓。持仓查询失败时本次卖单记为被拒、下一轮重试；持仓少于要卖的数量时不发单、标记 `RECONCILE_ORDER_STATUS`，按下一条的 2 分钟规则再试。
- 每次 live 提交前会 best-effort 调用 `unlock_trade`；若失败信息像解锁相关且环境变量有密码，再解锁并重试一次 `place_order`。
- `place_order` **明确被拒**（OpenD 返回错误且订单列表无该 client id，含解锁失败）→ 立即 `REJECTED`，attention 为 `ENTRY_ORDER_REJECTED` / `EXIT_ORDER_REJECTED` / `TRADE_UNLOCK_REQUIRED`，并写入 `last_error`；下一笔用**新的** client order id。
- `place_order` **结果不明**（超时等，可能已进簿）→ 订单记为 `UNKNOWN`，attention `RECONCILE_ORDER_STATUS`，同样记录完整错误；不重发同一 id。之后每轮按客户端订单号查找。找到就按真实状态继续；意图创建 2 分钟后刷新订单列表仍找不到，才判定没有下单（`REJECTED`），允许重新入场或重新卖出。
- 订单状态靠每轮轮询 OpenD 订单列表获得。成交时间和入场时的正股价格按发现成交的那一轮记录，最多晚一个轮询间隔（缺省 5 秒）。
- 每次订单状态或成交数量变化记日志 `order`；配置了 WxPusher SPT 时推送到手机（失败不影响循环）。行情或 K 线暂时缺失只记日志（`quote_error` / `frame_error`），循环继续。
- 任务结束（`DONE`）后进程自动退出。Ctrl-C 只停止轮询：OpenD 上的挂单和持仓保持不变，日志 `stopped` 列出未完成订单和持仓；重跑同一条命令即可接着管理。
- 强平时刻取自 OpenD 交易日历：不是全天交易（`WHOLE`）的日子按 13:00 收盘计算。

## 6. 查看与人工停止

```bash
python3 -m custody status --db custody-paper.sqlite                  # 全部任务概要
python3 -m custody status --db custody-paper.sqlite --job <job_id>   # 单个任务，含订单
python3 -m custody stop   --db custody-paper.sqlite --job <job_id>   # 人工停止
```

`stop` 对 round_trip / sell_only 在数据库里请求退出（撤掉未成交的买单，再卖出持仓，不会假装已平仓），由正在运行的 `dryrun` / `run` 进程在下一轮执行。进程没有运行时，重跑同一条启动命令来执行退出。对 buy_only 仅停止买入、撤销余单并保留仓位，不覆盖“不卖出”权限。

## 7. 执行边界

- 只有 `custody/broker.py` 使用 OpenD 交易接口；其他模块不得引用 `OpenSecTradeContext`、`place_order`、`unlock_trade`、`modify_order`（测试扫描）。
- `dryrun` 模式的服务拒绝发单，控制器也不带券商对象；模拟成交只允许在 dryrun 使用。
- `live` 只接受状态为 `accepted` 的策略（见 [STANDARD](STANDARD.md)），或带单票与每日权利金上限的智能单（见 1b）。
