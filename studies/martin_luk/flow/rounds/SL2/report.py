"""Render the paired results and independently reconcile the finished ledgers."""
import argparse
from collections import defaultdict
import csv
from itertools import product
from statistics import fmean, median

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.E2E1.report import table
from studies.martin_luk.flow.rounds.LK1 import likeness
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines
from studies.martin_luk.flow.rounds.SL1.report import SOURCE

from .fit import BASE, CORE, FA, FOLDS, MODELS, SA, SB, SC, STAGES, coefficients
from .replay import ARMS, FAST, LEVELS, archive_pooled, cases, ea
from .runtime import OUT, ROOT, WORK, require_limits

PAIR_FIELDS = (
    ('v4', 'v4', '.2f'), ('coverage_2024', '覆盖 2024', '.2f'),
    ('coverage_2025', '覆盖 2025', '.2f'), ('entry', '段内首开数', '.2f'),
    ('held', '段内持有数', '.2f'), ('early_entry', '及时首开数', '.2f'),
    ('half', '吃到一半的段', '.2f'), ('half_2025', '2025 吃到一半的段', '.2f'),
    ('money_share', '段内资金', '.2%'), ('inside', '2025 段内贡献', '+.2%'),
    ('outside', '2025 段外贡献', '+.2%'), ('finance', '2025 融资成本', '.2%'), ('drawdown', '回撤', '.2%'),
    ('2024', '2024 收益', '+.2%'), ('2025', '2025 收益', '+.2%'),
    ('compound', '两年累计', '+.2%'), ('win_rate', '胜率', '.2%'),
    ('mean_win', '平均赢', '+.2%'), ('mean_loss', '平均亏', '+.2%'),
    ('payoff', '盈亏比', '.2f'), ('winner_peak', '赢家仓位', '.2%'),
)
YEAR_TITLES = {'forward': ('2024→2025', '2025'), 'reverse-warm': ('2025→2024', '2024')}
FA_FIELDS = ('cuw_executed', 'weak_added', 'weak_avoided', 'entry_proof_add')
FA_LABELS = ('C-uw 实际次开退出', '新增次开退出', '跳过 C-50 次开退出', '首日证实次开加仓')


def read_json(name):
    return ea.reading(OUT / f'{name}.json')


def pair_cell(rows, name, fmt):
    values = [r['metrics'][name] for r in rows]
    return ' → '.join(format(fmean(r[k] for r in values), fmt) for k in ('reference', 'candidate'))


def verify_ledgers(rows, runs):
    count = 0
    for fold, run in runs.items():
        seen = set()
        for tape in ea.read_rows(OUT / f'ledgers-{fold}.jsonl.gz'):
            key = (fold, tape['model'], tape['leverage'], tape['seed'])
            assert key not in seen
            seen.add(key)
            row = rows[key]
            days = tape['curve']['days']
            guard_dates(days)
            assert (days[0], days[-1]) == tuple(row['manifest']['period']) == tuple(run['period'])
            for trade in tape['trades']:
                guard_dates((trade['signal_day'], trade['entry'], trade['exit']))
                for event in trade['executions']:
                    guard_dates(event[k] for k in ('time', 'signal_day', 'proof_day') if event.get(k))
            assert ea.Q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']
        assert len(seen) == run['accounts'] and run['timing_unknown'] == 0
        count += len(seen)
    return count


def feature_tables(fits):
    with (OUT / 'coefficients.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(('fold', 'model', 'feature', 'state', 'basis', 'coefficient'))
        for name, fit in fits.items():
            writer.writerows((name, *row) for row in coefficients(fit['arms']))
    groups = defaultdict(list)
    for model, name, state, _, value in coefficients(fits['pooled']['arms']):
        if not state or name in STAGES:
            groups[state or name, model].append(value)
    return table(['合并拟合列', 'PF1', 'S-a / S-a+F-a', SB, SC], (
        [name, *('／'.join(f'{v:+.4f}' for v in groups[name, a]) or '—' for a in MODELS)]
        for name in dict.fromkeys(name for name, _ in groups)))


def source_table():
    rows = [[name, *SOURCE[name]] for name in (*CORE, *STAGES)]
    rows.extend((
        ['50M 观察资格', 'Martin 原话', '2025-11-25 直播 56ECvN_79n0 00:20:57，完整 20 日均成交额下限'],
        ['PF1 / S-a 特征保留与删减', 'SL1／PFH1', 'S-a 整族移除 14 个波动压缩列，其余列沿 SL1 的逐列出处'],
        ['秩二次基、成交额单调秩、缺失项、L2', '研究编码', '拟合偏好，三级阶段分开编码；低维版只保留阶段截距'],
        ['C-uw', '原话／KF1 日 K 适配', '快速处理失败仓，入场日收盘低于成本且 CLoc 未达 0.60 时次开退出'],
        ['首日证实', '原话／KF1 日 K 适配', '确认 +1R 和 EMA9 后加仓，首日晚判断，次开成交'],
        ['K-pre、R-idx、资金截单', 'QO1／SL1', '前夜定触发、风险锚和名额，按既有资金前缀挂单'],
    ))
    return table(['列或机制', '出处类型', '日 K 口径'], rows)


def render(report_decision, risk):
    fits = {fold: read_json(f'fit-{fold}') for fold in FOLDS}
    gates = {fold: read_json(f'preflight-{fold}') for fold in FOLDS}
    runs = {fold: read_json(f'replay-{fold}') for fold in FOLDS}
    rows = {(fold, r['model'], r['leverage'], r['seed']): r
            for fold in FOLDS for r in ea.read_rows(OUT / f'accounts-{fold}.jsonl')}
    verified = verify_ledgers(rows, runs)
    archives = archive_pooled()
    gate = gates['pooled']
    passed = gate['evaluated']
    shown = (BASE, SA, *passed)
    groups, pairs = defaultdict(list), defaultdict(list)
    for (fold, arm, level, seed), row in rows.items():
        if fold == 'pooled':
            groups[arm, level].append(row)
    for (arm, level, seed), row in archives.items():
        if arm == SA:
            groups[arm, level].append(row)
    assert all(sorted(r['seed'] for r in groups[a, level]) == list(FAST) for a, level in product(shown, LEVELS))
    for row in ea.read_rows(OUT / 'pairs-pooled.jsonl'):
        for metric in row['metrics'].values():
            assert metric['kind'] == 'diagnostic' and metric['delta'] is None
        pairs[row['model'], row['reference'], row['leverage']].append(row)
    assert sum(map(len, pairs.values())) == runs['pooled']['pairs']
    assert all(sorted(r['seed'] for r in rows_) == list(FAST) for rows_ in pairs.values())

    starts = []
    for a in ARMS:
        if a not in passed:
            starts.append(f'{a} 的及时前四为 {gate["arms"][a]["top4"]}/28，止于预检')
            continue
        starts.append(a + ' 的 ' + '、'.join(f'{level} {pair_cell(pairs[a, BASE, level], "v4", ".2f")}'
                                                 for level in LEVELS))

    focus = [g for g in gate['segments'] if g['code'] in ('US.TSLA', 'US.AMPX')]
    assert len(focus) == 2
    legacy_cases = {}
    for tape in ea.read_rows(OUT.with_name('sl1') / 'ledgers-pooled.jsonl.gz'):
        if tape['model'] == SA:
            key = (SA, tape['leverage'], tape['seed'])
            assert ea.Q.digest([tape['trades'], tape['curve']]) == archives[key]['ledger_sha256']
            days = tape['curve']['days']
            # Segment ordinals in the frozen context include the 2023 warmup.
            offset = focus[0]['first'] - days.index(focus[0]['first_date'])
            legacy_cases[key] = cases(tape, focus, [''] * offset + days,
                                      {day: d + offset for d, day in enumerate(days)})
    assert set(legacy_cases) == set(product((SA,), LEVELS, FAST))

    def focus_rows():
        for g, arm in product(focus, gate['arms']):
            item = gate['arms'][arm]['cases'][g['key']]
            actual = []
            for level in LEVELS:
                if arm not in shown:
                    actual.append('门禁')
                    continue
                records = [legacy_cases[arm, level, s] if arm == SA else rows['pooled', arm, level, s]['segments']
                           for s in FAST]
                actual.append('／'.join((r[g['key']]['first'] or '—') + ('*' if r[g['key']]['timely'] else '')
                                       for r in records))
            yield [g['code'], g['first_date'], arm, f'{item["floor50_days"]}/{item["window"]}',
                   *(item[k] or '—' for k in ('listed', 'pending', 'top4', 'touch4')), *actual]

    def annual():
        for arm, level in product(shown, LEVELS):
            results = groups[arm, level]
            annuals = [[r['summary']['annual'][year]['return_'] for r in results] for year in ea.YEARS]
            yield [arm, level, *('／'.join(f'{v:+.2%}' for v in a) for a in annuals),
                   sum(x > 0 and y > 0 for x, y in zip(*annuals, strict=True)),
                   sum(all(r['hard'].values()) for r in results),
                   f'{fmean(r["summary"]["drawdown"] for r in results):.2%}',
                   f'{max(r["realized"]["max_active"] for r in results):.2%}',
                   f'{max(r["likeness"]["single_peak"] for r in results):.2%}']

    def cross():
        for fold, (label, year) in YEAR_TITLES.items():
            paired = {(r['model'], r['leverage']): r['metrics']['v4']
                      for r in ea.read_rows(OUT / f'pairs-{fold}.jsonl')}
            assert len(paired) == runs[fold]['pairs']
            for arm, level in product(gates[fold]['arms'], LEVELS):
                row = rows[fold, arm, level, 0]
                upstream = gates[fold]['arms'][arm]
                scoped = row['year_scope']
                score = f'{row["summary"]["v4"]:.2f}'
                if arm != BASE:
                    pair = paired[arm, level]
                    assert pair['kind'] == 'diagnostic' and pair['candidate'] == row['summary']['v4']
                    score += f' ({pair["candidate"]-pair["reference"]:+.2f})'
                yield [label, arm, level, upstream['n'], *(upstream[k] for k in ('listed', 'pending', 'top4', 'touch4')),
                       sum(case['timely'] for case in scoped['cases'].values()), f'{scoped["share"]:.2%}',
                       score,
                       f'{row["summary"]["annual"][year]["return_"]:+.2%}', f'{row["summary"]["drawdown"]:.2%}']

    activation = table(['档位', '种子', *FA_LABELS], (
        [lev, seed, *(rows['pooled', FA, lev, seed]['fa'][k] for k in FA_FIELDS)]
        for lev, seed in product(LEVELS, FAST)))
    source = ROOT.parents[2] / 'notes' / 'RULES_CN.md'
    report = '\n\n'.join((
        '# SL2 · 低维核心和首日证实',
        '相对 C-50 / PF1 底座，选择期三种子配对为 ' + '，'.join(starts) + '。',
        report_decision.rstrip('。') + '。',
        risk.rstrip('。') + '。',
        '## LK1 · 像不像他与神似标尺',
        table(['取值', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
              likeness_lines(groups, shown)),
        '每个合并账户取种子 0、1、2 的均值。赢家仓位取已平盈利多头的收盘峰值仓位中位。'
        '主动部署仓位和收盘漂移分列。' + likeness.sources(),
        '## 跑前预检',
        table(['取值', '日均名单', '及时名单／28', '及时可挂／28', '及时前四／28', '前四触价／28', '回放'],
              ([arm, f'{g["width"]:.2f}', *(g[k] for k in ('listed', 'pending', 'top4', 'touch4')),
                'SL1 对照' if arm == SA else '底座' if arm == BASE else '通过' if g['pass'] else '止步']
               for arm, g in gate['arms'].items())),
        f'静态预检耗时 {gate["seconds"]:.2f} 秒。低于底座 18 段的一半才淘汰。及时窗到该段交易日中点。'
        '下表实买按种子 0／1／2 列各段首笔，星号为及时买到。 [完整 28 段](preflight-pooled.json)',
        table(['代码', '段首', '取值', '≥50M 日／及时窗', '首次名单', '首次可挂', '首次前四', '首次前四触价',
               'L2.8 实买', 'L1 实买'], focus_rows()),
        '## 合并拟合配对',
        table(['取值', '对照', '档位', *(label for _, label, _ in PAIR_FIELDS)], (
            [arm, ref, level, *(pair_cell(pair, name, fmt) for name, _, fmt in PAIR_FIELDS)]
            for (arm, ref, level), pair in pairs.items())),
        '覆盖分沿冻结 v4。段外是 2025 年初权益口径的逐日盯市贡献，含成交费，融资单列。'
        '历史冻结股票池含事后成分，合同将本轮配对记为选择期诊断。 [逐种子配对](pairs-pooled.jsonl)',
        table(['取值', '档位', '2024 种子 0／1／2', '2025 种子 0／1／2', '两年各盈利／3', '硬线全过／3',
               '均值回撤', '主动部署峰值', '收盘单票峰值'], annual()),
        table(['取值', '档位', '前三赢家样本', '前夜 20 日成交额中位数', '前夜 ADR 中位数', '重叠公开段', '前三占正利润'], (
            [arm, level, len(winners), f'${median(w["turnover"] for w in winners)/1e6:.1f}M',
             f'{median(w["adr"] for w in winners):.2%}', sum(w['known_leg'] for w in winners),
             f'{fmean(r["top3_share"] for r in groups[arm, level]):.2%}']
            for arm, level in product(shown, LEVELS)
            for winners in [[w for r in groups[arm, level] for w in r['taste']]])),
        '## F-a 生效次数',
        activation,
        '新增与跳过按同一笔 F-a 成交套用 C-50 与 C-uw 判定，属于规则触发计数。首日加仓列只计次日开盘实际成交。',
        '## 普通跨年参考',
        table(['训练→评估', '取值', '档位', '公开段数', '及时名单', '可挂', '前四', '前四触价', '及时实买',
               '段内资金', 'v4（比同折底座）', '评估年收益', '回撤'], cross()),
        '种子 0，两折独立用训练年标签、参考秩和定宽，在评估年空仓起跑。使用同一份 2023 年起常规暖机矩阵，'
        '保留全部股票代码。同一样本期做的方向参考。 [2024→2025](accounts-forward.jsonl) · [2025→2024](accounts-reverse-warm.jsonl)',
        '## 系数',
        '技术列依次为秩、二次秩、缺失项。25 维模型的成交额二次系数固定为零。'
        '阶段行列偏空、中性、偏多和缺值截距，PF1／S-a 的交互见完整系数。 [三折全系数](coefficients.csv)',
        feature_tables(fits),
        '## 出处',
        source_table(),
        f'[Martin 原话]({source}) · [用户原话](/opt/opend-us-options/docs/USER_VIEWS_CN.md) · '
        '[SL1 逐列出处](../sl1/REPORT_CN.md) · [KF1](../kf1/REPORT_CN.md)',
        '## 账本与风险',
        table(['取值／档位', '当日风险口径', '首开数', 'P95', 'P99', '最差'], (
            [arm, '收盘损失' if key == 'close' else '全日 Low 暴露', numbers['n'],
             *(f'{numbers[k]:.2%}' for k in ('p95', 'p99', 'max'))]
            for arm, group in read_json('tails').items() for key, numbers in group.items())),
        '全日 Low 暴露含可能出现在成交前的低点。各账户主要输入和源码摘要见运行记录。'
        ' [预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · [合并账户](accounts-pooled.jsonl) · '
        '[压缩账本](ledgers-pooled.jsonl.gz) · [尾部统计](tails.json) · [运行记录](stage-status.log)',
    )) + '\n'

    pooled = fits['pooled']
    assert not WORK.exists()
    review = '\n\n'.join((
        '# SL2 自审',
        '## 跑前核验输出',
        table(['取值', '最终原始输入', '有效原始输入（含截距）', '成交额主秩系数', '三级行情'],
              ([arm, len(pooled['arms'][arm]['columns']), len(pooled['effective'][arm]),
                f'{pooled["effective"][arm]["dollar_vol20_M"]["rank"]:+.6f}', '大盘／板块 ETF／个股各有有效状态差']
               for arm in MODELS)),
        '完整入模清单和全部非零系数在每折开跑账户前输出。PF1 与 S-a 复算参考秩和分数，参数、定宽、标签与 SL1 一致。'
        ' [合并](fit-pooled.log) · [正向](fit-forward.log) · [反向](fit-reverse-warm.log) · [全系数](coefficients.csv)',
        f'静态预检 {gate["seconds"]:.2f} 秒。同档种子 0 的 F-a 机制核验回放在其他账户前运行，结果复用。 [回放日志](replay-pooled.log)',
        activation,
        '## 时点与边界',
        '名单、偏好、三级行情、周线、20 日成交额完整窗口、触发与风险锚及资金预留均用 d−1 或更早。'
        '当天开高用于判定前夜订单触价，C-uw 和首日证实使用已完成的当天日 K，交易发生在下一开盘。'
        '合并拟合使用整个选择期标签，属于同段研究。跨年分别冻结其训练年的参数。',
        table(['代码', '决策日', '日 K 截点', '完成周截点', '独立前缀重算列'],
              ([r[k] for k in ('code', 'decision', 'cutoff', 'week', 'columns')] for r in pooled['prefixes'])),
        f'核对 {verified} 个新账本的资金、仓位、事件日期及摘要，合并底座六个账本与 SL1 摘要一致。'
        '盘口只用日 K，时点未知为零。源行情止于 2025-12-31，指数 CSV 以无读前缓存方式在末日行结束即停。'
        '行情、标签和留出账本都没有读 2026，混期原文件没有整文件哈希。仓库测试通过选择期守卫执行。'
        ' [测试与阶段日志](stage-status.log)',
        '## 资源',
        f'CPU 1、80% 配额、单进程单线程、850 MiB cgroup 限额、禁交换。'
        f'特征峰值 RSS {pooled["feature_rss_mib"]:.1f} MiB，拟合峰值 {max(r["rss_mib"] for r in fits.values()):.1f} MiB，'
        f'回放峰值 {max(r["rss_mib"] for r in runs.values()):.1f} MiB。常规暖机特征只重建一次，工作数组已清理。',
    )) + '\n'
    (OUT / 'REPORT_CN.md').write_text(report, encoding='utf-8')
    (OUT / 'SELF_REVIEW_CN.md').write_text(review, encoding='utf-8')


if __name__ == '__main__':
    require_limits()
    parser = argparse.ArgumentParser()
    parser.add_argument('--decision', required=True)
    parser.add_argument('--risk', required=True)
    args = parser.parse_args()
    render(args.decision, args.risk)
