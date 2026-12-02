# 独立 Codex Astra 盲审结论（V5 R1）：FAIL

两品种八组合的 `PBO = 0.200`、恒指 P4 的 `+11.25 bp/日`、科指 P3 的 `+15.63 bp/日`，均能从本地分钟面板独立复现。FAIL 的依据是已复现的历史特征被未来日期改写、Wave 1 全样本阈值泄漏、撮合与统计口径缺陷，以及报告与 JSON 的直接矛盾。报告对 2026 下半年已被使用、只能进入前向纸面观察的边界披露成立。

## [MANDATORY]

1. **期权到期剩余天数 DTE 随数据文件的截止日变化，影响推荐组合使用的 Charm。** 代码把每月在面板中出现的倒数第二天当成结算日。本地面板截至 11 月 27 日，11 月 26 日和 27 日的 DTE 分别是 `0、15`。只在日期列表末尾补入 `2026-11-30`，不改变任何价格，这两个历史值即变为 `1、0`。DTE 还进入 Gamma、Vanna、Charm 计算，P3、P4 均使用 Charm 腿。应使用当时已知的合约到期日历重建受影响特征，再核算收益。现有前缀扰动测试未覆盖这条路径。[DTE 构造](/opt/opend-us-options/studies/hk_index_internals/v5_eight_axis_panel.py:216) · [Greeks 使用 DTE](/opt/opend-us-options/studies/hk_index_internals/v5_eight_axis_panel.py:318) · [测试覆盖范围](/opt/opend-us-options/studies/hk_index_internals/tests/test_v5_eight_axis.py:56)

2. **Wave 1 有三处全样本阈值泄漏。** VM1 先用全部 214 天计算 20/80 分位、确定触发分钟，之后才按折切收益。轴内 PBO 和 `mean_oos_top1` 都继承该阈值，代表性因子的方向与模板还经过全期收益择优。VM2、VM4 的逐折评分确实使用训练阈值，但生成汇总交易表时，又对全部 OOS 预测计算一次分位数。因此，这两份 JSON 的逐折均值与汇总交易收益、DSR 属于不同口径。Wave 2 对部分腿重新校准，也无法追溯修正 Wave 1 的轴榜和选腿过程。[VM1](/opt/opend-us-options/studies/hk_index_internals/v5_vm1_axis_audit.py:81) · [VM2](/opt/opend-us-options/studies/hk_index_internals/v5_vm2_proto_ridge.py:277) · [VM4](/opt/opend-us-options/studies/hk_index_internals/v5_vm4_proto_signature.py:229)

3. **两套限价撮合器都能用成交前的极值止盈。** 在内存中复现了一个多单反例。限价 `99`，ATR `10`，E1 止盈 `106`，成交分钟 OHLC 为 `100/107/98/99`，随后价格保持 `99`。合法路径 `100 → 107 → 98 → 99` 先到最高价，后穿限价成交，此后无法止盈。代码却按 `106` 出场，扣费后记 **`+706.07 bp`**。先检查止损无法解决这类先后顺序歧义，成交棒的极值也会影响移动止损。另有两处可比性偏差：市价基准会把现货 ATR 按期开盘价比换算，限价、追单和延迟测试直接用现货 ATR；E1/E4 的限价和追单路径还比市价路径多算一根持仓棒。只统一 ATR 和持仓棒数后，两项推荐混合执行的样本均值为恒指 `+11.65`、科指 `+19.88 bp`，仍高于市价；上述反例证明撮合漏洞存在，不能据此断言本样本的全部改善都由漏洞造成。[被动限价](/opt/opend-us-options/studies/hk_index_internals/v5_cpcv_core.py:132) · [限价与追单](/opt/opend-us-options/studies/hk_index_internals/v5_w2_exec_deep.py:111) · [市价持仓期限](/opt/opend-us-options/studies/hk_index_internals/ensemble_features.py:50) · [ATR 换算](/opt/opend-us-options/studies/hk_index_internals/ensemble_features.py:203)

4. **PBO 选训练冠军时使用了测试折可用性。** 公共函数先取 IS、OOS 均有限的候选交集，再在交集中选 IS 第一。部分调用方还要求测试折达到最低交易笔数，才写入训练分数。真实面板中，`ax1_put_wall_dist_atr` 高尾在第 10 折有 **44 个训练触发日、0 个测试触发日**，因此训练成绩被抹去。应先按训练信息锁定冠军，再按预先规定的规则处理测试期无交易。固定八组合在无交易日记零，分数完整，独立复算仍是两品种各 `3/15 = 0.200`。这项数值只描述该八组合池在六块取二设计下的折间失排名次，不能当作全研究流程的过拟合概率。[PBO 选冠军](/opt/opend-us-options/studies/hk_index_internals/v5_cpcv_core.py:335) · [VM1 交易数过滤](/opt/opend-us-options/studies/hk_index_internals/v5_vm1_axis_audit.py:114) · [固定组合评分](/opt/opend-us-options/studies/hk_index_internals/v5_w2_ortho_combo.py:515)

5. **DSR 的公式声明和试错计数均不成立。** 代码实现了偏度、峰度修正和预期最大 Sharpe 的两个正态分位项，但把跨试验 Sharpe 方差固定成 `1/(n−1)`，据此得到的是特定独立零假设下的近似值。214 天对应的假设标准差为 `0.06852`，从八个固定组合日收益实算的跨组合 Sharpe 样本标准差为恒指 `0.09596`、科指 `0.09891`。此外，VM1 八轴 JSON 的试验数相加为 **1,520**，已经超过报告声称“全部计入”的 1,400。单把 M 从 1,400 改为 1,520，沿用原近似公式，恒指固定 P4 从 `0.9031` 降至 `0.8989`，科指固定 P3 从 `0.7900` 降至 `0.7828`。VM3 更直接使用遍历到当前候选时的 `len(is_cols)`，调换枚举顺序即可改变同一策略的 DSR。应分别披露实际搜索数、有效独立试验数的假设和方差估计方法。[DSR 实现](/opt/opend-us-options/studies/hk_index_internals/v5_cpcv_core.py:288) · [VM3 的 M](/opt/opend-us-options/studies/hk_index_internals/v5_vm3_proto_regime.py:334) · [轴内试验真值](/opt/opend-us-options/studies/hk_index_internals/reports/v5_vm1_axis_audit.json)

6. **“取消所有人工阈值”和“收益、夏普不降”均与实现或 JSON 冲突。** Fold-Inside 重估了各腿的主因子分位数，但 P3、P4 保留 `VR ≤ 0.90`、牛证距离 `≥ 0`，P6 还保留 `VPIN ≥ 0.27` 或 `Hawkes ≥ 2.0`。直接对比固定版与折内版，科指 P3 日均 `15.63 → 14.35 bp`、年化 SR `4.45 → 4.15`，科指 P4 为 `15.25 → 14.73 bp`、`4.24 → 4.16`。两者折内版仍为 15 折全正。第六节所写的核心组合 `DSR(M=1400)` 下限 `0.790` 也漏掉了科指折内 P3 的 `0.6913` 和 P4 的 `0.6878`。[固定门控](/opt/opend-us-options/studies/hk_index_internals/v5_w2_robust_verify.py:400) · [折内交易](/opt/opend-us-options/studies/hk_index_internals/v5_w2_robust_verify.py:425) · [报告结论](/opt/opend-us-options/studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md:135)

## [ADVISORY] / [KNOWN_LIMITATION]

- **共享日时间槽置换的核心实现可以复现。** 各腿共享同一日期排列，保留各自分钟槽，按置换后有效交易的均笔净收益比较，使用 `(ge+1)/(B+1)`。独立复算两品种 P3、P4 均得 `1/3001 = 0.0003332`。窗口含 213 个全日、1 个半日，映射到无效分钟后会丢笔，P3 每次有效 `397–399` 笔，P4 为 `353–355` 笔。该 p 值检验固定腿、全期日期可交换条件下的时间槽关联；没有在每次置换中重复 Wave 1 选腿，也没有保留跨日连续性。[置换实现](/opt/opend-us-options/studies/hk_index_internals/v5_w2_robust_verify.py:304)
- **15 折之间共享测试日。** 214 天六块取二确有 15 折，每个交易日恰好测试五次，训练日与测试日最小间距为四个交易日，双边三天 embargo 成立。折内组合把同一天五套训练校准的收益平均后计算 SR，其含义是交叉验证平均路径。报告规则表所写的“滚动 80 分位”仍缺少独立的、只用当时历史数据的逐日验证。[分折实现](/opt/opend-us-options/studies/hk_index_internals/v5_cpcv_core.py:252) · [按日合并](/opt/opend-us-options/studies/hk_index_internals/v5_w2_robust_verify.py:447)
- **执行表的分母需要标明。** 深挂撤单 `0.20 ATR / 10m` 的收益均值只覆盖恒指 **4/18**、科指 **8/18** 条达到成交数门槛的规则。`83%–91%` 是未成交占比，资料未逐笔标注这些交易均为强趋势。负的逆向选择差支持“未成交组的同源市价平均收益更高”。[聚合口径](/opt/opend-us-options/studies/hk_index_internals/v5_w2_exec_deep.py:412)
- **2026 下半年的资格披露合格。** 报告明确说明 H2 已经审阅，Wave 2 继承 Wave 1 选腿，12 月起才进入前向纸面观察。五日移动块 bootstrap 的区间同样以腿组已选定为条件。七份 JSON 未提供独立的 Colab 账单、会话释放或 OpenD 额度日志，本审查不认证这些运行声明。[报告边界](/opt/opend-us-options/studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md:167)

## 逐项核验清单

| 对象 | 核验结果 |
|---|---|
| 面板与测试 | 窗口 `2026-01-16..2026-11-27`、214 天、69 个新增 `ax*` 列相符。`346` 是 NPZ 全部数组数，含日界索引和继承的 DXY、NQ、VIX 字段；V5 八轴注册表确实未选这些宏观字段。指定测试文件 **4/4 通过**，未覆盖 DTE 日期追加、成交棒先后顺序或 DSR 跨试验方差。 |
| VM1 轴审计 | 八轴的特征数、逐轴试验数、PBO、Top1 均值和表列代表信号收益基本吻合；`iceod_mean = −0.9891` 相符。其 IC 排名函数对并列值按原始顺序拆秩，离散因子的数值不能直接称为标准 Spearman。轴榜的泄漏和总 M 见上。 |
| VM2 Ridge | `64` 配置、PBO `0.4667` 相符。JSON 首行恒指 `−5.80`、折均 `−1.91` 对应的科指是 **`+2.76`**。报告的 `+5.40` 来自另一配置；已保存的 25 行中还有科指 `+16.82`、恒指折均 `−1.20`。因此“最优”无论指同一行还是按该列取最大，都需更正或明确选择规则。 |
| VM3 状态门控 | `476` 和 PBO `0.3333` 对应 **E1 空头块**。代码实际枚举 **8 门控 × 71 触发**，通过样本数筛选后每个方向与模板块留 476 项。E1 空头前两条 15 折全正记录分别为恒指/科指 `11.51/24.68`、`10.31/10.87 bp`；表列 `13.05/25.80` 来自 **E4 空头**。 |
| VM4 路径签名 | `24` 配置、PBO `0.5333`、HGBT 恒指 `−13.44 至 −1.93 bp` 相符。纯签名 Ridge 实际为 **`−13.32 至 −1.73 bp`**。签名加状态 Ridge 有三条恒指折均为正，最高 `+2.57 bp`；汇总记录中恒指最高 `+5.60`、科指最高 `+13.28 bp`。低 DSR 支持“证据不足”，报告所写“均未跑出正样本外优势”混淆了收益符号与统计证据。 |
| Wave 2 执行 | 表列市价、限价、混合执行均值及逆向选择差可对回 JSON；两品种市价候选池 PBO `0.7333/0.4000` 相符。严格穿价、普通超时按下一根开盘追单、Maker/Taker 扣 `1/3 bp` 均可复现。 |
| Wave 2 正交组合 | §3.1 **科指 `t1_hsio_vol_pcr` 一整行有误**。从分钟面板重算为 **`13/15`、`+23.37 bp`、H1/H2 `+30.54/+14.49 bp`、DSR `0.5894`**，与 JSON 一致；报告写 `14/15`、`+24.62`、`+34.2/+14.5`、`0.562`。其余五条展示因子与 JSON 基本一致。Part B 两池 PBO `0.6667/0.8000` 相符。Part C 用预定腿数 K 定权，各腿首次触发、逐笔扣费；**未发现用当日最终触发数定仓**。 |
| Wave 2 稳健性 | §3.2 两品种各六条组合主表和 §3.3 四条折内组合的主要数值可对回 JSON。独立复算 P4 的 95% 日均区间为恒指 `[6.26, 15.99]`、科指 `[7.59, 22.43] bp`。恒指高原 `9/14`、科指空腿 `8/8` 及 P3/P4 盈亏平衡成本相符。五档阈值实际为逐腿手设，例如 PCR 是 `1.28、1.34、1.40、1.46、1.52`，与报告统一标注的 `±15%/±30%` 不符。科指 3033 空腿延迟曲线从 `18.71` 降至 `14.91 bp`，也不足以支持“所有核心腿几乎零衰减”。 |

本次仅执行只读核验，复算在内存中完成，未创建、修改或删除工作区文件。