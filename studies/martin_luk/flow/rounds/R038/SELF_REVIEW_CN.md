# R038 自我复核

## 第1段（候选运行前）

主路径`r038_ladder`从R036事后事件账户加回指定环节；层0完整权益复现原事后账户。28段实际首次成交日全部等于段首。无再买层1/2/3为74.632596/63.615337/59.717773分，池内再买列86.647788/77.984055/74.555663；D25原账户75.421471。1r仍有事后终点，不算候选达标。

独立代码路径`r038_check numbers`使用`r035_values`逐笔事件向量、自己的capture计算及`r036_check.score`公式，9账户全部年分项、252个capture一致；逐段金额另由本轮向量现金/股数差分重算，不调用主路径daily_trade，28段分年金额差及capture差一致。`retry_dates`用向量比较重建触发、冻结H4 picks/basic及实际入场/退出，196个逐日字段全部一致；不是只核对合计。

工作树外Codex先封存方案与独立算术，再读本轮结果：`/root/replication-jobs/r038-audit/A_INDEPENDENT_CN.md` SHA256 `760babf118e459b5b7271180a8d14b78244de9e75510602382e18ac66f4d0b53`，首版`arithmetic.py` SHA256 `7a08f15a6f994bc5f8435ff981ba0cfa8786fdb85eb6273f8b39a8189bf0f9e9`。它独立重建全部现金流/融资、9账户分项及252个capture、28段差额、36次退出和196个买点，权益误差小于5×10⁻¹⁴；另独立逐票循环核查348条阶梯交易的最早退出/价格/原因、分批与再买attempt，全部一致。审计补查basic合格排名外100、不合格1，与主统计一致。它的第一次attempt核验遗漏RGTI已存在的额外日期注入，修正审计预期后通过，未改变主账户。

最大掉分为固定首仓止损12.010618，其次EMA9为11.017259。3→4包含D25确认/加仓预算抬止损、再买及非段管理差异，不冒称单一规则因果。金额差受连续复利影响，不能把capture已满但金额差大的RGTI/QBTS/AMD说成没吃到。原话日K买点为简化代理，未实现盘中支撑/3%不追；全平日仍遵守冻结v4卖出VWAP。

R036受限reader为唯一台账读取口径，54条/37有日期及选择期摘要一致；21项冻结摘要一致，无2026行情/台账解码、无新数据、无G1。rflow overview/status/next/brief/profile成功，仅使用原有状态；没有改变版本/历史。已有pre-commit确实调用本checkout的secret_guard，安装器因既有hooksPath拒绝覆盖，正常提交不绕过。

custody指定入口238项通过，原始日志`work/custody-diagnostic-tests.log`。数值研究使用系统systemd scope MemoryMax850MiB/MemorySwapMax0与BLAS单线程，主阶梯峰值708.78MiB；独立审计51.88MiB。最初用户systemd bus不可用的命令没有启动计算，改系统scope正常；没有指纹重开。磁盘仍约3.3GiB，无旧文件删除、push或PR。

候选、最终测试与收口复核将在结果产生后追加，不将未运行写成通过。
