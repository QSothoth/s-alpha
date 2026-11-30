"""Render and audit the FZ5 selection handoff from the locked replay evidence."""
import os
from pathlib import Path
from statistics import fmean

from . import ar1, fz2, fz4_report, replay, sl6
from .fz2_report import PARTS, YEARS, files, score_cell
from .fz5 import LEVELS, NAMES, PE, ROLES, assets_for, disk, pin_profile, seeds_for
from .gt1_report import counts, likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, ROOT, SOURCE_SUFFIXES, mixed_review, read_json, sha256
from .open_audit import LOG_DIR

LABELS = tuple(f'{LEVELS[name]} {name}' for name in NAMES)
VERIFICATION = (*fz4_report.VERIFICATION, 'parity/job-result.json', 'test-full/job-result.json', 'replay-job/job-result.json')
FREEZE_NAMES = ('FREEZE.json', 'PACKAGE_CN.md')


def results(out):
    stages = {}
    for stage in fz2.STAGES:
        data = stages[stage] = read_json(out / f'{stage}.json')
        if data['stage'] != stage or data['guard_denied'] or data['free_gib'] < 3 or tuple(data['cases']) != NAMES:
            raise ValueError(f'Invalid FZ5 stage: {stage}')
        for name, case in data['cases'].items():
            rows = case['accounts']
            check = case['seed_zero_check']
            added = tuple(seed for seed, origin in case['origins'].items() if origin is None)
            expected_added = tuple(map(str, range(3, 11))) if stage == 'pooled' and name == PE else ()
            if (tuple(map(int, rows)) != seeds_for(stage, name) or set(rows) != set(case['origins'])
                    or check['summary_max_delta'] != 0
                    or any(check[key] != rows['0'][key] for key in ('ledger_sha256', 'mask_sha256'))
                    or added != expected_added
                    or any(origin not in data['source_sha256'] for origin in case['origins'].values() if origin)):
                raise ValueError(f'Incomplete FZ5 evidence: {stage}/{name}')
    return stages


def render(out, stages):
    def accounts(stage, name):
        return list(stages[stage]['cases'][name]['accounts'].values())

    pooled = [accounts('pooled', name) for name in NAMES]
    overview, scores = [], []
    for label, role, rows in zip(LABELS, ROLES, pooled, strict=True):
        years = [('summary', 'annual', y) for y in YEARS]
        overview.append([label, role, f'{mean(rows, ("summary", "v4")):.2f}',
                         *(f'{mean(rows, (*y, "return_")):+.2%}' for y in years),
                         f'{mean(rows, ("summary", "compound")):+.2%}', f'{mean(rows, ("summary", "drawdown")):.2%}',
                         counts(rows), sum(r['summary']['compound'] < 0 for r in rows),
                         f'{fmean(map(sl6.coverage, rows)):.2f}'])
        for year, y in zip(YEARS, years, strict=True):
            parts = {key: mean(rows, (*y, 'parts', key)) for key in PARTS}
            scores.append([label, year, f'{mean(rows, (*y, "v4")):.2f}', score_cell(parts)])

    def stage_table(stage):
        rows = []
        for name, label in zip(NAMES, LABELS, strict=True):
            group = accounts(stage, name)
            v4, ret, dd = (mean(group, ('summary', key)) for key in ('v4', 'compound', 'drawdown'))
            rows.append([label, len(group), f'{v4:.2f}', f'{ret:+.2%}', f'{dd:.2%}',
                         sum(r['summary']['compound'] < 0 for r in group)])
        return table(('配置', '种子数', 'v4', '净收益', '最大回撤', '亏损种子'), rows)

    sections = [
        '# FZ5 交易与组合架构待考包',
        '本包封存 2024–25 的六个配置。盲评只能读这份清单，不得改任何参数。 [冻结清单](FREEZE.json)',
        '## 合并期 · 种子 0–10',
        '各列取逐种子均值，两年净收益先按账户复利。28 段覆盖分按年度可评分段数加权。'
        '亏年列依次为 2024、2025、任一年。 [逐种子证据](pooled.json)',
        table(('配置', '角色', 'v4', '2024 净收益', '2025 净收益', '两年净收益', '最大回撤', '亏年',
               '两年净亏', '28 段覆盖分'), overview),
        '年度分项依次为收益、主升段有效覆盖、盈亏比、胜率和空头。破折号表示缺年度评分基准。',
        table(('配置', '年度', 'v4', '分项均值'), scores),
        '## LK1、神似标尺与前三赢家',
        'LK1 括号内为相对公开值的差距，2025 年持有期参照来自 7 笔公开交易。仓位和敞口峰值含收盘盯市漂移。'
        '前三重合按已平仓前三盈利交易与公开主升段的同票持有期交集统计。',
        likeness_table(pooled, LABELS), taste_table(LABELS, pooled),
        '## 双向跨年',
        '跨年只用训练年锁定的排序资产，评估年从 1.0 净值和空仓开始。'
        '四个配置使用种子 0–10，PE-u 使用 0–2，PF1_C50 使用 0。'
        ' [24→25](cross-forward.json) · [25→24](cross-reverse-warm.json)',
        '### 24→25', stage_table('cross-forward'),
        '### 25→24', stage_table('cross-reverse-warm'),
        '## AUD7',
        '合并期种子 0，成交日先处理可触及的初始止损。 [逐账户证据](aud7.json)',
        stage_table('aud7'),
        '## 次开',
        '合并期种子 0，完整日 K 确认后次开入场。 [逐账户证据](next-open.json)',
        stage_table('next-open'),
        '## 本阶段结论',
        'AR1b 的 U-nb-L1 通过 AR1 预登记的五项转正门槛。PE-u 在合并期把日均持仓和赢家峰值仓位带进神似区间，'
        '两个跨年方向的 v4 和两项压力测试均低于 U-nb，保留为参考。'
        'AR2 的 21EMA 回调资格几乎全与原通道重合，未新增成交。离场缓冲和扩队列的表现依赖原成交时点，换次开后'
        'L1 缓冲及组合的 v4 各比底座低 9.64 分，单独扩队列与底座相同。AR3 的首次跌破 50EMA 后首次反抽形态频率太低，'
        '完整规则在 2025 年无信号，放宽后反向跨年空头独立净亏。'
        ' [AR1](../ar1/REPORT_CN.md) · [AR1b](../ar1b/REPORT_CN.md) · [AR2](../ar2/REPORT_CN.md) · [AR3](../ar3/REPORT_CN.md)',
        '## 风险',
        '- 固定股票池含事后成分。配对属于选择期诊断。',
        '- 同根日 K 内入场与止损的先后次序影响收益和回撤。幅度见 AUD7 和次开。',
        f'- U-nb、U-nb-L1、PE-u 的 28 段覆盖分为 {overview[1][-1]}、{overview[2][-1]}、{overview[5][-1]}。'
        f'同表 McInt65_Cuw50 为 {overview[0][-1]}，PF1_C50 为 {overview[4][-1]}。',
        '- 历次盲区事故包括 SL4、GT2、PS1 第 0 步、SL5 首轮回归读取完整配置及 SL7 收尾 Git 检查触及混合期配置。'
        '均未进入拟合、回放或计分。本轮通用 parity 入口读取了工作树画像，校验显示与 FZ4 锁定画像逐字节一致。'
        '交付的 parity 使用 FZ5 只读画像重新核验。 [FZ4](../fz4/PACKAGE_CN.md) · [本轮自审](SELF_REVIEW_CN.md)',
        '## 盲评指标',
        '- v4 及年度分项、逐年和累计收益、最大回撤、亏年种子数、跨年配对差。',
        '- LK1、神似标尺、首开笔数、胜率、平均赢亏、盈亏比、持有期、同时持仓、每日首开。',
        '- 主动单票仓位、收盘单票峰值、毛敞口、赢家峰值仓位。',
        '- 28 段有效覆盖、首半段首开、段内资金、收益捕获、前三赢家重合。',
        '- 门禁触发、空头首开占比、AUD7 和次开敏感度。',
    ]
    (out / 'PACKAGE_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')


def lab_hashes():
    return {str(p.relative_to(ROOT)): sha256(p) for p in sorted(Path(__file__).parent.rglob('*'))
            if p.is_file() and '__pycache__' not in p.parts}


def seal(out, revision, frozen):
    fz4_report.verification(out)
    if any(read_json(out / rel)['exit_code'] for rel in VERIFICATION[2:]):
        raise ValueError('FZ5 verification job failed')
    stages, models = results(out), assets_for(frozen)
    profile = pin_profile(out, frozen)
    archives = {path: checksum for data in stages.values() for path, checksum in data['source_sha256'].items()}
    for path, checksum in (archives | frozen['cache_manifests']).items():
        if sha256(path) != checksum:
            raise ValueError(f'Frozen source changed: {path}')
    names = ('summary', 'ledger_sha256', 'mask_sha256')
    candidates = []
    for name, role in zip(NAMES, ROLES, strict=True):
        cases = {}
        for stage, data in stages.items():
            case = data['cases'][name]
            spec, row = case['spec'], case['accounts']['0']
            cases[stage] = dict(spec=spec, spec_sha256=replay.digest(spec), model_asset=f'{spec["fold"]}/{spec["model"]}',
                                settings=row['settings'], ledger_and_execution_manifest=row['manifest'],
                                origins=case['origins'], seeds=sorted(map(int, case['accounts'])),
                                seed_zero={key: row[key] for key in names}, seed_zero_check=case['seed_zero_check'])
        candidate = dict(name=name, role=role, leverage=LEVELS[name], cases=cases)
        if name == PE:
            candidate['regime'] = dict(implementation='lab.ar1.ProgressiveExposure', max_holdings=11,
                                       levels=[dict(gross=g, max_open=s, max_new=d) for g, s, d in ar1.BUDGETS],
                                       proof='prior close >= first fill + initial price risk, and > prior EMA9',
                                       tier2='at least two proven positions and prior R-idx green',
                                       pause='tier falls or prior holdings exceed current tier slots, block opens and adds',
                                       source_sha256=sha256(ar1.__file__))
        candidates.append(candidate)
    manifest = dict(
        schema='fz5', instruction='盲评只能读这份清单，不得改任何参数。',
        code_commit=revision, lab_sha256=lab_hashes(), base_freeze=frozen['base_freeze'],
        parent_freeze=dict(path=str(ar1.FZ4 / 'FREEZE.json'), sha256=ar1.FREEZE_SHA),
        scoring_profile=profile, selection_inputs=frozen['selection_inputs'], cache_manifests=frozen['cache_manifests'],
        model_assets={key: dict(asset, asset_sha256=replay.digest(asset)) for key, asset in models.items()},
        execution=frozen['execution'], gates=frozen['gates'], candidates=candidates, ranking=frozen['ranking'],
        inline_sha256_format='UTF-8 canonical JSON, sorted keys, separators comma and colon, no newline',
        archived_inputs=archives, replay_evidence=files(out / f'{stage}.json' for stage in stages),
        verification=files(out / path for path in VERIFICATION),
        independent_review=dict(frozen['independent_review'], frozen_cases=LABELS,
                                roles=dict(zip(LABELS, ROLES, strict=True))),
    )
    render(out, stages)
    sl6.save(out / 'FREEZE.json', manifest)
    for name in FREEZE_NAMES:
        (out / name).chmod(0o444)
    disk(out)


def self_review(out, revision, frozen):
    parity, suites = fz4_report.verification(out)
    stages = results(out)
    manifest_path = out / 'FREEZE.json'
    manifest = read_json(manifest_path)
    if (manifest['code_commit'] != revision or manifest['scoring_profile'] != pin_profile(out, frozen)
            or manifest['lab_sha256'] != lab_hashes()):
        raise ValueError('FZ5 manifest disagrees with the revision or current files')
    for path, checksum in (manifest['replay_evidence'] | manifest['verification']).items():
        if sha256(path) != checksum:
            raise ValueError(f'FZ5 evidence changed: {path}')
    current = Path(os.environ[LOG_DIR]).resolve() / f'open-{os.getpid()}.json'
    audits = sorted(path for path in out.glob('*/*/open-*.json') if path != current and path.stat().st_size)
    opened, denied = set(), set()
    profiles = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    prefixes = {p.resolve() for p in replay.INDEX_FILES.values()}
    for path in audits:
        data = read_json(path)
        job = path.parent.parent.name
        if job != 'test-full' and data['denied_paths']:
            raise ValueError(f'Non-test open was blocked: {path}')
        allowed = set(map(Path, data['readable_paths']))
        if job == 'parity-original':
            # The standard CLI pins the digest but uses the default path.
            original = read_json(out / 'parity-original/account-checks.json')
            if original['profile_sha256'] != manifest['scoring_profile']['sha256']:
                raise ValueError('Initial CLI parity did not use the frozen profile bytes')
            allowed -= profiles
        for p in allowed:
            if not p.is_relative_to(JOBS) and not p.is_relative_to('/opt/opend-us-options'):
                continue
            if (mixed_review(p) or p in profiles or p == JOBS / 'fz1/PACKAGE_CN.md'
                    or p.name in {'legs_frozen.json', 'trades.csv'} or any(s.startswith('eval-2026') for s in p.parts)
                    or p.suffix not in SOURCE_SUFFIXES and any('2026' in s for s in p.parts)
                    or p not in prefixes and any(p.is_relative_to(root) for root in FULL_DATA)):
                raise ValueError(f'FZ5 audit crossed the selection boundary: {p}')
        opened.update(data['readable_paths'])
        denied.update(data['denied_paths'])
    jobs = {p.parent.name: read_json(p) for p in sorted(out.glob('*/job-result.json'))}
    required = {'parity', 'replay-job', 'test-full', 'seal-job'}
    if not required <= jobs.keys() or not required <= {p.parent.parent.name for p in audits}:
        raise ValueError('FZ5 audit or job evidence is incomplete')
    if any(jobs[name]['exit_code'] for name in required):
        raise ValueError('An FZ5 required job exited nonzero')
    manual = out / 'source-opens.log'
    disk_log = out / 'disk.tsv'
    minimum = min(disk(out), parity['disk_before_gib'], parity['disk_after_gib'],
                  *(data['free_gib'] for data in stages.values()),
                  *(float(line.split('\t')[1]) for line in disk_log.read_text().splitlines()))
    if minimum < 3:
        raise ValueError(f'FZ5 disk floor was breached: {minimum:.3f} GiB')
    (out / 'OPENED_FILES.txt').write_text('\n'.join([
        '人工读取和路径检查', *sorted(set(manual.read_text().splitlines())), '',
        '自审输入', str(manifest_path), str(disk_log), str(manual), *map(str, audits),
        *map(str, sorted(out.glob('*/job-result.json'))), str(current), '',
        '进程获准读取', *sorted(opened), '', '进程拦截读取', *sorted(denied), '',
    ]), encoding='utf-8')
    sections = [
        '# FZ5 自审',
        f'本地提交 `{revision}`。冻结清单 SHA256 `{sha256(manifest_path)}`。'
        f'锁定画像 SHA256 `{manifest["scoring_profile"]["sha256"]}`，权限 0400。',
        '30 个口径的种子 0 摘要差为 0，账本与掩码 SHA256 全部相同。新增回放只补 PE-u 合并种子 3–10。'
        'U-nb 排序的三折分箱边界、平滑概率和冻结分数矩阵均核验。',
        '首跑将 Sa_C50 的 AUD7 规格别名误识别为 L2.8，精确核对在写出 AUD7 读数前中止。'
        '修正回放入口以封存档位为准后，全阶段重新核对。',
        f'归档账户 134/134、冻结文件 {parity["frozen_files_verified"]}/350。另有 {parity["not_applicable"]} 个历史无档项。'
        ' [逐账户核验](parity/account-checks.json)',
        table(('回归套件', '运行数', '跳过', '预期失败', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
        '回放、归档核验和封存用 lab 模式。六套回归用实验台要求的 codex 模式串行启动子进程，'
        '每个解释器启用选择期守卫与打开文件审计。',
        table(('作业', '退出码', '墙钟秒', '内存峰值 MiB'),
              [(name, row['exit_code'], f'{row["elapsed_s"]:.1f}', row['cgroup_peak_mib']) for name, row in jobs.items()]),
        f'最低可用磁盘 {minimum:.3f} GiB。沿用只读内存映射，未重建缓存。 [磁盘记录](disk.tsv)',
        f'{len(audits)} 份进程审计记录 {len(opened)} 个获准唯一路径、{len(denied)} 个拦截唯一路径。'
        '三份指数原文件只通过无缓冲前缀读取器读到 2025-12-31。正式回放和正式 parity 均使用 FZ5 锁定画像。'
        '首轮通用 parity 读取了工作树画像，运行时哈希确认字节与 FZ4 锁定件一致。'
        '开工时一次 Git 状态检查在 Python 审计之外，无法回溯它是否打开同尺寸工作树画像。'
        '此后 Git 检查限于索引、提交对象和本轮文件。'
        ' [打开过的文件清单](OPENED_FILES.txt) · [交互读取记录](source-opens.log)',
    ]
    (out / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')
