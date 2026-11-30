"""Seal the FZ7 selection evidence and render its handoff and self-review."""
import os
from pathlib import Path
from statistics import fmean

from . import ar4, fz4_report, fz5, fz5_report, hl1, hl2, hl3, replay, sl6
from .fz2_report import PARTS, YEARS, files, score_cell
from .fz7 import LEVELS, L1_BASE, MW, NAMES, OUT, PARENT, STAGES, WC, seeds_for
from .gt1_report import counts, likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, SOURCE_SUFFIXES, mixed_review, read_json, sha256
from .open_audit import LOG_DIR

ROLES = ('L1 主候选', 'L1 原主候选', 'L2.8 主候选', 'L2.8 泛化版',
         'AR4 集中参考（未转正）', 'AR4 集中参考（未转正）', '对照')
LABELS = tuple(f'{LEVELS[name]} {name}' for name in NAMES)
RUN_JOBS = ('replay-job', 'parity', 'test-full')
STUDIES = {study.OUT / 'PREREG_CN.md': study.PREREG_SHA for study in (hl1, hl2, hl3, ar4)}
STUDIES.update({hl1.OUT / 'REPORT_CN.md': 'b6e74dd51e71bdabbbff58854027dea642df84ecb5e8660f2e383892a6e6b52d',
                hl2.OUT / 'REPORT_CN.md': '03d5fbb263636357c1b9194c73422c140f04312381dc28c330c4a19aee8dc1f4',
                hl3.OUT / 'REPORT_CN.md': 'cd345b1c61476b36503b97e7d69c65b731c729e15c5783b65df726b875b0f0ef'})


def read_stages():
    stages = {}
    for stage in STAGES:
        data = stages[stage] = read_json(OUT / f'{stage}.json')
        if data['stage'] != stage or tuple(data['cases']) != NAMES or data['guard_denied'] or data['free_gib'] < 3:
            raise ValueError(f'Invalid stage evidence: {stage}')
        for name, case in data['cases'].items():
            accounts, captures = case['accounts'], case['capture']
            if (tuple(map(int, accounts)) != seeds_for(stage) or '0' not in case['exact']
                    or replay.digest(case['spec']) != case['spec_sha256']
                    or set(captures) != (set(accounts) if stage == 'pooled' else set())):
                raise ValueError(f'Incomplete frozen case: {name}/{stage}')
            for key, check in case['exact'].items():
                if check['summary_max_delta'] != 0 or any(
                        check[k] != accounts[key][k] for k in ('ledger_sha256', 'mask_sha256')):
                    raise ValueError(f'Replay differs: {name}/{stage}/{key}')
            for key, item in captures.items():
                if (item['segments'] != 28 or not 0 <= item['segments_captured'] <= item['touch'] <= 28
                        or not 0 <= item['captured'] <= item['eligible']
                        or item['miss_rate'] != 1 - item['captured'] / item['eligible']):
                    raise ValueError(f'Invalid capture result: {name}/{key}')
    return stages


def freeze_candidate(stages, name, role):
    result = dict(name=name, role=role, leverage=LEVELS[name], cases={})
    if name == WC:
        knobs = dict(base=L1_BASE, weak_close='off', keep_planned_stop=False,
                     scope='入场日首日弱收离场。使用底座的次日保护线、EMA 离场、加仓与费用。次开本身无首日弱收。')
        result.update(knobs=knobs, knobs_sha256=replay.digest(knobs))
    if name in MW:
        regime = dict(base='U-nb', implementation='lab.ar4.Exposure', queue='lab.ar4.BudgetQueue',
                      default_entry=dict(gross=1., max_open=7, max_new=3),
                      proof=dict(gross='R-idx', target=.30, confirm_r=1., above_ema=9, cutoff='prior_close'),
                      caps='首开受各档和 R-idx 的较小毛敞口、日上限及底座坑位约束。按总毛敞口预留，计买入费用。',
                      source_sha256=sha256(ar4.__file__))
        if name == 'MW-b':
            regime.update(warm_entry=dict(gross=1.8, max_open=8, max_new=4),
                          cold_entry=dict(gross=1., max_open=5, max_new=3),
                          feedback=dict(closed_longs=10, status='正常', minimum_proven_longs=1,
                                        cutoff='prior_close', minimum_win_rate=.15, minimum_net_pnl=0.,
                                        warm_with_fewer_trades=False,
                                        implementation='flow.rounds.E2E2.diagnose.feedback'))
        result.update(regime=regime, regime_sha256=replay.digest(regime))
    for stage, data in stages.items():
        case = data['cases'][name]
        spec, row = case['spec'], case['accounts']['0']
        source = case['archived_from']
        result['cases'][stage] = dict(
            spec=spec, spec_sha256=case['spec_sha256'], model_asset=f'{spec["fold"]}/{spec["model"]}',
            settings=row['settings'], ledger_and_execution_manifest=row['manifest'],
            seeds=list(seeds_for(stage)), seed_zero={k: row[k] for k in ('summary', 'ledger_sha256', 'mask_sha256')},
            seed_zero_check=case['exact']['0'], archived_from=source, archived_sha256=data['source_sha256'][source],
            archived_seeds=case['archived_seeds'], replay_evidence=f'{stage}.json')
    return result


def render(stages):
    def accounts(stage, name):
        return list(stages[stage]['cases'][name]['accounts'].values())

    def stage_table(stage):
        rows = []
        for name, label in zip(NAMES, LABELS, strict=True):
            group = accounts(stage, name)
            v4, ret, dd = (mean(group, ('summary', key)) for key in ('v4', 'compound', 'drawdown'))
            rows.append([label, len(group), f'{v4:.2f}', f'{ret:+.2%}', f'{dd:.2%}',
                         counts(group) if len(group[0]['summary']['annual']) == 2 else
                         sum(r['summary']['compound'] < 0 for r in group)])
        loss_header = '亏年 24/25/任一' if stage in STAGES[3:] else '亏损种子'
        return table(('配置', '种子数', 'v4', '净收益', '最大回撤', loss_header), rows)

    pooled = [accounts('pooled', name) for name in NAMES]
    overview, parts, captures = [], [], []
    for name, label, role, group in zip(NAMES, LABELS, ROLES, pooled, strict=True):
        stats = list(stages['pooled']['cases'][name]['capture'].values())
        holding = fmean(r['holding'] for r in stats)
        winner = mean(group, ('likeness_scale', 'winner_peak'))
        overlap = [t for row in group for t in row['taste']]
        overview.append([label, role, f'{mean(group, ("summary", "v4")):.2f}',
                         *(f'{mean(group, ("summary", "annual", yr, "return_")):+.2%}' for yr in YEARS),
                         f'{mean(group, ("summary", "compound")):+.2%}', f'{mean(group, ("summary", "drawdown")):.2%}',
                         counts(group), f'{fmean(map(sl6.coverage, group)):.2f}',
                         f'{sum(t["known_leg"] for t in overlap)}/{len(overlap)}', f'{holding:.2f}',
                         f'{mean(group, ("likeness_scale", "holdings")):.2f}', f'{winner:.2%}'])
        parts.append([label, *(score_cell({k: mean(group, ('summary', 'annual', yr, 'parts', k))
                                          for k in PARTS}) for yr in YEARS)])
        miss = fmean(r['miss_rate'] for r in stats)
        captures.append([label, f'{sum(r["captured"] for r in stats)}/{sum(r["eligible"] for r in stats)}',
                         f'{1-miss:.2%}', f'{miss:.2%}', f'{fmean(r["touch"] for r in stats):.2f}',
                         f'{fmean(r["segments_captured"] for r in stats):.2f}', f'{holding:.2f}',
                         f'{mean(group, ("likeness_scale", "mean_win")):+.2%}', f'{winner:.2%}'])
    tradeoff = 100 * (mean(pooled[1], ('summary', 'compound')) - mean(pooled[0], ('summary', 'compound')))
    sections = [
        '# FZ7 HL 阶段待考包',
        '封存 2024–25 选择期七个配置。盲评只能读这份清单，不得改任何参数。 [冻结清单](FREEZE.json)',
        '## 合并期 · 种子 0–10',
        '每列按种子取均值，两年净收益先按账户复利。28 段覆盖分按年度可评分段数加权。'
        '前三重合按已平仓前三盈利交易与同票公开段持有期相交计数。 [逐种子证据](pooled.json)',
        table(('配置', '角色', 'v4', '2024', '2025', '两年净收益', '最大回撤', '亏年 24/25/任一',
               '28 段覆盖分', '前三重合', '持有中位天数', '日均持仓', '赢家峰值仓位中位'), overview),
        table(('配置', '2024 v4 分项', '2025 v4 分项'), parts),
        'v4 分项依次为收益、覆盖、盈亏比、胜率、空头。',
        '## LK1 与神似标尺',
        'LK1 括号内为相对公开值的差距。2025 持有期参照来自 7 笔公开交易。收盘仓位和敞口含价格漂移。',
        likeness_table(pooled, LABELS), taste_table(LABELS, pooled),
        '## 已买到牛股的漏赚率与单票捕获对比表',
        '分母为具备完整 40 个交易日观察窗的已平多头，且入场后第 1–40 日最高涨幅 ≥30%。'
        '实际扣费后的投入资本回报 ≥15% 计捕获。比率和段数按种子取均值，笔数为 11 个种子合计。'
        '触达计有有效捕获测量的持仓交集，捕获段需兑现公开段涨幅至少 30%。',
        table(('配置', '捕获/符合笔数', 'MFE40≥30% 中捕获≥15%', '漏赚率', '28 段触达数', '捕获≥30% 段数',
               '持有中位天数', '平均赢', '赢家峰值仓位中位'), captures),
        '## 双向跨年 · 种子 0–10',
        '各折锁定训练年的排序资产，评估年从空仓和 1.0 净值开始。',
        '### 24→25', stage_table('cross-forward'), '### 25→24', stage_table('cross-reverse-warm'),
        '## AUD7 · 合并种子 0',
        '成交日先处理可触及的初始止损。 [逐账户证据](aud7.json)', stage_table('aud7'),
        '## 次开 · 合并种子 0',
        '完整日 K 确认后次开入场。 [逐账户证据](next-open.json)', stage_table('next-open'),
        '## 本阶段结论',
        'HL1 显示首日弱收洗掉一部分好票。L1 关闭弱收后，持有中位由 1 天升至 2 天，平均多捕获 0.27 个公开段，'
        '满足转正条件。单独调整次日止损上跳的漏赚率改善均不到 1 个百分点。'
        'HL2 的持有与加仓改动未通过整套门槛，两段加仓的代表组在 24→25 和次开均退步，'
        '通过配对和压力的 MW-b 减半版本也少捕获 0.33 段。'
        'HL3 仅找到 4 笔越界且落在公开段内的短持反包，其中 3 笔尚未被底座买回，四组均止于快轨。'
        ' [HL1](../hl1/REPORT_CN.md) · [HL2](../hl2/REPORT_CN.md) · [HL3](../hl3/REPORT_CN.md)',
        '## 风险',
        '- 固定股票池含事后成分，配对属于选择期诊断。\n'
        '- 同根日 K 内入场与止损的先后会改变成绩，敏感度见 AUD7 和次开。\n'
        '- U-nb 系列尤其 L1 的 28 段覆盖分偏低。\n'
        f'- U-nb-L1+WC-off 的两年合并净收益比 U-nb-L1 低 {tradeoff:.2f} 个百分点。\n'
        '- 历次盲区记录包括 SL4、GT2、PS1 第 0 步、SL5 首轮回归、SL7 收尾 Git 检查和 FZ5/HL3 初次 '
        'parity 使用工作树画像。处理与复核见历次记录。 [FZ6 风险记录](../fz6/PACKAGE_CN.md) · [本轮自审](SELF_REVIEW_CN.md)',
        '## 盲评指标',
        '- v4 及年度分项、逐年和累计收益、最大回撤、亏年种子数、跨年配对差\n'
        '- LK1、神似标尺、首开笔数、胜率、平均赢亏、盈亏比、持有期、同时持仓、每日首开\n'
        '- 主动单票仓位、收盘单票峰值、毛敞口、赢家峰值仓位\n'
        '- 28 段有效覆盖、首半段首开、段内资金、触达段数、收益捕获、前三赢家重合\n'
        '- MFE40 捕获率、MFE40 漏赚率、门禁触发、空头首开占比、AUD7 和次开敏感度',
    ]
    return '\n\n'.join(sections) + '\n'


def successful_jobs(names):
    jobs = {name: read_json(OUT / name / 'job-result.json') for name in names}
    if any(item['exit_code'] or item['status'] != 'success' for item in jobs.values()):
        raise ValueError('A required FZ7 job failed')
    return jobs


def manifest_for(revision, frozen, profile, stages):
    parity, _ = fz4_report.verification(OUT)
    successful_jobs(RUN_JOBS)
    if parity['profile_sha256'] != profile['sha256'] or parity['freeze_sha256'] != frozen['base_freeze']['sha256']:
        raise ValueError('Parity used different frozen inputs')
    archives = {p: h for data in stages.values() for p, h in data['source_sha256'].items()}
    archives.update({str(p): h for p, h in STUDIES.items()})
    for path, expected in (archives | frozen['cache_manifests']).items():
        if sha256(path) != expected:
            raise ValueError(f'Frozen source differs: {path}')
    candidates = [freeze_candidate(stages, name, role) for name, role in zip(NAMES, ROLES, strict=True)]
    models = sorted({case['model_asset'] for item in candidates for case in item['cases'].values()})
    evidence = files(OUT / f'{stage}.json' for stage in STAGES)
    verification = files(OUT / rel for rel in (*fz4_report.VERIFICATION,
                                                *(f'{job}/job-result.json' for job in RUN_JOBS)))
    return dict(frozen, schema='fz7', code_commit=revision, lab_sha256=fz5_report.lab_hashes(),
                parent_freeze=dict(path=str(PARENT), sha256=hl1.FREEZE_SHA), scoring_profile=profile,
                candidates=candidates, model_assets={key: frozen['model_assets'][key] for key in models},
                archived_inputs=archives, replay_evidence=evidence, verification=verification,
                independent_review=dict(frozen['independent_review'], frozen_cases=LABELS,
                                        roles=dict(zip(LABELS, ROLES, strict=True))))


def seal(revision, frozen, profile):
    stages = read_stages()
    manifest = manifest_for(revision, frozen, profile, stages)
    package = OUT / 'PACKAGE_CN.md'
    package.write_text(render(stages), encoding='utf-8')
    freeze = OUT / 'FREEZE.json'
    sl6.save(freeze, manifest)
    for path in (freeze, package):
        path.chmod(0o444)


def audit_paths():
    scopes, pinned_scopes = set(), set()
    readable, denied = set(), set()
    logs = sorted(path for path in OUT.glob('*/opens/open-*.json') if path.stat().st_size)
    profiles = {MARTIN / 'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    indexes = {p.resolve() for p in replay.INDEX_FILES.values()}
    for path in logs:
        data = read_json(path)
        scope = path.parent.parent.name
        scopes.add(scope)
        if str(OUT / fz5.PROFILE) in data['readable_paths']:
            pinned_scopes.add(scope)
        if scope != 'test-full' and data['denied_paths']:
            raise ValueError(f'Unexpected blocked read: {path}')
        for filename in data['readable_paths']:
            opened = Path(filename)
            if not opened.is_relative_to(JOBS) and not opened.is_relative_to('/opt/opend-us-options'):
                continue
            if (mixed_review(opened) or opened in profiles or opened == JOBS / 'fz1/PACKAGE_CN.md'
                    or opened.name in {'legs_frozen.json', 'trades.csv'}
                    or any(p.startswith('eval-2026') for p in opened.parts)
                    or opened.suffix not in SOURCE_SUFFIXES and any('2026' in p for p in opened.parts)
                    or opened not in indexes and any(opened.is_relative_to(root) for root in FULL_DATA)):
                raise ValueError(f'FZ7 open audit crossed the selection boundary: {filename}')
        readable.update(data['readable_paths'])
        denied.update(data['denied_paths'])
    if not {*RUN_JOBS, 'seal-job'} <= scopes or not {'replay-job', 'parity'} <= pinned_scopes:
        raise ValueError('Missing FZ7 audit logs')
    return logs, readable, denied


def self_review(revision, frozen, profile):
    stages = read_stages()
    freeze, package = OUT / 'FREEZE.json', OUT / 'PACKAGE_CN.md'
    expected = manifest_for(revision, frozen, profile, stages)
    if replay.digest(read_json(freeze)) != replay.digest(expected):
        raise ValueError('Freeze differs from the guarded evidence')
    if package.read_text(encoding='utf-8') != render(stages):
        raise ValueError('Package differs from the guarded evidence')
    if any(path.stat().st_mode & 0o222 for path in (freeze, package, OUT / profile['path'])):
        raise ValueError('FZ7 sealed file is writable')
    parity, suites = fz4_report.verification(OUT)
    jobs = successful_jobs((*RUN_JOBS, 'seal-job'))
    logs, opened, denied = audit_paths()
    disk_log, manual = OUT / 'disk.tsv', OUT / 'source-opens.log'
    minimum = min(fz5.disk(OUT), parity['disk_before_gib'], parity['disk_after_gib'],
                  *(stage['free_gib'] for stage in stages.values()),
                  *(int(line.split('\t')[1]) / 1024**3 for line in disk_log.read_text(encoding='utf-8').splitlines()))
    if minimum < 3:
        raise ValueError(f'FZ7 disk floor breached: {minimum:.3f} GiB')
    current = Path(os.environ[LOG_DIR]) / f'open-{os.getpid()}.json'
    (OUT / 'OPENED_FILES.txt').write_text('\n'.join([
        '人工读取和路径检查', *manual.read_text(encoding='utf-8').splitlines(), '',
        '打开审计、作业与磁盘记录', str(manual), str(disk_log), *map(str, logs), str(current),
        *(str(OUT / job / 'job-result.json') for job in jobs), '',
        '进程获准读取', *sorted(opened), '', '进程审计拦截读取', *sorted(denied), '',
    ]), encoding='utf-8')
    sections = [
        '# FZ7 自审',
        f'代码提交 `{revision}`。冻结清单 SHA256 `{sha256(freeze)}`。'
        f'画像从 FZ6 逐字节复制，权限 0400，SHA256 `{profile["sha256"]}`。',
        '七个对象共 245 个账户。五种口径的 35 个种子 0 重放摘要差均为 0，逐笔账本、掩码和设置完全一致。'
        '新增 44 个账户，MW-a 与 MW-b 的合并和双向跨年各补种子 3–10，PF1_C50 双向跨年各补种子 1–10。'
        '捕获表复用 HL1 已有诊断。其余捕获指标按同一口径重放，逐项核对已有账户后保留原读数。',
        f'归档账户 134/134，冻结文件 {parity["frozen_files_verified"]}/350，另有 {parity["not_applicable"]} 个历史无档项。'
        ' [逐账户核验](parity/account-checks.json)',
        table(('回归套件', '运行数', '跳过', '预期失败', '退出码'),
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
        '回放、归档核验和封存使用 run-job.sh 的 lab 模式。六套回归按实验台约定用 codex 包装器串行启动，'
        '每个测试进程启用选择期回归守卫和打开审计。',
        table(('作业', '退出码', '墙钟秒', '内存峰值 MiB'),
              [(name, item['exit_code'], f'{item["elapsed_s"]:.1f}', f'{item["cgroup_peak_mib"]:.1f}')
               for name, item in jobs.items()]),
        f'最低实测可用磁盘 {minimum:.3f} GiB。回放逐折读取既有只读内存映射。 [磁盘记录](disk.tsv)',
        f'{len(logs)} 份进程审计记录了 {len(opened)} 个获准唯一路径、{len(denied)} 个拦截唯一路径。'
        '三个指数原文件通过无缓冲前缀读取器在 2025-12-31 截止。'
        '正式回放与 parity 均用 FZ7 只读画像。开工的 Git 状态和人工阅读在 Python 审计之外，已列明命令涉及的路径。'
        ' [打开过的文件清单](OPENED_FILES.txt)',
        '首次自审的清单吻合，回读中文报告时使用了系统默认编码。改为显式 UTF-8 后重新封包和自审。',
    ]
    (OUT / 'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections) + '\n', encoding='utf-8')
