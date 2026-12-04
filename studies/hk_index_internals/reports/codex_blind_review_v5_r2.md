# 独立 Codex Astra 盲审结论（V5 R2 终审）：FAIL

**19/19 个单元测试通过。** 终审仍发现三项会改变实证结果的问题：期权换月时把已到期合约的持仓配给新合约的 DTE；VM1 的跨品种收益随测试折枚举顺序改变；VM3 在分折前按全期交易数筛选候选，实际改变了训练冠军和 PBO。另有一处 VM2 收益口径，按报告所称的日均路径复算后由正转负。

本次只读核验了全部七份 JSON。以当前 NPZ 在内存中复算，VM1、VM2、VM3、Wave 2 执行、正交组合及稳健性六份 JSON 除运行耗时外，保存字段全部一致。VM4 的 16 个 Ridge 配置也逐字段一致。其余 8 个 HGBT 配置完成了代码和 JSON 对表，因项目环境缺少 `scikit-learn`，未独立重训。全程未创建、修改或删除工作区文件。

## R1 六项闭环复验

### 1. [MANDATORY] DTE 追加不变性通过，换月 Greeks 仍使用错误合约

11 月 26、27 日的 DTE 分别为 **1、0**，符合港交所公布的 11 月 27 日到期日。在原始输入尾部追加 `2026-11-30` 后，原面板 224 天的 DTE 全部不变。从原始衍生品数据重建的八个 AX1 数组，包括 GEX、Vanna、Charm，与当前 NPZ 逐元素一致，追加日期后的历史前缀也逐元素一致。缓存和数据目录两份 NPZ 的 SHA-256 相同。[港交所到期日历](https://www.hkex.com.hk/Services/Trading/Derivatives/Overview/Trading-Calendar-and-Holiday-Schedule?sc_lang=en) · [DTE 实现](/opt/opend-us-options/studies/hk_index_internals/v5_eight_axis_panel.py:231)

**剩余错误发生在到期后的首个交易日。** 代码从 T−1 快照取 `front_month` 的持仓及 IV，却按交易日当天的新近月 DTE 计算 Greeks。评估窗口内有 **10 天**合约月份错配。例如 5 月 29 日使用已于 5 月 28 日到期的 `MAY-26` 持仓。保持 DTE、行情、公式和门控不变，改读同一份 5 月 28 日原始文件中的 `JUN-26` 行，5 月 29 日 10:30 的 Charm 从 **−0.80543 变为 −0.45073**，跨过 P3、P4 的 `−0.60` 入场线。相同复验还使 8 月 31 日、9 月 30 日、10 月 30 日由全天无该腿交易变为 10:30 触发。该错误已影响推荐组合的交易清单。[快照合约选择](/opt/opend-us-options/studies/hk_index_internals/fetch_hkex_derivatives.py:271) · [持仓与 DTE 的拼接](/opt/opend-us-options/studies/hk_index_internals/v5_eight_axis_panel.py:334)

### 2. [MANDATORY] 全样本分位数重切已消除，Wave 1 汇总口径仍有错误

VM1 的 20/80 分位数已逐折从训练分钟计算。VM2 两阶段和 VM4 的预测阈值也均来自训练预测，测试交易直接按该折阈值触发。R1 指出的三处全样本分位数问题已修复。[VM1 阈值](/opt/opend-us-options/studies/hk_index_internals/v5_vm1_axis_audit.py:86) · [VM2 阈值](/opt/opend-us-options/studies/hk_index_internals/v5_vm2_proto_ridge.py:229) · [VM4 阈值](/opt/opend-us-options/studies/hk_index_internals/v5_vm4_proto_signature.py:197)

- **VM1 的两品种收益使用不同成交分钟口径。** 恒指按日平均各触发折的收益，科指、现货和被动单却只取首个触发折的分钟；恒指置换检验也用单一槽位对比多折平均的观测值。以 AX5 的 3033 折价做空为例，79 个触发日中有 24 天的成交分钟随折而异。科指按当前顺序得到 **+13.02 bp**，仅逆序遍历同一批折便变为 **+16.78 bp**，按恒指的逐日多折平均口径则为 **+15.73 bp**。这解释了 §1.1 与 §3.1 对同一配置给出不同科指收益的原因。[VM1 首折分钟与收益汇总](/opt/opend-us-options/studies/hk_index_internals/v5_vm1_axis_audit.py:146) · [VM1 置换统计量](/opt/opend-us-options/studies/hk_index_internals/v5_vm1_axis_audit.py:189)
- **VM2 首行的 `+0.34 bp` 是有交易条件下的均值。** 该配置在 214 天中有 172 天至少一折触发，合计 483 笔折内测试交易。代码先剔除无交易日，每日又只除以触发折数。按每个测试日五折等权、未触发记零复算，恒指日均为 **−1.19 bp**。VM4 采用相同的条件分母。VM2 首行的 `long_frac=0.53` 同样统计“至少一折做多”的活跃日占比；逐笔测试交易的多单占比为 **47.83%**。[VM2 分母及输出字段](/opt/opend-us-options/studies/hk_index_internals/v5_vm2_proto_ridge.py:297) · [VM4 分母](/opt/opend-us-options/studies/hk_index_internals/v5_vm4_proto_signature.py:241)

### 3. 两套被动限价撮合器通过

两套实现对多、空**被动限价成交棒**均先查止损，随后跳过同棒 TP 和移动止损更新。R1 的 `100/107/98/99` 反例已通过，另用多空镜像路径复验了 E1 止盈和 E2 移动止损。限价与追单持仓末棒均为 `成交棒 − 1 + max_bars`，期货 ATR 与延迟实验均按与市价基准相同的期现开盘价比换算。混合执行中，超时追单在开盘成交，可以使用该棒开盘后的高低价，与市价基准一致。报告 §2 的“成交棒仅查 SL”应明确限定为被动成交。[被动限价](/opt/opend-us-options/studies/hk_index_internals/v5_cpcv_core.py:132) · [限价与追单分支](/opt/opend-us-options/studies/hk_index_internals/v5_w2_exec_deep.py:127) · [延迟实验 ATR](/opt/opend-us-options/studies/hk_index_internals/v5_w2_robust_verify.py:133)

### 4. [MANDATORY] 公共 PBO 函数通过，调用方仍以全期可用性筛选候选

公共函数只在当折有限 IS 分数中选冠军，再把缺失 OOS 按 `0.0` 纳入排位。逐折写 IS 的直接条件也已修复。问题在构造评分矩阵之前：VM3 先要求候选**全期至少 20 笔**，而单折训练资格只要求 **10 笔**。VM1 另有去重 OOS 天数门槛，Exec 和正交组合 Part B 也有分折前的全期笔数门槛。[公共 PBO](/opt/opend-us-options/studies/hk_index_internals/v5_cpcv_core.py:345) · [VM3 全期筛选](/opt/opend-us-options/studies/hk_index_internals/v5_vm3_proto_regime.py:262) · [VM1 候选入池](/opt/opend-us-options/studies/hk_index_internals/v5_vm1_axis_audit.py:155) · [Part B 入池](/opt/opend-us-options/studies/hk_index_internals/v5_w2_ortho_combo.py:152)

在真实面板上，只移除 VM3 全期 20 笔门槛，保留每折训练 10 笔和测试空仓记零，**每块有 42 个原被排除的候选至少在一折具备训练资格**。结果如下。固定八组合的两品种 PBO 另行复算仍为 **3/15 = 0.200**。

| VM3 块 | 当前 JSON PBO | 仅按当折训练资格计算 | 冠军 OOS 均值变化 |
|---|---:|---:|---:|
| E1 空头 | 0.3333 | **0.4000** | +1.89 → **−3.51 bp** |
| E2 空头 | 0.7333 | **0.6000** | −14.51 → **−4.73 bp** |
| E4 空头 | 0.4000 | **0.2667** | −3.44 → **−1.18 bp** |

### 5. [MANDATORY] 实测方差和顺序无关 DSR 通过，5,416 的披露口径未闭环

`dsr_daily_m8_emp_var` 确实使用八个固定组合日 Sharpe 的样本方差。恒指、科指跨组合标准差分别为 **0.09596、0.09891**；恒指固定 P4 的经验方差 DSR 为 **0.9965**，科指固定 P3 为 **0.9844**。VM3 在枚举结束后统一使用该块的 `M=476`，已经消除遍历顺序依赖。核心 P3/P4 固定版及折内版的零假设近似 DSR，`M=1520` 实为 **0.6689–0.9356**，`M=5416` 实为 **0.5355–0.8773**。[经验方差计算](/opt/opend-us-options/studies/hk_index_internals/v5_w2_ortho_combo.py:606) · [VM3 块总数](/opt/opend-us-options/studies/hk_index_internals/v5_vm3_proto_regime.py:338)

**5,416 是计入现有结果矩阵的配置总数。** VM3 每块实际枚举 `8 × 71 = 568` 项，全期筛选后才剩 476 项。八块合计枚举 **4,544** 项，留存 **3,808** 项。Wave 1 按原始枚举计为 `1,520 + 64 + 4,544 + 24 = 6,152`，按留存口径计才是 `5,416`。两者都不能直接确定有效独立试验数。报告将后者称为“全量总试错”和“保守下界”，超出了该计数及零假设方差近似能够支持的范围。[报告计数声明](/opt/opend-us-options/studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md:13)

### 6. [MANDATORY] 主要表格已对齐，仍有数值串行和执行标的误述

VM1 八轴展示值、VM2 首行与全 64 配置最大值、VM3 各展示块、Exec 收益达标分母、§3.1 六条因子、§3.2 十二条固定组合及 §3.3 四条折内组合，均能按报告的显示精度对回相应 JSON。科指 PCR 已更正为 **13/15、+23.37 bp、H1/H2 +30.54/+14.49、DSR 0.5894**。科指 P3、P4 的折内回落和保留的固定门控均已披露；§4 的逐腿五档网格与 3033 延迟衰减也能复现。[正交组合真值](/opt/opend-us-options/studies/hk_index_internals/reports/v5_w2_ortho_combo.json) · [稳健性真值](/opt/opend-us-options/studies/hk_index_internals/reports/v5_w2_robust_verify.json)

仍需更正两处：

- **VM4 摘要将两个 HGBT 配置拼成一条。** 恒指最高收益 **+0.17 bp** 对应 `E5 / q85`，其 DSR 为 **0.0256**。最高 DSR **0.0258** 来自 `E2 / q85`，其收益为 **+0.16 bp**。§1.2 可以分别列两个最大值，摘要将两值配给同一配置则与 JSON 矛盾。[报告摘要](/opt/opend-us-options/studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md:24) · [VM4 真值](/opt/opend-us-options/studies/hk_index_internals/reports/v5_vm4_proto_signature.json)
- **§4 将期货成本压力测试写成现货收益。** 恒指 P4 的 **+10.56 bp** 确实可复现，计算方式是在同一组 `HSImain` 期货成交上把每笔成本从 3 bp 提到 6 bp。该实验没有用现货价格重新进出场。[报告 §4](/opt/opend-us-options/studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md:154) · [成本曲线实现](/opt/opend-us-options/studies/hk_index_internals/v5_w2_robust_verify.py:333)

## 剩余提示与边界

- **[ADVISORY]** Exec 表的“达标规则数”只对应收益均值。在 `0.20 ATR / 10m` 下，恒指、科指的收益分母分别为 **4/18、8/18**，逆向选择差的分母分别为 **9/18、12/18**，成交率则是全 18 条规则等权平均。JSON 支持负的样本均差，未提供该差值的显著性检验。[执行聚合代码](/opt/opend-us-options/studies/hk_index_internals/v5_w2_exec_deep.py:428)
- **[ADVISORY]** 两品种的“涨日／跌日”都按恒指现货当日收盘相对开盘划分。214 天中有 **32 天**恒指与科指的方向标签不同，科指表宜注明分组基准。[分组代码](/opt/opend-us-options/studies/hk_index_internals/v5_w2_ortho_combo.py:640)
- **[KNOWN_LIMITATION]** 每日进入五个测试折，Wave 2 继承了同一窗口内的选腿结果。固定八组合 PBO、固定腿时间槽置换和五日块 bootstrap 均以已经选定的组合为条件。报告保留 `2026-12+` 前向纸面观察的研究边界是准确的。[报告 §6](/opt/opend-us-options/studies/hk_index_internals/reports/HK_INDEX_V5_FULL_SPACE_CN.md:175)