# R035 验证与边界

诊断先提交7019b31，四假设及策略源码固定于01d9ba9后预登记。正式R035完成S/R/M/SRM与8个逐叶消融；selected=null、g1={}、holdout=null。无候选达到v5+2分，未运行独立G1，无2026评测、收益调参或指纹中止重开。

## 真实产物核对

| 检查 | 结果 | 凭据 |
|---|---|---|
| 默认关闭 | v5/H4验收档完整账户逐字段相同 | preflight.json |
| 真实前缀 | 四候选×2024-09-30、2025-09-30、2025-12-31，12组名单/真实成交/权益前缀一致 | prefix_checks.json、prefixes.txt |
| 独立算术 | 四候选三档v4总分/分项、逐段capture、分年段内外损益、集中度及收盘峰值敞口一致 | independent_values.json、values.txt |
| 来源账 | 每笔来源与各年/合计的笔数、已平胜率、段内外R、段外金额、名额天数、资金天数、权益天数一致 | independent_values.json、SELF_REVIEW_CN.md |
| 先知 | 16组a/b逐段capture与吃到数一致，含峰日止损/峰前洗出逐笔核对 | ../R035/oracles.json、oracles.txt |
| 数据 | 21项选择期文件和R028只读特征摘要不变，未改冻结IE47/v4或历史报告 | preflight.json、prefix_checks.json |
| 原生核验 | verify通过；原生记账与最终检查点另以record.txt/checkpoint.txt及events.jsonl核实 | native-verify.txt |

第二数值路径使用逐笔累计现金/股数差分、独立capture与v4公式，不调用主报告损益、覆盖、评分函数；来源从旧v5/H4全部attempt重建。数值复核只需实际保存规则；候选全局规则与N仅差H4倍数1时冗余的stop_sizing_1r=false，L1/L2逐字段核对，其余费用与资本口径不变。细节及修正项见SELF_REVIEW_CN.md。

## 测试

| 套件 | 实际结果 | 日志 |
|---|---|---|
| 新入场信息与原覆盖规则 | 6项通过；预登记另逐文件运行两组各3项通过 | focused-tests.txt、prereg.txt |
| custody | 238项通过 | custody-tests.txt |
| watch指定入口 | 11项通过，命令为python3 watch/test_watch.py | watch-tests.txt |
| Martin | 519项，1项既有错误、2跳过 | martin-tests.txt |
| 通用复刻 | 1261项退出0，33跳过、1预期失败 | trader-tests.txt |

Martin的唯一错误仍为test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate：旧夹具缺behaviour_card_files，与R034一致，未修改。Martin/通用测试启用RFLOW_SELECTION_ONLY与selection_only/sitecustomize；跳过的留出依赖不记成通过。通用日志中的临时合成G1失败属于单测夹具，不是本轮候选的独立G1。

## 资源与复算

回放及核对均单进程单线程、MemoryMax=850M、MemorySwapMax=0。默认关460.56MiB，报告848.14MiB，先知737.53MiB，前缀803.56MiB，独立数字273.22MiB；未发生OOM。磁盘始终高于2GiB，未删历史或启动长期采集。

复算用项目虚拟环境，依次运行r035_report的prepare/evidence/oracle-all、r035_check的prefixes/values、r035_render；选择期work账户保留本机，不进本次提交。正式策略只沿用已登记的R035计划和原生rflow，不授权再开候选。

前缀核对是在固定拟合常数下截断行情数组与名单，不能冒充独立原始数据G1，也不能排除未来复权影响。2024反向拟合仅迁移诊断，两年均非样本外。无2026、新数据、后台采集、删除、push或PR。安装器检测到既有绝对hooksPath后未覆盖，现有密钥钩子继续检查本checkout，提交不绕过保护。
