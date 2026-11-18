# DN1 预登记

| 机制 | 环节 | 档案状态 | 出处 |
|---|---|---|---|
| pool_liquidity | pool | active | quote |
| scans | ranking | active | quote |
| watchlist_tiers | selection | active | quote |
| setups | entry | active | ledger_stat,quote |
| entry_trigger | entry | active | quote |
| stop | stop | active | quote |
| partial_exits | exit | active | quote |
| trail_9ema | exit | active | quote |
| climax_sell | exit | active | quote |
| climax_maturity | exit | exploration | - |
| risk_budget | sizing | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| single_cap | sizing | active | quote,user_directive |
| gross_cap | sizing | active | quote |
| max_positions | sizing | active | quote,user_directive |
| daily_open_cap | sizing | active | aggregate,user_directive |
| regime_feedback | regime | active | quote |
| short_first_rally | short | active | quote |
| close_fill_proxy | execution | active | exec_assumption |
| same_bar_stop | execution | active | exec_assumption |
| slot_priority_rotation | sizing | exploration | - |
| winner_yield | sizing | retired | - |

[分时→日 K 对照](DAILY_TRANSLATION_CN.md) 已在回放前完成。假设沿用任务书。分时窄线直接落到日 K 易过早出局，宽结构线与按风险定仓可以延长持有并改善随段表现。只看 2024–25 已用选择期。

- **DN0** 取 martin-l0-1 的 C2 为规则底座，复用默认 JS1、2024 折、前夜排名及 C2 两批收盘买入方式。任务要求全池与禁用审计补丁，故撤去 L0 票／日期输入改为全池，初始止损从原来的收窄夹断改为完整日低结构过宽拒单。C2 的 1% 最小宽度照留，具体保护为 min(日低, 收盘×0.99)，距离上限 min(3%, 前夜 ADR 的一半)。其余底座止损和离场不动。历史 49.89 分是喂票和日期的结果，本轮另算 DN0。
- **DN-a** 对同一候选、同一排行和同一收盘代理成交价，取 min(信号日低, 前日低)。距离上限为前夜 ADR%×成交价，过宽拒绝，不移动结构。初始权益风险 0.5%（按含双边费用约束的计划止损成交），单票买入后 ≤30%，仍受同一账户敞口和试仓风险池限制。加仓确认和分步目标沿用底座，保留结构线并反算可加股数，整笔计划止损亏损 ≤入场权益 0.5%。盘中结构线生效始于入场后第一交易日，首次持仓后的完成日收低于 9EMA 则下一可成交开盘出。EMA 判定不要求另等一次站回后才启动。
- **DN-b** 初始结构和定仓同 DN-a。入场后只以完成日收盘判止损。收盘首次达到 +1 个首仓 R，不论当日是否加仓，启用 9EMA−0.5 ATR14。ATR14 是含当日的最近 14 根真实波幅均值，须有 15 根对应收盘历史；保护线单向上移。先比较当天收盘与昨天已锁定的线，后更新用于下一交易日收盘的线。收盘严格低于线则下一可成交开盘清仓。保持风险预算只约束按保护线成交的计划风险，DN-b 收盘确认和跳空可造成超额亏损。
- 三组的 3R/5R 各 15% 首仓为事前止盈限价，盘中触价仅用于此类减仓，双触发仍按已有保守路径。维持空头 JS1 既有日 K 译法（短均线反抽代理、开盘／盘中成交、当日触损保守、首个盈利日分批和 5 日上限）。旧 L0 输入过滤器会吞台账空单，全池现有路径独立产生空单。维护性强平沿共用引擎。
- 多头信号确认与成交保持 C2 的 preclose 近似，含信号日低点。所有用于候选排序的量价为前夜。DN-a/DN-b 延后止损是策略动作，入场时点口径相同。底座待单触发组仍排在底座普通收盘组前；当天的价只决定本组是否形成收盘意图。手续费、融资、融券和 L2.8 跨组相同。仅种子 0 完整路径另跑 L1，作为非杠杆诊断。
- 种子 0 为未经扰动，1–10 每个按 default_rng(1000+seed) 独立丢 2% 日×票候选，三组共用同一掩码。去单票按每个种子的 DN0 原版，在各入场年排除净利润最高的一只非公开台账票，三组以同样屏蔽表整账重放。去票选自已知盈亏，作为压力诊断登记 hindsight。去票子表用 contract.compare 返回的两边分数计算诊断差。原版仅使用接口通过资格的配对 Δ。
- 持仓行为主口径为已实际退出的多头交易，持有交易日差与 MH1 的本人 7 天（仅 7 笔有完整离场）对比。同步报全账户持有期及每年闭合胜率、开仓数。0–N 日累计止损按实际成交日算，计 gap_stop、stop、stop_day0、close_stop，EMA 清仓单列；另报包含 EMA 的早退和右删失量。日 K 同根路径未知只见证已有成交与保护，单列。资金比例为段窗内多头权重日／全部多头权重日，段分母固定 28 个完成段，以冻结 v4 的 capture≥0.5 计吃到。≥5R 统计真实闭合交易，R 沿共享首仓实际风险归一。
- 已登记判据分别报告。行为须持有中位离 7 更近且 3 日累计止损率下降。分数配对均值须 >+3 且 >2SE。硬线为每年胜率 ≤35%、新开 ≥52、最多 15 仓，按每个种子逐年核验。周、月、年用日收盘权益复利，初始权益计入最大回撤，正收益月严格大于零。配对 SE 用 11 个差值的样本标准差除 √11。无结果择参或加跑变体。
- 抽查种子 0 原版的 10 笔，按臂和离场原因取最早的案例，优先覆盖盘中结构触损、跳空、9EMA 次开、两类收盘止损、刚过 1R 的武装和分批。独立进程用保存的全账户成交与回放期已冻结 K 线重建资金、段覆盖和评分，再贴 10 组实际 K 线到自审。
