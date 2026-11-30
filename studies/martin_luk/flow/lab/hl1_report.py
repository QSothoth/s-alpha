"""Render HL1 tables and verify the selection evidence before publishing."""
from pathlib import Path
from statistics import fmean

from . import ar1, ar4, fz5, replay, sl6
from .ar4_report import STAGES
from .gt1_report import likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, SOURCE_SUFFIXES, mixed_review, read_json, sha256
from .hl1 import ARMS, FREEZE_SHA, OUT, PREREG_SHA, decide

CHECKS = dict(STAGES, capture='漏赚或段捕获', v4='合并 v4', drawdown='合并回撤', behavior='行为硬线')
PRIMARY = 'U-nb-L1 / SK+WC'


def audit_opens(jobs, *, out=OUT):
    readable, denied, fixtures = set(), set(), set()
    logs = []
    profiles = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    indexes = {p.resolve() for p in replay.INDEX_FILES.values()}
    for job in jobs:
        group = sorted((out / job / 'opens').glob('open-*.json'))
        if not group:
            raise ValueError(f'No file-open audit for {job}')
        logs.extend(group)
        for log in group:
            data = read_json(log)
            if job != 'test-full' and data['denied_paths']:
                raise ValueError(f'Non-test open was blocked: {log}')
            readable.update(data['readable_paths'])
            denied.update(data['denied_paths'])
            if job == 'test-full':
                # The regression opener only accepts these names in registered temporary fixtures.
                fixtures.update(name for name in data['readable_paths'] if name.startswith('/tmp/tmp'))
    for name in readable - fixtures:
        path = Path(name)
        if (mixed_review(path) or path in profiles or path == JOBS / 'fz1/PACKAGE_CN.md'
                or path.name.casefold() in {'legs_frozen.json', 'trades.csv'}
                or 'overnight' in path.name.casefold()
                or any(p.startswith('eval-2026') for p in path.parts)
                or path.suffix not in SOURCE_SUFFIXES and any('2026' in p for p in path.parts)
                or path not in indexes and any(path.is_relative_to(root) for root in FULL_DATA)):
            raise ValueError(f'File audit crossed the selection boundary: {name}')
    listing = ['# Audited file opens', *sorted(readable), '', '# Blocked test opens', *sorted(denied)]
    (out / 'OPENED_FILES.txt').write_text('\n'.join(listing) + '\n', encoding='utf-8')
    return len(logs), len(readable), len(denied)


def groups(data, label):
    own = data['rows'][label]
    base = data['controls'][label.split(' / ', 1)[0]]
    return list(own.values()), [base[k] for k in own]


def matched_trades(rows, references, *, metric='hl1'):
    matches = []
    trades = f'{metric}_trades'
    for row, base in zip(rows, references, strict=True):
        previous = {(t['code'], t['entry']): t for t in base[trades]}
        for item in row[trades]:
            other = previous.get((item['code'], item['entry']))
            if not other or not item['full_window'] or item['marked'] or other['marked']:
                continue
            assert other['mfe40'] == item['mfe40'] and other['fill'] == item['fill']
            if item['mfe40'] >= .30:
                matches.append((row['seed'], item, other))
    return matches


def capture_table(data, arms):
    lines = []
    metric = data.get('metric', 'hl1')
    for label in arms:
        rows, refs = groups(data, label)
        matching = matched_trades(rows, refs, metric=metric)
        changes = [tuple(t['ret'] >= .15 for t in item[1:]) for item in matching]

        def counts(group):
            return '/'.join(str(sum(r[metric][k] for r in group)) for k in ('captured', 'eligible', 'entries'))

        def stages(group):
            a, b = (mean(group, (metric, k)) for k in ('touch', 'segments_captured'))
            return f'{a:.2f} / {b:.2f}'

        lines.append((label, len(rows), counts(rows), counts(refs),
                      f'{mean(rows, (metric, "miss_rate")):.2%} / {mean(refs, (metric, "miss_rate")):.2%}',
                      f'{sum(a for a, _ in changes)} / {sum(b for _, b in changes)}（{len(matching)} 笔）',
                      f'{sum(a and not b for a, b in changes)} / {sum(b and not a for a, b in changes)}',
                      stages(rows), stages(refs)))
    return table(('配置', '种子', '候选 捕获/符合/全单', '底座 捕获/符合/全单', '漏赚率 候选 / 底座',
                  '同票同日捕获 候选 / 底座', '同票同日 新增 / 损失', '候选触达 / 捕获段', '底座触达 / 捕获段'), lines)


def trade_examples(matches):
    improved = [item for item in matches if item[1]['ret'] >= .15 > item[2]['ret']]
    worsened = [item for item in matches if item[2]['ret'] >= .15 > item[1]['ret']]
    ordered = [*sorted(improved, key=lambda r: r[2]['ret'] - r[1]['ret'])[:2],
               *sorted(worsened, key=lambda r: r[1]['ret'] - r[2]['ret'])[:2]]
    return table(('种子', '股票', '成交日', 'MFE40', '底座回报 / 离场', '候选回报 / 离场'),
                 [(seed, own['code'], own['entry'], f'{own["mfe40"]:+.2%}',
                   f'{base["ret"]:+.2%} / {base["exit"]} {base["why"]}',
                   f'{own["ret"]:+.2%} / {own["exit"]} {own["why"]}') for seed, own, base in ordered])


def accounts_table(stages):
    lines = []
    for stage, data in stages.items():
        metric = data.get('metric', 'hl1')
        for label in data['rows']:
            own, base = groups(data, label)

            def values(group):
                return [format(mean(group, path), fmt) for path, fmt in (
                    ((metric, 'miss_rate'), '.2%'), ((metric, 'holding'), '.2f'),
                    (('trade_stats', 'mean_win'), '+.2%'), (('trade_stats', 'mean_loss'), '+.2%'),
                    (('trade_stats', 'payoff'), '.2f'), (('realized', 'winner_peak'), '.2%'))]

            def coverage(group):
                touch, captured, total = (mean(group, (metric, k)) for k in ('touch', 'segments_captured', 'segments'))
                overlaps = [w['known_leg'] for row in group for w in row['taste']]
                return [f'{touch:.2f}/{captured:.2f}/{total:.0f}', f'{fmean(map(sl6.coverage, group)):.2f}',
                        f'{sum(overlaps)}/{len(overlaps)}']

            lines.append((STAGES[stage], label, len(own), *(' / '.join(pair) for pair in zip(
                values(own) + coverage(own), values(base) + coverage(base), strict=True))))
    return table(('口径', '配置', '种子', '漏赚率', '持有天数中位', '平均赢', '平均亏', '盈亏比',
                  '赢家峰值仓位中位', '触达/捕获/总段', '覆盖分', '前三重合'), lines)


def score_table(decision, stages, track):
    lines = []
    for label, result in decision.items():
        for stage in stages:
            stats = result['stats'][stage]
            own, base = groups(stages[stage], label)
            n = len(own)
            cells = []
            for key in ('v4', 'compound', 'drawdown'):
                metric = stats[key]
                scale = 1 if key == 'v4' else 100
                suffix = '' if key == 'v4' else '%'
                se = f' ± {metric["se"]*scale:.2f}' if metric['se'] is not None else ''
                cells.append(f'{metric["candidate"]*scale:.2f}{suffix} / {metric["reference"]*scale:.2f}{suffix}'
                             f'（{metric["delta"]*scale:+.2f}{se}，{metric["positive"]}/{n}）')
            base_loss = sum(any(y['return_'] < 0 for y in row['summary']['annual'].values()) for row in base)
            lines.append((track, STAGES[stage], label, n, *cells, f'{result["losing"][stage]} / {base_loss}'))
    return lines


def render(frozen, revision):
    assert revision and len(revision) == 40
    fast = {stage: read_json(OUT / f'fast-{stage}.json') for stage in STAGES}
    decision = read_json(OUT / 'fast-decision.json')
    assert decision == decide(fast, ARMS)
    expanded = tuple(label for label in ARMS if decision[label]['passed'])
    full = {stage: read_json(OUT / f'full-{stage}.json') for stage in STAGES} if expanded else {}
    confirmed = read_json(OUT / 'full-decision.json') if expanded else {}
    if expanded:
        assert confirmed == decide(full, expanded)
    passing = [label for label, result in confirmed.items() if result['passed']]

    frozen_code = frozen['lab_sha256']
    changed = [name for name, expected in frozen_code.items() if sha256(replay.ROOT / name) != expected]
    assert changed == ['studies/martin_luk/flow/lab/engine.py']
    code = replay.digest([sha256(replay.engine.__file__), sha256(Path(__file__).with_name('hl1.py')),
                          sha256(ar4.__file__), PREREG_SHA])
    for stages in (fast, full):
        for stage, data in stages.items():
            assert data['code'] == code and not data['guard_denied']
            need = {0} if stage in ar1.STRESS else set(range(3 if stages is fast else 11))
            for label, rows in data['rows'].items():
                assert set(map(int, rows)) == need
                assert all(row['hl1']['code'] == code for row in rows.values())
                assert set(data['pairs'][label]) == set(rows)
    n_exact = sum(len(rows) for d in fast.values() for rows in d['exact'].values())
    assert n_exact == 33

    parity = read_json(OUT / 'parity-final/account-checks.json')
    suites = read_json(OUT / 'test-full/test-full.json')['suites']
    assert parity['matched'] == parity['expected'] == {'V3': 104, 'V4': 30}
    assert parity['frozen_files_verified'] == 350 and not parity['guards_denied']
    assert len(suites) == 6 and all(s['success'] and not s['exit_code'] for s in suites)
    job_names = ('fast-job', *(['full-job'] if expanded else []), 'parity', 'parity-final', 'test-full')
    jobs = {name: read_json(OUT / name / 'job-result.json') for name in job_names}
    assert all(not d['exit_code'] for d in jobs.values())
    low_disk = min(int(line.split()[-1]) for line in (OUT / 'disk.tsv').read_text().splitlines()) / 1024**3
    assert low_disk >= 3
    nlogs, npaths, denied = audit_opens(job_names)

    pooled = fast['pooled']
    primary = passing[0] if passing else PRIMARY
    use_full = primary in confirmed
    rows, refs = groups(full['pooled'] if use_full else pooled, primary)
    miss = [mean(g, ('hl1', 'miss_rate')) for g in (refs, rows)]
    hold = [mean(g, ('hl1', 'holding')) for g in (refs, rows)]
    stats = (confirmed if use_full else decision)[primary]['stats']
    paired = '、'.join(f'{STAGES[s]} {stats[s]["v4"]["delta"]:+.2f}' for s in STAGES)
    verdict = ('转正候选为 ' + '、'.join(passing) + '。') if passing else '本轮无候选转正。'
    if not expanded:
        verdict = '十组均未触发 11 种子扩跑，无候选转正。'

    labels = [*pooled['controls'], *ARMS]
    all_groups = [list(pooled['controls'][x].values()) if x in pooled['controls'] else groups(pooled, x)[0]
                  for x in labels]
    likeness = []
    if full:
        expanded_rows = [groups(full['pooled'], label)[0] for label in expanded]
        expanded_base = groups(full['pooled'], expanded[0])[1]
        likeness.extend(['### 11 种子', likeness_table([expanded_base, *expanded_rows], ['U-nb-L1', *expanded]),
                         '### 快轨种子 0–2'])
    sections = [
        '# HL1 · 入场后头两日的离场消融',
        f'{primary} 在 {len(rows)} 个种子中，持有交易日中位由 {hold[0]:.2f} 天变为 {hold[1]:.2f} 天，'
        f'MFE40 ≥30% 交易的漏赚率从 {miss[0]:.2%} 变为 {miss[1]:.2%}。\n'
        f'同种子配对 Δv4 为 {paired} 分。\n{verdict}',
        '## LK1 与神似标尺',
        *likeness,
        likeness_table(all_groups, labels),
        '合并快轨用种子 0–2。括号内是 LK1 相对公开值偏差，2025 年持有期参照来自 7 笔公开交易。'
        '单票峰值与毛敞口含价格漂移，行为门槛使用实际首开与加仓成交权重。',
        taste_table(labels, all_groups),
        '前三重合按已平前三盈利交易是否与同票公开段的持有区间相交计算。',
        '## 漏赚率与单票捕获对比表',
        capture_table(pooled, ARMS),
        '符合指有 40 个交易日观察窗的已平多头，且入场后第 1–40 个交易日最高价至少上涨 30%。'
        '捕获要求扣费后的已投入资本回报达到 15%。漏赚率为各同种子账户的漏赚率均值，'
        '笔数为跨种子合计。触达及捕获段为种子均值。捕获段至少兑现公开段涨幅的 30%。'
        '同票同日比较控制成交名单变化。 [逐账户和逐笔](fast-pooled.json)',
    ]
    if full:
        sections.extend(['### 11 种子扩跑', capture_table(full['pooled'], expanded),
                         '[11 种子逐笔证据](full-pooled.json)'])
    if passing:
        result = confirmed[primary]
        pooled_scores = result['stats']['pooled']
        sections.append(
            f'{primary} 由公开段捕获门槛过线，平均多 {result["segments_captured_delta"]:.2f} 段。'
            f'合并收益变化 {pooled_scores["compound"]["delta"]*100:+.2f} 个百分点，'
            f'最大回撤变化 {pooled_scores["drawdown"]["delta"]*100:+.2f} 个百分点。'
            '回撤变化为负表示回撤加深。')
    sections.extend([f'{primary} 同票同日跨过 15% 捕获线的交易，按回报改善或恶化幅度各取前两笔。',
                     trade_examples(matched_trades(rows, refs))])
    control = pooled['controls']['U-nb-L1']['0']['hl1']
    stop_trades = [t for t in pooled['controls']['U-nb-L1']['0']['hl1_trades'] if t['why'] == 'stop']
    stop_mfe = sum(t['mfe40'] is not None and t['mfe40'] >= .30 for t in stop_trades)
    sections.append(
        f'L1 底座种子 0 共 {control["entries"]} 笔。沿用期末截断窗作背景核对，'
        f'{control["clipped_missed"]} 笔漏赚，{control["clipped_eligible"]} 笔达到 MFE40 门槛。'
        f'弱收离场 {control["weak_close"]} 笔，其中 {control["weak_mfe"]} 笔达到 MFE40 门槛。'
        f'全期归因标签 stop 为 {len(stop_trades)} 笔，其中 {stop_mfe} 笔达到门槛。'
        f'入场次日止损（含跳空止损）{control["day1_stops"]} 笔，其中 {control["day1_stop_mfe"]} 笔达到门槛。'
        f'本轮门槛采用完整窗与已平仓口径，有 {control["censored"]} 笔观察窗不足，{control["marked"]} 笔期末仍持有。'
        f'按该口径漏赚 {control["eligible"] - control["captured"]}/{control["eligible"]} 笔。任务书的背景计数为 160/476。')
    transitions = []
    for label in ARMS:
        base = ARMS[label][0]
        own = pooled['rows'][label]['0']['hl1']
        ref = pooled['controls'][base]['0']['hl1']
        columns = [f'{ref[k]} → {own[k]}' for k in ('stop_raises', 'next_day_raises', 'weak_close', 'holding')]
        transitions.append((label, *columns, f'{own["seconds"]:.2f}'))
    sections.extend([
        '## 种子 0 预检',
        table(('配置', '有效止损抬高', '次日抬高', '弱收离场', '持有交易日中位', '候选耗时秒'), transitions),
        '每笔持仓首次实际检查到高于 stop0 的保护线计一次。关闭弱收后，会有更多仓位进入次日止损路径。'
        'S-keep 与 SK+WC 的剩余抬高均发生在证实之后。',
        '## 合并、跨年和压力配对',
        table(('阶段', '口径', '配置', '种子', 'v4 候选 / 底座（差 ± SE，正向）',
               '收益 候选 / 底座（差 pp）', '回撤 候选 / 底座（差 pp）', '亏年种子 候选 / 底座'),
              score_table(decision, fast, '快轨') + (score_table(confirmed, full, '扩跑') if full else [])),
        '两个跨年折仅用训练年冻结矩阵，评估年从 1.0 NAV、空仓开始。配对按同种子，括号内正向数为严格大于零的种子数。'
        '固定池含事后成分，合同结论为选择期诊断。AUD7 首日止损顺序保留。'
        '次开底座照常用完整日 K 后次开成交，沿用收盘保护线和 EMA 路径。'
        '次开底座原来已关闭首日弱收与盘中止损上跳，因此所有次开候选的账本、摘要和掩码逐项相同。',
        '## 各口径持有与覆盖',
        accounts_table(fast),
    ])
    if full:
        sections.extend(['### 11 种子持有与覆盖', accounts_table(full)])
    sections.extend([
        '各格为候选 / 同种子底座。段分母按评估期计，完整两年为 28 段。前三重合的分母为各账户合计前三交易数。',
        '## 转正门槛',
        table(('配置', '阶段', '漏赚差 pp', '捕获 ≥30% 段差', '未过门槛'),
              [(label, step, f'{d["miss_delta"]*100:+.2f}', f'{d["segments_captured_delta"]:+.2f}',
                '、'.join(CHECKS[k] for k, ok in d['checks'].items() if not ok) or '全部通过')
               for step, results in (('快轨', decision), ('11 种子', confirmed)) for label, d in results.items()]),
        '单独 S-keep 消除了次日止损上跳，三个底座的漏赚率改善均不到 1 个百分点，合并 v4 均下降。'
        'L1 的 SK+WC 同时延长持有并降低漏赚，但合并回撤和 24→25 收益没过线。'
        'WC-uw 快轨通过，扩跑后捕获段减少。L2.8 的 U-nb / WC-off 通过两折及压力，回撤超限。',
        '冻结文件 350/350，归档账户 134/134，全量回归 6/6 套。'
        ' [预登记](PREREG_CN.md) · [快轨判定](fast-decision.json) · [自审](SELF_REVIEW_CN.md)',
    ])
    (OUT / 'REPORT_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')
    review = [
        '# HL1 自审',
        f'本地提交 `{revision}`。预登记 SHA-256 `{PREREG_SHA}`，FZ6 清单 SHA-256 `{FREEZE_SHA}`。',
        f'冻结 350 个文件 SHA-256 一致，归档账户 134/134。快轨底座 {n_exact} 个账户与 FZ6 或 AR4 '
        '摘要、逐笔账本、种子掩码和账户条款一致。候选始终复用逐折只读分数矩阵，训练日期在对应训练年内。'
        'FZ6 封存的 lab 文件中，engine.py 新增保护线钩子，旧配方的回放通过上述核验。'
        '要重建 FZ6 源码封存本身，使用其固定 Git 版本。 [归档核验](parity-final/account-checks.json)',
        '采用 HL1 预登记的 5 个百分点漏赚门槛。期末未平仓和不足 40 个交易日的持仓从主漏赚率分母剔除，'
        '背景核对使用截断窗口。首次符合 +1R 与 9EMA 的收盘仅影响下一交易日。'
        'S-keep 不挪动定仓 stop0，原证实加仓和 EMA 顺序保持。次开压力对此消融路径不敏感。',
        f'回放与核验的文件审计记录 {nlogs} 个进程、{npaths} 个去重打开路径、{denied} 条测试拦截路径。'
        '指数文件按无缓冲前缀截读至 2025-12-31。开工时的 Git 状态命令在 Python 审计范围外，返回文件名与状态。'
        '之后 Git 检查限定为本轮源码。回归生成的临时合成台账保留在打开清单里。 [文件打开记录](OPENED_FILES.txt)',
        f'阶段监测的最低可用磁盘为 {low_disk:.3f} GiB。回放及 parity 用 lab 模式，'
        '全量回归用实验台规定的 codex 包装器并串行隔离测试子进程。 [磁盘记录](disk.tsv)',
        '首次 parity 的服务退出码为 0，更新中的外层 shell 随后报告语法错误。11 种子扩跑后，另一次 parity 和全量回归按顺序完成。',
        table(('作业', '墙钟秒', '内存峰值 MiB'),
              [(name, f'{job["elapsed_s"]:.2f}', f'{job["cgroup_peak_mib"]:.1f}') for name, job in jobs.items()]),
        table(('回归', '用例数', '跳过', '预期失败', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
    ]
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(review) + '\n', encoding='utf-8')
