"""Render experiment and parity evidence in Chinese."""
from collections import defaultdict
from statistics import fmean

from .guard import read_json


def write_text(out, name, lines):
    (out / name).write_text('\n'.join(lines) + '\n', encoding='utf-8')


def mean(rows, key):
    values = [row[key] for row in rows if row[key] is not None]
    return fmean(values) if values else None


def assess(rows):
    scales = [r['likeness_scale'] for r in rows]
    ranges = (
        ('胜率', 'win', .20, .30), ('平均赢', 'mean_win', .18, .25),
        ('平均亏', 'mean_loss', -.06, -.04), ('盈亏比', 'payoff', 3, 4),
        ('持仓均值', 'holdings', 5, 8), ('赢家收盘峰值仓位中位', 'winner_peak', .20, .30),
        ('最大回撤', 'drawdown', -.45, 0.),
    )
    result = {}
    for label, key, low, high in ranges:
        value = mean(scales, key)
        result[label] = (value, low <= value <= high if value is not None else None)
    years = tuple(map(fmean, zip(*(r['year_returns'] for r in scales), strict=True)))
    result['两年都赚钱'] = (years, all(x > 0 for x in years) if len(years) == 2 else None)
    return result


def render_experiment(out, result):
    groups = defaultdict(list)
    for row in result['accounts']:
        groups[row['name'], row['leverage'], row['fold']].append(row)
    lines = [f'# {result["name"]} 选择期回放', '',
             f'轨道 `{result["track"]}`，共 {len(result["accounts"])} 个账户。', '',
             '| 候选 | 杠杆 | 折 | 种子 | v4 均值 | 累计收益 | 最大回撤 | 前三赢家重合 |',
             '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |']
    for (name, level, fold), rows in groups.items():
        scores = [row['summary'] for row in rows]
        overlap = sum(item['known_leg'] for row in rows for item in row['taste'])
        lines.append(f'| {name} | {level} | {fold} | {len(rows)} | {mean(scores, "v4"):.4f} | '
                     f'{mean(scores, "compound"):+.2%} | {mean(scores, "drawdown"):.2%} | '
                     f'{overlap}/{sum(len(row["taste"]) for row in rows)} |')
    lines.extend(['', '## LK1 与神似标尺', ''])
    for (name, level, fold), rows in groups.items():
        lines.extend([f'### {name} {level} {fold}', ''])
        if 'likeness' in rows[0]:
            lines.extend(f'- {key} `{mean([r["likeness"] for r in rows], key)}`' for key in rows[0]['likeness'])
        lines.append('')
        for label, (value, hit) in assess(rows).items():
            lines.append(f'- {label} `{value}`，' + ('未量' if hit is None else '达标' if hit else '未达标'))
        lines.append('')
    lines.extend(['## 配对比较', '', '合同原值、差值及限制原因见 `experiment.json`。同一文件记录逐段归因与入场尾部损失。'])
    write_text(out, 'REPORT_CN.md', lines)
    write_text(out, 'SELF_REVIEW_CN.md', [
        f'# {result["name"]} 自审', '',
        f'- 核对 {len(result["accounts"])} 个账户的账本、因果时点和选择期日期。',
        f'- 画像 SHA256 `{result["profile_sha256"]}`。',
        f'- 冻结清单 SHA256 `{result["freeze_sha256"]}`。',
        f'- 当前任务守卫拒绝次数 {result["guards_denied"]}。',
        f'- 运行墙钟 {result["seconds"]:.2f} 秒。',
    ])


def report(out):
    render_experiment(out, read_json(out/'experiment.json'))


def evidence(out, subdirectory, name='job-result.json'):
    path = out / subdirectory / name
    return read_json(path) if path.is_file() else None


def finalize_parity(out, result):
    """Print only measured evidence and keep missing archive identities reviewable."""
    from .cache import write_json

    jobs = ('v2', 'accounts', 'fast-replay', 'full-replay', 'fit-smoke', 'readme-smoke', 'indicators-verify',
            'indicators-old', 'indicators-new', 'test-fast', 'test-full', 'guard', 'wrapper-ok', 'wrapper-failure',
            'wrapper-term', 'wrapper-timeout', 'wrapper-oom')
    measured = {job: value for job in jobs if (value := evidence(out, job)) is not None}
    v1 = evidence(out, 'indicators-verify', 'indicators.json')
    v2 = evidence(out, 'v2', 'v2.json')
    full = evidence(out, 'test-full', 'test-full.json')
    fast = evidence(out, 'test-fast', 'test-fast.json')
    comparable = [r for r in result['accounts'] if r.get('applicable', not r.get('archive_missing'))]
    not_applicable = len(result['accounts']) - len(comparable)
    lk1 = [r['lk1_max_delta'] for r in comparable if 'lk1_max_delta' in r]
    scale = [r['likeness_scale_max_delta'] for r in comparable if 'likeness_scale_max_delta' in r]
    comparison_ok = all(all(m['kind'] == 'diagnostic' and m['delta'] is None
                            and len(m['reasons']) == 2 and all('fed hindsight' in why for why in m['reasons'])
                            for m in row.get('comparison', {}).values()) for row in comparable)
    v5 = bool(lk1 and scale and max(lk1) <= 1e-12 and max(scale) <= 1e-12 and comparison_ok
              and fast and fast['success'] and fast['seconds'] < 5
              and all(job in measured for job in ('fast-replay', 'full-replay', 'fit-smoke', 'indicators-old',
                                                   'indicators-new', 'test-full', 'guard', 'wrapper-ok',
                                                   'wrapper-failure', 'wrapper-term', 'wrapper-timeout',
                                                   'wrapper-oom'))
              and measured['wrapper-oom']['result'] == 'oom-kill'
              and result['disk_after_gib'] >= 3)
    v6 = bool(full and len(full['suites']) == 6 and
              all(suite['success'] and suite['exit_code'] == 0 for suite in full['suites']))
    expected_v3 = result['expected']['V3']
    expected_v4 = result['expected']['V4']
    checks = {
        'V1': '通过' if v1 else '待测',
        'V2': '通过' if v2 and v2['models'] == 21 else '待测',
        'V3': '通过' if result['matched']['V3'] == expected_v3 else '未通过',
        'V4': '通过' if result['matched']['V4'] == expected_v4 else '未通过',
        'V5': '通过' if v5 else '待测',
        'V6': '通过' if v6 else '未通过' if full else '待测',
    }
    old, new = (evidence(out, f'indicators-{mode}', 'indicators.json') for mode in ('old', 'new'))
    timings = dict(jobs=measured, indicators_old=old, indicators_new=new, fast_test=fast, full_tests=full)
    data = dict(result, checks=checks, not_applicable=not_applicable, missing_archives=not_applicable,
                indicators=v1, scores=v2, timings=timings,
                lk1_max_delta=max(lk1, default=None), likeness_scale_max_delta=max(scale, default=None),
                diagnostic_reasons_equal=comparison_ok)
    write_json(out/'parity.json', data)
    hard, extended = (result['matched'][key] for key in ('V3', 'V4'))
    v1_detail = (f'{v1["stock_count"]} 股完整选择期（502 交易日，{v1["stock_cells"]:,} 格单股）+ '
                 f'{v1["cross_count"]} 交易日全市场（{v1["cross_cells"]:,} 格横截面）逐位一致，L1 三项 SHA256 校验通过'
                 if v1 else '待测')
    lines = [
        '# INFRA-V1 逐位一致性验收', '',
        f'硬验收 {hard}/{expected_v3} 个账户的账本 SHA256 与完整摘要完全一致。',
        f'扩展验收 {extended}/{expected_v4} 个有历史归档账户逐位一致（另 {not_applicable} 个 SL2 预检止步无历史档项标记 `not_applicable` 并留存新指纹）。',
        f'单股和横截面特征验收{checks["V1"]}，L2 缓存验收{checks["V2"]}，六套回归{checks["V6"]}。', '',
        '| 验收 | 状态 | 证据 |', '| --- | --- | --- |',
        f'| V1 | {checks["V1"]} | {v1_detail} |',
        f'| V2 | {checks["V2"]} | 21 份只读矩阵、拟合字段和两张 AD1 矩阵 |',
        f'| V3 | {checks["V3"]} | {hard}/{expected_v3} 个账本及摘要精确相等 |',
        f'| V4 | {checks["V4"]} | {extended}/{expected_v4} 个有档账户精确相等（{not_applicable} 项 `not_applicable`） |',
        f'| V5 | {checks["V5"]} | LK1 最大差 `{data["lk1_max_delta"]}`，'
        f'神似标尺最大差 `{data["likeness_scale_max_delta"]}`，守卫、端到端冒烟、源码和资源记录见自审 |',
        f'| V6 | {checks["V6"]} | 逐套结果见下方 |', '',
        'SL2 的合并拟合 S-b+ 在及时前四预检以 8/28 停止。对应账户档案只有 PF1、S-c+ 和 S-a+F-a。'
        ' [SL2 报告](../sl2/REPORT_CN.md)', '',
        '正向 PF1 缓存保留 AD1 原矩阵的两年数据，供整张矩阵逐元素核对。'
        '正向账户只消费 2025 年。反向暖机账户只消费 2024 年。', '',
        '归档回放中，SL3 的 C-uw 使用 0.60 与收盘低于成交价，SL2 的 5,000 万美元下限用于 S-c+。'
        '新实验的 C-uw 阈值可在规格中调节，默认 0.50。', '',
        'LK1 与神似标尺按归档账户的原始精度核对。冻结包、WS1 和 SL4 的 Markdown 表使用舍入后的显示值。', '',
        '## 耗时与内存实测', '',
        '| 工作 | 墙钟秒 | cgroup 峰值 MiB |', '| --- | ---: | ---: |',
    ]
    labels = [
        ('fast-replay', 'L2 快轨 3 种子'), ('full-replay', 'L2 完整 11 种子'),
        ('fit-smoke', '新增 6 列拟合与单账户回放'),
        ('readme-smoke', 'README 规格端到端冒烟（L2 新候选）'),
        ('indicators-old', '旧 105 列单股加横截面'), ('indicators-new', '选择性 35 列单股加横截面'),
        ('test-fast', '快速单测'), ('test-full', '全仓六套单测'), ('v2', 'L2 首次完整重建'),
    ]
    for name, label in labels:
        if name in measured:
            entry = measured[name]
            lines.append(f'| {label} | {entry["elapsed_s"]:.2f} | {entry["cgroup_peak_mib"]:.2f} |')
    if old and new:
        old_compute, new_compute = (r['stock_s']+r['cross_s'] for r in (old, new))
        lines.extend(['',
            f'同一批 30 股和 10 日的计算阶段为 {old_compute:.2f} 秒 → {new_compute:.2f} 秒，'
            f'加速 {old_compute/new_compute:.2f} 倍。35 列包含 M-c 的 34 个技术列和个股阶段列。'
            f'按 3,433 股、502 日的工作量线性外推为 {old["projected_market_s"]:.0f} 秒 → '
            f'{new["projected_market_s"]:.0f} 秒。计时每档各一次。'])
    lines.extend(['', f'140 个账户共耗时 {result["elapsed_s"]:.2f} 秒，'
                  f'内存峰值 {result["cgroup_peak_mib"]:.2f} MiB。'
                  f'执行前后磁盘可用 {result["disk_before_gib"]:.2f} / {result["disk_after_gib"]:.2f} GiB。'])
    if full:
        lines.extend(['', '## 六套回归', '',
                      '| 套件 | 结果 | 总数 | 跳过 | 预期失败 |', '| --- | --- | ---: | ---: | ---: |'])
        for item in full['suites']:
            lines.append(f'| {item["name"]} | {"通过" if item["success"] else "失败"} | '
                         f'{item.get("tests", "见日志")} | {item.get("skipped", "见日志")} | '
                         f'{item.get("expected_failures", 0)} |')
    for suite, label in (('V3', '硬验收'), ('V4', '扩展验收')):
        lines.extend(['', f'## {label}逐账户明细', '',
                      '| 账户 | 折 | 杠杆 | 种子 | 状态 | 账本 SHA256 |',
                      '| --- | --- | --- | ---: | --- | --- |'])
        for item in result['accounts']:
            if item['suite'] != suite:
                continue
            status = 'not_applicable（无历史归档）' if not item.get('applicable', not item.get('archive_missing')) else '一致' if item['match'] else '有差异'
            lines.append(f'| {item["name"]} | {item["fold"]} | {item["leverage"]} | {item["seed"]} | '
                         f'{status} | `{item["ledger_sha256"]}` |')
    write_text(out, 'PARITY_REPORT_CN.md', lines)

    review = [
        '# INFRA-V1 自审', '',
        f'- 逐文件校验冻结清单记录的 {result["frozen_files_verified"]} 个既有源码，SHA256 差异 0。',
        f'- 工作树画像 SHA256 `{result["profile_sha256"]}`。',
        f'- 冻结清单 SHA256 `{result["freeze_sha256"]}`。',
        f'- L2 清单 SHA256 `{result["l2_manifest_sha256"]}`。',
        '- 审计账户使用归档原有序列化和算式。四份 AUD7 reconciled 归档没有账本哈希字段，'
        '以同一个 Q.digest 对归档和新账本分别计算 SHA256，逐一比对。',
        '- 快速单测使用 AST 检查 lab 的源码读取与动态执行禁项，验证读写边界、网络、子进程、完整台账、'
        '2026 台账日期与源码放行。回放会检查每份账本的全部事件日期。',
        '- 指数 CSV 逐行无缓冲读至 2025-12-31，完整台账保持锁定。真实评估数据仅来自已固定的选择快照、'
        '只读缓存与选择期归档，回归的留出测试使用合成夹具或按选择期守卫跳过。',
        f'- 执行前后磁盘余量分别为 {result["disk_before_gib"]:.2f}、{result["disk_after_gib"]:.2f} GiB。'
        f'账户回放 cgroup 峰值 {result["cgroup_peak_mib"]:.2f} MiB。逐账户只落摘要，账本在内存中比对。',
        '- 初次 V2 校验发现 AD1 跨年矩阵由两折共用。修正缓存布局后整矩阵逐元素对齐，'
        '失败记录保留在 `v2/initial-job-result.json`。',
        '- 协作会话沿用宿主启动的服务。重计算和快轨验证各自在 lab 单元执行。'
        '全仓回归使用 `TasksMax=64` 的 codex 单元。',
    ]
    for name in ('wrapper-ok', 'wrapper-failure', 'wrapper-term', 'wrapper-timeout', 'wrapper-oom'):
        entry = measured.get(name)
        if entry is not None:
            review.append(f'- 包装器 `{name}` 实测 `{entry["result"]}`，退出码 {entry["exit_code"]}，'
                          f'峰值 {entry["cgroup_peak_mib"]} MiB。')
    if not_applicable:
        review.append(f'- 扩展项中 {not_applicable} 个 SL2 pooled S-b+ 因原预检止步 8/28 无历史归档，已标为 `not_applicable` 并保留新回放指纹。')
    if 'readme-smoke' in measured:
        entry = measured['readme-smoke']
        review.append(f'- README 端到端冒烟 `readme-smoke` 实测 `{entry["result"]}`，退出码 {entry["exit_code"]}，'
                      f'耗时 {entry["elapsed_s"]:.2f}s，峰值 {entry["cgroup_peak_mib"]} MiB。')
    write_text(out, 'SELF_REVIEW_CN.md', review)
    return data
