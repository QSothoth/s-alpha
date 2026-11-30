"""Seal the verified FZ2 replay and render the selection-period handoff."""
import argparse
from pathlib import Path
from statistics import fmean

from . import cache, feedback_gate
from .fz2 import ARMS, FIT_MODEL, OUT, SLOTS, STAGES, source_for
from .gt1 import SEAL, paired_stats
from .gt1_report import counts, likeness_table, mean, table, taste_table
from .gt2 import GT2
from .guard import JOBS, L1, L2, ROOT, install_guard, preflight_check, read_json, sha256
from .replay import PROFILE, PROFILE_SHA

ROLES = ('L2.8 主候选', 'L1 主候选', 'L2.8 对照', '风险控制备选', '风险控制备选')
LABELS = ('1 · McInt65_Cuw50', '2 · Sa_C50', '3 · PF1_C50', '4 · BR-c L2.8', '4 · BR-c L1')
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
YEARS = ('2024', '2025')


def stage_dir(out, stage):
    return out / (stage if stage.startswith('cross-') else 'pooled')


def files(paths):
    return {str(path): sha256(path) for path in sorted(set(paths))}


def model_assets(out):
    l2 = read_json(L2 / 'MANIFEST.json')
    models = {}
    for fold, stage in zip(('pooled', 'forward', 'reverse-warm'), STAGES[:3], strict=True):
        for name in ('PF1', 'S-a', FIT_MODEL):
            key = f'{fold}/{name}'
            if name == FIT_MODEL:
                source = SEAL / ('lowdim' if fold == 'pooled' else stage) / 'fits.json'
                record = read_json(source)[key]
                grid = (source.parent if fold == 'pooled' else out / stage) / record['file']
            else:
                source = L2 / 'MANIFEST.json'
                record = l2['folds'][fold][name]
                grid = L2 / record['file']
            if sha256(grid) != record['sha256']:
                raise ValueError(f'Model grid differs from the seal for {key}')
            models[key] = dict(fit_source=str(source), fit_source_sha256=sha256(source),
                               fit=record, training_years=cache.FOLDS[fold],
                               interaction_design=record.get('interactions', name in cache.INTERACTIONS),
                               liquidity_square_option=record.get('liquidity_square'),
                               score_grid=str(grid), score_grid_sha256=record['sha256'])
    return models


def manifest(out, revision, stages):
    pooled = stages['pooled']
    parity = read_json(out / 'parity/account-checks.json')
    tests = read_json(out / 'test-full/test-full.json')
    if (parity['matched'] != {'V3': 104, 'V4': 30} or parity['frozen_files_verified'] != 350
            or sha256(PROFILE) != PROFILE_SHA
            or any(d['guard_denied'] for d in stages.values()) or parity['guards_denied']
            or len(tests['suites']) != 6 or not all(s['success'] and s['exit_code'] == 0 for s in tests['suites'])):
        raise ValueError('Selection boundary or required verification failed')
    for stage, data in stages.items():
        expected = {'pooled': 6, 'next-open': 0}.get(stage, 3)
        if len(data['exact']) != expected or any(c['summary_max_delta'] for c in data['exact'].values()):
            raise ValueError(f'Frozen replay verification incomplete: {stage}')

    lab = Path(__file__).parent
    lab_files = {str(path.relative_to(ROOT)): sha256(path) for path in sorted(lab.rglob('*'))
                 if path.is_file() and '__pycache__' not in path.parts}
    assets = [SEAL / stage / name for stage in ('lowdim', 'highdim', *STAGES[1:4])
              for name in ('spec.json', 'experiment.json')]
    assets += [SEAL / stage / 'fits.json' for stage in ('lowdim', *STAGES[1:4])]
    assets += [GT2 / 'PREREG_CN.md', GT2 / 'PREREG_CN.md.sha256', GT2 / 'SEALED_SPECS.sha256',
               GT2 / 'pooled.json', SEAL.parent / 'SEAL_V2_SUMMARY_CN.md', JOBS / 'e2e2/manifest.json']
    arms = []
    for (name, level), slot, role in zip(ARMS, SLOTS, ROLES, strict=True):
        row = pooled['accounts'][slot]['0']
        arms.append(dict(name=name, role=role, leverage=level, max_gross=float(level[1:]),
                         training_fold='pooled', seeds=list(range(11)),
                         selection_archive=(str(SEAL / source_for('pooled', name) / 'experiment.json')
                                            if slot in SLOTS[:3] else None),
                         spec=pooled['specs'][slot], account_settings=row['settings'],
                         ledger_and_execution_manifest=row['manifest'],
                         seed_zero=dict(summary=row['summary'], ledger_sha256=row['ledger_sha256'],
                                        mask_sha256=row['mask_sha256']),
                         reference_specs={stage: dict(spec=stages[stage]['specs'][slot],
                                                       manifest=stages[stage]['accounts'][slot]['0']['manifest'])
                                          for stage in STAGES[1:]}))
    cache.write_json(out / 'FREEZE.json', dict(
        schema='fz2', instruction='盲评只能读这份清单，不得改任何参数。',
        code_commit=revision, lab_sha256=lab_files,
        base_freeze=dict(path=str(cache.FREEZE), sha256=parity['freeze_sha256'], verified_code_files=350),
        scoring_profile=dict(path=str(PROFILE), sha256=PROFILE_SHA, source='pinned_selection_worktree'),
        selection_inputs=read_json(out / 'pooled/inputs.json'),
        cache_manifests=files([L1 / 'MANIFEST.json', L2 / 'MANIFEST.json']),
        archived_inputs=files(assets), model_assets=model_assets(out),
        replay_evidence=files([stage_dir(out, stage) / f'{stage}.json' for stage in STAGES]),
        execution=dict(initial_equity=1., frequency='daily', scoring='v4',
                       main='前夜名单、偏好和预算。首开在开盘或盘中触发。收盘管理于次开成交。',
                       aud7='成交日同根日 K 先执行可触及的初始止损，再处理收盘管理。',
                       next_open='完整日 K 确认后次开入场，保留相同账户与模型参数；按原生次开模式管理。',
                       sizing='含成本首开风险预算。试仓 ≤15%，证实后加至 25% 目标，主动仓位 ≤30%。',
                       passive_drift='名义杠杆和仓位上限适用于主动成交，收盘盯市可因价格漂移越线。',
                       seed_protocol='冻结 MS1 掩码，种子 0 不遮挡。同档同种子配对。'),
        gates=dict(
            index=dict(mode='R-idx', indexes=['QQQ', 'IWM'], ema_sessions=50, cutoff='prior_close',
                       state='低于均线的指数个数', gross_caps=[2.8, 1.8, 1.], daily_caps=[5, 5, 2]),
            breadth=dict(mode='BR-c', liquidity_floor_usd=65_000_000, extrema_sessions=20,
                         mean_sessions=10, comparison_lag=20, timing='prior_close',
                         trigger='领涨均值严格下降且落后均值严格上升。比较最高/最低价与前 19 个交易日极值。',
                         action='首开笔数上限向下取整减半。首开与加仓的新增毛敞口取 1.8 倍和既有上限的较小值。',
                         L1_risk_cap=.0035),
            feedback=dict(mode='FB-DD', timing='prior_close', drawdown_thresholds=[.15, .25],
                          gross_caps=feedback_gate.GROSS_CAPS, entry_risk_caps=feedback_gate.RISK_CAPS,
                          restore='前夜全平 ≥2R 或收复本档最深回撤的一半，恢复一档。先判实际降档。',
                          state='初始零档，按向下跨过回撤线降档。换到较轻档时重记该档最大回撤，跨年状态连续。',
                          combine='首开风险、首开和加仓的新增敞口取适用上限的较严者。另叠加宽度笔数限制。')),
        candidates=arms,
        independent_review=dict(fit_end='2025-12-31', parameters_locked=True,
                                model_fold='pooled', seeds=list(range(11)),
                                frozen_cases=SLOTS, references=['aud7', 'next-open'],
                                execution='按已封存的账户、模型、门禁、种子、费用和时点原样运行。')))


def score_cell(parts):
    return ' / '.join(f'{parts[key]:.2f}' if parts[key] is not None else '—' for key in PARTS)


def stress_cell(row):
    s = row['summary']
    return f'{s["v4"]:.2f} / {s["compound"]:+.2%} / {s["drawdown"]:.2%}'


def pair_rows(data):
    labels = dict(zip(SLOTS, LABELS, strict=True))
    for slot, paired in data['paired'].items():
        seeds = list(paired['seeds'].values())
        stats = paired_stats(seeds)
        cells = []
        for key, scale in (('v4', 1), ('drawdown', 100), ('compound', 100)):
            stat = stats[key]
            se = '' if stat['se'] is None else f' ± {stat["se"]*scale:.2f}'
            cells.append(f'{stat["delta"]*scale:+.2f}{se}（{stat["positive"]}/{len(seeds)}）')
        yield [labels[slot], labels[paired['reference']], *cells]


def report(out, stages):
    pooled = stages['pooled']
    groups = [list(pooled['accounts'][slot].values()) for slot in SLOTS]
    overview, scores, limits = [], [], []
    for label, rows in zip(LABELS, groups, strict=True):
        summary = lambda key: mean(rows, ('summary', key))
        annual = lambda year, key: mean(rows, ('summary', 'annual', year, key))
        overview.append([label, f'{summary("v4"):.2f}', *(f'{annual(y, "return_"):+.2%}' for y in YEARS),
                         f'{summary("compound"):+.2%}', f'{summary("drawdown"):.2%}', counts(rows),
                         sum(r['summary']['compound'] < 0 for r in rows)])
        for year in YEARS:
            values = {k: mean(rows, ('summary', 'annual', year, 'parts', k)) for k in PARTS}
            scores.append([label, year, f'{annual(year, "v4"):.2f}', score_cell(values)])
        yearly = [y for r in rows for y in r['summary']['annual'].values()]
        limits.append([label, min(y['entries'] for y in yearly), f'{max(y["win"] for y in yearly):.2%}',
                       max(r['max_holdings'] for r in rows), max(r['max_daily'] for r in rows),
                       f'{max(r["realized"]["max_active"] for r in rows):.2%}'])
    a = paired_stats(list(pooled['paired'][SLOTS[3]]['seeds'].values()))
    b = paired_stats(list(pooled['paired'][SLOTS[4]]['seeds'].values()))
    lines = [
        '# FZ2 待考包', '',
        '冻结 L2.8 主候选 McInt65_Cuw50、L1 主候选 Sa_C50、L2.8 对照 PF1_C50。'
        'BR-c 为两档风险备选，均使用 McInt65_Cuw50，L1 配对 Sa_C50。'
        '四个候选共五个账户配置，盲评只按冻结清单执行。 [冻结清单](FREEZE.json)', '',
        '## 2024–25 选择期', '',
        '以下为 11 种子算术均值。两年收益先逐种子复利再取均值。回撤为各账户全期最大回撤的均值。'
        '候选 1–3 引用 SEAL-V2 原账目，并重放种子 0 核对。 [SEAL-V2](../ft-campaign/SEAL_V2_SUMMARY_CN.md)'
        ' · [逐种子账户与合同](pooled/pooled.json)', '',
        table(['配置', 'v4', '2024', '2025', '两年', '最大回撤', '亏年 24/25/任一', '两年累计为负'], overview), '',
        '年度分项顺序为收益、主升段有效覆盖、盈亏比、胜率、空头。破折号代表该年无该评分基准。', '',
        table(['配置', '年度', 'v4', '分项均值'], scores), '',
        '同档同种子配对由 `contract.compare` 生成。固定股票池含事后成分，合同判为 `diagnostic`。'
        '下表按合同原值计算研究差、样本标准误和正向种子数，正回撤差表示回撤收窄。', '',
        table(['配置', '对照', 'Δv4', 'Δ回撤 pp', 'Δ两年收益 pp'], pair_rows(pooled)), '',
        '下表为各配置全部种子的最少年度首开和各项观测上限。主动仓位按首开与加仓后的成交权重。', '',
        table(['配置', '年度首开最少', '年度最高胜率', '同时持仓最多', '单日首开最多', '单票主动峰值'], limits), '',
        '## LK1 与神似标尺', '',
        'LK1 括号内为相对公开值的差距。2025 年持有期来自公开的 7 笔。'
        '神似第八项“两年稳健盈利”看上表两年的收益与亏年种子数，选股审美看下表前三赢家。', '',
        likeness_table(groups, LABELS), '',
        '候选 1 的 2024 年净收益、首开笔数和盈亏比接近公开值，2025 年主要差在净收益、笔数、亏损宽度与持有期。'
        'L1 主候选的胜率与持仓数接近公开值，2024 年平均赢及两年的盈亏比、收益和首开笔数偏低。'
        'PF1 命中较多公开赢家，2025 年段外贡献为负。BR-c 两档的回撤达神似线，L1 的全期胜率和平均赢低于神似区间。', '',
        taste_table(LABELS, groups), '',
        '## 双向跨年、AUD7 和次开参考', '',
        '全部为种子 0，格内依次为 v4、该段净收益、最大回撤。24→25 和 25→24 用各自冻结训练折、空账户起跑。'
        'AUD7 用成交日先止损。次开走实验台原生完整日 K 确认后次开队列，沿用候选的模型与门禁。', '',
        table(['配置', '24→25', '25→24', 'AUD7', '次开'], [
            [label, *(stress_cell(stages[stage]['accounts'][slot]['0']) for stage in STAGES[1:])]
            for slot, label in zip(SLOTS, LABELS, strict=True)]), '',
        '跨年低维矩阵使用冻结系数重建，SHA256 和封存矩阵一致。候选 1–3 在合并、双向跨年及 AUD7 的种子 0 摘要差均为 0，'
        '账本与遮挡掩码指纹一致。 [正向](cross-forward/cross-forward.json) · [反向](cross-reverse-warm/cross-reverse-warm.json)'
        ' · [AUD7](pooled/aud7.json) · [次开](pooled/next-open.json)', '',
        '## 门禁为何保留为备选', '',
        'GT1 的 FB-DD 在 L2.8 快轨改善回撤 4.34 pp，收益只保留 72.6%，v4 差 −1.10。'
        'GT2 的 BR-c 快轨改善 8.86 pp，收益只保留 68.0%，v4 差 −3.22，L1 当时的 Sa_C50 底座还在预检削弱了 6 段。'
        'GT3 的同票重复止损只占 L2.8 最大峰谷净损失 3.91%，低于预登记停线，CD-2 种子 0 还挡掉了 OKLO 的盈利重入。'
        f'本轮 BR-c 扩到 11 种子，L2.8 相对主候选的回撤差 {a["drawdown"]["delta"]*100:+.2f} pp、'
        f'v4 差 {a["v4"]["delta"]:+.2f}，两年收益保留 {a["compound"]["candidate"]/a["compound"]["reference"]:.1%}。'
        f'L1 相对 Sa_C50 的回撤差 {b["drawdown"]["delta"]*100:+.2f} pp、v4 差 {b["v4"]["delta"]:+.2f}，'
        f'两年收益保留 {b["compound"]["candidate"]/b["compound"]["reference"]:.1%}。'
        'L2.8 正向跨年转亏，L1 AUD7 小亏。两档继续保留原主候选。'
        ' [GT1](../gt1/REPORT_CN.md) · [GT2](../gt2/REPORT_CN.md) · [GT3](../gt3/REPORT_CN.md)', '',
        '## 风险', '',
        '- L2.8 主候选的前三赢家与公开段重合 13/33，低于 PF1 的 31/33。它在公开段内及段外都赚钱，仍须分别看重合与收益。',
        '- K-pre 对同根日 K 的成交与止损先后敏感。AUD7 和次开给出不同执行时点下的读数。',
        '- 股票池事后确定。主动单票和名义毛敞口有上限，收盘价格漂移可能推高峰值。',
        '- 历史盲区事故有 SL4 读到一条 2026 台账、GT2 读到全景页的 2026 旧摘要。两次均未进入运算。'
        '真正前向证据来自冻结后的看板记录。 [本轮自审](SELF_REVIEW_CN.md)', '',
        '## 盲评指标', '',
        '- v4 及其可计分分项、净收益、最大回撤、盈利与亏损种子数。',
        '- 首开笔数、胜率、平均赢亏、盈亏比、持有期、同时持仓和每日首开数。',
        '- 首开及加仓主动权重、收盘单票峰值、毛敞口、赢家峰值仓位。',
        '- 公开段的同票同日和近日期命中、首半段首开、段内资本占比、收益捕获、前三赢家重合。',
        '- 同档同种子配对、门禁触发和削弱段、AUD7 与次开敏感度。', '',
        '## 逐种子记分', '',
        '分项顺序与上文相同。前三按已平净盈利排序，星号表示交易窗口与该票公开段重合。', '',
    ]
    for label, rows in zip(LABELS, groups, strict=True):
        lines += [f'### {label}', '', table(['种子', 'v4', '2024 v4 / 分项', '2025 v4 / 分项', '前三赢家'], [
            [r['seed'], f'{r["summary"]["v4"]:.2f}',
             *(f'{r["summary"]["annual"][y]["v4"]:.2f} ｜ {score_cell(r["summary"]["annual"][y]["parts"])}'
               for y in YEARS),
             ' / '.join(w['code'].removeprefix('US.') + ('*' if w['known_leg'] else '') for w in r['taste'])]
            for r in rows]), '']
    (out / 'PACKAGE_CN.md').write_text('\n'.join(lines), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--revision', required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    preflight_check(out, (out,))
    install_guard(out, (out,), (L1, L2, SEAL / 'lowdim'))
    data = {stage: read_json(stage_dir(out, stage) / f'{stage}.json') for stage in STAGES}
    manifest(out, args.revision, data)
    report(out, data)


if __name__ == '__main__':
    main()
