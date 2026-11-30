"""Seal FZ3 evidence and render the selection-period handoff."""
import argparse
from pathlib import Path
import shutil

from . import cache, fz2, ps1
from .fz2_report import PARTS, YEARS, files, model_assets, score_cell, stage_dir, stress_cell
from .fz3 import OUT, PS_PINS, RS_ARMS, SLOTS, STAGES, pinned_json
from .gt1_report import counts, likeness_table, mean, table, taste_table
from .guard import L1, L2, ROOT, install_guard, preflight_check, read_json, sha256
from .regime_sizing import BUDGETS
from .replay import PROFILE_SHA

ROLES = ('L2.8 主候选', 'L1 主候选', 'L2.8 对照', *('备选，选择期内未转正',)*3)
LABELS = ('L2.8 McInt65_Cuw50', 'L1 Sa_C50', 'L2.8 PF1_C50', 'L2.8 BR-c', 'L2.8 RS-b', 'L1 RS-a')


def verify(out, stages):
    parity = read_json(out / 'parity/account-checks.json')
    tests = read_json(out / 'test-full/test-full.json')['suites']
    if (parity['matched'] != {'V3': 104, 'V4': 30} or parity['frozen_files_verified'] != 350
            or parity['guards_denied'] or len(tests) != 6
            or not all(row['success'] and row['exit_code'] == 0 for row in tests)):
        raise ValueError('Required parity or regression verification did not pass')
    for stage, result in stages.items():
        expected_exact = set(SLOTS) - ({SLOTS[4]} if stage != 'pooled' else set())
        if (result['stage'] != stage or set(result['accounts']) != set(SLOTS) or result['guard_denied']
                or set(result['exact']) != expected_exact
                or any(item['summary_max_delta'] != 0 for item in result['exact'].values())):
            raise ValueError(f'Invalid replay evidence: {stage}')


def regime_config():
    fields = ('gross', 'entry_risk', 'daily_entries', 'max_holdings')
    return dict(
        replaces='R-idx', timing='prior_close', indexes=['QQQ', 'IWM'], emas=[21, 50],
        sensor_models={'L2.8': 'M-c-int-65m', 'L1': 'PF1'},
        sensor='同档同折的底座挂单股票池和排序，按前夜打分取有限值前十。沿用其流动性门槛。',
        breakout='当日最高价严格高于前日最高价，且当日有有效收盘价。',
        confirmation='突破日 CLoc ≥0.6 当天成功，否则次日收盘严格更高才成功，缺价为失败。',
        window=dict(dates=10, minimum_confirmed=5, initial_rate=.4,
                    timing='只用截至前夜已确认的突破。每个回放从评估期首日的挂单累积。'),
        states=dict(S1='两个指数均严格高于 EMA21，且延续率 ≥50%',
                    S4='两个指数均严格低于 EMA50，且延续率 <30%',
                    S3='其他情况下任一指数严格低于 EMA50 或延续率 <30%',
                    S2='其余情况'),
        budgets={level: {f'S{i}': dict(zip(fields, values, strict=True))
                         for i, values in enumerate(BUDGETS[level], 1)} for _, level, _ in RS_ARMS},
        use='状态每日重算。首开风险含双边费，用于预留与成交。新增敞口约束首开和加仓。持仓数上限约束首开。',
        exits='沿用底座管理、退出和维持保证金流程。',
        RS_a=dict(fast_unlock=False),
        RS_b=dict(fast_unlock=True, trigger_r=1, days=1,
                  rule='S3/S4 开的多仓仍持有，收盘首次达首开价加初始止损价差。每单仅确认一次。'
                       '确认日处于 S3/S4，次日取原始状态与确认日状态上调一档中较强者。'))


def manifest(out, revision, stages, previous):
    profile_copy = out / 'profile.pinned.json'
    source = fz2.OUT / profile_copy.name
    if sha256(source) != previous['scoring_profile']['sha256'] or sha256(source) != PROFILE_SHA:
        raise ValueError('FZ2 pinned scoring profile differs from the selection runtime')
    if not profile_copy.exists():
        shutil.copyfile(source, profile_copy)
        profile_copy.chmod(0o400)
    if sha256(profile_copy) != PROFILE_SHA or profile_copy.stat().st_mode & 0o222:
        raise ValueError('FZ3 scoring profile is writable or differs from FZ2')

    lab = Path(__file__).parent
    lab_files = {str(p.relative_to(ROOT)): sha256(p) for p in sorted(lab.rglob('*'))
                 if p.is_file() and '__pycache__' not in p.parts}
    models = model_assets(out)
    for key, model in models.items():
        model['training_years'] = list(model['training_years'])
        if {k: v for k, v in model.items() if k != 'score_grid'} != {
                k: v for k, v in previous['model_assets'][key].items() if k != 'score_grid'}:
            raise ValueError(f'FZ3 model differs from FZ2: {key}')

    arms = []
    for slot, role in zip(SLOTS, ROLES, strict=True):
        cases = {}
        for stage, result in stages.items():
            row = result['accounts'][slot]['0']
            cases[stage] = dict(spec=result['specs'][slot], settings=row['settings'],
                                ledger_and_execution_manifest=row['manifest'], archive=result['origins'][slot],
                                seeds=list(map(int, result['accounts'][slot])),
                                seed_zero={key: row[key] for key in ('summary', 'ledger_sha256', 'mask_sha256')},
                                replay_check=result['exact'].get(slot))
        pooled = cases['pooled']
        arms.append(dict(name=slot.rsplit(' ', 1)[0], leverage=slot.rsplit(' ', 1)[1], role=role,
                         max_gross=pooled['settings']['max_gross'],
                         regime_sizing=pooled['spec']['name'] if slot in SLOTS[4:] else None, cases=cases))

    return dict(schema='fz3', instruction='盲评只能读这份清单，不得改任何参数。',
                code_commit=revision, lab_sha256=lab_files, base_freeze=previous['base_freeze'],
                scoring_profile=dict(path=profile_copy.name, sha256=PROFILE_SHA, source=str(source)),
                selection_inputs=previous['selection_inputs'], cache_manifests=previous['cache_manifests'],
                archived_inputs={str(fz2.OUT/'FREEZE.json'): ps1.FZ2_SHA, **previous['replay_evidence'],
                                 **{str(path): value for path, value in PS_PINS.items()}},
                model_assets=models, execution=previous['execution'], gates=dict(previous['gates'], regime=regime_config()),
                candidates=arms,
                replay_evidence=files(stage_dir(out, stage) / f'{stage}.json' for stage in STAGES),
                verification=files([out/'parity/account-checks.json', out/'test-full/test-full.json']),
                independent_review=dict(previous['independent_review'], frozen_cases=SLOTS,
                                        roles=dict(zip(SLOTS, ROLES, strict=True))))


def report(out, stages):
    groups = [list(stages['pooled']['accounts'][slot].values()) for slot in SLOTS]
    overview, scores = [], []
    for label, role, rows in zip(LABELS, ROLES, groups, strict=True):
        annual_returns = [mean(rows, ('summary', 'annual', year, 'return_')) for year in YEARS]
        overview.append([label, role, f'{mean(rows, ("summary", "v4")):.2f}',
                         *(f'{value:+.2%}' for value in annual_returns),
                         f'{mean(rows, ("summary", "compound")):+.2%}',
                         f'{mean(rows, ("summary", "drawdown")):.2%}', counts(rows),
                         sum(r['summary']['compound'] < 0 for r in rows)])
        for year in YEARS:
            path = ('summary', 'annual', year)
            parts = {key: mean(rows, (*path, 'parts', key)) for key in PARTS}
            scores.append([label, year, f'{mean(rows, (*path, "v4")):.2f}', score_cell(parts)])

    (out / 'PACKAGE_CN.md').write_text('\n'.join([
        '# FZ3 待考包', '',
        '冻结 2024–25 选择期的两档主候选、一个对照和三个备选。独立盲评按冻结清单运行。 [冻结清单](FREEZE.json)', '',
        '## 11 种子合并', '',
        '读数为种子 0–10 的算术均值。两年收益先逐种子复利，再取均值。回撤为各账户全期最大回撤的均值。 '
        '[FZ2](../fz2/PACKAGE_CN.md) · [PS1](../ps1/REPORT_CN.md) · [逐种子读数](pooled/pooled.json)', '',
        table(['配置', '身份', 'v4', '2024', '2025', '两年', '最大回撤', '亏年 24/25/任一', '两年累计为负'], overview), '',
        '年度分项顺序为收益、主升段有效覆盖、盈亏比、胜率、空头。破折号表示无该年评分基准。', '',
        table(['配置', '年度', 'v4', '分项均值'], scores), '',
        '## LK1、神似标尺与前三赢家', '',
        'LK1 括号显示相对公开值的差距。2025 持有期参照来自 7 笔公开交易。神似的两年稳健盈利见收益和亏年表，选股审美见前三赢家表。', '',
        likeness_table(groups, LABELS), '', taste_table(LABELS, groups), '',
        '## 双向跨年、AUD7 与次开', '',
        '均为种子 0。每格依次为 v4、净收益和最大回撤。跨年按各自冻结训练折空仓起跑。AUD7 为成交日先止损。次开在完整日 K 确认后入场。', '',
        table(['配置', '24→25', '25→24', 'AUD7', '次开'], [
            [label, *(stress_cell(stages[stage]['accounts'][slot]['0']) for stage in STAGES[1:])]
            for label, slot in zip(LABELS, SLOTS, strict=True)]), '',
        'RS-b 的四项压力读数是本轮新增诊断。其余 26 个已有口径重放种子 0，摘要差为 0，账本与掩码 SHA256 一致。 '
        '[正向](cross-forward/cross-forward.json) · [反向](cross-reverse-warm/cross-reverse-warm.json) · '
        '[AUD7](pooled/aud7.json) · [次开](pooled/next-open.json)', '',
        '## 本阶段结论', '',
        'GT1 的 FB-DD 与 GT2 的 BR-c 收窄回撤，同时损失收益。BR-c L2.8 的 11 种子平均回撤收窄 8.91 pp，'
        '两年收益保留 71.2%，正向跨年转亏。GT3 的同票重复止损只占峰谷净损失的 3.91%，冷却还挡掉盈利重入。'
        'PS1 的 L2.8 RS-b 收窄回撤 2.90 pp，低于 3 pp 门槛。本轮补跑时，RS-b 正向跨年及 AUD7 改善，'
        '反向跨年与次开 v4 分别低 11.85 和 2.35 分。L1 RS-a 在合并期同时改善 v4、收益和回撤，'
        'PS2 的两向跨年 v4 与收益均退步，次开 v4 低 2.30 分。PS2 的 L2.8 RS-d 只收窄 0.01 pp，前三赢家净利保留 75.26%。'
        '两档主候选维持冻结配置。 [GT1](../gt1/REPORT_CN.md) · [GT2](../gt2/REPORT_CN.md) · '
        '[GT3](../gt3/REPORT_CN.md) · [PS1](../ps1/REPORT_CN.md) · [PS2](../ps2/REPORT_CN.md)', '',
        '## 风险', '',
        '- L2.8 主候选的前三赢家与公开段重合 13/33。',
        '- 同根日 K 内的成交与止损先后会影响结果，见 AUD7 和次开读数。',
        '- 股票池含事后成分。冻结合同将选择期配对判为诊断。',
        '- 历次盲区事故发生在 SL4、GT2 和 PS1 第 0 步。三次均未进入运算。 [自审](SELF_REVIEW_CN.md)', '',
        '## 盲评指标', '',
        '- v4、计分分项、净收益、最大回撤、亏年种子数。',
        '- 首开笔数、胜率、平均赢亏、盈亏比、持有期、同时持仓、每日首开。',
        '- 主动单票仓位、收盘单票峰值、毛敞口、赢家峰值仓位。',
        '- 公开段同票同日与邻日命中、首半段首开、段内资本占比、收益捕获、前三赢家重合。',
        '- 同档同种子配对差、门禁触发、首半段削弱、AUD7 和次开敏感度。', '',
    ]), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=OUT)
    parser.add_argument('--revision', required=True)
    args = parser.parse_args()
    out = args.out.resolve()
    preflight_check(out, (out,))
    selection, _ = cache.selection_inputs()
    install_guard(selection, (out,), (L1, L2, ps1.SEAL/'lowdim'))
    previous = pinned_json(fz2.OUT/'FREEZE.json', ps1.FZ2_SHA)
    stages = {stage: read_json(stage_dir(out, stage) / f'{stage}.json') for stage in STAGES}
    verify(out, stages)
    frozen = manifest(out, args.revision, stages, previous)
    report(out, stages)
    cache.write_json(out/'FREEZE.json', frozen)
    (out/'FREEZE.json').chmod(0o444)
    (out/'PACKAGE_CN.md').chmod(0o444)


if __name__ == '__main__':
    main()
