"""Verify sealed queue results and write the two report copies."""

from collections import Counter, defaultdict
import csv
import gzip
from statistics import fmean

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E6.report import spirit_rows
from studies.martin_luk.flow.rounds.E2E9.report import TITLES, ratio
from studies.martin_luk.flow.rounds.LK1 import likeness

from .preflight import GATE_SEGMENTS, OUT, PREFLIGHT, ROOT, choices, ea, previous
from .queue import BASE, CANDIDATES
from .run import ACCOUNTS, LEDGERS, LEVELS, METRICS, REJECTIONS, SEGMENTS, cases, compare, controls, key


def csv_rows(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', newline='', encoding='utf-8') as stream:
        yield from csv.DictReader(stream)


def verify():
    run = ea.reading(OUT/'manifest.json')
    gate = ea.reading(OUT/PREFLIGHT)
    refs = controls()
    assert all(ea.Q.sha(p) == sha for p, sha in run['inputs'].items())
    assert all(ea.Q.sha(OUT/p) == sha for p, sha in run['outputs'].items())
    assert ea.Q.digest(run['inputs']) == run['fingerprint']
    assert run['chosen'] == gate['chosen'] == choices(gate['measured'])
    assert run['pins'] == gate['pins'] and run['masks'] == gate['masks']
    rows = {key(row): row for row in ea.read_rows(OUT/ACCOUNTS)} if run['chosen'] else {}
    assert tuple(rows) == tuple(cases(run['chosen'])) and len(rows) == run['accounts']
    ledgers = set()
    if rows:
        for ledger in ea.read_rows(OUT/LEDGERS):
            k = key(ledger)
            assert k not in ledgers
            row = rows[k]
            ledgers.add(k)
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            assert row['likeness'] == likeness.measure(ledger, row)
            assert row['periods'] == ea.dn.period_results(ledger['curve'])
            assert row['comparison'] == compare(row, refs)
            assert row['mask_sha256'] == run['masks'][str(row['seed'])]
            assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
    assert ledgers == rows.keys()
    stock_days = Counter()
    timely = defaultdict(set)
    keys = set()
    for r in csv_rows(OUT/GATE_SEGMENTS):
        arm, seed, segment = r['arm'], int(r['seed']), r['segment']
        k = arm, seed, segment
        assert k not in keys and seed in ea.SEEDS
        keys.add(k)
        assert 0 <= int(r['timely_days']) <= int(r['stock_days'])
        stock_days[arm] += int(r['stock_days'])
        if int(r['timely_days']):
            timely[arm].add((seed, segment))
    assert len(keys) == (1+len(CANDIDATES))*len(ea.SEEDS)*28
    for arm, metrics in gate['measured'].items():
        assert metrics == dict(stock_days=stock_days[arm], timely_segment_seeds=len(timely[arm]),
                               unique_timely_segments=len({s for _, s in timely[arm]}))
    sealed_days = sum(r['admission']['public']['filled'] for r in refs.values() if
                      r['leverage'] == 'L2.8' and r['sort'] == 'PF1' and not r['delayed'])
    assert stock_days[BASE] == sealed_days
    return run, gate, refs, rows, timely


def rejection_lines(primary, candidates):
    main = {(r['arm'], r['leverage'], r['seed']): r for r in primary}
    missed = Counter()
    causes = previous.CAUSES
    inputs = [(BASE, previous.OUT/SEGMENTS), *((arm, OUT/SEGMENTS) for arm in candidates)]
    for arm, path in inputs:
        for r in csv_rows(path):
            if r.get('arm', BASE) != arm or r['leverage'] not in LEVELS:
                continue
            n = int(r['signals'])
            assert n == sum(int(r[c]) for c in ('filled', *causes))
            if r['overlap'] == '0' and n:
                assert not int(r['filled'])
                missed[arm, r['leverage']] += 1
    if candidates:
        actual = defaultdict(Counter)
        for r in csv_rows(OUT/REJECTIONS):
            k = r['arm'], r['leverage'], int(r['seed'])
            for scope in ('full', 'public', 'missed'):
                if scope == 'full' or r[scope] == '1':
                    actual[k, scope][r['cause']] += 1
        for k, row in main.items():
            if k[0] != BASE:
                for scope in ('full', 'public', 'missed'):
                    assert actual[k, scope] == Counter(row['admission'].get(scope, {}))
    for arm, level in ((arm, level) for arm in (BASE, *candidates) for level in LEVELS):
        account_rows = [main[arm, level, seed] for seed in ea.SEEDS]
        for scope, label in (('missed', '首半段有信号、至峰日无持仓交叠'), ('public', '段首至峰日全部信号')):
            counts = Counter()
            for row in account_rows:
                counts.update(row['admission'].get(scope, {}))
            denied = sum(counts[c] for c in causes)
            episodes = f'{missed[arm, level]}/{len(ea.SEEDS)*28}' if scope == 'missed' else '—'
            yield [arm, level, label, episodes, sum(counts.values()), counts['filled'], denied,
                   *[ratio(counts[c], denied) for c in causes]]


def reading_rows(refs, rows):
    checks = 0
    table_rows = []
    for arm in (BASE, *CANDIDATES):
        for level in LEVELS:
            control = refs[level, 0, 'PF1', False]
            for label, sort, delayed in (('收盘代理', 'PF1', False), ('次开成交', 'PF1', True),
                                         ('去除全部排序后按代码', 'code', False)):
                if arm == BASE or sort == 'code':
                    row = refs[level, 0, sort, delayed]
                    comparison = previous.compare_rows(row, control, METRICS)
                    assert all(p['kind'] == 'diagnostic' and p['delta'] is None for p in comparison.values())
                    checks += 1
                    origin = 'E2E9 封存' if arm == BASE else '共用 E8-c 纯代码序'
                else:
                    row = rows.get((arm, level, 0, delayed))
                    origin = '本轮回放' if row else '停在门禁'
                values = ['—']*6
                if row:
                    s = row['summary']
                    values = [f'{s["v4"]:.2f}', *[f'{s["annual"][y]["return_"]:+.2%}' for y in ea.YEARS],
                              f'{s["compound"]:+.2%}', f'{s["drawdown"]:.2%}', s['half']]
                table_rows.append([arm, level, label, origin, *values])
    return table_rows, checks


def main():
    run, gate, refs, rows, timely = verify()
    candidates = run['chosen']
    base = [refs[level, seed, 'PF1', False] for level in LEVELS for seed in ea.SEEDS]
    primary = [*base, *(r for r in rows.values() if not r['delayed'])]
    full = groups(primary)
    lk_rows = []
    for arm in (BASE, *candidates):
        rendered = likeness.render({level: {r['seed']: r['likeness'] for r in full[arm, level, False]}
                                    for level in LEVELS}).splitlines()
        lk_rows.extend(f'| {arm} {line}' for line in rendered[2:])
    lk = '\n'.join([f'| 方案 {rendered[0]}', f'| --- {rendered[1]}', *lk_rows])
    slots = gate['measured']
    best = max(CANDIDATES, key=lambda arm: slots[arm]['timely_segment_seeds'])
    hit = timely[BASE]
    gate_rows = []
    for arm, m in slots.items():
        h = timely[arm]
        gate_rows.append([arm, m['stock_days'], f'{len(h)}/{len(ea.SEEDS)*28}', f'{m["unique_timely_segments"]}/28',
                          len(h & hit), len(h-hit), len(hit-h),
                          '对照' if arm == BASE else '扩跑' if arm in candidates else '停在门禁'])
    segment_additions = Counter(seg for _, seg in timely[best]-hit)
    added = '、'.join(f'{segment}（{n} 个种子）' for segment, n in segment_additions.most_common())
    comparison_rows = []
    for (arm, level, delayed), account in full.items():
        if delayed or arm == BASE:
            continue
        checks = [r['comparison'][BASE]['v4'] for r in account]
        comparison_rows.append([arm, level, len(checks), f'{fmean(p["candidate"] for p in checks):.2f}',
                                f'{fmean(p["reference"] for p in checks):.2f}'])
    reference_rows, reference_checks = reading_rows(refs, rows)
    rejected = list(rejection_lines(primary, candidates))
    fit = gate['fit']
    findings = []
    for level in LEVELS:
        accounts = full[BASE, level, False]
        value = lambda field: fmean(r['summary'][field] for r in accounts)
        hold = fmean(r['likeness']['concurrent_mean'] for r in accounts)
        lost = sum(r['summary']['annual']['2025']['return_'] < 0 for r in accounts)
        findings.append(
            f'- **{level}**　E8-c 两年 {value("compound"):+.2%}，半段 {value("half"):.2f}，'
            f'段内资金 {value("money_share"):.2%}，日均持仓 {hold:.2f} 只，最大回撤 {value("drawdown"):.2%}，'
            f'2025 年亏损种子 {lost}/11。'
        )
    first = slots[BASE]
    leading = slots[best]
    intro = (
        f'三个排序取值中，{best} 最接近 E8-c，公开段入额股日为 {leading["stock_days"]} 对 '
        f'{first["stock_days"]}，首半段命中 {leading["timely_segment_seeds"]} 对 '
        f'{first["timely_segment_seeds"]} 个段种子。\n'
        f'{best} 在原对照漏掉的地方新增 {len(timely[best]-hit)} 个及时段种子，同时丢掉 '
        f'{len(hit-timely[best])} 个原命中。\n'
        + ('三个取值均停在前置门禁，底座保留 E8-c。' if not candidates else
           f'进入账户的取值为 {"、".join(candidates)}。')
    )
    sections = [
        '# E2E10 · E8-c 入场队列',
        intro,
        '## LK1 · 像不像他', lk, likeness.sources(),
        '## 神似标尺',
        table(['方案', '档', '胜率 20–30%', '平均赢 +18% 至 +25%', '平均亏 −4% 至 −6%', '盈亏比 3–4',
               '平均持仓 5–8', '赢家主动仓位中位', '赢家收盘峰值中位 20–30%', '最大回撤幅度 ≤45%', '两年收益',
               '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单交叠公开段', '前三笔占正利润'],
              list(spirit_rows(full))),
        '审美用每个种子贡献最大的三笔已平仓多头。公开段段首前夜 20 日均成交额与 ADR 中位为 323 百万美元及 7.74%。',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'], score_lines(full)),
        '胜率 ≤30% 时该项满分。2024 年缺公开多空基准，2025 年纯多账户多空项为 0。',
        '## 前置门禁',
        table(['取值', '段内入额股日', '首半段入额的段种子', '跨种子唯一段', '保留原命中', '新增', '失去', '处置'],
              gate_rows),
        f'用 L2.8 的 11 种子，核对 {gate["queues"]:,} 个有实际有效单的日队列，其中 '
        f'{gate["competing"]:,} 个触发排序。逐日在原码序或 PF1 顺序下排进前 K 的票全部与 '
        f'{gate["actual_fills"]:,} 次实际首开一致。K 为原队列当日实际成交数，保留了持仓、日上限、敞口及掩码的影响。'
        '首半段采用锚定日至交易日中点（含）。'
        ' [逐段逐种子](/root/replication-jobs/e2e10/preflight-segments.csv)',
        f'{best} 的新增来自 {added}。固定 E8-c 的每日成交名额后，三个取值都失去了多数原命中。'
        '门禁量的是 L2.8 原持仓路径上的队列机会。L1 的排序结果及两档切换排序后的持仓路径均未测量。',
        table(['前夜维度', '有效段首', 'P10', '中位数', 'P90'], [
            [label, fit['counts'][i], *[format(fit[k][i], fmt) for k in ('p10', 'center', 'p90')]]
            for i, (label, fmt) in enumerate((('ADR20', '.2%'), ('C／9EMA−1', '+.2%'),
                                             ('5／20 日真实波幅', '.3f'), ('已完成四周区间位置', '.2%')))
        ]),
        '## 分档账户与硬线',
        '\n'.join(findings),
        table(['方案', '档', '2024 收益', '2025 收益', '2025 亏损种子', '两年复合', '最大回撤',
               '最差月均值', '最低单月（月 · 种子 · 收益）'], list(outcome_lines(full))),
        table(['方案', '档', '年度胜率超 35% 种子', '年度少于 52 笔种子', '同时最多', '日首开最多',
               '主动单票最高', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        '硬线表按 2024／2025 顺序列年度违规种子。E8-c 两档均有封存的 11 种子全池账本。'
        + ('' if candidates else '本轮三个取值的账户收益、回撤和硬线均未测量。'),
        '## 公开段拒单原因',
        table(['方案', '档', '范围', '漏段／308', '信号股日', '首开', '拒单', *TITLES], rejected),
        '首半段有信号且至峰日从未持有才计入漏段。把可成交单移到队首可成交、但前单耗尽名额或敞口时归为排序。'
        '排序包含无竞争时的代码序。其他包含当日已持同票、掩码和无效保护价。'
        ' [E2E9 逐股日账](/root/replication-jobs/e2e9/rejections.csv.gz)',
        '## 种子 0 执行参考',
        table(['方案', '档', '口径', '来源', 'v4', '2024 收益', '2025 收益', '两年复合', '最大回撤', '半段'],
              reference_rows),
        '纯代码序撤去 PF1 及本轮全部排序，观察池和执行沿用 E8-c，因此共用封存读数。'
        '次开用信号日收盘确认，次日开盘价须高于信号日保护线。收盘代理沿用同日完整日 K 确认和同收盘估成交。'
        ' [E2E9 执行参考](/root/replication-jobs/e2e9/REPORT_CN.md)',
        '## 合同与复算',
        '使用 2023 暖机及 2024–25 合并拟合。PF1 和 taste 的排序输入均截止信号前夜，'
        '合并拟合阶段分别使用公开段标签和公开段首的汇总值。'
        '账户对照与执行参考调用 `contract.compare`，事后冻结名单按历史诊断处理，保留双方原值。'
        f'本轮重放 {run["accounts"]} 个候选账户，种子 0 参考核对 {reference_checks} 行。'
        f'前置门禁用时 {gate["seconds"]:.2f} 秒，峰值 RSS {gate["peak_rss_mib"]:.1f} MiB。'
        ' [预登记](PREREG_CN.md) · [复算](README_CN.md) · [核验](/root/replication-jobs/e2e10/verification.json)',
    ]
    if comparison_rows:
        sections.append(table(['方案', '档', '历史诊断对数', '候选 v4 原值', '基线 v4 原值'], comparison_rows))
    checked = dict(gate_rows=(1+len(CANDIDATES))*len(ea.SEEDS)*28, archived_controls=len(refs),
                   candidate_accounts=len(rows), reference_contract_rows=reference_checks,
                   chosen=candidates, peak_rss_mib=max(gate['peak_rss_mib'], run['peak_rss_mib']))
    previous.pools.DUMP(OUT/'verification.json', checked)
    report = '\n\n'.join(sections) + '\n'
    for directory in (OUT, ROOT):
        (directory/'REPORT_CN.md').write_text(report, encoding='utf-8')
    print(checked, flush=True)


if __name__ == '__main__':
    main()
