# R024 执行实现与默认关闭重放

第1段完成，尚未开策略轮。增加三个默认关闭的规则：yield_mature_winner、fresh_ignition_order、pool_breadth_min。新增分支只在显式开启时改变成交行为。

Y1在既有换仓逻辑之后、总名额仍满时，为当收批次排名第一的待成交多头卖出一只持有至少10交易日、原始止损距离浮盈至少10R的多头赢家。多只合格时卖当收EMA21延伸/ADR20最大的；每日最多一次。先通过新单定仓检查才卖旧，卖旧与买新均为当收。事件及卖旧身份保留在mature_yields。

O1按当日涨幅/当日ADR20减前夜EMA21延伸/前夜ADR20降序，跨来源层，同分保留现有次序。ADR输入是百分比，延伸度复用仓库标准指标(close/EMA21−1)/(ADR20/100)。B1在resolve后的持续观察与花名册信号中按代码去重，包含已持仓信号，少于6时阻池来源，原生不受影响。

## 执行时点与边界

- Y1仅名额满时触发，不因单纯资金余量不足触发；原有rotate优先。
- 不足10交易日、不足10R、非当日第一待成交多头均不触发。10日和10R边界包含。
- 不回溯收盘入场当日止损。O1不读下一日；同分顺序保持。
- M2仍在换仓前检查池来源。因此池信号不能借Y1占保留空位，排名第一池单被挡时也不能将次位原生提升为第一来触发Y1。这是任务书中Y1与“不改变M2”同时成立时采用的现有代码约束。
- 同日5只池触发阻池单不阻原生，6只放行；同票两种来源只算一只。

## 先失败后通过

tests-before.log保留实现前的8项行为测试，5项断言失败。典型失败为“让位次数0，不是1”、来源顺序SYN_00/SYN_01与预期SYN_01/SYN_00不符。随后加入10日10R边界和O1首名联动检查，最终10项全部通过，见timing-final.log；连同R023和WF05相关测试37项通过，见timing-tests.log。

## 默认配置重放

replay.py只读冻结选择期输入，不联网、不启动子进程、不读2026面板。运行于MemoryMax=850M、CPUQuota=60%的systemd scope，OPENBLAS_NUM_THREADS=1。峰值RSS589.92 MiB，实际1线程。

|账户|比较范围|完整交易数|账户差异|v4评分差异|
|---|---|---:|---:|---:|
|v5|R020保存的candidate、risk_track|855|0|0|
|R023 L4|baseline、candidate、risk_track完整保存对象|1034|0|0|

v5评分57.56663942596104，L4评分46.974359780520004。v5的R020外层baseline是v4，而重放用R023的v5冻结输入，因此包装文件摘要不同；没有把包装基准的差异混入候选逐笔核对。L4完整文件SHA256相同。全部比较字段和摘要见replay.json。

replay.log和replay-retry.log保留预检脚本的口径错误，前者错用R020旧reference，后者误比R020包装baseline。修正脚本比较范围后通过，未改策略来匹配结果，未覆盖历史文件。

复算命令：

```bash
systemd-run --scope -p MemoryMax=850M -p CPUQuota=60% -q env OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1 /opt/opend-us-options/.venv/bin/python -B -m studies.martin_luk.flow.rounds.R024_ENGINE.replay
```

## 测试状态

- custody：238项通过，83.977秒。
- watch：41项通过。
- trader_replication：1261项，33项选择期保护跳过、1项既有预期失败，另有1项错误。test_workflow_fingerprint_includes_the_plan_scanner引用STAGE_PROFILE_v5_10843c846fec54a7_CN.md，文件在本任务开始时已不存在；HEAD的profile.json仍引用它。后续按流程profile命令刷新，不将此错误写成通过。
- martin_luk：483项，2项跳过，1项错误。test_round_context的历史夹具缺behaviour_card_files，是任务书列明的既有问题；没有修复。
- 两套研究测试均启用RFLOW_SELECTION_ONLY和selection_only/sitecustomize保护器。未读取2026行情；跳过不计通过。

已有core.hooksPath指向仓库原钩子，安装器拒绝覆盖；已核实pre-commit调用本checkout的scripts/secret_guard.py staged。提交沿用原钩子，不绕过。
