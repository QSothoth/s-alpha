# AD1 · 偏好概率门控快加仓预登记

| 机制 | 环节 | 档案状态 | 出处 |
| --- | --- | --- | --- |
| watchlist_tiers | selection | active | quote |
| trial_size | sizing | active | user_directive |
| confirm_add | add | active | quote,user_directive |
| single_cap | sizing | active | quote,user_directive |
| gross_cap | sizing | active | quote |
| max_positions | sizing | active | quote,user_directive |
| daily_open_cap | sizing | active | aggregate,user_directive |
| regime_feedback | regime | active | quote |
| close_fill_proxy | execution | active | exec_assumption |
| same_bar_stop | execution | active | exec_assumption |

快加仓门控属于探索机制。DD1 与 NX1 的成交后漏斗显示试仓经常未达 10%，EX7 的全池入场偏好区分度约 0.8 AUC。假设是首个盈利收盘的快加仓可以保住公开主升段的收益，前提是只对符合交易员偏好的票放大仓位，且全池两年守住亏损线。

[11 月 19 日更正任务书](/root/replication-jobs/task-ad1-pref-add.md) · [KN4](../KN4/REPORT_CN.md) · [KN3](../KN3/REPORT_CN.md) · [CY1](../CY1/REPORT_CN.md) · [EX12](../EX12/REPORT_CN.md) · [DD1](/root/replication-jobs/dd1/REPORT_CN.md) · [NX1](../NX1/REPORT_CN.md)

1. 主尺为 2024–25 合并拟合的连续账户。底座 G1 是 KN3 U1（T15n 执行配 DK2-a 与 KN1 K10 并集）加 KN4 挡格（两份名单都有 × 前夜个股中性 × 前夜大盘多头）。试仓 1.5%，无试仓风险池，A1 分两级加仓，X3 离场。零改动 G1 要与 KN4 同种子、同档复现；报告核对 L1 被拦的六笔段内成交。
2. 三个候选都在首个可检查且严格高于试仓成交价的收盘判一次门控。概率行的日期是证实收盘日，输入截至前一交易日。A-p50 与 A-p20 用合并期全部可评分股日的 LOG+ 分数锁定前 50% 或 20% 的切点。沿 PF1 容量算法，同分档整体处理，等距离时取较窄档，判定用严格大于。A-list 用同一股日的 KN1 K10。缺值或未放行沿 A1，后续无重新判定。
3. 放行则使用 EX12 P2，次开仅尝试一次至 30%，沿 1% 整笔含费风险、保护和毛敞口约束。次开失败后该持仓的加仓路径也结束。A1 路径保留 1R／2R、EMA9、15%／30% 目标。两条路径沿原排序和离场规则。
4. 全池固定 3,433 只、两档、11 个相同种子掩码。L0 与 N1 各两档种子 0，沿 KN2 的 T15n 提示供单分别诊断执行；概率门控仍用合并拟合。CY1 仅作参考，参考的全池 G1 保留 KN4 挡格，换用 CY1 的对年 K10 及对年概率，P50／P20 阈值仅由各训练年全部可评分股日确定。每折空仓起跑，按同种子复合净值并保持高水位，从两个折的年度等权分得到参考总分。2025→2024 是反向读数。参考只检查偏好训练口径的敏感度，KN4 挡格及 DK2-a 参数沿两年拟合。
5. 所有分数对照走 `contract.compare`。主跑对照复用 KN4 的冻结全池 Manifest 口径，拟合参数含整段标签，结论只限样本内。延用 3 分噪声线。全池任一档任一种子两年亏损即判该取值不可用。行为核对用逐年已平胜率 ≤35%、逐年首开 ≥52、同持 ≤15、每日首开 ≤6、主动单票投入 ≤30%。保留为后续研究候选须主跑两档均守硬线、配对均差均 ≥3 且大于两倍标准误，并且平均最大回撤不深于 G1；同时列段内损益、资金占比和半段差的方向。跨年参考结果不参与判定。
6. 主跑及 L0／N1 的半段和达 10% 均按 28 段，跨年参考半段按 CY1 的 27 个年内完成段，28 段达 10% 在两折取并集。快加仓后五日清出按真实快加成交计，实际全平且距成交 0–5 个交易日入分子，期末估值不计清出，观察不足且未平单列。自审在主跑全池优先 L2.8、种子 0，按成交日、代码、候选固定顺序取五笔五日存活和五笔五日清出，同一股日持仓事件仅抽一次。
7. 只用冻结 2024–25 日 K 和历史暖机。复用现有 PF1 特征，核对负例秩摘要、训练标签计数及归档 K10／K20 名单和分数。运行单进程，CPU1 的 80% 配额，内存硬上限 850 MiB。
