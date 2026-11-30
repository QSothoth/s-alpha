"""Check the sealed artifacts and render the E2E13 report."""
from collections import Counter
import csv
import gzip
from statistics import fmean

import numpy as np

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E5.attribution import segment_days
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.E2E7.report import likeness_table
from studies.martin_luk.flow.rounds.E2E8.report import attributed_rows, coverage_rows
from studies.martin_luk.flow.rounds.E2E11.measure import archive
from studies.martin_luk.flow.rounds.E2E11.report import PAIR_FIELDS, PCT, expectation_lines, pair_values
from studies.martin_luk.flow.rounds.LK1 import likeness

from .preflight import E8, E9, OUT, ea, pools, prepare
from .run import ACCOUNTS, LEDGERS, REFERENCES, cases, closed_returns, controls, key, pair, hard_lines as assess
from .signals import ARMS, BASE, CONDITIONS, PRIOR, build

NAMES = dict(ema9='前夜离 9EMA', setup='近 5 日回踩、内包或收窄', pdh='破前高', cloc='收盘位置',
             watch='观察池', other='合法日 K 和保护价')


INTRO_END = '三组均守住任务硬线，两档的两年收益与每笔等权期望均低于 E8-c，本轮保留 E8-c。'
DIRECTION = (
    '**L2.8。** 三组中点前实际新开的段均更多。W1 由 12.82 到 15.73 段，吃到半段由 9.55 到 6.82 段，'
    '段内资金占比由 7.83% 到 6.85%。W1 种子 0 实际首开前夜离 9EMA 的中位数为 +2.37%，E8-c 为 +0.05%，'
    'Martin 公开段锚定日前夜为 +0.15%。W1 给更远离均线的首开留出了空间。'
    'W3 的 v4 原值最接近底座，56.39 对 57.33。其 2025 收益 +83.70%、半段 7.64、回撤 −65.29%，'
    'E8-c 分别为 +112.47%、9.55、−60.68%。W3 的累计投入加权期望为 +3.34%，底座为 +3.31%。'
    'W3 次开种子 0 的两年收益为 +543.83%，E8-c 同次开为 +33.02%。W3 该账户前三笔赢单占正利润 16.63%，其中 IREN 和 UUUU 在公开段外。\n\n'
    '**L1。** W1 的半段 3.73 和段内资金 10.06% 均高于底座的 3.18 和 8.52%，两年收益为 +90.51%，'
    '底座为 +202.00%。W2 平均回撤 −44.65%，六个种子在 45% 内，E8-c 为 −46.59%、七个种子在 45% 内。'
    'W2 的 2025 段外拖累较小，段内贡献和两年半段较低。W3 的平均持仓为 7.94 只，来到神似标尺内。'
    '其半段和平均每笔期望为三组最低。次开种子 0 只有 W2 的两年收益高于同口径底座。\n\n'
    '**K-pre。** 种子 0 的 L2.8/L1 两年收益为 +327.56%/+80.59%，等权期望为 −0.23%/−0.54%。'
    'L1 平均持仓 5.07 只，吃到 5 个半段，钱在他段上 11.49%。E8-c 同档种子 0 为 3 个半段与 9.07%。'
    'K-pre 两档的 v4 读数为 50.86 和 36.27，仅作前夜挂单参考。'
)



def verify_prior_supply():
    context, stages, panel, features, _, original = prepare()
    ea.Q.OUT = OUT
    di, ci = context['di'], context['ci']
    dates = range(di[ea.PERIOD[0]], di[ea.PERIOD[1]]+1)
    _, _, fills = build(context, stages, panel, features, original['limits'], dates, {}, lambda *_: None)
    matches = 0
    with gzip.open(archive(E9, 'prior-orders.csv.gz'), 'rt', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            fills[di[row['day']]].remove(ci[row['code']])
            matches += 1
    assert not any(fills.values())
    return matches


def verify():
    measured = ea.reading(OUT/'preflight.json')
    seal = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/name) == digest for name, digest in seal['outputs'].items())
    assert len({r['segment'] for r in measured['records']}) == 28
    assert measured['counts'] == {a: sum(bool(r['first'][a]) for r in measured['records']) for a in ARMS}
    assert measured['chosen'] == seal['chosen']
    public_days = [r for g in measured['records'] for r in g['days']]
    assert all(('watch' not in r['failed']) == all(r['watch'].values()) for r in public_days)
    assert all((r['setup'] is not None and r['setup'] <= 5) == any(
        any(bar[k] for k in ('touch9', 'touch21', 'inside', 'quiet')) for bar in r['previous'])
        for r in public_days)
    e11 = E8.with_name('e2e11')
    for directory in (E8, E9, e11):
        archive(directory, ACCOUNTS)
    measurement = e11/'measurement.json'
    assert ea.Q.sha(measurement) == ea.reading(e11/'manifest.json')['inputs'][str(measurement)]
    old = controls()
    assert seal['reproduced'] == {
        level: old[BASE, 'full', level, 0, 'PF1', False]['ledger_sha256'] for level in ea.LEVELS}
    rows = {key(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    assert tuple(rows) == tuple(cases(seal['chosen'])) and len(rows) == seal['count']
    seen, checks = set(), Counter()
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        assert k not in seen
        seen.add(k)
        row = rows[k]
        arm, _, level, seed, _, _ = k
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert row['mask_sha256'] == seal['masks'][str(seed)] and row['hard'] == assess(row)
        assert likeness.measure(ledger, row) == row['likeness']
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        assert row['timing']['unknown'] == 0 and row['cash_error'] < 1e-8
        di = {d: i for i, d in enumerate(ledger['curve']['days'])}
        legs = [dict(code=code, first=di[start], peak=di[end], key=r['segment'])
                for r in measured['records'] for code, start, end in [r['segment'].split(':')]]
        context = dict(di=di, snap=dict(legs=legs))
        assert row['coverage'] == ea.coverage_counts(context, ledger, row['captures'])
        assert row['expectation'] == closed_returns(ledger, segment_days(context), context)
        if arm != BASE:
            assert row['vs_base'] == pair(row, old[BASE, *k[1:]])
            checks['base_pairs'] += 1
        else:
            assert row['ledger_sha256'] == seal['reproduced'][level]
        if 'l0' in row:
            hint = old[BASE, 'L0', level, 0, 'PF1', False]
            assert row['l0'] == pair(hint, hint)
            checks['hint_pairs'] += 1
        if 'vs_main' in row:
            assert row['vs_main'] == pair(row, rows[arm, 'full', level, 0, 'PF1', False])
            checks['sensitivity_pairs'] += 1
        checks['trades'] += len(ledger['trades'])
        checks['max_cash_error'] = max(checks['max_cash_error'], row['cash_error'])
    assert seen == rows.keys()
    return old | rows, measured, seal, dict(checks, ledgers=len(seen), public_days=len(public_days))


def blockers(records, key, sole, missed=False):
    return [(g['segment'], r) for g in records if not missed or not g['first'][BASE]
            for r in g['days'] if r['baseline'] is None and key in r['failed'] and (len(r['failed']) == 1) == sole]


def block_table(records):
    for key in CONDITIONS:
        cells = []
        for missed in (False, True):
            for sole in (True, False):
                rows = blockers(records, key, sole, missed)
                cells.append(f'{len({s for s, _ in rows})} 段／{len(rows)} 日')
        yield [NAMES[key], *cells]


def dist(values, fmt):
    known = [v for v in values if v is not None]
    if not known:
        return 0, '—'
    return len(known), ' / '.join(show(x, fmt) for x in np.quantile(known, (0, .1, .5, .9, 1)))


def evidence_distributions(records):
    for key, label, fields in (
        ('ema9', NAMES['ema9'], [('ema9', '距离 / ADR', '+.2f'), ('ce9', '距离', PCT)]),
        ('setup', NAMES['setup'], [('setup', '上次合格形态距今交易日', '.1f')]),
        ('pdh', NAMES['pdh'], [('pdh', '当日高点 / 前高 − 1', PCT)]),
        ('cloc', NAMES['cloc'], [('cloc', 'CLoc', '.2f'), ('cloc_min', '适用门槛', '.2f')]),
        ('watch', NAMES['watch'], [('adr', '前夜 ADR', '.2%'), ('turnover', '前夜 20 日均额（百万美元）', '.1f'),
                                   ('rank', '前夜 60/126 日较强涨幅排名', '.2%'), ('v5', '前夜 5/20 日均量比', '.2f')]),
        ('other', NAMES['other'], [('stop_width', '收盘距低点', '.2%')]),
        (None, '独立统计', [('ce21', '前夜 C/EMA21 − 1', PCT), ('volume', '信号日量 / 前夜 20 日均量', '.2f')]),
    ):
        for field, metric, fmt in fields:
            scopes = [(g['days'][0] for g in records), (r for g in records for r in g['days'])] if key is None else [
                (r for _, r in blockers(records, key, sole)) for sole in (True, False)]
            names = ('锚定日', '全部首半段股日') if key is None else ('唯一阻挡股日', '共同阻挡股日')
            for scope, rows in zip(names, scopes, strict=True):
                values = [r[field] / 1e6 if field == 'turnover' and r[field] is not None else r[field] for r in rows]
                yield [label, metric, scope, *dist(values, fmt)]
    for scope, rows in (
        ('过去 5 根，形态唯一阻挡', [r for _, r in blockers(records, 'setup', True)]),
        ('过去 5 根，形态共同阻挡', [r for _, r in blockers(records, 'setup', False)]),
    ):
        for field, label in (('vol20', '回看单日量 / 该日前夜 20 日均量'), ('range_adr', '回看单日振幅 / 该日前夜 ADR')):
            yield ['缩量收窄分支', label, scope,
                   *dist([b[field] for r in rows for b in r['previous']], '.2f')]


def daily_csv(records):
    flat_fields = ('ema9', 'ce9', 'ce21', 'setup', 'pdh', 'cloc', 'cloc_min', 'volume', 'adr', 'turnover',
                   'v5', 'rank', 'stock_stage', 'theme_stage', 'market', 'stop_width', 'valid', 'ep', 'b_legal')
    with (OUT/'public-days.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('segment', 'day', 'anchor', 'failed_a', 'failed_watch', *flat_fields,
                         'touch9_days', 'touch21_days', 'inside_days', 'quiet_days', *ARMS))
        for g in records:
            for r in g['days']:
                writer.writerow([g['segment'], r['day'], r['day'] == g['anchor'], '/'.join(r['failed']),
                                 '/'.join(k for k, ok in r['watch'].items() if not ok),
                                 *[r[k] for k in flat_fields],
                                 *[sum(b[k] for b in r['previous']) for k in ('touch9', 'touch21', 'inside', 'quiet')],
                                 *[r['signals'][a] for a in ARMS]])


def main_pairs(full, arms):
    for arm in arms:
        for level in ea.LEVELS:
            pairs = [r['vs_base'] for r in full[arm, level, False]]
            yield [arm, level, len(pairs), *[pair_values(pairs, k, fmt) for k, fmt in PAIR_FIELDS],
                   pair_values(pairs, 'expectation_equal', PCT)]


def seed_reads(index, arms):
    for arm in (*arms, PRIOR):
        for level in ea.LEVELS:
            main = index[arm, 'full', level, 0, 'PF1', False]
            if arm == PRIOR:
                yield [arm, level, '前夜挂前高', show(main['vs_base']['v4']['reference']),
                       *[pair_values([main['vs_base']], k, fmt) for k, fmt in PAIR_FIELDS]]
                continue
            for pool, sort, delayed, label in REFERENCES:
                account = index[arm, pool, level, 0, sort, delayed] if pool != 'L0' else None
                p = main['l0'] if account is None else account['vs_base']
                yield [arm, level, label, show(main['summary']['v4']),
                       *[pair_values([p], k, fmt) for k, fmt in PAIR_FIELDS]]


def coverage(records, measured):
    for arm in ARMS:
        sizes = measured['averages'][arm]
        state = '冻结对照' if arm == BASE else '仅两档种子 0' if arm == PRIOR else (
            '按门禁回放' if arm in measured['chosen'] else measured['duplicate'].get(arm, '门禁停止'))
        yield [arm, sum(bool(g['days'][0]['signals'][arm]) for g in records), measured['counts'][arm],
               *[show(sizes[y]) for y in ('2024', '2025', '')], f'{sizes[""]/measured["averages"][BASE][""]:.2f}×', state]


def render(index, measured, seal, checks):
    arms = (BASE, *seal['chosen'])
    records, counts = measured['records'], measured['counts']
    full = groups(index[a, 'full', level, seed, 'PF1', False]
                  for a in (*arms, PRIOR) for level in ea.LEVELS for seed in ((0,) if a == PRIOR else ea.SEEDS))
    primary = {k: v for k, v in full.items() if k[0] != PRIOR}
    w1, w2 = measured['adjustments']
    return '\n\n'.join([
        '# E2E13 · 逐条件拆 A 类入场',
        f'只放宽前夜离 9EMA 上限（{w1["from_value"]:.2f} 到 {w1["value"]:.2f} ADR），首半段供单从 {counts[BASE]}/28 到 {counts["W1"]}/28，日均信号从 {measured["averages"][BASE][""]:.2f} 到 {measured["averages"]["W1"][""]:.2f}。\n'
        f'W2 再松观察池涨幅排名、W3 再松常态强收盘，均为 24/28，全池信号分别为底座的 {measured["averages"]["W2"][""]/measured["averages"][BASE][""]:.2f} 倍和 {measured["averages"]["W3"][""]/measured["averages"][BASE][""]:.2f} 倍。\n'
        + INTRO_END,
        '## LK1 · 像不像他',
        likeness_table(primary, arms),
        '公开数字沿用 LK1。模拟收盘单票峰值含价格漂移。 [LK1 口径](../LK1/likeness.py)',
        '## 神似标尺',
        table(['方案', '档', '胜率 20–30%', '平均赢 +18% 至 +25%', '平均亏 −4% 至 −6%', '盈亏比 3–4',
               '平均持仓 5–8', '赢家主动仓位中位', '赢家收盘峰值中位 20–30%', '最大回撤 ≤45%', '两年收益',
               '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单交叠公开段',
               '前三笔占正利润'], spirit_rows(primary)),
        '审美取各种子贡献最大的三笔已平多头。公开段锚定前夜 20 日均额与 ADR 中位为 323 百万美元、7.74%。',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(primary)),
        '胜率项在胜率 ≤30% 时满分。2024 缺公开多空计分基准，2025 年纯多账户多空项为零。',
        '## 逐条件拆解与日均供单',
        f'共 {sum(len(g["days"]) for g in records)} 个段内股日。段首日 E8-c 合法 A/B 信号 13/28，前夜 A 条件加破前高 17/28，其中 4 段未过对应市场状态的 A 收盘位置。前夜 21EMA 距离和量比分布单列，A 用 9EMA 距离，21EMA 回踩可独立满足形态，量能是缩量收窄分支的一项。 [逐股日 CSV]({OUT/"public-days.csv"}) · [完整五日形态与观察池分项]({OUT/"preflight.json"})',
        table(['A 条件', '唯一阻挡 · 28 段', '共同阻挡 · 28 段', '唯一阻挡 · 原漏 8 段', '共同阻挡 · 原漏 8 段'], block_table(records)),
        '段数按条件分别去重，同段不同股日可落入两列。A 判定的其余条件含合法日 K 和正的保护距离。同日已有合法 B 时，该股日仍保存 A 缺项，阻挡汇总省略该股日。B 始终优先，W 的观察池放宽只用于 A。',
        table(['条件', '实测量', '范围', '股日值数', '最小 / P10 / 中位 / P90 / 最大'], evidence_distributions(records)),
        f'W1 上侧证据对应 {w1["segments"]} 段 {w1["days"]} 日。W2 观察池涨幅排名从 P{w2["from_value"]*100:.0f} 到 P{w2["value"]*100:.0f}，该分项独自阻挡 {w2["segments"]} 段 {w2["days"]} 日。AMC 段首的 P3.20 决定了这次下限，但当天由 B 优先分流，W2 的池内调整只供 A。W3 常态 A 的 CLoc 从 0.60 到 0.50，空头市场保持 0.75。 [预登记](PREREG_CN.md)',
        table(['方案', '锚定日有信号 /28', '首半段有信号 /28', '2024 日均', '2025 日均', '两年日均', '底座倍数', '账户'], coverage(records, measured)),
        '首半段含段首与峰日的交易日下标中点。W 日均为掩码、排序和资金限制前的 A/B 信号，K-pre 为触及挂单规则的股日。门禁为 20/28，假设目标为至少 22/28 且日均低于底座两倍。',
        table(['公开段', '中点', *ARMS], ([g['segment'], g['midpoint'], *[g['first'][a] or '—' for a in ARMS]] for g in records)),
        'W1 补到 LMND、TEM、FUTU、AMD。W2 把 TEM 提早到 1 月 3 日，W3 把 FUTU 提早到 7 月 8 日。四个仍漏的段中，AMC 当天符合 B 形态，仍受 B 原观察池约束。GME 的 CLoc 只有 0.423。QUBT 首日 ADR 为 25.09%，CRCL 首三日未有 20 日 ADR，后续少数 A 合格形态日的 ADR 和涨幅排名同时出界。',
        '## 每笔期望',
        table(['方案', '档', '范围', '已平仓笔数', '种子', '胜率', '等权', '首开仓位加权',
               '累计投入仓位加权', '平均赢', '平均亏'], expectation_lines(full)),
        '沿 E2E11 口径。每笔含费盈亏除以该笔总买入金额，融资计入账户。先按各账户计算，再等权平均。段内组要求持有区间与公开段交叠，整笔收益记在一组。 [期望定义](../E2E11/REPORT_CN.md)',
        '## 全池收益、回撤与硬线',
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年收益', '最大回撤', '最差月均值', '最差单月'], outcome_lines(full)),
        table(['方案', '档', '胜率超线种子 24／25', '低于 52 笔 24／25', '同持最多', '日首开最多',
               '主动单票最大', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        'K-pre 行每档只有种子 0。硬线按年度胜率 35%、每年 52 笔、同时持仓 15 只、两年累计非负核查。主动仓位峰值按成交后计算。',
        '## 公开段与段外损益',
        table(['方案', '档', '2025 段内', '2025 段外', '其中段后净损益', '11–12 月对全年贡献', '11–12 月复合',
               '2025 半段', '两年半段', '平均持仓', '两年钱在他段上'], attributed_rows(full)),
        table(['方案', '档', '持仓交叠段', '段内开仓段', '中点前新开段', '日均信号', '回撤 ≤45% 种子'], coverage_rows(full)),
        '段内外损益按股日及 2025 年期初权益归因。段内资金用收盘权重日占比。 [股日归因](../E2E5/attribution.py)',
        '## 合同配对与种子 0 参考',
        table(['候选', '档', '配对数', 'v4', '2024 收益', '2025 收益', '两年收益', '最大回撤', '半段', '段内资金', '等权期望'], main_pairs(primary, seal['chosen'])),
        table(['候选', '档', '种子 0 口径', '全池同档收盘 v4', 'v4', '2024 收益', '2025 收益', '两年收益',
               '最大回撤', '半段', '段内资金'], seed_reads(index, seal['chosen'])),
        '双值顺序为 E8-c／候选，均由 `contract.compare` 提供。2026-10 冻结名单缺期间退市股，合同返回历史诊断，分差为空。L0 给票给日期，A 条件旁路，三组复用底座。N1 给 26 只公开段标的，由规则自行触发日期。撤 PF1 用代码序，CY1 只换对年拟合概率，仍保留合并拟合的观察池和入场阈值。次开保留信号确认，成交价须高于保护线。28 段标的均有本地数据。 [逐账户合同](%s)' % (OUT/ACCOUNTS),
        '## 分档判读',
        DIRECTION,
        '## 时点与核验',
        table(['环节', '最晚所用数据与成交时点'], [
            ['观察池、贴线、收窄、PF1、指数闸门', '前一交易日收盘'],
            ['W 主跑', '当日完整日 K 确认，收盘代理成交'],
            ['W 次开', '信号日收盘确认，下一交易日开盘尝试成交'],
            ['K-pre', '前夜按名额预排，严格越过前高成交，高开按开盘。用前日 Low 和成交价定首仓与 1R'],
            ['K-pre 成交日管理', '收盘得知该日 Low 后，从下一日起启用保护。CLoc < 0.60 则次开出'],
            ['EMA、T-D、加仓和分批', '完成日确认，随后有效开盘成交'],
        ]),
        table(['K-pre 档', '种子', '高开首开', '盘中首开', '弱收次开出', '挂牌保护退出'], [
            [level, 0, *[index[PRIOR, 'full', level, 0, 'PF1', False]['prior_fills'][k]
                         for k in ('open', 'intraday', 'weak', 'resting')]] for level in ea.LEVELS]),
        'K-pre 盘中同日订单按前夜队列顺序估计，开盘成交先记账。仓位计算使用成交价和开盘盯市权益，日 K 看不到盘中盯市、实际触及先后和滑点。挂单首半段 21/28 是约束前触发数。',
        f'核验 {checks["ledgers"]} 个回放账本、{checks["base_pairs"]} 个底座候选配对、'
        f'{checks["sensitivity_pairs"]} 个种子 0 敏感性配对、{checks["hint_pairs"]} 个 L0 对照。'
        f'K-pre 的 {checks["prior_supply"]:,} 个触发股日与 E2E9 逐股日一致。'
        f'两档底座种子 0 逐笔哈希一致。2023 暖机及 2024–25 合并拟合。'
        f'门禁、回放峰值 RSS 为 {measured["peak_rss_mib"]:.1f}／{seal["peak_rss_mib"]:.1f} MiB。'
        f' [复算](README_CN.md) · [封存清单]({OUT/"manifest.json"}) · [核验]({OUT/"verification.json"})',
    ])+'\n'


def main():
    index, measured, seal, checks = verify()
    checks['prior_supply'] = verify_prior_supply()
    daily_csv(measured['records'])
    report = render(index, measured, seal, checks)
    (OUT/'REPORT_CN.md').write_text(report, encoding='utf-8')
    pools.DUMP(OUT/'verification.json', checks)
    print(checks, flush=True)


if __name__ == '__main__':
    main()
