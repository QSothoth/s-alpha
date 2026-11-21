"""Render and check the FZ4 handoff without opening held-out data."""
import os
from pathlib import Path
from statistics import fmean

from . import cache, fz2, replay, sl5, sl6, sl7
from .fz2_report import PARTS, YEARS, files, score_cell, stress_cell
from .fz4 import CROSS, LEVELS, NAMES, ROLES, FULL_SEEDS, model_assets, pin_profile
from .gt1_report import counts, likeness_table, mean, table, taste_table
from .guard import FULL_DATA, JOBS, MARTIN, ROOT, SOURCE_SUFFIXES, mixed_review, read_json, sha256
from .open_audit import LOG_DIR

LABELS = tuple(f'{LEVELS[name]} {name}' for name in NAMES)
VERIFICATION = ('parity/account-checks.json', 'test-full/test-full.json')


def verification(out):
    parity, tests = (read_json(out/path) for path in VERIFICATION)
    if (parity['matched'] != parity['expected'] or parity['matched'] != {'V3': 104, 'V4': 30}
            or parity['frozen_files_verified'] != 350 or parity['guards_denied']
            or len(tests['suites']) != 6 or any(not s['success'] or s['exit_code'] for s in tests['suites'])):
        raise ValueError('FZ4 verification failed')
    return parity, tests['suites']


def staged_results(out):
    stages = {stage: read_json(out/f'{stage}.json') for stage in fz2.STAGES}
    for stage, data in stages.items():
        if data['stage'] != stage or tuple(data['cases']) != NAMES or data['guard_denied']:
            raise ValueError(f'Invalid FZ4 stage: {stage}')
        for name, case in data['cases'].items():
            seeds = tuple(sorted(map(int, case['accounts'])))
            archived = tuple(sorted(int(s) for s, path in case['origins'].items() if path))
            if stage == 'pooled':
                expected = FULL_SEEDS
                prior = (0, 1, 2) if name == sl7.STOP_BLEND else FULL_SEEDS
            elif stage in CROSS:
                prior, expected = {
                    fz2.MODEL: (FULL_SEEDS, FULL_SEEDS), 'U-nb': (FULL_SEEDS, FULL_SEEDS),
                    'Sa_C50': ((0, 1, 2), FULL_SEEDS), 'PF1_C50': ((0,), (0,)),
                    sl7.STOP_BLEND: ((0, 1, 2), (0, 1, 2)),
                }[name]
            else:
                prior = expected = (0,)
            if seeds != expected or archived != prior or case['seed_zero_check']['summary_max_delta'] != 0:
                raise ValueError(f'FZ4 replay evidence incomplete: {name}/{stage}')
    return stages


def readings(rows):
    return (f'{mean(rows, ("summary", "v4")):.2f} / {mean(rows, ("summary", "compound")):+.2%} / '
            f'{mean(rows, ("summary", "drawdown")):.2%}')


def render(out, stages):
    pooled = [list(stages['pooled']['cases'][x]['accounts'].values()) for x in NAMES]
    overview, scores = [], []
    for label, role, rows in zip(LABELS, ROLES, pooled, strict=True):
        years = [('summary', 'annual', y) for y in YEARS]
        overview.append([label, role, f'{mean(rows, ("summary", "v4")):.2f}',
                         *(f'{mean(rows, (*y, "return_")):+.2%}' for y in years),
                         f'{mean(rows, ("summary", "compound")):+.2%}',
                         f'{mean(rows, ("summary", "drawdown")):.2%}', counts(rows),
                         sum(r['summary']['compound'] < 0 for r in rows),
                         f'{fmean(map(sl6.coverage, rows)):.2f}'])
        for year, y in zip(YEARS, years, strict=True):
            parts = {key: mean(rows, (*y, 'parts', key)) for key in PARTS}
            scores.append([label, year, f'{mean(rows, (*y, "v4")):.2f}', score_cell(parts)])

    cross = []
    for name in (fz2.MODEL, 'Sa_C50', 'U-nb'):
        label = LABELS[NAMES.index(name)]
        for direction, stage in zip(('24→25', '25→24'), CROSS, strict=True):
            rows = list(stages[stage]['cases'][name]['accounts'].values())
            cross.append([label, direction, len(rows), readings(rows), sum(r['summary']['compound'] < 0 for r in rows)])

    decision = read_json(sl7.OUT/'full-decision.json')[sl7.NB]
    if (decision['checks']['pooled'] or decision['checks']['coverage']
            or not all(decision['checks'][key] for key in ('cross_both', 'cross_advantage', 'aud7', 'next_open'))):
        raise ValueError('Unexpected SL7 decision')
    pooled_delta = decision['stats']['pooled']['v4']['delta']
    coverage_delta = decision['coverage_delta']
    sections = [
        '# FZ4 待考包',
        '本包封存 2024–25 的五个配置。独立盲评按清单执行。 [冻结清单](FREEZE.json)',
        '## 11 种子合并',
        '各列为种子 0–10 的均值。两年收益逐账户复利后再取均值。28 段覆盖分按每年可评分段数加权。'
        ' [逐种子读数及归档出处](pooled.json)',
        table(['配置', '身份', 'v4', '2024', '2025', '两年', '最大回撤', '亏年 24/25/任一', '两年累计为负',
               '28 段覆盖分'], overview),
        '年度分项依次为收益、主升段有效覆盖、盈亏比、胜率、空头。破折号表示该年缺评分基准。',
        table(['配置', '年度', 'v4', '分项均值'], scores),
        '## LK1、神似标尺与前三赢家',
        'LK1 括号为相对公开值的差距。2025 持有期公开参照为 7 笔。单票仓位和毛敞口峰值按收盘盯市，'
        '含价格漂移。前三重合按已平仓前三盈利交易与公开段的同票持有期交集统计。',
        likeness_table(pooled, LABELS), taste_table(LABELS, pooled),
        '## 双向跨年、AUD7 与次开',
        '种子 0。每格依次为 v4、净收益和最大回撤。跨年仅用对应训练折，评估年从空仓开始。'
        'AUD7 在成交日先判可触及的止损。次开在完整日 K 确认后的开盘成交。',
        table(['配置', '24→25', '25→24', 'AUD7', '次开'], [
            [label, *(stress_cell(stages[stage]['cases'][name]['accounts']['0']) for stage in fz2.STAGES[1:])]
            for label, name in zip(LABELS, NAMES, strict=True)]),
        '## 主候选与 U-nb 的 11 种子跨年',
        table(['配置', '方向', '种子', 'v4 / 净收益 / 最大回撤', '亏年种子'], cross),
        '25 个口径的种子 0 重放均与归档摘要及账本、掩码指纹一致。Sa_C50 双向各补种子 3–10，'
        'B-nb+stop 合并补种子 3–10。跨年 PF1_C50 保留种子 0，B-nb+stop 保留种子 0–2。'
        ' [正向](cross-forward.json) · [反向](cross-reverse-warm.json) · [AUD7](aud7.json) · [次开](next-open.json)',
        '## 本阶段结论',
        'SL5 的当日横截面分位未通过合并与双向跨年门槛。SL7 的两种融合均未同时保住合并贴合与双向跨年 v4，'
        '次开也未过线。U-nb 沿用 McInt65_Cuw50 的执行，合并拟合门槛未过，'
        f'v4 差 {pooled_delta:+.2f} 分、28 段覆盖分差 {coverage_delta:+.2f}。'
        '同档 11 种子下，U-nb 双向跨年 v4、收益与回撤均优于主候选，种子 0 的 AUD7 与次开三项也领先。'
        '因此把 U-nb 并列交给盲评，检验跨年和执行时点的优势能否延续。'
        ' [SL5](../sl5/REPORT_CN.md) · [SL6](../sl6/REPORT_CN.md) · [SL7](../sl7/REPORT_CN.md)',
        '## 风险',
        '- U-nb 合并覆盖 25.13，首半段成交 59/308，段内资金 6.57%。前三赢家重合 14/33，对照 PF1_C50 为 31/33。\n'
        '- 同根日 K 的成交与止损顺序会影响结果，幅度见 AUD7 和次开。\n'
        '- 股票池含事后成分。固定池配对属于选择期诊断。\n'
        '- 历次盲区事故包括 SL4、GT2、PS1 第 0 步、SL5 首轮回归访问完整配置，以及 SL7 收尾时 Git 检查触及混合期配置。'
        '均未进入研究拟合、回放或计分。 [FZ3](../fz3/PACKAGE_CN.md) · [SL5 自审](../sl5/SELF_REVIEW_CN.md) · '
        '[SL7 自审](../sl7/SELF_REVIEW_CN.md) · [本轮自审](SELF_REVIEW_CN.md)',
        '## 盲评指标',
        '- v4、年度计分分项、净收益、最大回撤、亏年种子数。\n'
        '- 首开笔数、胜率、平均赢亏、盈亏比、持有期、同时持仓、每日首开。\n'
        '- 主动单票仓位、收盘单票峰值、毛敞口、赢家峰值仓位。\n'
        '- 28 段有效覆盖、同票同日和邻日命中、首半段首开、段内资金、收益捕获、前三赢家重合。\n'
        '- 同档同种子配对读数、门禁触发、AUD7 和次开敏感度。',
    ]
    (out/'PACKAGE_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


def seal_package(out, revision, seal):
    verification(out)
    profile = pin_profile(out, seal)
    stages = staged_results(out)
    models = model_assets(seal)
    for asset in models.values():
        for key in ('score_grid', 'fit_source'):
            if sha256(asset[key]) != asset[f'{key}_sha256']:
                raise ValueError(f'Frozen model asset changed: {asset[key]}')
    archives = {k: v for stage in stages.values() for k, v in stage['source_sha256'].items()}
    for path, checksum in (archives | seal['cache_manifests']).items():
        if sha256(path) != checksum:
            raise ValueError(f'Frozen input changed: {path}')
    candidates = []
    for name, role in zip(NAMES, ROLES, strict=True):
        cases = {}
        for stage, data in stages.items():
            case = data['cases'][name]
            spec, row = case['spec'], case['accounts']['0']
            cases[stage] = dict(spec=spec, model_asset=f'{spec["fold"]}/{spec["model"]}', settings=row['settings'],
                                ledger_and_execution_manifest=row['manifest'], origins=case['origins'],
                                seeds=sorted(map(int, case['accounts'])),
                                seed_zero={key: row[key] for key in ('summary', 'ledger_sha256', 'mask_sha256')},
                                seed_zero_check=case['seed_zero_check'])
        candidates.append(dict(name=name, role=role, leverage=LEVELS[name], cases=cases))
    lab = Path(__file__).parent
    lab_shas = {str(p.relative_to(ROOT)): sha256(p) for p in sorted(lab.rglob('*'))
                if p.is_file() and '__pycache__' not in p.parts}
    decision_path = sl7.OUT/'full-decision.json'
    manifest = dict(schema='fz4', instruction='盲评只能读这份清单，不得改任何参数。',
                    code_commit=revision, lab_sha256=lab_shas, base_freeze=seal['base_freeze'],
                    scoring_profile=profile, selection_inputs=seal['selection_inputs'],
                    cache_manifests=seal['cache_manifests'], model_assets=models,
                    execution=seal['execution'], gates=dict(index=seal['gates']['index']), candidates=candidates,
                    ranking=dict(input_timing='prior_close or last completed week',
                                 queue='descending finite scores only for competing orders, ticker breaks ties',
                                 static_reference=dict(method='fold-local negative-sample static midranks',
                                                       implementation='lab.cache.references and lab.sl6_fit.train_data',
                                                       fingerprint='model_assets[fold/model].fit.reference_sha256'),
                                 binning_sha256_format='UTF-8 JSON, sorted keys, separators comma and colon, no newline'),
                    archived_inputs=archives | files([sl5.FZ3/'FREEZE.json', decision_path,
                                                     *(p/'PREREG_CN.md' for p in (sl5.OUT, sl6.OUT, sl7.OUT))]),
                    replay_evidence=files(out/f'{stage}.json' for stage in stages),
                    verification=files(out/p for p in VERIFICATION),
                    independent_review=dict(seal['independent_review'], frozen_cases=LABELS,
                                            roles=dict(zip(LABELS, ROLES, strict=True))),
                    u_nb_selection_decision=read_json(decision_path)[sl7.NB])
    render(out, stages)
    cache.write_json(out/'FREEZE.json', manifest)
    for name in ('FREEZE.json', 'PACKAGE_CN.md'):
        (out/name).chmod(0o444)


def self_review(out, revision, seal):
    parity, suites = verification(out)
    manifest_path = out/'FREEZE.json'
    manifest = read_json(manifest_path)
    if manifest['code_commit'] != revision or manifest['scoring_profile'] != pin_profile(out, seal):
        raise ValueError('FZ4 manifest differs from the verified revision or profile')
    staged_results(out)
    for path, expected in (manifest['replay_evidence'] | manifest['verification']).items():
        if sha256(path) != expected:
            raise ValueError(f'FZ4 evidence checksum differs: {path}')
    allowed, denied = set(), set()
    current_audit = Path(os.environ[LOG_DIR]).resolve()/f'open-{os.getpid()}.json'
    audits = sorted(path for path in out.glob('*/audit/open-*.json') if path != current_audit)
    for path in audits:
        data = read_json(path)
        allowed.update(data['readable_paths'])
        denied.update(data['denied_paths'])
        if path.parent.parent.name != 'test-full' and data['denied_paths']:
            raise ValueError(f'Non-test file open was blocked: {path}')
    prefixes = {p.resolve() for p in replay.INDEX_FILES.values()}
    profiles = {MARTIN/'flow/profile.json', Path('/opt/opend-us-options/studies/martin_luk/flow/profile.json')}
    for p in map(Path, allowed):
        if not p.is_relative_to(JOBS) and not p.is_relative_to('/opt/opend-us-options'):
            continue
        if (mixed_review(p) or p in profiles or p == JOBS/'fz1/PACKAGE_CN.md'
                or p.name in {'legs_frozen.json', 'trades.csv'} or any(s.startswith('eval-2026') for s in p.parts)
                or p.suffix not in SOURCE_SUFFIXES and any('2026' in s for s in p.parts)
                or p not in prefixes and any(p.is_relative_to(root) for root in FULL_DATA)):
            raise ValueError(f'Unexpected read across selection boundary: {p}')
    manual = out/'source-opens.log'
    results = sorted(out.glob('*/job-result.json'))
    jobs = {p.parent.name: read_json(p) for p in results}
    if not {'parity', 'replay-job', 'test-full', 'seal-job'} <= jobs.keys() or not audits:
        raise ValueError('Incomplete job or audit evidence')
    if any(jobs[name]['exit_code'] for name in ('parity', 'replay-job', 'test-full', 'seal-job')):
        raise ValueError('An FZ4 job exited nonzero')
    (out/'OPENED_FILES.txt').write_text('\n'.join([
        '人工读取和检查', *sorted(set(manual.read_text(encoding='utf-8').splitlines())), '',
        '自审读取', *map(str, [manual, manifest_path, *results, *audits, *(out/p for p in VERIFICATION),
                               *(out/f'{s}.json' for s in fz2.STAGES)]), '',
        '进程获准读取', *sorted(allowed), '', '进程拦截读取', *sorted(denied), '',
        f'本次自审退出时写入的进程记录 {current_audit}', '',
    ]), encoding='utf-8')
    sections = [
        '# FZ4 自审',
        f'本地提交 `{revision}`。清单 SHA256 `{sha256(manifest_path)}`。'
        f'评分档案 SHA256 `{manifest["scoring_profile"]["sha256"]}`，权限 0400。',
        '五个配置共 25 个种子 0 账户，摘要最大差为 0，账本与掩码 SHA256 全部相同。'
        '参考 B-nb+stop 只补足合并种子，执行、排序和参数沿用已归档 SL7。',
        f'冻结文件 {parity["frozen_files_verified"]}/350 一致，可比账户 134/134 一致。'
        f'另有 {parity["not_applicable"]} 个历史无档项。 [逐账户核验](parity/account-checks.json)',
        table(['回归套件', '运行数', '跳过数', '预期失败', '退出码'],
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
        '回放、封存与冻结核验使用 lab 模式。全量回归按实验台说明使用 codex 模式串行启动六套测试，'
        '子进程启用选择期守卫。 [全量回归](test-full/test-full.json)',
        table(['作业', '退出码', '耗时 s', '内存峰值 MiB'],
              [(name, row['exit_code'], f'{row["elapsed_s"]:.1f}', row['cgroup_peak_mib'])
               for name, row in jobs.items()]),
        f'{len(audits)} 个进程审计文件记录 {len(allowed)} 个获准唯一路径及 {len(denied)} 个拦截唯一路径。'
        '三个指数的原文件只经无缓冲前缀读取器读到 2025-12-31。受保护历史夹具的读取尝试在全量回归中被守卫拦截。'
        '轮次开始的 Git 状态检查仅输出工作树路径及状态，后续 Git 检查限定到新增代码。'
        '审核资料和人工文件读取另有记录。 [打开过的文件清单](OPENED_FILES.txt)',
    ]
    (out/'SELF_REVIEW_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')
