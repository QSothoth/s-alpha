"""Verify the sealed E2E17 ledgers and render the paired readings."""

from collections import Counter
from math import isclose
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import show, table
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows
from studies.martin_luk.flow.rounds.LK1 import likeness

from .policy import EXIT
from .run import (
    ACCOUNTS, ARMS, BASE, LEDGERS, OUT, PREFLIGHT, ROOT,
    archive_rows, cases, ea, identity, key, paired, pools,
)

BANDS = (
    ('win_rate', '胜率', (.20, .30), '.2%'),
    ('mean_win', '平均赢', (.18, .25), '+.2%'),
    ('mean_loss', '平均亏', (-.06, -.04), '+.2%'),
    ('payoff', '盈亏比', (3, 4), '.2f'),
    ('lk1/concurrent_mean', '同时持仓均值', (5, 8), '.2f'),
    ('winner_peak', '赢家仓位（收盘峰值中位）', (.20, .30), '.2%'),
    ('drawdown', '最大回撤', (-.45, 0), '.2%'),
    ('compound', '两年复合收益', (0, float('inf')), '+.2%'),
)
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
HARD = ('win', 'entries', 'simultaneous', 'profitable', 'position', 'new')


def avg(values):
    values = list(values)
    return None if any(v is None for v in values) else fmean(values)


def reading(rows, field, side='candidate'):
    return avg(r['comparison'][field][side] for r in rows)


def toward(value, base):
    if value is None or base is None:
        return '—'
    if isclose(value, base, rel_tol=0., abs_tol=1e-10):
        return '＝'
    return '近' if value < base else '远'


def lk1_cell(value, base, ref, fmt, field):
    error, _ = likeness.gap(value, ref)
    old_error, _ = likeness.gap(base, ref)
    status = f'{error:.1%}' + (' ✓' if error <= .20+1e-10 else '') if error is not None else ''
    if field == 'money_share':
        direction = toward(-value, -base)
        status = {'近': '增加', '远': '减少'}.get(direction, direction)
    elif ref is not None:
        status = f'{status} {toward(error, old_error)}'.strip()
    return f'{show(value, fmt)}{f"（{status}）" if status else ""}'


def lk1_table(full, arms):
    rows = []
    trends = {}
    for level in ea.LEVELS:
        changes = {arm: Counter() for arm in arms}
        for field, label, ref, fmt in likeness.metrics():
            sides = {arm: reading(full[arm, level], f'lk1/{field}') for arm in (BASE, *arms)}
            base = sides[BASE]
            ref_text = ('–'.join(show(v, fmt) for v in ref) if isinstance(ref, tuple)
                        else show(ref, fmt) if ref is not None else '未公开')
            cells = []
            for arm, value in sides.items():
                text = lk1_cell(value, base, ref, fmt, field)
                if arm == BASE:
                    text = text.replace(' ＝）', '）').replace('（＝）', '')
                elif ref is not None:
                    changes[arm][toward(likeness.gap(value, ref)[0], likeness.gap(base, ref)[0])] += 1
                cells.append(text)
            rows.append([level, label, ref_text, *cells])
        for arm in arms:
            trends[arm, level] = changes[arm]
    return table(['档', 'LK1 指标', 'Martin Luk', BASE, *arms], rows), trends


def distance(value, band):
    return None if value is None else max(band[0]-value, 0., value-band[1])


def spirit_table(full, arms):
    rows = []
    trends = {}
    for level in ea.LEVELS:
        changes = {arm: Counter() for arm in arms}
        for field, label, band, fmt in BANDS:
            base = reading(full[BASE, level], field)
            cells = []
            for arm in (BASE, *arms):
                group = full[arm, level]
                value = reading(group, field)
                count = sum(distance(r['comparison'][field]['candidate'], band) == 0 for r in group)
                direction = toward(distance(value, band), distance(base, band))
                if arm != BASE:
                    changes[arm][direction] += 1
                cells.append(f'{show(value, fmt)}（{count}/{len(group)}' +
                             (f' {direction}）' if arm != BASE else '）'))
            interval = ('≥0%' if field == 'compound' else '≤45% 幅度' if field == 'drawdown'
                        else '至'.join(show(v, fmt) for v in band))
            rows.append([level, label, interval, *cells])
        for arm in arms:
            trends[arm, level] = changes[arm]
    return table(['档', '神似标尺', '目标', BASE, *arms], rows), trends


def arm_levels(full):
    for (arm, level), group in full.items():
        yield arm, level, group


def score_table(full):
    rows = []
    for arm, level, group in arm_levels(full):
        for year in ea.YEARS:
            detail = [show(reading(group, f'{year}/{part}')) for part in PARTS]
            rows.append([arm, level, year, show(reading(group, 'v4')),
                         show(reading(group, f'{year}/v4')), *detail])
    return table(['方案', '档', '年', 'v4', '年度 v4', '收益项', '覆盖项', '盈亏比项', '胜率项', '多空项'], rows)


def outcome_row(group):
    return [show(reading(group, name), fmt) for name, fmt in (
        ('v4', '.2f'), ('lk1/2024/entries', '.2f'), ('lk1/2025/entries', '.2f'),
        ('2024', '+.2%'), ('2025', '+.2%'), ('compound', '+.2%'), ('drawdown', '.2%'),
        ('money_share', '.2%'), ('half', '.2f'), ('winner_active', '.2%'))]


OUTCOME = ['v4', '2024 首开', '2025 首开', '2024 净收益', '2025 净收益', '两年复合',
           '最大回撤', '钱在他段上', '半段数', '赢家主动仓位']


def hard_table(full):
    rows = []
    for arm, level, group in arm_levels(full):
        counts = [sum(r['hard'][k] for r in group) for k in HARD]
        rows.append([arm, level, *[f'{n}/{len(group)}' for n in counts],
                     f'{max(r["max_holdings"] for r in group)}／{max(r["max_daily"] for r in group)}',
                     show(min(r['summary']['compound'] for r in group), '+.2%'),
                     show(avg(r.get('probe_exits', 0) for r in group))])
    return table(['方案', '档', '年度胜率', '年度笔数', '同持', '两年非负', '主动单票', '每日首开',
                  '最多在仓／首开', '最差两年收益', '新增退出笔数均值'], rows)


def effect_table(groups, categories):
    rows = []
    for arm, level, items in groups:
        for kind, label in categories:
            for scope, scope_label in (('inside', '段内'), ('outside', '段外')):
                cells = [item['scopes'].get(f'{kind}/{scope}', {}) for item in items]
                counts = [sum(r.get(k, 0) for r in cells)
                          for k in ('trades_or_windows', 'requested_days', 'original_trades')]
                pnl = fmean(r.get('original_pnl') or 0 for r in cells) if counts[2] else None
                rows.append([arm, level, label, scope_label, *counts, show(pnl, '+.2%')])
    return table(['方案', '档', '变化', '范围', '笔数', '名额日', '有原账的笔数',
                  '原整笔损益／期初权益（每种子均值）'], rows)


def with_annual(row, ref):
    getters = {f'{y}/v4': (lambda r, y=y: r['summary']['annual'][y]['v4']) for y in ea.YEARS}
    getters.update({k: (lambda r, k=k: r['summary'][k]) for k in ('segment_days', 'weight_days')})
    additional = compare_rows(row, ref, getters)
    return dict(row, comparison={**row['comparison'], **additional})


def verify(seal):
    assert all(ea.Q.sha(path) == digest for path, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/name) == digest for name, digest in seal['outputs'].items())
    original = archive_rows()
    rows = {key(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    assert tuple(rows) == tuple(cases(seal['chosen'])) and len(rows) == seal['count']
    seen = set()
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        row = rows[k]
        assert k not in seen
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert likeness.measure(ledger, row) == row['likeness']
        assert row['probe_exits'] == sum(t['why'] == EXIT for t in ledger['trades'])
        assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
        assert row['comparison'] == paired(row, original[identity(row)])
        assert all(t['signal_day'] == t['entry'] for t in ledger['trades'])
        seen.add(k)
    assert seen == rows.keys()
    return rows, original


def main():
    seal = ea.reading(OUT/'manifest.json')
    frozen = ea.reading(OUT/PREFLIGHT)
    arms = seal['chosen']
    assert arms == frozen['chosen'] == list(ARMS)
    rows, original = verify(seal)
    full = {}
    for level in ea.LEVELS:
        original_group = [original['full', level, seed, 'PF1'] for seed in ea.SEEDS]
        full[BASE, level] = [with_annual(dict(row, comparison=paired(row, row)), row)
                             for row in original_group]
        for arm in arms:
            full[arm, level] = [with_annual(rows[arm, 'full', level, seed, 'PF1'], ref)
                                for seed, ref in zip(ea.SEEDS, original_group, strict=True)]

    lk1_table_text, lk1_trends = lk1_table(full, arms)
    spirit_table_text, spirit_trends = spirit_table(full, arms)
    outcomes = table(['方案', '档', *OUTCOME], ([arm, level, *outcome_row(group)]
                                              for arm, level, group in arm_levels(full)))
    diagnostic = table(['范围', '档', '方案', *OUTCOME],
                       ([label, level, arm, *outcome_row([rows[arm, pool, level, 0, sort]])]
                        for level in ea.LEVELS
                        for pool, sort, label in (('full', 'PF1', '全池种子 0'), ('L0', 'PF1', 'L0 给票和日期'),
                                                  ('N1', 'PF1', 'N1 给票'), ('full', 'code', '全池代码序'))
                        for arm in (BASE, *arms)))
    direction = table(['档', '方案', 'LK1 近／远／等距', '神似近／远／等距', '全硬线种子'], (
        [level, arm, *['／'.join(str(count[k]) for k in ('近', '远', '＝'))
                       for count in (lk1_trends[arm, level], spirit_trends[arm, level])],
         f'{sum(all(r["hard"].values()) for r in group)}/{len(group)}']
        for arm, level, group in arm_levels(full) if arm != BASE))
    preflight = effect_table(
        ((arm, level, [frozen['accounts'][f'{level}/{seed}'][arm] for seed in ea.SEEDS])
         for level in ea.LEVELS for arm in arms),
        (('slot_cap', '被持仓上限挡'), ('daily_cap', '被日额度挡'), ('probe_cut', '试仓提前裁掉的尾部')),
    )
    realized = effect_table(
        ((arm, level, [r['effects'] for r in group]) for arm, level, group in arm_levels(full) if arm != BASE),
        (('new', '新增'), ('extended', '延长'), ('removed', '消失'), ('shortened', '缩短')),
    )
    concentration = table(['方案', '档', '2025 段内贡献', '2025 段外贡献', '前三笔占正利润',
                           '前三赢单交叠公开段', '公开段／全池权重日', '赢家主动／收盘峰值中位'], (
        [arm, level, show(reading(group, 'inside'), '+.2%'), show(reading(group, 'outside'), '+.2%'),
         show(reading(group, 'top3_share'), '.2%'), f'{sum(t["known_leg"] for r in group for t in r["taste"])}/{sum(len(r["taste"]) for r in group)}',
         f'{show(reading(group, "segment_days"))}／{show(reading(group, "weight_days"))}',
         f'{show(reading(group, "winner_active"), ".2%")}／{show(reading(group, "winner_peak"), ".2%")}']
        for arm, level, group in arm_levels(full)))
    opening = (
        '三组在全池两档的 11 个种子里都把平均持仓压到 5–8 只，也全部守住硬线。'
        '2025 年首开全部减少，L2.8 的半段数从 E8-c 的 9.55 降到 2.00–4.91，三个候选的段内资金占比虽上升，绝对权重日却下降。'
        'H-c 在 L1 的神似标尺有 5 项更近，回撤 11/11 在 45% 内，但半段从 3.18 降到 2.45，E8-c 继续作为底座。'
    )
    interpretation = (
        'H-b 在两档都让 LK1 的 10 项更近，主要变化包括平均亏损、单票峰值、持仓数和毛敞口峰值，'
        '但 2025 年首开只有 291.00／279.36 笔，离 940 更远。H-b 把水下退出前移一天，'
        '相较同样为 8 仓的 H-a，首开更多，两档赢家仓位都更低。L2.8 的赢家收盘峰值中位从 H-a 的 25.67% 降到 H-b 的 16.93%，'
        '平均亏损从 −5.73% 收浅到 −4.97%，平均赢也从 +15.79% 变成 +13.65%。'
        '\n\n'
        'H-c 的 L1 两年 +195.43%，接近 E8-c 的 +202.00%，回撤从 −46.59% 收浅到 −41.33%，'
        '实际段内权重日从 40.28 到 43.57，赢家仓位中位 14.59% 仍低于 20%。H-a 的 L1 有 3.82 个半段及 47.14 个段内权重日，'
        '同时 2025 年首开从 307.09 降到 242.64。'
        '\n\n'
        '这组日 K 节奏验证了能压持仓数，但更紧的名额下快砍释放的容量没把开仓频率推向 Martin。'
        'L2.8 的平均赢和盈亏比离神似区间更远，两档都没有候选同时改善首开频率、赢家仓位与半段覆盖。'
        'L2.8 的 v4 原值从 57.33 到 40.25–41.09，L1 从 42.33 到 37.04–41.65。'
    )
    report = '\n\n'.join((
        '# E2E17 · 水下试仓快退与持仓节奏', opening,
        '## 1. LK1 · 像不像他', lk1_table_text,
        '括号内为相对 Martin 参照的误差，✓ 表示在 20% 内。近／远／＝ 以同档 E8-c 为参照，'
        '持有 7 日来自 2025 年 7 笔公开样本。Martin 的段内资金占比未公开，该行只标 E8-c 到候选的变化方向。'
        '单票最大仓位来自收盘账，包含持有中的价格漂移。 '
        '[LK1](/root/replication-jobs/lk1/REPORT_CN.md) · '
        f'[公开资料]({ROOT.parents[2] / "notes/SOURCES.md"})',
        '## 2. 神似标尺', spirit_table_text,
        '括号内列逐种子达标数，方向按种子均值距目标区间的距离判断。区间内都记为等距。'
        '两年以选择期累计复合净收益衡量。赢家仓位是已平盈利多头的逐笔收盘峰值中位数，再等权种子。',
        direction, interpretation,
        '## 3. 冻结 v4 与实际成交', score_table(full), outcomes, hard_table(full), concentration,
        '全池采用 2024–25 合并拟合的冻结 PF1，仍含事后输入。所有账户按同一档、同种子、同供单与时点走 '
        '`contract.compare`，合同输出原值和不可比原因，配对分差留空。各年以实际开仓归属，'
        '收益按年末净值计算。收盘确认首开沿 E8-c 的同收盘代理，新增离场在信号后首个有效开盘。 '
        '[E2E8 封存底座](/root/replication-jobs/e2e8/REPORT_CN.md) · [E2E9 时点敏感性](/root/replication-jobs/e2e9/REPORT_CN.md)',
        '## 4. E2E16 双向门禁与段外影响',
        '三组和 E8-c 的首半段供单均为 20/28，首半段集合、A/B 触发和原始段外供单一致。'
        '第一张表只在冻结 E8-c 已成交序列上检查名额压力和试仓裁短，未填补新仓，也未重算资金。'
        '各笔只按优先原因计一次，并可按持仓日分计段内和段外。合并 11 种子计笔数和名额日。 '
        '[预登记](PREREG_CN.md) · [前置逐段明细](/root/replication-jobs/e2e17/preflight.json)',
        preflight,
        '第二张表按同档、同种子、完整代码、首开交易日对齐实际账本，列出变化的持仓区间。'
        '原整笔损益含费用，按每种子期初权益归一，跨段时各窗分别计入，不能合计为账户变化。'
        '新增交易没有原账损益，组合路径联动也可能造成原交易消失。',
        realized,
        'L2.8 三组在冻结账上的段外首开拦截都主要来自持仓上限。H-c 实际新增 8,319 个段外名额日，'
        '同期消失的原段外交易对应 44,115 个名额日，原整笔损益合计平均为期初权益的 +467.97%。'
        '其中包含跨段交易的整笔损益。 '
        '[单账户影响明细](/root/replication-jobs/e2e17/accounts.jsonl)',
        '## 5. 种子 0 诊断', diagnostic,
        'L0 喂票与日期，N1 只喂票，代码序用于诊断对合并拟合 PF1 的依赖。',
        '## 6. 复算核验',
        f'本轮回放 {seal["count"]} 个账户，其中 8 个 E8-c 种子 0 账户逐笔与封存账一致。'
        f'另从 E8-c 原档读取 20 个全池对照。逐份复核账本、种子掩码、LK1 和合同配对。'
        f'回放耗时 {seal["seconds"]:.1f} 秒，峰值 RSS {seal["peak_rss_mib"]:.1f} MiB。 '
        '[复算命令](README_CN.md) · [输入输出指纹](/root/replication-jobs/e2e17/manifest.json)',
    )) + '\n'
    for dest in (OUT, ROOT):
        (dest/'REPORT_CN.md').write_text(report, encoding='utf-8')
    pools.DUMP(OUT/'verification.json', dict(accounts=len(rows), base_replayed=8,
                                             base_sealed=20, report_sha256=ea.Q.sha(OUT/'REPORT_CN.md')))


if __name__ == '__main__':
    main()
