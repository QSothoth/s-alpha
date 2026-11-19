# E2E15 复算

输入为 E8-c 冻结日 K、供单、PF1 排序、种子掩码和两档账户。普通买单次开的对照取 E2E9。数据和逐笔账在 `/root/replication-jobs/`，Git 保留规则、运行器、测试和报告。

在工作树根目录运行。以下命令把每个 Python 阶段限制在 CPU 1、CPU 配额 80%、内存 850 MiB 和一个线程。正式输出目录 `/root/replication-jobs/e2e15/` 已有原始凭据，复算前请保留原文件并使用空的运行输出。

```bash
bash /root/replication-jobs/e2e15/run-phase.sh run preflight
bash /root/replication-jobs/e2e15/run-phase.sh run run
bash /root/replication-jobs/e2e15/run-phase.sh report
```

运行器先复现 N1 门禁的 E8-c，再按预登记决定后续账户。两阶段各写入 JSONL 账户、压缩账本和校验清单。报告脚本复查文件、每笔及曲线摘要、年度表现、LK1 与冻结比较合同，并使用按档判读文本渲染报告。
