"""Verify the sealed replays and render the E2E15 comparison."""

from collections import defaultdict
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.E2E7.report import likeness_table
from studies.martin_luk.flow.rounds.E2E11.report import pair_values
from studies.martin_luk.flow.rounds.LK1 import likeness

from .policy import REUP
from .run import ACCOUNTS, ARMS, BASE, BOTH, LEDGERS, MAIN, OUT, REFERENCES, ROOT
from .run import cases, compare, controls, ea, key, pools, qualified

FIELDS = (
    ('v4', '.2f'), ('2024_coverage', '.2f'), ('2025_coverage', '.2f'), ('half', '.2f'),
    ('2025_return_', '+.2%'), ('compound', '+.2%'), ('drawdown', '.2%'), ('money_share', '.2%'),
)
COLUMNS = ['v4', '2024 覆盖分', '2025 覆盖分', '两年半段', '2025 收益', '两年收益', '回撤', '段内资金']


INTRO = (
    'N1 种子 0 在 L2.8 复现 E8-c 的 13 个半段，U-reup、U-tdsoft、U-both 分别捕获 14、15、15 段，三组都达到扩跑门槛。\n'
    '全池 L2.8 三组半段数均低于 E8-c，U-reup 的 2025 年收益由 +112.47% 到 +152.59%，平均最大回撤由 −60.68% 到 −59.20%。\n'
    '全池 L1 的 U-both 捕获半段由 3.18 到 3.64，2025 年收益由 +18.44% 到 +42.58%，11 个种子的回撤均超过 45%，本轮保留 E8-c，U-both 留作 L1 诊断。'
)
DETAIL = (
    '**L2.8。** U-reup 两年收益为 +848.02%，E8-c 为 +675.64%。该版本的 2025 覆盖分由 40.80 到 34.24，'
    '半段由 9.55 到 8.36，2025 年有 1 个种子亏损。821 笔接回中 813 笔已平，等权平均 −0.23%，'
    '账户归一后贡献平均 +61.60 个百分点，较大的接回赢单与等权读数方向不同。'
    'U-tdsoft 与 U-both 的 2025 年收益分别为 +64.69% 和 +50.96%，回撤深于 E8-c。'
    '仅 U-reup 在全池兼有更高收益与更浅的平均回撤，公开段覆盖代价仍在。\n\n'
    '**L1。** U-both 的 2025 覆盖分由 20.52 到 20.99，2024 覆盖分由 17.48 到 16.26。'
    '两年收益 +261.69%，E8-c 为 +202.00%。基准 7 个种子在 45% 回撤以内，U-both 为 0 个。'
    '302 笔接回中 290 笔已平，等权平均 +2.17%，归一后贡献 +13.73 个百分点。'
    '单用 U-tdsoft 的两年收益为 +262.43%，平均回撤 −45.67%，3 个种子在 45% 以内，半段数与 E8-c 同为 3.18，'
    '两年覆盖分都较低。三组 2025 年均无亏损种子，E8-c 有 4 个。L1 有收益改善，持仓覆盖与回撤仍需同时审视。\n\n'
    '**时点和排序。** 撤 PF1 的种子 0 三组半段均少于同口径 E8-c。L2.8 普通买单切到次开后，'
    'U-reup 两年 +99.75%，对照 +33.02%，半段同为 4。L1 次开 U-both 两年 +160.53%，'
    '对照 +103.32%，半段同为 2。这些读数各只有一个种子。两档三组的全池主口径均守住硬线。'
)


def verify():
    gate, seal = (ea.reading(OUT/name) for name in ('preflight.json', 'manifest.json'))
    old = controls()
    index, events = {}, {}
    total_trades, max_error = 0, 0.
    for prefix, manifest in (('gate-', gate), ('', seal)):
        assert all(ea.Q.sha(p) == digest for p, digest in manifest['inputs'].items())
        assert all(ea.Q.sha(OUT/p) == digest for p, digest in manifest['outputs'].items())
        rows = {key(row): row for row in ea.read_rows(OUT/(prefix+ACCOUNTS))}
        expected = ([(a, 'N1', 'L2.8', 0, 'PF1', False) for a in (BASE, *ARMS)]
                    if prefix else list(cases(gate['chosen'])))
        assert list(rows) == expected and len(rows) == manifest['count']
        if prefix:
            assert qualified(rows.values()) == gate['chosen'] == seal['chosen']
        assert not index.keys() & rows.keys()
        index.update(rows)
        seen = set()
        for ledger in ea.read_rows(OUT/(prefix+LEDGERS)):
            k = key(ledger)
            assert k not in seen
            seen.add(k)
            row = rows[k]
            trades, curve = ledger['trades'], ledger['curve']
            assert ea.Q.digest([trades, curve]) == ledger['sha256'] == row['ledger_sha256']
            assert ea.dn.period_results(curve) == row['periods']
            assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
            assert row['vs_base'] == compare(row, old[BASE, *k[1:]])
            assert row['likeness'] == likeness.measure(ledger, row)
            assert len(row['captures']) == 28
            assert row['summary']['half'] == sum(c['capture'] >= .5 for c in row['captures'].values())
            reentered = {(t['entry'], t['code']): t for t in trades if t['kind'] == REUP}
            restored = ledger['reentries']
            assert len(restored) == len(reentered) == row['reentries'].get('filled', 0)
            for entry in restored:
                trade = reentered[entry['entry'], entry['code']]
                assert trade['ret_invested'] == entry['ret'] and trade['pnl'] == entry['pnl']
                assert trade['signal_day'] == entry['signal'] and trade['channel'] == 'reup'
            assert row['max_daily'] == max(d['entries'] for d in ledger['gate'])
            events[k] = restored
            total_trades += len(trades)
            max_error = max(max_error, row['cash_error'])
        assert seen == rows.keys()
    return index, old, events, seal, dict(ledgers=len(index), trades=total_trades, max_cash_error=max_error,
                                          base_checks=len(gate['checked'])+len(seal['checked']))


def paired(readouts):
    return [pair_values(readouts, metric, fmt) for metric, fmt in FIELDS]


def main_tables(full, chosen):
    for arm in (BASE, *chosen):
        for level in ea.LEVELS:
            rows = full[arm, level, False]
            pairs = [r['vs_base'] for r in rows]
            result = paired(pairs)
            score = pairs[0]['v4']
            assert score['delta'] is None
            if arm != BASE and abs(fmean(p['v4']['candidate']-p['v4']['reference'] for p in pairs)) < 3:
                result[0] += '（噪声内）'
            yield [arm, level, len(pairs), *result]


def reference_rows(index, chosen):
    for arm in chosen:
        for level in ea.LEVELS:
            for pool, sort, delayed, label in REFERENCES:
                k = arm, pool, level, 0, sort, delayed
                side = compare(index[k], index[arm, 'full', level, 0, 'PF1', False])
                yield [arm, level, label, show(side['v4']['reference']), *paired([index[k]['vs_base']])]


def captures(index):
    for level in ea.LEVELS:
        rows = [index.get((a, 'N1', level, 0, 'PF1', False)) for a in (BASE, *ARMS)]
        pair = [(row, rows[0]) for row in rows if row]
        for segment in rows[0]['captures']:
            metric = {'capture': lambda row: row['captures'][segment]['capture']}
            values = [compare_rows(row, base, metric)['capture']['candidate'] for row, base in pair]
            code, start, _ = segment.split(':')
            focus = code.rsplit('.', 1)[-1] in ('IONQ', 'AMPX', 'RIVN', 'UPST', 'TSLA')
            if focus or len({x >= .5 for x in values}) > 1:
                by_arm = iter(values)
                yield [level, f'{code} {start}', *[show(next(by_arm), '.2%') if row else '—' for row in rows]]


def event_rows(index, events, seal):
    for arm in seal['chosen']:
        for level in ea.LEVELS:
            views = [('全池 11 种子', ('full', 'PF1', False), ea.SEEDS)]
            views += [(label + ' 种子 0', (pool, sort, delayed), (0,)) for pool, sort, delayed, label in REFERENCES]
            for label, (pool, sort, delayed), seeds in views:
                keys = [(arm, pool, level, seed, sort, delayed) for seed in seeds]
                rows = [index[k] for k in keys]
                entries = [e for k in keys for e in events[k]]
                closed = [e for e in entries if e['exit_reason'] != 'end']
                eligible = sum(sum(v for k, v in row['reentries'].items() if k.startswith('eligible_')) for row in rows)
                per_seed = len(seeds)
                yield [arm, level, label, eligible, len(entries), len(closed),
                       sum(e['clipped'] for e in entries),
                       show(median(e['weight'] for e in entries), '.2%') if entries else '—',
                       show(fmean(e['ret'] > 0 for e in closed), '.2%') if closed else '—',
                       show(fmean(e['ret'] for e in closed), '+.2%') if closed else '—',
                       show(sum(e['pnl'] for e in entries)/per_seed, '+.2%') if entries else '—']


def restoration_breakdown(events, chosen):
    for arm in chosen:
        for level in ea.LEVELS:
            all_entries = [e for seed in ea.SEEDS for e in events[arm, 'full', level, seed, 'PF1', False]]
            for year in ea.YEARS:
                entries = [e for e in all_entries if e['entry'].startswith(year)]
                if not entries:
                    continue
                by_reason = defaultdict(list)
                for e in entries:
                    by_reason[e['sale_reason']].append(e)
                for reason, rows in sorted(by_reason.items()):
                    closed = [e for e in rows if e['exit_reason'] != 'end']
                    yield [arm, level, year, reason, len(rows), len(closed),
                           show(fmean(e['ret'] for e in closed), '+.2%') if closed else '—',
                           show(median(e['days'] for e in closed), '.1f') if closed else '—',
                           show(sum(e['pnl'] for e in rows)/len(ea.SEEDS), '+.2%')]


def sections(index, old, events, seal, checks):
    chosen = seal['chosen']
    arms = (BASE, *chosen)
    full = groups((old if arm == BASE else index)[arm, 'full', level, seed, 'PF1', False]
                  for arm in arms for level in ea.LEVELS for seed in ea.SEEDS)
    # The archived controls have no comparison to themselves in this round.
    for level in ea.LEVELS:
        full[BASE, level, False] = [dict(row, vs_base=compare(row, row)) for row in full[BASE, level, False]]
    gate_rows = [index[arm, 'N1', 'L2.8', 0, 'PF1', False] for arm in (BASE, *ARMS)]
    return [
        '# E2E15 · 已证实仓位接回与 T-D 退出线',
        INTRO,
        '## LK1 · 像不像他',
        likeness_table(full, arms).replace('\\n', '\n'),
        f'公开数字沿用 LK1。模拟收盘单票峰值包含被动涨跌造成的权重漂移。 [LK1 口径]({ROOT.parent}/LK1/likeness.py)',
        '## 神似标尺',
        table(['方案', '档', '胜率 20–30%', '平均赢 +18% 至 +25%', '平均亏 −4% 至 −6%', '盈亏比 3–4',
               '平均持仓 5–8', '赢家主动仓位中位', '赢家收盘峰值中位 20–30%', '回撤 ≤45%', '两年收益',
               '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单交叠公开段',
               '前三笔占正利润'], spirit_rows(full)),
        '审美代理取各种子绝对利润最大的三笔已平多头。公开段锚定前夜均额中位为 323 百万美元，ADR 中位为 7.74%。',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '胜率项在胜率不超过 30% 时满分。2024 年缺公开多空计分基准，2025 年纯多账户该项为零。',
        '## N1 门禁',
        table(['方案', '半段／28', '门禁', '接回', 'T-D 延后退出的公开股日 峰前／峰日／峰后'],
              ([r['arm'], r['summary']['half'], '底座' if r['arm'] == BASE else
                '扩跑' if r['arm'] in chosen else '停止', r['reentries'].get('filled', 0),
                '／'.join(str(r['soft_days']['public'].get(k, 0)) for k in ('before', 'peak', 'after'))]
               for r in gate_rows)),
        '门禁只看 L2.8 种子 0 是否至少捕获 13 个半段。公开股日从段首计到峰后 10 个交易日，统计同一账户路径下被 21EMA 留下的一日。',
        table(['档', '公开段', BASE, *ARMS], captures(index)),
        '表列 E2E14 的 T-D 或 Low 路径标的和半段命中状态变化的公开段。冻结覆盖要求收盘权重达到 10% 并捕获公开段至少 50% 涨幅。 [E2E14 诊断](/root/replication-jobs/e2e14/REPORT_CN.md)',
        'N1 L2.8 中，U-reup 在 10 月 3 日接回 IONQ，权重 17.44%，该笔含费 +3.79%。'
        'U-tdsoft 让 IONQ 和 AMPX 越过半段线。E8-c 的 UPST 与 TSLA 两笔相关 Low 离场前最高分别为 +0.32R 和 −1.22R，'
        '均没有进接回资格。 [门禁逐笔账本](/root/replication-jobs/e2e15/gate-ledgers.jsonl.gz)',
        '## 全池配对与硬线',
        table(['方案', '档', '配对数', *COLUMNS], main_tables(full, chosen)),
        '每格依次为同档 E8-c 和该取值。按种子对齐 2024–25 合并拟合，使用相同缺单掩码。冻结股票池带事后名单，`contract.compare` 返回历史诊断，分差为空。小于 3 分的 v4 原值差记为噪声内。',
        table(['方案', '档', '胜率超线种子 24／25', '笔数不足种子 24／25', '最多同持', '日首开最多',
               '最大主动单票', '两年亏损种子', '最弱两年收益'], hard_lines(full)),
        '## 种子 0 参考',
        table(['方案', '档', '口径', '该方案全池 PF1 收盘 v4', *COLUMNS], reference_rows(index, chosen)),
        'L0 给票和日期。N1 只给 26 只票。撤 PF1 在同池用代码序。普通买单次开在完成信号后的开盘成交。接回在各口径均按次开执行。',
        '## 接回后的结果',
        table(['方案', '档', '口径', '合格旧仓离场', '接回笔数', '已平笔数', '毛敞口截量笔数',
               '接回权重中位', '已平胜率', '已平平均收益', '账户贡献'], event_rows(index, events, seal)),
        table(['方案', '档', '接回年份', '前笔退出原因', '接回笔数', '已平笔数', '已平平均收益',
               '持有交易日中位', '账户贡献'], restoration_breakdown(events, chosen)),
        '合格旧仓离场可因已有普通仓、未重获 9EMA 和卖价、无有效开盘、掩码或账户限制而没有接回。收益按完整接回生命周期算，含买卖费和后续加仓。账户贡献为含期末标记的净损益除以两年首日账户本金，再对种子取均值。融资计在账户层。每笔接回在多种子中可重复出现。 [逐笔账本](/root/replication-jobs/e2e15/ledgers.jsonl.gz)',
        '## 按档判读',
        DETAIL,
        '## 预登记与核验',
        '同一规则用于所有标的。0.5% 首仓风险与 15% 试仓上限用于普通买单。接回用前次卖出前的权益权重及 30% 上限，重设信号 Low 和 1R 证实状态。T-D 在当晚用本笔当前 R 选 9EMA 或 21EMA，继续暂停加仓。 [预登记](PREREG_CN.md)',
        f'冻结 E8-c 的 {checks["base_checks"]} 个种子 0 对照逐笔复现。共核对 {checks["ledgers"]} 份回放账本、'
        f'{checks["trades"]} 笔交易及配对字段，最大现金误差 {checks["max_cash_error"]:.2g}。'
        f'全池阶段单进程，CPU 1 的配额 80%，峰值 RSS {seal["peak_rss_mib"]:.1f} MiB，硬内存限制 850 MiB。'
        '回放只读选择期冻结缓存。首次回归测试漏设 `RFLOW_SELECTION_ONLY`，读到了旧留出期夹具，'
        '其中 Martin 档案回归在既有缓存指纹检查处失败。中止该批研究测试后按选期限制重跑。'
        '回归发生在全部账户回放完成之后。 [运行清单](/root/replication-jobs/e2e15/manifest.json) · [复算说明](README_CN.md)',
    ]


def main():
    index, old, events, seal, checks = verify()
    report = '\n\n'.join(sections(index, old, events, seal, checks)) + '\n'
    (OUT/'REPORT_CN.md').write_text(report, encoding='utf-8')
    (ROOT/'REPORT_CN.md').write_text(report, encoding='utf-8')
    pools.DUMP(OUT/'verification.json', checks)
    print(checks)


if __name__ == '__main__':
    main()
