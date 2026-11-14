# 偏好区间审计验证（2026-11-14）

研究计算及测试均使用项目虚拟环境 Python、`-B`、`OPENBLAS_NUM_THREADS=1`，单进程顺序运行，重计算由 systemd scope 限制为850 MiB。没有跑账户候选、独立G1或新数据采集。

| 检查 | 结果 |
|---|---|
| `pref_bands check` | 见VERIFICATION.json：输入摘要未变；502个可执行夜晚点名一致，末夜截断单列；7代码全序列与21个前缀；2581616个原实现花名册状态；全部两折名单/命中/分母重联结 |
| `python -m unittest discover -s custody/tests` | 238项通过 |
| `python watch/test_watch.py` | 41项通过 |
| `python -m unittest discover -s studies/martin_luk/tests` | 485项：482通过、1跳过、2错误 |
| `python -m unittest discover -s studies/trader_replication/tests` | 1342项通过，含1项预期失败 |

Martin的两项错误如下，没有把它们标成通过，也没有在本任务修改旧缓存或测试画像：

1. `test_rflow_rehearsal.RehearsalTests.test_promotion_evidence_reproduces_from_pinned_accounts`：`workflow/frozen_cache.py`载入旧缓存时报`ValueError: frozen cache version or fingerprint mismatch`。其CODE清单不包含新审计脚本；清单内源码与本任务输入均未改动。
2. `test_round_context.RoundContextTests.test_report_contains_each_factor_and_candidate`：既有临时测试画像只有stage字段，现行`profile.load`要求`behaviour_card_files`，报`KeyError`。该测试与加载器未被本次修改，也未导入新审计脚本。

当前STATUS_CN已登记冻结缓存指纹及档案字段迁移遗留；本次实际复现的是上述2项错误。原始控制台日志保留本目录的`*-tests.log`，按仓库规则不提交Git。

审计修正了一次IPO指标缺失的描述口径：没有完整ADR/50日高点/21日相对强度暖机的事件记未知，不把未见事件当成确定没有。该修正不改变任何分数输入、池成员、每日名单或命中数，逐折完整对象一致性核对写入VERIFICATION.json；没有改参数再挑版本。
