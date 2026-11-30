# KN1 预登记

| 档案机制 | 环节 | 状态 | 证据 | 本轮应用 |
| --- | --- | --- | --- | --- |
| `watchlist_tiers` | selection | active | quote | PF1 的联合偏好阈值替代 DK2-a 的四项结构交集。 |
| `regime_feedback` | regime | active | quote | LOG+ 用大盘、ETF、个股阶段及交互，LOG 移除显式阶段块。 |
| `setups`、`entry_trigger` | entry | active | ledger_stat,quote | R05 沿用的形态和预置供单，H 仍在原池定义。 |
| `risk_budget`、`stop` | sizing / stop | active | quote | R05 的两日结构位及含费 0.5% 首仓预算，关闭 2% 风险池。 |
| `confirm_add`、`trail_9ema`、`partial_exits` | add / exit | active | quote,user_directive / quote | R05 的 A1 加仓和 X3 离场。2R 后改看 21EMA 沿用 EX4 的探索定义。 |
| `single_cap`、`gross_cap`、`max_positions`、`daily_open_cap` | sizing | active | quote,user_directive / quote / quote,user_directive / aggregate,user_directive | 首仓和加仓单票上限 30%，L2.8 和 L1，最多同时 15 仓、每天开 6 笔。 |
| `close_fill_proxy`、`same_bar_stop` | execution | active | exec_assumption | R05 的收盘代理、同根日 K 约定及收盘证实后次开加仓。 |

[原任务](/root/replication-jobs/task-kn1-pf1-account.md) · [机制档案](../../../notes/TRADER_PROFILE.json) · [PF1](../PF1/PREREG_CN.md) · [R05](../EX10b/PREREG_CN.md) · [MS1](/root/replication-jobs/ms1/REPORT_CN.md)

PF1 合并拟合的 LOG+-10 在前四覆盖 16/28 段，DK2-a 为 8/28。假设较早、较集中的下单机会接入 R05 后，相对 R05 和 DK2-a 能提高全池段内资金占比和 v4，且两年净获利。只测 K10（LOG+-10）、K20（LOG+-20）、L10（LOG-10）。三档容量是训练期的日均目标，跨年沿用本折阈值。L10 保留 LOG 自带的技术阶段特征，消融范围是 LOG+ 增加的显式阶段和交互。

- 重新生成 PF1 特征。用原训练负样本重建秩变换参考分布并校验摘要，使用 PF1 存档系数和严格大于阈值的规则，逐日核对名单和概率。评估日只用前一交易日或之前的市场输入。交易器只收股日名单及偏好值。
- 保持 R05 预置和收盘形态的内部名额、开空、持仓管理、成本与风控。多头预置、收盘、再试都用当日名单准入，开仓或持仓名额不足时用前夜偏好概率给同一成交时点的多头定先后。同概率用 DK2 固定 BLAKE2b。单票 30% 按成交时控制，行情导致的收盘权重漂移另列。
- 主尺用 2024–25 合并拟合并在同期回放，属样本内。跨年每个评估年独立从期初净值 1 启动，暖机用此前行情，R05 和 DK2-a 同年从空仓重跑。跨年拆的是 PF1 偏好模型的训练年，DK2-a 仍用既有结构区间，R05 执行设置仍来自已用的选择期。2025 拟合评 2024 是反向迁移。2026 留出行情和评测不打开。
- 现有冻结池 3,433 只，28 个已完成公开段。每个期间、两档杠杆均用 11 个 EX10/MS1 种子及原股日掩码。主尺对照读已核验的归档账户，种子 0 每档重放 R05 验证接线对照。所有配对经 `contract.compare`。时点口径不同的配对照列双方读数，正式分差为空。可比的配对报均差、标准误、正差计数，绝对均差小于 3 分按夜间记录列为噪声内。
- 全池两年等权复合收益小于零的取值记为不可用。逐种子报告亏损、胜率 >35% 或年笔数 <52，检查持仓和每日开仓上限。报告胜率分、覆盖、收益、盈亏比、多空及缺项。段内资金占比和半段沿 MS1，新增按 PF1 已知多头代码与名单外于已知代码的两组多头逐笔归因，期末估值笔保留逐笔账的估值退出费，融资另计。
- 自审固定 K10 合并拟合、L2.8、种子 0。两组按照净盈亏排序后，各抽最小值、四分位数附近三笔和最大值。每日展示前夜偏好概率、日 K、持仓、收盘权重、保护线和成交。其他账户核对净值、费用、分数及掩码。特征再生和回放均为单进程、CPU 1 使用 80% 外层配额、内存上限 850 MiB。
