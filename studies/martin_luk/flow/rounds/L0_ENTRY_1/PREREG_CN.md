# Martin 第 0 级第 1 轮预登记

机制出处表来自 `contract.profile.provenance_table`，引用档案 `TRADER_PROFILE.json` P1。

| 机制 | 环节 | 状态 | 证据 |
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

2024–25 选择期固定为同一拟合区间。唯一假设与淘汰门槛沿用任务书。C1 或 C2 须同时达到相对 C0 的配对 v4 诊断均值 ≥3 分、六笔中保住数大于 C0。六笔逐笔结果用未经候选扰动的完整路径。

- C0 取第二批最终 JS1 默认配置、L2.8、模型折 2024，沿用其原始盘中挂单及收盘补单路径。其盘中挂单用开盘或前夜突破价和固定百分比／前低止损。原先逐笔笔记的 MH1 开盘代理是本轮假设来源。C0 的已有 `e6c` 收盘单已经按当日低点和半 ADR 上限计算。
- C1 将 C0 已触发的多头盘中挂单改至同日收盘，已有多头收盘单也使用同一保护线。宽度取当日收盘至低点，至少 1%，上限取 5% 与前一交易日 ADR 的一半中较小者。半 ADR 低于 1% 时继承 JS1 已有的 1% 下限优先。收盘建仓后保护线开始生效，盘中已发生的低点只用于计算保护线。收盘成交声明 `preclose`。保留原有挂单触发判定、重试、名额、仓位、费用和离场规则。原挂单与原收盘单同日排队时，先原挂单组、后原收盘单组，各组内仍用前一收盘排序。空头路径沿用 C0。
- C2 仅将 C1 的 5% 上限换为 3%，保留半 ADR。上限有 Martin 原话出处，1% 下限和收盘价是已有日 K 执行口径。机制出处见 `RULES_CN` ⑤⑥ 与 R74。
- 配对种子取 1–5。沿用 `xp_ens.py` 的 2% 候选丢弃量，用 `default_rng(1000 + seed)` 为同一个第 0 级小面板生成日期×代码掩码。同一个掩码同时用于三个候选、两种成交阶段和重试。段分母保持原样。种子 0 指完整账户，另报完整账户结果与 L1。标准误为配对差样本标准差除以 √5。
- 六个大赢家沿用来源笔记口径。取已登记对账里 `big_label` 的已映射多头，只用该笔记使用的冻结正股面板可见的代码。TQQQ 在快工具中由额外面板补入，单列。保住定义为同代码同入场日的净 R ≥5 或该笔交易按冻结覆盖公式吃到锚定段的至少一半。账户另计全部 `stop_day0` 和亏损 `gap_stop`。最大一笔剔除用原账户期末净值扣除最大正净利润贡献，融资与其余成交按原账。
- 独立复算选 C1 六笔中净 R 最高的两笔盈利单，以及最早的亏损 `gap_stop` 和最早的亏损普通止损（`stop` 或 `close_stop`）。只用原始日 K、冻结规则和当时账户约束，独立算价格、保护线、股数、费用和 R。
