"""Render HL2 results after validating the paired, parity and audit evidence."""
from . import ar1
from .gt1_report import likeness_table, mean, table, taste_table
from .guard import read_json
from .hl1_report import CHECKS, STAGES, accounts_table, audit_opens, capture_table, groups
from .hl1_report import matched_trades, score_table, trade_examples
from .hl2 import ARMS, L1_BASE, OUT, PREREG_SHA, decide, source_digest


def stage_data(phase, arms):
    data = {stage: read_json(OUT / f'{phase}-{stage}.json') for stage in STAGES}
    code = source_digest()
    for stage, record in data.items():
        expected = {'0'} if stage in ar1.STRESS else set(map(str, range(3 if phase == 'fast' else 11)))
        assert record['stage'] == stage and record['code'] == code and not record['guard_denied']
        assert set(record['rows']) == set(record['pairs']) == set(arms)
        for label, rows in record['rows'].items():
            base, _ = ARMS[label]
            assert set(rows) == set(record['pairs'][label]) == expected
            for seed, row in rows.items():
                ref = record['controls'][base][seed]
                assert row['seed'] == ref['seed'] == int(seed) and row['mask_sha256'] == ref['mask_sha256']
    return data


def likeness(data, arms):
    labels = tuple(dict.fromkeys(ARMS[label][0] for label in arms))
    controls = [groups(data, next(a for a in arms if ARMS[a][0] == base))[1] for base in labels]
    own = [groups(data, label)[0] for label in arms]
    return likeness_table([*controls, *own], [*labels, *arms])


def findings(pooled, decision):
    pyr = f'{L1_BASE} / PYR-2'
    split = f'{ar1.U} / SPLIT-9/21'
    mw = 'MW-b / TD-half'
    l1 = decision[pyr]
    u = decision[split]
    td = decision[mw]
    weights = [tuple(mean(group, ('realized', 'winner_peak')) for group in reversed(groups(pooled, label)))
               for label in (pyr, split)]
    return [
        f'{pyr} 的赢家峰值仓位中位由 {weights[0][0]:.2%} 升到 {weights[0][1]:.2%}，'
        f'平均多捕获 {l1["segments_captured_delta"]:.2f} 个公开段。'
        f'24→25 的配对收益少 {abs(l1["stats"]["cross-forward"]["compound"]["delta"])*100:.2f} 个百分点，'
        f'次开 Δv4 为 {l1["stats"]["next-open"]["v4"]["delta"]:+.2f}。'
        '实际加仓能抬高赢家仓位，本轮的两段价格条件在这些口径下未过线。',
        f'{split} 也多捕获 {u["segments_captured_delta"]:.2f} 段，'
        f'赢家峰值仓位中位由 {weights[1][0]:.2%} 升到 {weights[1][1]:.2%}。'
        f'合并 Δv4 为 {u["stats"]["pooled"]["v4"]["delta"]:+.2f}，'
        f'回撤加深 {abs(u["stats"]["pooled"]["drawdown"]["delta"])*100:.2f} 个百分点，'
        '两向跨年的 v4 与收益均下降。',
        f'{mw} 通过配对、回撤和压力门槛，漏赚率增加 {td["miss_delta"]*100:.2f} 个百分点，'
        f'平均少捕获 {abs(td["segments_captured_delta"]):.2f} 段。'
        '合并交易持有期中位在各组维持底座水平。首日和结构止损仍参与实际离场，'
        '这里测得的幅度限于本轮四个管理改动与三个固定底座。',
    ]


def render(frozen, revision):
    assert revision and len(revision) == 40
    fast = stage_data('fast', ARMS)
    decision = read_json(OUT / 'fast-decision.json')
    assert decision == decide(fast, ARMS)
    expanded = tuple(label for label in ARMS if decision[label]['passed'])
    confirmed = read_json(OUT / 'full-decision.json')
    full = stage_data('full', expanded) if expanded else {}
    assert confirmed == (decide(full, expanded) if expanded else {})
    passing = tuple(label for label in expanded if confirmed[label]['passed'])
    n_exact = sum(len(rows) for data in fast.values() for rows in data['exact'].values())
    assert n_exact == 33
    parity = read_json(OUT / 'parity-final/account-checks.json')
    assert parity['matched'] == parity['expected'] == {'V3': 104, 'V4': 30}
    assert parity['frozen_files_verified'] == 350 and not parity['guards_denied']
    suites = read_json(OUT / 'test-full/test-full.json')['suites']
    assert len(suites) == 6 and all(s['success'] and not s['exit_code'] for s in suites)

    names = ('fast-job', 'full-job', 'parity-final', 'test-full')
    jobs = {name: read_json(OUT / name / 'job-result.json') for name in names}
    assert all(not d['exit_code'] for d in jobs.values())
    retried = ('fast-precheck-assert',) if (OUT / 'fast-precheck-assert').is_dir() else ()
    nlogs, npaths, denied = audit_opens((*retried, *names), out=OUT)
    low_disk = min(int(line.split()[-1]) for line in (OUT / 'disk.tsv').read_text().splitlines()) / 1024**3
    assert low_disk >= 3

    primary = passing[0] if passing else min(ARMS, key=lambda label: decision[label]['miss_delta'])
    result = confirmed.get(primary, decision[primary])
    pooled = fast['pooled']
    own, refs = groups(full['pooled'] if primary in expanded else pooled, primary)
    miss = [mean(g, ('hl2', 'miss_rate')) for g in (refs, own)]
    hold = [mean(g, ('hl2', 'holding')) for g in (refs, own)]
    paired = '、'.join(f'{STAGES[s]} {result["stats"][s]["v4"]["delta"]:+.2f}' for s in STAGES)
    verdict = f'转正候选为 {"、".join(passing)}。' if passing else (
        f'{len(expanded)} 组进入 11 种子复核，本轮无候选转正。' if expanded
        else '12 组均止于快轨，本轮无候选转正。')
    opening = (
        f'{primary} 在 {len(own)} 个种子中，MFE40 ≥30% 的交易漏赚率从 {miss[0]:.2%} 变为 {miss[1]:.2%}，'
        f'持有交易日中位由 {hold[0]:.2f} 天变为 {hold[1]:.2f} 天。\n'
        f'该组同种子配对 Δv4 为 {paired} 分。\n{verdict}'
    )

    labels = [*pooled['controls'], *ARMS]
    all_groups = [list(pooled['controls'][label].values()) if label in pooled['controls']
                  else groups(pooled, label)[0] for label in labels]
    sections = [
        '# HL2 · 主升浪持有与证实加仓',
        opening,
        '## LK1 与神似标尺',
        likeness(pooled, ARMS),
        '合并快轨用种子 0–2。LK1 括号为与公开参照的相对差，2025 年持有期参照来自 7 笔公开交易。'
        '单票和毛敞口峰值含价格漂移，主动单票上限按首开与增仓成交核对。',
        taste_table(labels, all_groups),
        '前三重合按已平前三盈利交易与同票公开段的持有期交集判断。',
    ]
    if expanded:
        sections.extend(['### 11 种子', likeness(full['pooled'], expanded)])

    sections.extend([
        '## 漏赚率与单票捕获',
        capture_table(pooled, ARMS),
        '符合指入场后有完整 40 个交易日观察窗、最高价至少上涨 30% 的已平多头。捕获要求含成本的已投入资本回报 ≥15%。'
        '漏赚率取种子均值，笔数为跨种子合计。公开段触达需有有效捕获测量，捕获需兑现公开段涨幅至少 30%。'
        '同票同日配对用来观察相同入场的差异。 [逐账户和逐笔](fast-pooled.json)',
    ])
    if expanded:
        sections.extend(['### 11 种子捕获', capture_table(full['pooled'], expanded),
                         '[11 种子逐笔证据](full-pooled.json)'])
    sections.extend([
        f'{primary} 同票同日跨过 15% 捕获线的交易，按回报改善或恶化幅度各取前两笔。',
        trade_examples(matched_trades(own, refs, metric='hl2')),
    ])
    metrics = ('ema21', 'early_ema21', 'ema9_half_trim', 'top_drawdown_half_trim', 'add_1', 'early_add',
               'add_2', 'holding')
    preflight = []
    for label, (base, _) in ARMS.items():
        x, y = pooled['rows'][label]['0']['hl2'], pooled['controls'][base]['0']['hl2']
        preflight.append((label, *(f'{y[k]} → {x[k]}' for k in metrics), f'{x["seconds"]:.2f}'))
    sections.extend([
        '## 种子 0 预检',
        table(('配置', '按 R 转 21EMA', '低于 2R 转线', '普通 9EMA 减半', 'T-D 减半', '第一段成交',
               '低于 1R 增仓', '第二段成交', '持有中位日', '候选耗时秒'), preflight),
        '每行用同底座的种子 0 对照。加仓与减半统计实际成交。转线按首次达到 R 门槛计。'
        '减半后余仓固定用 21EMA，结构止损和其他底座规则继续生效。',
        '## 合并、跨年与压力配对',
        table(('阶段', '口径', '配置', '种子', 'v4 候选 / 底座（差 ± SE，正向）',
               '收益 候选 / 底座（差 pp）', '回撤 候选 / 底座（差 pp）', '亏年种子 候选 / 底座'),
              score_table(decision, fast, '快轨') + (score_table(confirmed, full, '扩跑') if expanded else [])),
        '双向跨年用当折训练年矩阵，评估年以 1.0 NAV 空仓起步。回撤差为负表示加深。'
        '固定股票池含事后成分，合同结果属于选择期诊断。',
        '## 各口径持有与覆盖',
        accounts_table(fast),
    ])
    if expanded:
        sections.extend(['### 11 种子持有与覆盖', accounts_table(full)])

    checks = [(label, phase, f'{d["miss_delta"]*100:+.2f}', f'{d["segments_captured_delta"]:+.2f}',
               '、'.join(CHECKS[k] for k, ok in d['checks'].items() if not ok) or '全部通过')
              for phase, ledger in (('快轨', decision), ('11 种子', confirmed)) for label, d in ledger.items()]
    sections.extend([
        '## 转正门槛',
        table(('配置', '阶段', '漏赚差 pp', '捕获 ≥30% 段差', '未过门槛'), checks),
        *findings(pooled, decision),
        '冻结文件 350/350，归档账户 134/134，全量回归 6/6 套。'
        ' [预登记](PREREG_CN.md) · [快轨判定](fast-decision.json) · [自审](SELF_REVIEW_CN.md)',
    ])
    (OUT / 'REPORT_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')

    review = [
        '# HL2 自审',
        f'本地提交 `{revision}`，预登记 SHA-256 为 `{PREREG_SHA}`。'
        f'冻结文件 350/350，归档账户 134/134。另有 {parity["not_applicable"]} 个预检止步配置没有历史归档。'
        f'快轨底座 {n_exact}/33 个账户的摘要、账本哈希、'
        '种子掩码和账户设置与 HL1、FZ6 或 AR4 归档逐项一致。'
        f'跨年各折从 FZ6 的 {len(frozen["model_assets"])} 个冻结资产中复用各自的只读训练年矩阵。'
        ' [归档核验](parity-final/account-checks.json)',
        '配对使用同轮、同底座、同种子。MW-b 的首开档位维持 AR4 的 +1R 条件，'
        '两段增仓使用下一开盘价和原加仓敞口约束。账本检查逐笔重算现金与股数，核对加仓信号前一日、'
        'R 门槛、9EMA、成交价和仓位上限，并核对减半按实际剩余股数成交。',
        f'阶段审计覆盖 {nlogs} 个进程、{npaths} 个去重路径。测试拦截 {denied} 条路径，'
        '测试生成的临时合成台账在打开清单保留。指数文件按无缓冲前缀读取至 2025-12-31。'
        ' [打开清单](OPENED_FILES.txt)',
        f'最低可用磁盘 {low_disk:.3f} GiB。回放与 parity 用 lab 模式，六套回归用 codex 模式在子进程守卫下串行执行。'
        ' [磁盘记录](disk.tsv)',
        table(('作业', '墙钟秒', '内存峰值 MiB'),
              [(name, f'{job["elapsed_s"]:.2f}', f'{job["cgroup_peak_mib"]:.1f}') for name, job in jobs.items()]),
        table(('回归', '用例数', '跳过', '预期失败', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
    ]
    if retried:
        review.insert(3, '首次预检把底座原有的第一段增仓误当作应为零。'
                      '修正检查后，改计低于 +1R 的实际增仓与第二段实际成交，按原预登记重跑。')
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(review) + '\n', encoding='utf-8')
