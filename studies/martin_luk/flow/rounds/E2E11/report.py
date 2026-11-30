"""Verify the sealed replay and publish the two E2E11 report copies."""

from collections import Counter, defaultdict
import csv
import gzip
from math import isclose
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.E2E7.report import likeness_table
from studies.martin_luk.flow.rounds.E2E8.report import attributed_rows, coverage_rows
from studies.martin_luk.flow.rounds.LK1 import likeness

from .measure import LOSS_FIELDS
from .run import ACCOUNTS, ARM, BASE, LEDGERS, MEASUREMENT, OUT, ROOT, archives, cases, ea, key, pair, pools

ARMS = (BASE, ARM)
LEVELS = ea.LEVELS
PCT = '+.2%'
LOSS_GROUPS = ('all', 'A', 'B')
EXPECTATION_GROUPS = ('all', 'inside', 'outside', 'A', 'B', 'inside-A', 'inside-B', 'outside-A', 'outside-B')
LABELS = {'all': '全部', 'inside': '交叠公开段', 'outside': '全程段外'}


def verify():
    seal = ea.reading(OUT/'manifest.json')
    assert all(ea.Q.sha(path) == digest for path, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/path) == digest for path, digest in seal['outputs'].items())
    measurement = ea.reading(OUT/MEASUREMENT)
    old = archives(measurement)
    new = {key(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    assert tuple(new) == tuple(cases()) and len(new) == seal['count']
    assert seal['gate']['early'] == sum(bool(d) for d in measurement['orders']['first'].values())
    assert seal['gate']['early'] < seal['gate']['required']
    all_rows = old | new
    counts = Counter()
    seen = set()
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        assert k not in seen
        seen.add(k)
        arm, pool, level, seed, sort, delayed = k
        row = new[k]
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert row['mask_sha256'] == seal['masks'][str(seed)]
        assert likeness.measure(ledger, row) == row['likeness']
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        assert row['timing']['unknown'] == 0
        assert row['cash_error'] < 1e-8
        counts['trades'] += len(ledger['trades'])
        counts['max_cash_error'] = max(counts['max_cash_error'], row['cash_error'])
        if arm == ARM:
            exits = Counter(t['why'] for t in ledger['trades'] if t['why'] in ('gap_stop', 'stop'))
            assert exits == row['resting_stops']
            assert all(t['entry'] < t['exit'] for t in ledger['trades'] if t['why'] in exits)
            counts['stop_exits'] += sum(exits.values())
            assert row['vs_base'] == pair(row, all_rows[BASE, pool, level, seed, sort, delayed])
            counts['base_pairs'] += 1
        if 'vs_main' in row:
            assert row['vs_main'] == pair(row, all_rows[arm, 'full', level, 0, 'PF1', False])
            counts['sensitivity_pairs'] += 1
    assert seen == new.keys()
    loss_totals = defaultdict(Counter)
    with gzip.open(OUT/'losses.csv.gz', 'rt', newline='', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            parts = {k: float(row[k]) for k in LOSS_FIELDS}
            assert isclose(parts['actual'], sum(parts[k] for k in ('distance', 'close_beyond', 'overnight')),
                           abs_tol=1e-10)
            loss_totals[row['leverage'], int(row['seed'])].update(dict(n=1, **parts))
    for r in measurement['accounts']:
        assert loss_totals[r['leverage'], r['seed']] == r['losses']['all:all']
    counts['losses_reconciled'] = sum(c['n'] for c in loss_totals.values())
    return all_rows, seal, measurement, dict(counts, ledgers=len(seen),
        measurement_rss_mib=measurement['peak_rss_mib'], replay_rss_mib=seal['peak_rss_mib'])


def mean_expectation(rows, group, field):
    return fmean(r['expectation'][group][field] for r in rows if group in r['expectation']
                 and r['expectation'][group][field] is not None)


def expectation_lines(full):
    for (arm, level, _), rows in full.items():
        for group in EXPECTATION_GROUPS:
            values = [r['expectation'][group] for r in rows if group in r['expectation']]
            if not values:
                continue
            averages = [show(mean_expectation(rows, group, k), PCT)
                        if any(v[k] is not None for v in values) else '—'
                        for k in ('equal', 'entry_weight', 'deployed_weight', 'win', 'loss')]
            yield [arm, level, LABELS.get(group, group.replace('inside', '段内').replace('outside', '段外')),
                   sum(v['n'] for v in values), len(values),
                   show(fmean(v['wins']/v['n'] for v in values), '.2%'), *averages]


def loss_lines(measurement):
    reasons = ('all', 'signal_low', 'ema9', 'ema21', 'top_drawdown_ema9', 'stale', 'margin_call')
    for level in LEVELS:
        total = defaultdict(Counter)
        for r in measurement['accounts']:
            if r['leverage'] == level:
                for label, stats in r['losses'].items():
                    total[label].update(stats)
        labels = [('all', why) for why in reasons]
        labels.extend((c, why) for c in LOSS_GROUPS[1:] for why in reasons)
        assert {f'{c}:{why}' for c, why in labels} >= set(total), sorted(total)
        for channel, why in labels:
            values = total[f'{channel}:{why}']
            n = values['n']
            if n:
                yield [level, LABELS.get(channel, channel), LABELS.get(why, why), n,
                       *[show(values[k]/n, PCT) for k in LOSS_FIELDS[:6]],
                       f'{values["hit"]}（{values["hit"]/n:.1%}）', values['gap'], values['was_added']]


def prior_lines(order):
    for name, groups in order['groups'].items():
        n = sum(r['n'] for r in groups.values())
        for kind, row in groups.items():
            yield [name, '弱' if kind == 'weak' else '强', row['n'], show(row['n']/n, '.1%'),
                   row['n5'], show(row['median5'], PCT)]


def pair_values(pairs, metric, fmt):
    return '／'.join(show(fmean(p[metric][side] for p in pairs), fmt) for side in ('reference', 'candidate'))


PAIR_FIELDS = (('v4', '.2f'), ('2024', PCT), ('2025', PCT), ('compound', PCT),
               ('drawdown', '.2%'), ('half', '.2f'), ('money_share', '.2%'))


def paired_main(full):
    for level in LEVELS:
        pairs = [r['vs_base'] for r in full[ARM, level, False]]
        yield [level, len(pairs), *[pair_values(pairs, k, fmt) for k, fmt in PAIR_FIELDS],
               pair_values(pairs, 'expectation_equal', PCT)]


def seed_readouts(index):
    views = [('L0', 'PF1', False, 'L0 给票和日期'), ('N1', 'PF1', False, 'N1 给票'),
             ('full', 'code', False, '撤 PF1'), ('full', 'CY1', False, 'CY1 跨年排序'),
             ('full', 'PF1', True, '次开成交')]
    for level in LEVELS:
        for pool, sort, delayed, view in views:
            row = index[ARM, pool, level, 0, sort, delayed]
            sensitivity = row.get('vs_main')
            if sensitivity is None:
                sensitivity = pair(row, index[ARM, 'full', level, 0, 'PF1', False])
            reference = row['vs_base']
            yield [level, view, show(sensitivity['v4']['reference']),
                   *[pair_values([reference], k, fmt) for k, fmt in PAIR_FIELDS]]


def render(index, seal, m, checks):
    full = groups(index[a, 'full', level, seed, 'PF1', False]
                  for a in ARMS for level in LEVELS for seed in ea.SEEDS)
    first, last = LEVELS
    before = {level: full[BASE, level, False] for level in LEVELS}
    after = {level: full[ARM, level, False] for level in LEVELS}
    misses = [r for r in m['public_stops'] if r['first_hit']]
    stop_count = sum(sum(r['resting_stops'].values()) for r in (*after[first], *after[last]))
    sections = [
        '# E2E11 · 每笔期望、挂单止损与成交',
        f'E8-c 全池 L2.8 每笔等权期望 {mean_expectation(before[first], "all", "equal"):+.2%}，'
        f'按累计投入相对首开权益加权为 {mean_expectation(before[first], "all", "deployed_weight"):+.2%}。\n'
        f'K-rest 在 L2.8／L1 的全池等权期望为 '
        f'{mean_expectation(after[first], "all", "equal"):+.2%}／{mean_expectation(after[last], "all", "equal"):+.2%}，'
        f'平均亏损 {mean_expectation(after[first], "all", "loss"):+.2%}／{mean_expectation(after[last], "all", "loss"):+.2%}。\n'
        f'前夜买入止损单首半段可成交 {m["orders"]["early"]}/28，K-pre 和 K-both 按 22/28 门禁停止。',
        '## LK1 · 像不像他',
        likeness_table(full, ARMS),
        'Martin 的公开仓位峰值和持有期按 LK1 原定义。模拟收盘单票峰值包含被动漂移。'
        f' [公开数字]({ROOT.parents[2] / "notes/SOURCES.md"}) · [LK1 口径]({ROOT.parent / "LK1/likeness.py"})',
        '## 神似标尺',
        table(['方案', '档', '胜率 20–30%', '平均赢 +18% 至 +25%', '平均亏 −4% 至 −6%', '盈亏比 3–4',
               '平均持仓 5–8', '赢家主动仓位中位', '赢家收盘峰值中位 20–30%', '最大回撤 ≤45%', '两年收益',
               '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单交叠公开段',
               '前三笔占正利润'], spirit_rows(full)),
        '审美取每种子贡献最大的三笔已平仓多头。公开段段首前夜 20 日均额和 ADR 中位为 323 百万美元及 7.74%。',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '胜率项在胜率不超过 30% 时满分。2024 年缺公开多空基准，2025 年纯多账户多空项为零。',
        '## 每笔期望',
        table(['方案', '档', '范围', '已平仓笔数', '种子', '胜率', '等权', '首开仓位加权',
               '累计投入仓位加权', '平均赢', '平均亏'], expectation_lines(full)),
        '期望按已平仓交易的含费盈亏除以整笔实际买入金额，含所有加仓与分批，融资单列在账户层。'
        '每种子先算，再等权平均。首开权重用实际首开仓位，累计投入权重把实际首开及加仓买入金额按首开权益归一。'
        '段内定义为持有区间与 28 段之一交叠，同一笔的全生命周期回报归入一组。'
        '段外包括公开段之前和之后，以及未公开标的或时窗。'
        'Martin 公开汇总折算的等权期望为 2024 年约 +1.43%、2025 年约 +1.52%。'
        f' [计算口径](PREREG_CN.md) · [公开汇总]({ROOT.parents[2] / "notes/SOURCES.md"})',
        '## 冻结亏损单拆解',
        table(['档', '通道', '最终出场', '亏损笔数', '实际亏损', '首开距原保护', '买入到原保护含费',
               '原保护到出场确认收盘', '确认收盘到实际成交', '同笔改挂 Low', '实际提前停', '其中低开', '有加仓'],
              loss_lines(m)),
        '后面三项带符号相加等于实际亏损。首开距原保护只看第一笔成交，展示结构宽度。'
        '买入到原保护按每笔实际买入量加权，并将买卖费归于此项。'
        '实际卖出的每一批从原保护拆到各自确认收盘，再拆到成交开盘。'
        '追保退出使用前收。EMA／时间卖出可以发生在保护价上方，因此中间项可以为正。'
        '拆解按亏损笔数汇总，期望表则先在各种子内计均值。'
        '同笔改挂 Low 保留原首开、首仓股数和靠前的实际动作，至原交易结束为止。'
        '有触价则按新保护清掉剩余，不把释放的资金供给其他交易。'
        ' [逐笔亏损账](/root/replication-jobs/e2e11/losses.csv.gz)',
        '## 公开段保护与入场门禁',
        f'按锚定日 Low 从次日起挂五个交易日，{len(misses)}/28 段被扫，{28-len(misses)}/28 存活。'
        f'严格比较低点和只看收盘分别有 {sum(r["low_broke"] for r in m["public_stops"])} 段、'
        f'{sum(r["close_broke"] for r in m["public_stops"])} 段跌破。'
        '锚定日来自公开图表，个别日期可能偏移。观察窗按交易日，个别短段可越过段峰。',
        table(['段', '首次触发', 'Low 保护价', '成交价', '开盘穿线'],
              ([r['segment'], r['first_hit'], show(r['stop']), show(r['fill']), '是' if r['gap'] else '否']
               for r in misses)),
        table(['口径', '收盘', '成交股日', '占比', '五日样本', '五日中位'], prior_lines(m['orders'])),
        '逐行复算 E2E9 全部 28,381 个严格越过前高的成交股日。'
        'E2E9 在前夜大盘空头时用 0.75 判强收盘，其他时用 0.6。任务书的固定 0.6 另列。'
        '五日回报从盘中估计买价到第五个交易日收盘并扣双边费，缺期末报价的股日剔除。'
        '另有 282 个只触及前高的股日，公开段为 0。'
        ' [原逐股日表](/root/replication-jobs/e2e9/prior-orders.csv.gz)',
        table(['方案', '中点前可成交', '要求', '账户'],
              [['K-rest', '沿 E8-c 原 A／B', '原供单', '跑两档全池与诊断'],
               *[[a, f'{seal["gate"]["early"]}/28', '≥22/28', '门禁停止'] for a in seal['gate']['stopped']]]),
        table(['公开段', '前夜订单首半段首次可成交'],
              ([leg, day or '—'] for leg, day in m['orders']['first'].items())),
        '## 全池收益、回撤与硬线',
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年收益', '最大回撤', '最差月均值',
               '最差单月'], outcome_lines(full)),
        table(['方案', '档', '胜率超线种子 24／25', '低于 52 笔 24／25', '同持最多', '日首开最多',
               '主动单票最大', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        f'K-rest 两档全池共 {stop_count:,} 笔挂单保护退出。'
        '主动单票上限按首开和加仓成交后的权重判断。收盘后价格漂移见 LK1。',
        '## 公开段与段外损益',
        table(['方案', '档', '2025 段内', '2025 段外', '其中段后净损益', '11–12 月对全年贡献',
               '11–12 月复合', '2025 半段', '两年半段', '平均持仓', '两年钱在他段上'], attributed_rows(full)),
        table(['方案', '档', '持仓交叠段', '段内开仓段', '中点前新开段', '日均 A／B 信号', '回撤 ≤45% 种子'],
              coverage_rows(full)),
        '段内损益按股日归属，以 2025 年期初权益为分母。钱在段上按段内收盘权重日占比。'
        f' [股日归因]({ROOT.parent / "E2E5/attribution.py"})',
        '## 合同配对与种子 0 参考',
        table(['档', '配对数', 'v4', '2024 收益', '2025 收益', '两年收益', '最大回撤', '半段', '段内资金', '等权期望'],
              paired_main(full)),
        table(['档', '种子 0', 'K-rest 主跑 v4', '参考 v4', '2024 收益', '2025 收益', '两年收益', '最大回撤',
               '半段', '段内资金'], seed_readouts(index)),
        '双值依次为 E8-c／K-rest，取自 `contract.compare`。冻结名单有事后成分，'
        '本轮主跑和参考均为历史诊断，合同分差为空。K-rest 的保护成交另增时点路径。'
        'L0 给票和日期，N1 给票但自行定入场。撤 PF1 用完整代码序，CY1 逐年用对年概率重排并保持两年连续账户。'
        '次开参考只移动入场并按开盘重新定仓。 '
        '[逐账户合同](/root/replication-jobs/e2e11/accounts.jsonl)',
        '## 分档判读',
        *direction(before, after),
        '## 时点与复算',
        table(['环节', '使用时点'], [
            ['观察池、近线、收窄、排序、指数闸门', '上一交易日收盘及以前'],
            ['K-rest 首开', '当日完整日 K 确认，同收盘价代理'],
            ['K-rest 次开参考', '信号日收盘确认，下一交易日开盘成交且须高于保护'],
            ['K-rest 挂单保护', '自成交后一交易日开始，开盘穿线成交，否则盘中触线成交'],
            ['EMA、T-D、加仓与分批', '完成日确认，在随后有效开盘成交'],
            ['样本', '2023 暖机，2024–25 选择期，合并拟合'],
        ]),
        f'核验 {checks["ledgers"]} 个新账本、{checks["base_pairs"]} 个底座配对、'
        f'{checks["sensitivity_pairs"]} 个主读数对照及 {checks["losses_reconciled"]:,} 笔冻结亏损。'
        f'测量与回放进程峰值 RSS 为 {checks["measurement_rss_mib"]:.1f}／{checks["replay_rss_mib"]:.1f} MiB。'
        ' [复算](README_CN.md) · [封存清单](/root/replication-jobs/e2e11/manifest.json) · '
        '[核验](/root/replication-jobs/e2e11/verification.json)',
    ]
    return '\n\n'.join(sections)+'\n'


def direction(before, after):
    yield ('原亏损的主要部分在止损距离。L2.8 原保护类退出确实多亏了 2.88 个百分点的确认日收盘穿线，'
           '但这类单的平均次开滑移仅 0.01 个百分点。全体亏损单里，EMA 等离场平均会在初始保护价上方卖出，'
           '而挂单会提前退出其中一部分。')
    for level in LEVELS:
        old, new = before[level], after[level]
        result = [r['vs_base'] for r in new]
        yield (f'**{level}。** E8-c／K-rest 的两年收益为 {pair_values(result, "compound", PCT)}，'
               f'最大回撤 {pair_values(result, "drawdown", ".2%")}，半段 {pair_values(result, "half", ".2f")}，'
               f'段内资金 {pair_values(result, "money_share", ".2%")}。'
               f'平均亏损为 {mean_expectation(old, "all", "loss"):+.2%}／'
               f'{mean_expectation(new, "all", "loss"):+.2%}。'
               + ('覆盖和收益均退，平均回撤仍接近六成。' if level == 'L2.8' else
                  '11 个种子的回撤均在 45% 内，最差种子两年仍赚 +92.81%。半段基本持平，'
                  '段内用资略高，2025 年亏损种子从 4 个增到 7 个。保留其低回撤读数。'))
    yield ('两档平均亏损均变浅，同时胜率和平均赢均下降，等权期望更低。'
           'B 类在两档的等权期望仍低于 −5%。保护收紧有防守价值，E8-c 保留为全池底座。'
           '种子 0 次开在 L2.8 两年收益较原次开高，2025 年仍亏；L1 的次开收益较原次开低。'
           '撤 PF1 后 L2.8 种子 0 两年亏损，合并拟合排序与收盘成交路径仍明显影响读数。')


def main():
    index, seal, measured, checks = verify()
    report = render(index, seal, measured, checks)
    for root in (ROOT, OUT):
        (root/'REPORT_CN.md').write_text(report, encoding='utf-8')
    pools.DUMP(OUT/'verification.json', checks)
    print(checks)


if __name__ == '__main__':
    main()
