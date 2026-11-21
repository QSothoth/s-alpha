"""Check HL3 evidence and render the selection-period report."""
from statistics import fmean

from . import ar1, hl1
from .gt1_report import likeness_table, mean, table, taste_table
from .guard import read_json
from .hl1_report import CHECKS, STAGES, accounts_table, audit_opens, capture_table, groups, score_table
from .hl3 import ARMS, OUT, PREREG_SHA, decide, source_digest


def stage_data(phase, arms, use_fast):
    stages = {stage: read_json(OUT / f'{phase}-{stage}.json') for stage in STAGES}
    code = source_digest()
    for stage, data in stages.items():
        n = 1 if stage in ar1.STRESS or not use_fast else 11 if phase == 'full' else 3
        assert data['code'] == code and data['stage'] == stage and not data['guard_denied']
        assert set(data['rows']) == set(data['pairs']) == set(arms)
        for label, rows in data['rows'].items():
            base, _ = ARMS[label]
            expected = set(map(str, range(n)))
            assert set(rows) == set(data['pairs'][label]) == expected
            assert expected <= data['exact'][base].keys()
            for seed, row in rows.items():
                ref = data['controls'][base][seed]
                assert row['seed'] == ref['seed'] == int(seed) and row['mask_sha256'] == ref['mask_sha256']
    return stages


def likeness(data, arms):
    controls = {ARMS[label][0]: groups(data, label)[1] for label in arms}
    labels = (*controls, *arms)
    rows = [*controls.values(), *(groups(data, label)[0] for label in arms)]
    return likeness_table(rows, labels), taste_table(labels, rows)


def near_blocked(row):
    return row['near'] in ('above', 'below')


def precheck_tables(data, pooled):
    lines, forward, leg_cases = [], [], []
    for base, row in data['rows'].items():
        for arm in ('RE-1', 'RE-1n'):
            limit = 3 if arm == 'RE-1' else float('inf')
            stops = [r for r in row['stops'] if r['hold'] <= limit]
            ops = [r for r in row['opportunities'] if r['hold'] <= limit]
            away = [r for r in ops if near_blocked(r)]
            overlap = [r for r in away if r['in_legs']]
            fresh = [r for r in overlap if not r['already_reentered']]
            lines.append((base, arm, len(stops), sum(not r['full_window'] for r in stops), len(ops),
                          sum(r['near'] == 'above' for r in away), sum(r['near'] == 'below' for r in away),
                          sum(r['near'] == 'missing' for r in ops), sum(bool(r['in_legs']) for r in ops),
                          len(overlap), sum(bool(r['order_legs']) for r in away), len(fresh),
                          sum(r['already_reentered'] for r in away), sum(r['ordinary_next'] for r in away)))
            for title, group in (('全部反包', ops), ('near 越界', away), ('near 越界且在段内', overlap),
                                 ('near 越界、在段内且尚未买回', fresh)):
                measured = [r['forward'] for r in group if r['forward']['status'] == 'measured']
                counts = [sum(r['forward']['status'] == status for r in group)
                          for status in ('unfilled', 'censored')]
                stats = ('—', '—', '—')
                if measured:
                    stats = (f'{fmean(t["ret"] for t in measured):+.2%}',
                             f'{fmean(t["r"] for t in measured):+.2f}',
                             f'{fmean(t["ret"] > 0 for t in measured):.2%}')
                forward.append((base, arm, title, len(group), len(measured), *counts, *stats))
            if arm == 'RE-1':
                account = pooled['rows'][f'{base} / {arm}']['0']
                traces = {(r['code'], r['exit'], r['signal']): r for r in account['retry_trace']}
                fills = {(r['code'], r['prior_exit'], r['signal_day']): r for r in account['retry_fills']}
                for r in overlap:
                    key = r['code'], r['exit'], r['signal']
                    match, fill = traces.get(key), fills.get(key)
                    if r['already_reentered']:
                        route = '底座已买回'
                    elif match is None:
                        route = '候选台账未出现同一止损与信号'
                    elif fill is not None:
                        route = f'重入成交，实际回报 {fill["ret_invested"]:+.2%}'
                    else:
                        screens = dict(watch='观察池', shape='近期形态', structure='前日高低', near_outside='near 越界')
                        checks = [(screens[k], ok) for k, ok in match['screens'].items()]
                        checks.extend((name, not match[key]) for name, key in (
                            ('已有普通挂单', 'ordinary'), ('种子掩码', 'masked'), ('冷却期', 'cooldown')))
                        rejects = [name for name, ok in checks if not ok]
                        if rejects:
                            route = '、'.join(rejects)
                        elif not match['reserved']:
                            route = '原队列未预留'
                        elif not match['submitted']:
                            route = '已预留，未触发'
                        else:
                            route = '下单时账户约束未通过'
                    net = r['forward'].get('ret')
                    leg_cases.append((base, r['code'], r['exit'], r['signal'], f'{r["extension"]:+.2f}',
                                      f'{net:+.2%}' if net is not None else '—', route))
    return [
        table(('底座', '范围', '止损', '5 日窗不足', '反包', 'near >0.6', 'near <−0.8', 'near 缺失',
               '信号落段', '越界且信号落段', '越界且挂单日落段', '越界落段且尚未买回',
               '越界的普通已买回', '越界的普通次日买回'), lines),
        '反包逐笔按首次收盘越过出局前高且收在 21EMA 上方计数。公开段用同票起点至峰值，'
        '信号日和计划挂单日分别计算。普通路径计数取底座台账。 '
        '[两份底座的逐笔诊断](precheck.json)',
        table(('底座', '范围', '样本', '机会', '可算', '未成交', '窗不足或缺价',
               '净收益均值', 'R 均值', '胜率'), forward),
        '20 日诊断沿用 K-pre 触发价与跳空限制，固定信号日低点止损。止损后结束该笔，'
        '未止损用第 20 个交易日收盘。按完整观察窗计，扣买卖费，成交日低点触止损时采用不利顺序。'
        '单票诊断独立计算，样本可能重复暴露于同一段行情。',
        table(('底座', '股票', '止损日', '反包收盘日', '偏离 ADR', '20 日净收益', '种子 0 账户漏斗'), leg_cases),
    ]


def fills_table(stages, phase):
    lines = []
    for stage, data in stages.items():
        for label in data['rows']:
            rows, refs = groups(data, label)
            own = [r['hl3'] for r in rows]
            fills = [t for row in rows for t in row['retry_fills'] if t['why'] != 'end']
            ret = f'{fmean(t["ret_invested"] for t in fills):+.2%}' if fills else '—'
            miss = ' / '.join(f'{mean(group, ("hl3", "miss_rate")):.2%}' for group in (rows, refs))
            segments = ' / '.join(f'{mean(group, ("hl3", "segments_captured")):.2f}' for group in (rows, refs))
            lines.append((phase, STAGES[stage], label, len(rows), miss, segments,
                          *(sum(r[k] for r in own) for k in ('reclaims', 'near_outside', 'near_only',
                                                           'submitted', 'reentries', 'closed', 'wins')),
                          f'{fmean(r["pnl"] for r in own):+.2%}', ret,
                          f'{fmean(r["marked_pnl"] for r in own):+.2%}'))
    return lines


def render(revision):
    assert revision and len(revision) == 40
    precheck = read_json(OUT / 'precheck.json')
    hits = len(precheck['threshold_hits'])
    use_fast = precheck['use_fast']
    assert use_fast == (hits >= 3) and not precheck['guard_denied']
    fast = stage_data('fast', ARMS, use_fast)
    decision = read_json(OUT / 'fast-decision.json')
    assert decision == decide(fast, ARMS, use_fast=use_fast)
    expanded = tuple(label for label in ARMS if decision[label]['passed'])
    full = stage_data('full', expanded, use_fast) if expanded else {}
    confirmed = read_json(OUT / 'full-decision.json')
    assert confirmed == decide(full, expanded, use_fast=use_fast)
    passing = [label for label, result in confirmed.items() if result['passed']]

    parity = read_json(OUT / 'parity-final/account-checks.json')
    suites = read_json(OUT / 'test-full/test-full.json')['suites']
    assert parity['matched'] == parity['expected'] == {'V3': 104, 'V4': 30}
    assert parity['frozen_files_verified'] == 350 and not parity['guards_denied']
    assert len(suites) == 6 and all(s['success'] and not s['exit_code'] for s in suites)
    names = ('precheck-job', 'fast-job', 'full-job', 'parity-final', 'test-full')
    jobs = {name: read_json(OUT / name / 'job-result.json') for name in names}
    assert all(not d['exit_code'] for d in jobs.values())
    nlogs, npaths, denied = audit_opens(names, out=OUT)
    low_disk = min(int(line.split()[-1]) for line in (OUT / 'disk.tsv').read_text().splitlines()) / 1024**3
    assert low_disk >= 3

    primary = passing[0] if passing else min(ARMS, key=lambda label: decision[label]['miss_delta'])
    result = confirmed.get(primary, decision[primary])
    paired = '、'.join(f'{STAGES[s]} {result["stats"][s]["v4"]["delta"]:+.2f}' for s in STAGES)
    rows, refs = groups((full or fast)['pooled'] if primary in expanded else fast['pooled'], primary)
    ref_miss, own_miss = (mean(g, ('hl3', 'miss_rate')) for g in (refs, rows))
    raw = [r for row in precheck['rows'].values() for r in row['opportunities']
           if r['hold'] <= 3 and r['in_legs'] and near_blocked(r)]
    fresh = len({(r['code'], r['exit']) for r in raw if not r['already_reentered']})
    verdict = '本轮转正 ' + '、'.join(passing) + '。' if passing else '本轮无候选转正。'
    if not expanded:
        verdict = '四组均未触发 11 种子扩跑，无候选转正。' if use_fast else '预检样本未过线，仅跑种子 0 留证。'
    track = '快轨种子 0–2' if use_fast else '种子 0'
    scale, taste = likeness(fast['pooled'], ARMS)
    sections = [
        '# HL3 · 洗出后反包再进',
        f'合并种子 0 的底座预检找到 {hits} 笔 near 越界且落在公开段内的短持反包，'
        f'其中 {fresh} 笔在信号日仍未被底座买回。\n'
        f'{primary} 的漏赚率由 {ref_miss:.2%} 变为 {own_miss:.2%}，'
        f'捕获段变化 {result["segments_captured_delta"]:+.2f}，配对 Δv4 为 {paired} 分。\n{verdict}',
        '## LK1 与神似标尺',
        scale,
        f'合并使用{track}。LK1 括号内为相对公开值的差。单票和敞口峰值含价格漂移，'
        '主动上限按首开和增仓成交权重核对。前三重合按盈利前三的持有期与同票公开段交集。',
        taste,
    ]
    if full:
        sections.extend(['### 11 种子扩跑', *likeness(full['pooled'], expanded)])
    sections.extend(['## 底座反包诊断', *precheck_tables(precheck, fast['pooled']),
                     '## 漏赚与单票捕获', capture_table(fast['pooled'], ARMS)])
    if full:
        sections.append(capture_table(full['pooled'], expanded))
    sections.extend([
        '漏赚分母为具备完整 40 日窗、MFE40 ≥30% 的已平多头，扣费后投入资本回报 ≥15% 算捕获。'
        '公开段兑现达到该段涨幅的 30% 算捕获。合并的段分母为 28。',
        '## 重入成交与盈亏',
        table(('轨道', '口径', '配置', '种子', '漏赚率 候选 / 底座', '捕获段 候选 / 底座',
               '反包', 'near 越界', '通过其余入口筛选', '进成交检查', '重入成交', '已平', '盈利笔',
               '已平净盈亏 / 初始 NAV', '已平单笔回报均值', '期末标记盈亏 / 初始 NAV'),
              fills_table(fast, track) + (fills_table(full, '扩跑') if full else [])),
        '笔数合计，净盈亏和期末标记按账户平均，以初始 NAV 为单位。已平单笔回报按投入资本计算。'
        '重入成交仅计新增 RE 入口；普通再买仍走底座。通过其余入口筛选后仍须过掩码、门禁、原队列与成交约束。'
        ' AUD7 保留首日保护，次开在同一 RE 信号后按次日开盘成交。',
        '## 合并、跨年和压力配对',
        table(('轨道', '口径', '配置', '种子', 'v4 候选 / 底座（差 ± SE，正向）',
               '收益 候选 / 底座（差 pp）', '回撤 候选 / 底座（差 pp）', '亏年种子 候选 / 底座'),
              score_table(decision, fast, track) + (score_table(confirmed, full, '扩跑') if full else [])),
        '两方向跨年各用当折训练年冻结矩阵，评估年空仓、1.0 NAV 起步。固定池含事后成分，配对属于选择期诊断。',
        accounts_table(fast),
    ])
    if full:
        sections.append(accounts_table(full))
    checks = {**CHECKS, 'sample': '预检样本'}
    sections.extend([
        '## 转正判定',
        table(('配置', '轨道', '漏赚差 pp', '捕获段差', '未过门槛'),
              [(label, phase, f'{r["miss_delta"]*100:+.2f}', f'{r["segments_captured_delta"]:+.2f}',
                '、'.join(checks[k] for k, ok in r['checks'].items() if not ok) or '全部通过')
               for phase, results in ((track, decision), ('扩跑', confirmed)) for label, r in results.items()]),
        '冻结文件 350/350，归档账户 134/134，全量回归 6/6 套。 '
        '[预登记](PREREG_CN.md) · [快轨判定](fast-decision.json) · [合并逐笔](fast-pooled.json) · [自审](SELF_REVIEW_CN.md)',
    ])
    (OUT / 'REPORT_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')

    exact = sum(len(rows) for data in (full or fast).values() for rows in data['exact'].values())
    review = [
        '# HL3 自审',
        f'本地提交 `{revision}`。预登记 SHA-256 `{PREREG_SHA}`，FZ6 清单 SHA-256 `{hl1.FREEZE_SHA}`。',
        f'预检 2 个底座、回放 {exact} 个底座账户通过逐笔、摘要、设置与种子掩码核对。'
        '冻结文件 350/350、归档账户 134/134。矩阵按折从既有只读资产映射，训练年份与评估年分开。'
        ' [归档核验](parity-final/account-checks.json)',
        '出局前高取出局前已完整收盘的交易日，出局日当天的数据不参与前高。当天止损用入场前一日高点。'
        '收盘反包信号只供下一交易日使用。同一次出局的信号只消耗一次。'
        '成交校验独立重建前一笔同票止损、首次反包日、near、计划止损及成交价，并检查掩码。'
        '账户的已有风险、仓位、名额与现金核对继续生效。',
        f'预检跨底座按同票同止损日去重得到 {hits} 笔越界落段，{fresh} 笔截至信号收盘尚未普通买回。'
        '这些机会按实际离场后统计，观察窗有限且可能来自同一股同一段。20 日期望为独立单票反事实，'
        '按固定止损、成交日不利顺序和完整窗计算。快轨由实际可成交的两条路径复算。',
        f'研究、parity 和测试累计 {nlogs} 个进程打开日志，{npaths} 个去重可读路径，{denied} 条测试拦截路径。'
        '测试临时文件为用例自建夹具，真实指数文件只截读至 2025-12-31。'
        '初始 Git 状态与目录列表在 Python 审计外，仅用于识别已有改动和文件名。 [打开路径](OPENED_FILES.txt)',
        '首次 parity 打开了工作树评分画像。Replay 在通过 SHA-256 校验后完成核对，'
        '该文件与 FZ6 封存的选择期画像逐字节一致。报告审计拦下路径偏差后，入口改为直接锁定 FZ6 副本，'
        '并重新执行了快轨、parity 和全量测试。 [首次 parity 日志](parity-initial/opens/)',
        f'监测最低可用磁盘 {low_disk:.3f} GiB。回放和 parity 通过 lab 模式运行。'
        '全量回归使用 codex 包装器，只为串行启动受保护的测试子进程。 [磁盘记录](disk.tsv)',
        table(('作业', '墙钟秒', '内存峰值 MiB'),
              [(name, f'{r["elapsed_s"]:.2f}', f'{r["cgroup_peak_mib"]:.1f}') for name, r in jobs.items()]),
        table(('回归', '用例数', '跳过', '预期失败', '退出码'),
              [(r['name'], r.get('tests', '脚本'), r.get('skipped', 0), r.get('expected_failures', 0), r['exit_code'])
               for r in suites]),
    ]
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(review) + '\n', encoding='utf-8')
