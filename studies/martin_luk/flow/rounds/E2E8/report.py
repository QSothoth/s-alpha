"""Verify frozen inputs and ledgers, then render both copies of the E2E8 report."""

from collections import Counter
import csv
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E5.signals import DRAWDOWN_EXIT
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.E2E7.report import likeness_table
from studies.martin_luk.flow.rounds.LK1 import likeness

from .measure import ARMS, SIGNALS, WINDOWS, qualified, states
from .run import (
    BASE, CLEAN, DUMP, LEVELS, METRICS, OUT, ROOT, SEEDS, YEARS, cases, compare_rows,
    ea, key, load_controls, read_rows, hard_lines as hard_check,
)
from .policy import ScaledDrawdown

CONTROLS = (BASE, CLEAN)
RETURN_FORMATS = (('2024', '+.2%'), ('2025', '+.2%'), ('compound', '+.2%'),
                  ('drawdown', '.2%'), ('worst_month', '.2%'), ('half', '.2f'), ('money_share', '.2%'))


def verify():
    seal = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/p) == digest for p, digest in seal['outputs'].items())
    assert seal['chosen'] == qualified(seal['exposures'])
    exposure = Counter()
    observed = set()
    with (OUT/'signals-by-segment.csv').open(newline='', encoding='utf-8') as signals:
        for r in csv.DictReader(signals):
            group = r['arm'], r['leverage'], int(r['seed']), r['signal'], r['segment']
            assert group not in observed
            observed.add(group)
            for window in WINDOWS:
                exposure[group[0], group[1], group[3], window] += int(r[window])
    assert len(observed) == len(CONTROLS)*len(LEVELS)*len(SEEDS)*len(SIGNALS)*28
    for arm in CONTROLS:
        for level in LEVELS:
            for signal in SIGNALS:
                assert dict((w, exposure[arm, level, signal, w]) for w in WINDOWS) == seal['exposures'][arm][level][signal]

    reference, old_policy = load_controls()
    baseline = {key(r): r for r in read_rows(OUT/'controls.jsonl')}
    assert len(baseline) == seal['controls'] == len(reference)
    for k, row in baseline.items():
        original = reference[k]
        assert all(row[field] == value for field, value in original.items()), k
        assert 'attribution' in row
    rows = {key(r): r for r in read_rows(OUT/'accounts.jsonl')}
    assert len(rows) == seal['count'] and tuple(rows) == tuple(cases(seal['chosen']))
    tally = Counter()
    seen = set()
    for ledger in read_rows(OUT/'ledgers.jsonl.gz'):
        k = key(ledger)
        assert k not in seen
        seen.add(k)
        row = rows[k]
        arm, pool, level, seed, sort = k
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        assert row['mask_sha256'] == seal['masks'][str(seed)]
        assert likeness.measure(ledger, row) == row['likeness']
        assert hard_check(row) == row['hard']
        assert row['policy']['active_days'] == states(ledger['curve'], level)
        days = set(row['policy']['active_days'])
        exits = 0
        for trade in ledger['trades']:
            for event in trade['executions']:
                if event['action'] == DRAWDOWN_EXIT:
                    assert event['signal_day'] in days and event['signal_day'] < event['time']
                    exits += 1
                if event['action'] == 'add':
                    assert event['proof_day'] not in days
        assert row['policy']['fills'].get(DRAWDOWN_EXIT, 0) == exits
        tally['drawdown_exits'] += exits
        for ref in CONTROLS:
            pair = compare_rows(row, baseline[ref, pool, level, seed, sort], METRICS)
            assert row['pairs'][ref] == pair
            assert all(v['kind'] == 'diagnostic' and v['delta'] is None and v['reasons'] for v in pair.values())
            tally['full_pairs' if pool == 'full' and sort == 'PF1' else
                  'code_pairs' if sort == 'code' else 'hint_pairs'] += 1
        if arm == 'E8-c' and level == 'L2.8' and sort == 'PF1':
            original = old_policy['T-D', pool, level, seed, sort]
            assert row['ledger_sha256'] == original['ledger_sha256'] and row['policy'] == original['policy']
            tally['e2e5_l28'] += 1
    assert seen == rows.keys() and tally['e2e5_l28'] == seal['e2e5_l28']
    for level in LEVELS:
        assert rows['E8-a', 'L0', level, 0, 'PF1']['ledger_sha256'] == rows['E8-c', 'L0', level, 0, 'PF1']['ledger_sha256']
    return baseline | rows, seal, dict(tally, ledgers=len(seen), controls=len(baseline),
                                       preflight_rss_mib=ea.reading(OUT/'preflight.json')['peak_rss_mib'],
                                       replay_rss_mib=seal['peak_rss_mib'])


def pair_rows(full, chosen):
    fields = (('v4', '.2f'), *RETURN_FORMATS[:4], ('post_peak', '+.2%'), ('half', '.2f'),
              ('money_share', '.2%'))
    for level in LEVELS:
        for arm in chosen:
            rows = full[arm, level, False]
            for ref in CONTROLS:
                pairs = [r['pairs'][ref] for r in rows]
                yield [arm, level, ref, *[
                    '／'.join(show(fmean(p[field][side] for p in pairs), fmt)
                             for side in ('reference', 'candidate')) for field, fmt in fields]]


def seed_rows(index, pool):
    code = pool == 'full'
    sort = 'code' if code else 'PF1'
    for arm in (*CONTROLS, *ARMS):
        for level in LEVELS:
            left = index.get((arm, pool, level, 0, sort))
            if left is None:
                yield [arm, level, '—', '门禁停止', *(['—']*(7 if code else 9))]
                continue
            right = index[arm, 'full', level, 0, 'PF1']
            pair = compare_rows(left, right, METRICS)
            score = [show(pair['v4'][side]) for side in ('reference', 'candidate')]
            if code:
                metrics = RETURN_FORMATS
            else:
                metrics = (*RETURN_FORMATS, ('post_peak', '+.2%'))
            values = [show(pair[field]['candidate'], fmt) for field, fmt in metrics]
            if not code:
                values.append(len(left['policy']['active_days']) if 'policy' in left else '—')
            yield [arm, level, *score, *values]


def exposure_rows(seal):
    for arm in CONTROLS:
        for level in LEVELS:
            days = seal['frozen_days'][arm][level]
            for signal in SIGNALS:
                hits = seal['exposures'][arm][level][signal]
                counts = [sum(row[mode] for row in days.values()) for mode in ('fixed', 'scaled')]
                yield [arm, level, 'T-'+signal, *[hits[w] for w in WINDOWS],
                       *(counts if signal == 'D' else ['—', '—'])]


def trigger_rows(full):
    for (arm, level, _), rows in full.items():
        if 'policy' not in rows[0]:
            continue
        days = [r['policy']['active_days'] for r in rows]
        threshold = ScaledDrawdown([], level)
        yield [arm, level, show(threshold.drawdown, '.2%'), show(threshold.trailing, '.2%'),
               *[sum(day.startswith(y) for series in days for day in series) for y in YEARS],
               sum(map(len, days)), f'{min(map(len, days))}–{max(map(len, days))}',
               sum(r['policy']['fills'].get(DRAWDOWN_EXIT, 0) for r in rows)]


def attributed_rows(full):
    for (arm, level, _), rows in full.items():
        yield [arm, level, *[show(fmean(r['attribution'][k] for r in rows), '+.2%')
                             for k in ('inside', 'outside', 'post_peak', 'nov_dec_pp', 'nov_dec')],
               show(fmean(r['attribution']['half_2025'] for r in rows)), show(fmean(r['summary']['half'] for r in rows)),
               show(fmean(r['likeness']['concurrent_mean'] for r in rows)),
               show(fmean(r['summary']['money_share'] for r in rows), '.2%')]


def coverage_rows(full):
    for (arm, level, _), rows in full.items():
        yield [arm, level, *[show(fmean(r['coverage'][field] for r in rows))
                             for field in ('held', 'entry', 'early_entry')],
               show(fmean(sum(r['signal_count'])/len(r['signal_count']) for r in rows)),
               sum(r['summary']['drawdown'] >= -.45 for r in rows)]


INTRO = (
    'L2.8 全池 11 种子的 v4 最高为 E8-c 57.33，两年收益 +675.64%，平均最大回撤 −60.68%，'
    '距 60 分和 45% 回撤目标仍有差距。\n'
    'C1 加缩放 T-D 后，两档两年收益和回撤均改善，但公开段后回吐加深，撤 PF1 后的种子 0 v4 均低于 C1。\n'
    'T-D 的 L1 触发与 L2.8 同量级，T-E 在 C1 只于峰前触发，E8-b 停在门禁。'
)

DIRECTION = (
    '**L2.8。** E8-a 相对 C1 的两年收益原值为 +316.11%／+546.25%，回撤 −59.80%／−57.03%。'
    '2025 年段内贡献和半段数均较高，段外净损益从 −18.38% 转为 +21.81%，但其中段后净损益从 −36.27% '
    '变为 −54.15%，两年半段原值为 7.82／7.45。E8-c 相对 R-idx 减少 2025 段后回吐并多拿半段，'
    '两年收益原值为 +468.39%／+675.64%，主跑回撤仍在六成左右。两组均无种子达到 45% 回撤。\n\n'
    '**L1。** E8-a 回撤 −37.04%，11 个种子均在 45% 内，平均持仓 7.26 只。相对 C1，'
    '两年收益原值为 +131.22%／+150.71%，两年半段同为 3.64，段后净损益从 −8.88% 变为 −11.57%。'
    'E8-c 两年收益 +202.00%，半段和段内用资均高于 R-idx，平均最大回撤 −46.59%，'
    '段后回吐加深，最差月也更深。两组在各档的全部全池种子均守住四条任务硬线。\n\n'
    '**排序与回吐。** E8-a 的代码序种子 0 在两档均比 R-idx 的代码序 v4 原值高，'
    '但低于加离场前的 C1，收益原值也低于 C1。E8-c 在 L2.8 代码序下的两年收益只有 +18.02%。'
    'T-D 在 L1 的实际触发天数为 E8-a 1,019、E8-c 1,710，对应 L2.8 为 918、1,153。'
    'E8-a 两档回撤得到改善，E8-c 在 L2.8 的收益与主升段捕获值得保留为研究证据。'
    '这轮未同时观察到代码序、段后回吐和回撤的预登记方向。'
)


def render(index, seal, checks):
    chosen = seal['chosen']
    arms = (*CONTROLS, *chosen)
    full = groups(index[arm, 'full', level, seed, 'PF1']
                  for arm in arms for level in LEVELS for seed in SEEDS)
    sections = ['# E2E8 · C1 与按杠杆缩放的高位离场', INTRO,
        '## LK1 · 像不像他', likeness_table(full, arms), likeness.sources(),
        '## 神似标尺',
        table(['方案', '档', '胜率（20–30%）', '平均赢（+18% 至 +25%）', '平均亏（−4% 至 −6%）',
               '盈亏比（3–4）', '平均持仓（5–8）', '赢家主动仓位中位', '赢家收盘峰值中位（20–30%）',
               '最大回撤（幅度 ≤45%）', '两年收益', '前三赢单前夜 20 日均额中位（百万美元）',
               '前三赢单前夜 ADR 中位', '前三赢单交叠公开段', '前三笔占正利润'], spirit_rows(full)),
        '审美取每个种子贡献最大的三笔已平仓多头。Martin 公开段首前夜的 20 日均额和 ADR 中位为 323 百万美元及 7.74%。'
        'LK1 按种子等权，收盘仓位峰值包含在持期间的价格漂移。 [审美口径](/root/replication-jobs/e2e2/REPORT_CN.md)',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'],
              score_lines(full)),
        '冻结 v4 胜率项在胜率不超过 30% 时满分。2024 年缺公开多空基准，2025 年纯多账户该项为 0。',
        '## 30 秒前置门禁',
        table(['底座', '档', '信号', '峰前', '峰日', '峰后 10 日', '原阈值有效账户日', '缩放后有效账户日'],
              exposure_rows(seal)),
        f'用时 {seal["seconds"]:.1f} 秒。每个触发格累计 11 个账户的持仓股日，按 28 个公开段的时间窗计数。'
        '两个账户日列来自同一条未启用离场的冻结权益曲线。信号使用完成日行情、收盘账户权益以及截至前一收盘的三月涨幅。'
        'T-D 量曾达 2R 的持仓暴露，T-E 量当收仍达 2R 的暴露。E8-b 的 T-E 只有峰前触发，停在门禁。'
        ' [逐段计数](/root/replication-jobs/e2e8/signals-by-segment.csv) · [预登记](PREREG_CN.md)',
        '## 全池收益、回撤与硬线',
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年复合', '最大回撤',
               '最差月均值', '最低单月（月 · 种子 · 收益）'], outcome_lines(full)),
        table(['方案', '档', '胜率超 35% 种子 24／25', '不足 52 笔种子 24／25', '同时最多',
               '每日最多', '主动单票最高', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        '最大回撤与最差月先按各账户计算，再对种子取均值。开仓笔数按首开，主动仓位按建仓或加仓当时计算。',
        '## 公开段与实际防守',
        table(['方案', '档', '2025 段内', '2025 段外', '其中段后净损益', '11–12 月对全年贡献',
               '11–12 月复合', '2025 半段', '两年半段', '平均持仓', '两年钱在他段上'], attributed_rows(full)),
        '段后净损益是与公开段交叠的同笔交易在最后一次交叠后产生的含费损益，以年初净值为分母。'
        '各组按各自的交叠持仓归因。两年段内资金按公开段内权重日占全部多头权重日计算。 [归因口径](/root/replication-jobs/e2e4/REPORT_CN.md)',
        table(['方案', '档', '持仓交叠段', '段内开仓段', '中点前新开段', '日均 A／B 信号', '回撤 ≤45% 种子'],
              coverage_rows(full)),
        '观察池资格沿 E2E7，C1 中点前入池 25/28，2025 年日均 142.32 只。'
        '信号数在股日掩码与账户限制之前计量。中点前新开只计段首起的成交，段首前已在仓可计持仓交叠。 [C1 门禁](/root/replication-jobs/e2e7/REPORT_CN.md)',
        table(['方案', '档', '回撤门槛', '三月涨幅门槛', '2024 有效账户日', '2025 有效账户日',
               '两年有效账户日', '单种子日数范围', '9EMA 清仓笔数'], trigger_rows(full)),
        '账户日累计 11 个种子，同一账户同日计一次。T-D 当收确认，暂停安排次开加仓。'
        '9EMA 次开清仓笔数只计 D 标记的真实成交。E2E5 的 L1 T-D 以原阈值实际触发 169 个账户日。'
        ' [E2E5 防守覆盖](/root/replication-jobs/e2e5/REPORT_CN.md)',
        '## 与 R-idx 和 C1 的合同配对',
        table(['方案', '档', '对照', 'v4', '2024 收益', '2025 收益', '两年复合', '最大回撤',
               '2025 段后', '两年半段', '两年段内资金'], pair_rows(full, chosen)),
        '每格为对照／候选原值，来自同档 11 个同种子同掩码的 `contract.compare`。'
        '底层 3,433 个代码来自事后冻结快照，合同判为历史诊断，保留双方原值和拒配原因。'
        ' [比较合同](/root/replication-jobs/e2e8/accounts.jsonl) · [股票名单时点](/root/replication-jobs/aud6/AUDIT_CN.md)',
        '## 撤掉 PF1 · 代码序种子 0',
        table(['方案', '档', '原 PF1 v4', '代码序 v4', '2024 收益', '2025 收益', '两年复合',
               '最大回撤', '最差月', '半段', '钱在他段上'], seed_rows(index, 'full')),
        '代码序按完整股票代码排竞争顺序。观察池、买点及股日掩码沿同档同种子。'
        '此表只有种子 0，规模与 11 种子主跑不同。',
        '## L0 与 N1 · 种子 0',
        *[part for pool, label in [('L0', 'L0 · 给票及日期'), ('N1', 'N1 · 给票')]
          for part in ('### '+label,
          table(['方案', '档', '全池 PF1 v4', '提示池 v4', '2024', '2025', '两年复合', '回撤',
                 '最差月', '半段', '钱在他段上', '2025 段后', 'T-D 有效日'], seed_rows(index, pool)))],
        '提示池原值均为不可比诊断。L0 的日期直接供单，C1 与 R-idx 共用账本。'
        'N1 在每日观察池资格确定后才限制公开票名。',
        '## 分档判读', DIRECTION,
        '## 时点与复算',
        table(['环节', '使用时点'], [
            ['观察池、PF1、指数闸门', '下单日前一交易日收盘及以前'],
            ['A／B 首开', '当日收盘确认并用同收盘成交代理'],
            ['T-D 回撤', '完成日权益含当日成交及费用，和截至该日收盘的前高比较'],
            ['T-D 三月涨幅', '截至前一收盘，向前三个日历月取对应日或更早的最近收盘'],
            ['加仓、分批、离场', '完成日确认，次个有效开盘成交'],
            ['公开段与样本', '2023 暖机，2024–25 合并拟合，公开段用于冻结拟合及事后评价'],
        ]),
        f'核验 {checks["ledgers"]} 个新账本、{checks["controls"]} 个归档对照、'
        f'{checks["full_pairs"]} 对全池 PF1 合同、{checks["code_pairs"]} 对代码序合同、'
        f'{checks["hint_pairs"]} 对提示池合同。E8-c L2.8 原 PF1 回放的 {checks["e2e5_l28"]} 个账户逐笔'
        '复现 E2E5 T-D。'
        f'门禁与账户回放峰值 RSS 分别为 {checks["preflight_rss_mib"]:.1f} 和 {checks["replay_rss_mib"]:.1f} MiB。'
        ' [复算](README_CN.md) · [封存清单](/root/replication-jobs/e2e8/manifest.json) · '
        '[核验](/root/replication-jobs/e2e8/verification.json)']
    return '\n\n'.join(sections)+'\n'


def main():
    index, seal, checks = verify()
    DUMP(OUT/'verification.json', checks)
    report = render(index, seal, checks)
    for path in (OUT, ROOT):
        (path/'REPORT_CN.md').write_text(report, encoding='utf-8')
    print(checks, flush=True)


if __name__ == '__main__':
    main()
