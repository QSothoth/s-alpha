"""Build and audit the FZ6 handoff from guarded selection-period evidence."""
import os
from pathlib import Path
from statistics import fmean

from . import ar1, ar4, ar5, fz2, fz4_report, fz5, fz5_report, replay, sl6
from .fz2_report import files
from .fz6 import LABELS, LEVELS, NAMES, OUT, PARENT, ROLES, SMOOTH, disk, smooth_seeds
from .gt1 import paired_stats
from .gt1_report import counts, likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, ROOT, SOURCE_SUFFIXES, mixed_review, read_json, sha256
from .open_audit import LOG_DIR

JOBS_REQUIRED = ('replay-job', 'parity', 'test-full')
VERIFICATION = (*fz4_report.VERIFICATION, *(f'{job}/job-result.json' for job in JOBS_REQUIRED))
STUDY_INPUTS = {
    ar4.OUT / 'PREREG_CN.md': ar4.PREREG_SHA,
    ar4.OUT / 'REPORT_CN.md': '96145eea071ad66fbf137a391abcc5b13cd603e99ad20fb8aaa03a74cfc00fb5',
    ar5.OUT / 'PREREG_CN.md': ar5.PREREG_SHA,
    ar5.OUT / 'REPORT_CN.md': 'e14434f0e7b719d1991358721e1cb5f4a2048ad28af8f5f8af541f6c743c7f32',
}


def evidence():
    stages = {}
    for stage in fz2.STAGES:
        data = stages[stage] = read_json(OUT / f'{stage}.json')
        if (data['stage'] != stage or data['guard_denied'] or data['free_gib'] < 3
                or tuple(data['cases']) != NAMES):
            raise ValueError(f'Invalid selection evidence: {stage}')
        for name, case in data['cases'].items():
            accounts = case['accounts']
            if name == SMOOTH:
                seeds = smooth_seeds(stage)
                checked = case['ar4_checks']
                if (tuple(checked) != (('0',) if stage in ar1.STRESS else ('0', '1', '2'))
                        or set(case['pairs']) != set(accounts)):
                    raise ValueError(f'Missing AR4 or paired evidence: {stage}')
            else:
                seeds = fz5.seeds_for(stage, name)
                checked = {'0': case['seed_zero_check']}
            if tuple(map(int, accounts)) != seeds or any(
                    check['summary_max_delta'] != 0 or any(
                        check[k] != accounts[seed][k] for k in ('ledger_sha256', 'mask_sha256'))
                    for seed, check in checked.items()):
                raise ValueError(f'Incomplete replay: {name}/{stage}')
    return stages


def render(stages):
    def accounts(stage, name):
        return list(stages[stage]['cases'][name]['accounts'].values())

    pooled = [accounts('pooled', name) for name in NAMES]
    overview = []
    for label, role, group in zip(LABELS, ROLES, pooled, strict=True):
        overview.append([
            label, role, f'{mean(group, ("summary", "v4")):.2f}',
            *(f'{mean(group, ("summary", "annual", year, "return_")):+.2%}' for year in ('2024', '2025')),
            f'{mean(group, ("summary", "compound")):+.2%}', f'{mean(group, ("summary", "drawdown")):.2%}',
            counts(group), f'{fmean(map(sl6.coverage, group)):.2f}',
        ])

    def stage_table(stage):
        rows = []
        for name, label in zip(NAMES, LABELS, strict=True):
            group = accounts(stage, name)
            v4, ret, dd = (mean(group, ('summary', key)) for key in ('v4', 'compound', 'drawdown'))
            rows.append([label, len(group), f'{v4:.2f}', f'{ret:+.2%}', f'{dd:.2%}',
                         sum(r['summary']['compound'] < 0 for r in group)])
        return table(('配置', '种子数', 'v4', '净收益', '最大回撤', '亏损种子'), rows)

    paired = [paired_stats(stages[stage]['cases'][SMOOTH]['pairs'].values()) for stage in fz2.STAGES]
    pooled_pair, forward, reverse, aud7, next_open = paired
    pe_holdings, pe_peak = (mean(pooled[-1], ('likeness_scale', k)) for k in ('holdings', 'winner_peak'))
    base_holdings = mean(pooled[1], ('likeness_scale', 'holdings'))
    sections = [
        '# FZ6 交易与组合架构待考包',
        '本包封存 2024–25 的七个配置。盲评只能读这份清单，不得改任何参数。 [冻结清单](FREEZE.json)',
        '## 合并期 · 种子 0–10',
        '各列为逐种子均值。两年收益先按账户复利。28 段覆盖分按年度可评分段数加权。'
        '亏年计数依次为 2024、2025、任一年。 [逐种子证据](pooled.json)',
        table(('配置', '角色', 'v4', '2024 净收益', '2025 净收益', '两年净收益', '最大回撤', '亏年',
               '28 段覆盖分'), overview),
        '## LK1、神似标尺与前三赢家',
        'LK1 括号内为相对公开值的差距。2025 持有期参照来自 7 笔公开交易。收盘仓位和敞口含价格漂移。'
        '前三重合按已平仓前三盈利交易与公开段的同票持有期交集统计。',
        likeness_table(pooled, LABELS), taste_table(LABELS, pooled),
        '## 双向跨年',
        '各折复用训练年锁定的排序资产，评估年从 1.0 净值和空仓开始。'
        'PE-u 为种子 0–2，PF1_C50 为种子 0，其余为种子 0–10。',
        '### 24→25',
        stage_table('cross-forward'),
        '### 25→24',
        stage_table('cross-reverse-warm'),
        '## AUD7',
        '合并期种子 0，成交日先处理可触及的初始止损。 [逐账户证据](aud7.json)',
        stage_table('aud7'),
        '## 次开',
        '合并期种子 0，完整日 K 确认后次开入场。 [逐账户证据](next-open.json)',
        stage_table('next-open'),
        '## 本阶段结论',
        f'AR4 的 L2.8 敞口限制在合并期改善了回撤和集中度。PE-smooth 取消降档时的全停，并把各档限额'
        f'约束在 R-idx 上限内。相对 U-nb，11 种子合并最大回撤改善 {pooled_pair["drawdown"]["delta"] * 100:.2f} 个百分点，'
        f'日均持仓从 {base_holdings:.2f} 降到 {pe_holdings:.2f} 只，赢家峰值仓位为 {pe_peak:.2%}。'
        f'AR4 快轨的两折 v4 均少约 5 分。扩到 11 种子后，24→25 和 25→24 的 v4 分差分别为'
        f' {forward["v4"]["delta"]:+.2f} 和 {reverse["v4"]["delta"]:+.2f}，'
        f'收益差分别为 {100 * forward["compound"]["delta"]:+.2f} 和 {100 * reverse["compound"]["delta"]:+.2f} 个百分点。'
        f'AUD7 和次开 v4 分差为 {aud7["v4"]["delta"]:+.2f} 和 {next_open["v4"]["delta"]:+.2f}。'
        'PE-smooth 保留参考资格。AR5 中原放量条件未挡掉可新增成交的公开段，两档的两种放宽均新增 0/28 段。'
        ' [AR4](../ar4/REPORT_CN.md) · [AR5](../ar5/REPORT_CN.md)',
        '## 风险',
        '- 固定股票池含事后成分。配对属于选择期诊断。',
        '- 同根日 K 内入场与止损的先后次序影响收益和回撤。幅度见 AUD7 和次开。',
        f'- U-nb 与 PE-u 的 28 段覆盖分为 {overview[1][-1]} 和 {overview[5][-1]}。'
        f'U-nb-L1 为 {overview[2][-1]}，是本包最低。',
        '- 历次盲区事故包括 SL4、GT2、PS1 第 0 步、SL5 首轮回归读取完整配置及 SL7 收尾 Git 检查触及混合期配置。'
        'FZ5 首轮通用 parity 使用了与冻结画像字节一致的工作树画像，正式交付用只读画像重跑。'
        '上述事故未进入盲区数据运算。 [FZ5](../fz5/PACKAGE_CN.md) · [本轮自审](SELF_REVIEW_CN.md)',
        '## 盲评指标',
        '- v4 及年度分项、逐年和累计收益、最大回撤、亏年种子数、跨年配对差',
        '- LK1、神似标尺、首开笔数、胜率、平均赢亏、盈亏比、持有期、同时持仓、每日首开',
        '- 主动单票仓位、收盘单票峰值、毛敞口、赢家峰值仓位',
        '- 28 段有效覆盖、首半段首开、段内资金、收益捕获、前三赢家重合',
        '- 门禁触发、空头首开占比、AUD7 和次开敏感度',
    ]
    (OUT / 'PACKAGE_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')


def smooth_candidate(stages, frozen):
    regime = dict(
        implementation='lab.ar4.Exposure', queue='lab.ar4.BudgetQueue', base=ar1.U,
        levels=[dict(gross=g, max_open=s, max_new=d) for g, s, d in ar1.BUDGETS],
        proof='Prior-close open long at or above first fill plus initial price risk and strictly above prior EMA9. '
              'Both marks must be finite.',
        default_tier=0, tier1='At least one proven long.',
        tier2='At least two proven longs and pre-tier R-idx max gross equals 2.8.',
        caps='First-entry gross and daily limits are the minimum of tier and R-idx limits. '
             'First-entry slots are the minimum of tier and account slots. Proof adds share tier gross and keep '
             'the base proof target. Existing positions are retained as tiers fall. Gross caps are never zeroed.',
        source_sha256=sha256(ar4.__file__),
    )
    cases = {}
    for stage, data in stages.items():
        case = data['cases'][SMOOTH]
        spec, row = case['spec'], case['accounts']['0']
        model_asset = f'{spec["fold"]}/{spec["model"]}'
        if model_asset not in frozen['model_assets']:
            raise ValueError(f'Missing PE-smooth model asset: {stage}')
        cases[stage] = dict(
            spec=spec, spec_sha256=replay.digest(spec), model_asset=model_asset, settings=row['settings'],
            ledger_and_execution_manifest=row['manifest'], seeds=list(smooth_seeds(stage)),
            seed_zero={k: row[k] for k in ('summary', 'ledger_sha256', 'mask_sha256')},
            ar4_checks=case['ar4_checks'],
        )
    return dict(name=SMOOTH, role=ROLES[-1], leverage=LEVELS[SMOOTH], cases=cases,
                regime=regime, regime_sha256=replay.digest(regime))


def seal(revision, frozen, profile):
    parity, _ = fz4_report.verification(OUT)
    if parity['profile_sha256'] != profile['sha256'] or any(
            read_json(OUT / path)['exit_code'] for path in VERIFICATION[2:]):
        raise ValueError('FZ6 verification differs from the pinned run')
    stages = evidence()
    archives = {path: digest for data in stages.values() for path, digest in data['source_sha256'].items()}
    archives.update({str(path): digest for path, digest in STUDY_INPUTS.items()})
    for path, expected in (archives | frozen['cache_manifests']).items():
        if sha256(path) != expected:
            raise ValueError(f'Frozen input changed: {path}')
    manifest = dict(
        frozen, schema='fz6', code_commit=revision, lab_sha256=fz5_report.lab_hashes(),
        parent_freeze=dict(path=str(PARENT), sha256=ar4.FZ5_SHA), scoring_profile=profile,
        candidates=[*frozen['candidates'], smooth_candidate(stages, frozen)],
        archived_inputs=archives, replay_evidence=files(OUT / f'{stage}.json' for stage in stages),
        verification=files(OUT / path for path in VERIFICATION),
        independent_review=dict(frozen['independent_review'], frozen_cases=LABELS,
                                roles=dict(zip(LABELS, ROLES, strict=True))),
    )
    render(stages)
    sl6.save(OUT / 'FREEZE.json', manifest)
    for name in ('FREEZE.json', 'PACKAGE_CN.md'):
        (OUT / name).chmod(0o444)


def audit_paths():
    readable, denied = set(), set()
    scopes = set()
    logs = sorted(path for path in OUT.glob('*/opens/open-*.json') if path.stat().st_size)
    profiles = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    indexes = {p.resolve() for p in replay.INDEX_FILES.values()}
    for path in logs:
        data = read_json(path)
        scope = path.parent.parent.name
        scopes.add(scope)
        if scope != 'test-full' and data['denied_paths']:
            raise ValueError(f'Non-test open was blocked: {path}')
        for name in data['readable_paths']:
            opened = Path(name)
            if not opened.is_relative_to(JOBS) and not opened.is_relative_to('/opt/opend-us-options'):
                continue
            if (mixed_review(opened) or opened in profiles or opened == JOBS / 'fz1/PACKAGE_CN.md'
                    or opened.name in {'legs_frozen.json', 'trades.csv'}
                    or any(p.startswith('eval-2026') for p in opened.parts)
                    or opened.suffix not in SOURCE_SUFFIXES and any('2026' in p for p in opened.parts)
                    or opened not in indexes and any(opened.is_relative_to(root) for root in FULL_DATA)):
                raise ValueError(f'FZ6 audit crossed the selection boundary: {name}')
        readable.update(data['readable_paths'])
        denied.update(data['denied_paths'])
    if not {*JOBS_REQUIRED, 'seal-job'} <= scopes:
        raise ValueError('Missing one or more FZ6 open audit logs')
    return logs, readable, denied


def self_review(revision, frozen, profile):
    parity, suites = fz4_report.verification(OUT)
    stages = evidence()
    freeze = OUT / 'FREEZE.json'
    manifest = read_json(freeze)
    if (manifest['code_commit'] != revision or manifest['scoring_profile'] != profile
            or manifest['lab_sha256'] != fz5_report.lab_hashes()
            or manifest['model_assets'] != frozen['model_assets']
            or manifest['candidates'] != [*frozen['candidates'], smooth_candidate(stages, frozen)]):
        raise ValueError('FZ6 manifest differs from locked inputs or code')
    for path, checksum in (manifest['replay_evidence'] | manifest['verification']).items():
        if sha256(path) != checksum:
            raise ValueError(f'FZ6 output changed: {path}')
    jobs = {name: read_json(OUT / name / 'job-result.json') for name in (*JOBS_REQUIRED, 'seal-job')}
    if any(result['exit_code'] or result['status'] != 'success' for result in jobs.values()):
        raise ValueError('FZ6 job failed')
    logs, opened, denied = audit_paths()
    manual = OUT / 'source-opens.log'
    disk_log = OUT / 'disk.tsv'
    minimum = min(disk(), parity['disk_before_gib'], parity['disk_after_gib'],
                  *(data['free_gib'] for data in stages.values()),
                  *(int(line.split('\t')[2]) / 1024**3 for line in disk_log.read_text().splitlines()))
    if minimum < 3:
        raise ValueError(f'FZ6 disk floor was breached: {minimum:.3f} GiB')
    current = Path(os.environ[LOG_DIR]) / f'open-{os.getpid()}.json'
    (OUT / 'OPENED_FILES.txt').write_text('\n'.join([
        '人工读取和路径检查', *manual.read_text().splitlines(), '',
        '审计与自审输入', str(manual), str(disk_log), *map(str, logs),
        *(str(OUT / j / 'job-result.json') for j in jobs), str(current), '',
        '进程获准读取', *sorted(opened), '', '进程拦截读取', *sorted(denied), '',
    ]), encoding='utf-8')
    sections = [
        '# FZ6 自审',
        f'代码提交 `{revision}`。冻结清单 SHA256 `{sha256(freeze)}`。'
        f'画像逐字节复制自 FZ5，权限 0400，SHA256 `{profile["sha256"]}`。',
        'FZ5 六个配置在五种口径的 30 个种子 0 账户摘要差为 0，账本与掩码 SHA256 相同，账户参数相同。'
        'PE-smooth 五种口径共跑 35 个账户，与 AR4 已有的 11 个账户精确吻合。'
        '三折排序资产、缓存和底座规格均来自冻结件。',
        f'归档账户 134/134、冻结文件 {parity["frozen_files_verified"]}/350。'
        f'另有 {parity["not_applicable"]} 个历史无档项。 [逐账户核验](parity/account-checks.json)',
        table(('回归套件', '运行数', '跳过', '预期失败', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
        '回放、归档核验和封存使用 run-job.sh 的 lab 模式。'
        '六套回归依实验台约定用同一包装器的 codex 模式逐套启动，子进程启用选择期回归守卫与打开审计。',
        table(('作业', '退出码', '墙钟秒', '内存峰值 MiB'),
              [(name, row['exit_code'], f'{row["elapsed_s"]:.1f}', f'{row["cgroup_peak_mib"]:.1f}') for name, row in jobs.items()]),
        f'最低实测可用磁盘 {minimum:.3f} GiB。回放使用只读内存映射，逐口径写出读数。 [磁盘记录](disk.tsv)',
        f'{len(logs)} 份进程审计记录 {len(opened)} 个获准唯一路径、{len(denied)} 个拦截唯一路径。'
        '指数原文件由无缓冲前缀读取器截在 2025-12-31。回放和归档核验使用 FZ6 只读画像。'
        '开工的 Git 状态与差异行数统计位于审计之外，可能打开了工作树画像，无法补证。'
        '命令只输出文件名及行数，正式回放和计分均通过守卫。'
        ' [打开过的文件清单](OPENED_FILES.txt) · [人工文件记录](source-opens.log)',
    ]
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')
