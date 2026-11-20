"""Verify the sealed round and render LK1, both execution paths, and daily head trades."""

from collections import defaultdict
from itertools import product
from math import isfinite
from statistics import fmean
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E1.report import score_lines, show, table
from studies.martin_luk.flow.rounds.E2E19.report import SPIRIT, TITLES, metrics, taste_rows, trade_days
from studies.martin_luk.flow.rounds.E2E20.measure import archived_ledgers
from studies.martin_luk.flow.rounds.E2E20.report import NAMES, entry_table, mean_part

from .preflight import LEVELS, OUT, PREFLIGHT, base, ea
from .run import ACCOUNTS, COMPARISONS, LEDGERS, MANIFEST, PATHS, case_key, identity, references
from .trail import ARMS, MAIN, STRESS, Lines

PATH_LABELS = {MAIN: '原文', STRESS: '成交日保护', 'close': '收盘代理'}
HARD_LABELS = {'win': '胜率', 'entries': '年度首开数', 'simultaneous': '同时持仓',
               'position': '主动单票仓位', 'new': '每日首开', 'profitable': '两年累计收益'}


def label(arm, path):
    return f'{arm} {PATH_LABELS[path]}'


def pair_stats(arm, level, path, groups):
    candidate = groups[arm, level, path]
    seeds = {r['seed'] for r in candidate}
    reference = [r for r in groups[base.PRIOR, level, path] if r['seed'] in seeds]
    assert len(candidate) == len(reference)
    return metrics(reference), metrics(candidate)


def qualifies(arm, groups):
    for level, path in product(LEVELS, PATHS):
        rows = groups.get((arm, level, path), ())
        if len(rows) != len(ea.SEEDS) or not all(all(r['hard'].values()) for r in rows):
            return False
        ref, alt = pair_stats(arm, level, path, groups)
        if (alt['compound'] < ref['compound'] or alt['half'] < ref['half'] or
                any(a < b for a, b in zip(alt['coverage'], ref['coverage'], strict=True)) or
                any(alt['spirit'][i] <= ref['spirit'][i] for i in (1, 3, 5))):
            return False
    return True


def highlights(groups, stats, preflight):
    score, gains = [], []
    for arm in ARMS:
        if not preflight['arms'][arm]['replay']:
            score.append(f'{arm} 止于固定账本预检，两档均无账户分')
            continue
        for level in LEVELS:
            n = len(groups[arm, level, MAIN])
            paths = []
            for path in PATHS:
                m = stats[arm, level, path]
                names = '、'.join(s[0] for s, ok in zip(SPIRIT, m['passes'], strict=True) if ok) or '无'
                cov = '／'.join(show(v) for v in m['coverage'])
                paths.append(f'{m["v4"]:.2f}（覆盖 {cov}，神似 {m["fit"]}/8 · {names}）')
                ref, alt = pair_stats(arm, level, path, groups)
                measures = '、'.join(f'{show(ref["spirit"][i], fmt)}→{show(alt["spirit"][i], fmt)}'
                                    for i, fmt in ((1, '+.2%'), (3, '.2f'), (5, '.2%')))
                gains.append(f'{arm} {level} {PATH_LABELS[path]} {measures}')
            score.append(f'{arm} {level}（{n} 种子）' + '／'.join(paths))
    replaceable = [arm for arm in ARMS if qualifies(arm, groups)]
    verdict = ('具备替换条件的取值为 ' + '、'.join(replaceable) if replaceable
               else '保留 K-pre，三个取值均未满足两种执行口径同时前进的替换条件')
    return ['冻结 v4、2024／25 覆盖分和神似达标项依主行／参考行排列，' + '，'.join(score) + '。',
            '按平均赢、盈亏比、赢家收盘峰值仓位中位的顺序列出同种子变化，'
            + ('，'.join(gains) if gains else '三组均无账户回放') + '。', verdict + '。']


def gate_sections(preflight, manifest):
    fixed, half, explanations = [], [], []
    for arm, gate in preflight['arms'].items():
        for level in LEVELS:
            s = gate['levels'][level]
            fixed.append([arm, level, *(s.get(k, 0) for k in ('before', 'peak', 'after', 'earlier_signal', 'extended',
                         'additional_days', 'additional_days_at_gross_cap', 'displaced_floor')),
                         f'{show(mean_part(s, "increment", "priced"), "+.2%")}（{s.get("priced", 0)}）'])
        replay = manifest['half_gate'].get(arm, {})
        cells = []
        for level, path in product(LEVELS, PATHS):
            check = replay.get('checks', {}).get(f'{level}/{path}')
            cells.append(f'{check["candidate"]}／{check["reference"]}' if check else '—')
        status = '每档 11 种子' if replay.get('expanded') else '仅种子 0' if replay else '停止于账本预检'
        half.append([arm, *cells, status])
        if gate['only_before']:
            explanations.append(f'{arm} 在公开段窗内只在峰前发出变体离场信号，停在预检。')
        if gate['outside_bad']:
            explanations.append(f'{arm} 两档段外续持均值均低于 −2 个百分点，同时占用接近毛敞口上限的名额日，停在预检。')
    return [
        '## 双向门禁',
        f'冻结账本预检用时 {preflight["seconds"]:.1f} 秒。峰前、峰日、峰后只计变体离场线的信号，'
        '同一股票归入匹配的公开段窗口。提前信号计全账。段外续持以原持有窗和公开段无交叠为准，'
        '名额日按同账户同股同日去重。增量按原退出剩余股份折算到累计投入，计卖费差，'
        '只计有可用成交价或完整 20 日末收盘价的续持。原入场日 Low 与 T-D 可先终止续持。',
        table(['取值', '档', '峰前', '峰日', '峰后', '全账提前信号', '段外续持笔数', '额外名额日',
               '贴毛敞口额外日', '受挤原新开的下限', '续持费后均增量（笔数）'], fixed),
        '受挤原新开下限按前收持股冻结，计续持占住的同票和超出剩余 15 仓名额的原新开。'
        '该数汇总 11 种子，可受账户反馈、预算和候选替换影响。',
        table(['取值', 'L1 原文半段', 'L1 保护半段', 'L2.8 原文半段', 'L2.8 保护半段', '回放范围'], half),
        '半段列为变体／同档同执行口径 K-pre，来自全池种子 0。',
        *explanations,
    ]


def render(groups, preflight, manifest):
    stats = {k: metrics(v) for k, v in groups.items()}
    body = ['# E2E21 · K-pre 已证实赢家的离场线', *highlights(groups, stats, preflight)]
    dk = {(label(arm, path), level): rows for (arm, level, path), rows in groups.items()}
    dm = {(label(arm, path), level): m for (arm, level, path), m in stats.items()}
    labels = {name: name for name, _ in dk}
    with patch.dict(NAMES, labels):
        body.append(entry_table(dk, dm))
    with patch.dict(TITLES, labels):
        taste = list(taste_rows({(name, level, False): rows for (name, level), rows in dk.items()
                                if all('taste' in r and 'attribution' in r for r in rows)}))
    matched = []
    for arm, level, path in product(manifest['half_gate'], LEVELS, PATHS):
        control = next(r for r in groups[base.PRIOR, level, path] if r['seed'] == 0)['summary']
        trial = next(r for r in groups[arm, level, path] if r['seed'] == 0)['summary']
        scores = [f'{a["v4"]:.2f}' for a in (control, trial)]
        coverage = ['／'.join(show(a['annual'][y]['parts']['coverage']) for y in ea.YEARS) for a in (control, trial)]
        matched.append([arm, level, PATH_LABELS[path], *scores, *coverage])
    body.extend([
        'LK1 按 Martin 的公开值及区间报告相对差。神似用八个数值标尺，'
        '审美另列前夜成交额、ADR 和公开段交叠。仓位的收盘峰值含涨跌漂移，'
        '主动成交仓位由 30% 硬线检查。两年都赚钱要求两年度种子均值均正。',
        *gate_sections(preflight, manifest),
        '## 全池账户与冻结分项',
        table(['种子 0 取值', '档', '路径', 'K-pre v4', '变体 v4', 'K-pre 年度覆盖', '变体年度覆盖'], matched),
        table(['口径', '档', '种子', 'v4', '半段', '段内资金', '2024 收益', '2025 收益',
               '两年累计', '最大回撤', '神似', '守硬线账户'], [
            [label(arm, path), level, len(rows), show(m['v4']), show(m['half']), show(m['money_share'], '.2%'),
             *[show(x, '+.2%') for x in (*m['annual'], m['compound'])], show(m['drawdown'], '.2%'),
             f'{m["fit"]}/8', f'{sum(all(r["hard"].values()) for r in rows)}/{len(rows)}']
            for (arm, level, path), rows in groups.items() for m in (stats[arm, level, path],)
        ]),
        table(['口径', '档', '年', '合并 v4', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'],
              score_lines({(name, level, False): rows for (name, level), rows in dk.items()})),
        table(['口径', '档', '前三赢单前夜成交额中位（百万美元）', '前三赢单前夜 ADR 中位', '前三赢单碰到公开段',
               '前三赢单占总赢利', '公开段内账户贡献', '段外账户贡献', '2025 半段'], taste),
        '覆盖及胜率各按冻结 v4。2024 多空公开目标缺项，2025 账户纯多。'
        '比较通过合同保存。E2E19 的事后冻结池和合并拟合 PF1 使结果属于选择期诊断。'
        'E8-c 使用确认日收盘代理，其时点与 K-pre 不同。',
    ])
    for (arm, level, path), rows in groups.items():
        failed = [f'{r["seed"]}（' + '、'.join(HARD_LABELS[k] for k, v in r['hard'].items() if not v) + '）'
                  for r in rows if not all(r['hard'].values())]
        if failed:
            body.append(f'{label(arm, path)} {level} 有硬线未达的种子 ' + '、'.join(failed) + '。')
    for arm, decision in manifest['half_gate'].items():
        if not decision['expanded']:
            losses = [f'{key.split("/")[0]} {PATH_LABELS[key.split("/")[1]]} '
                      f'{v["reference"]}→{v["candidate"]}'
                      for key, v in decision['checks'].items() if v['candidate'] < v['reference']]
            body.append(f'{arm} 的半段在' + '、'.join(losses) +
                        '，阶段门禁停止扩种子。续持的价格增量需承担账户稀缺名额的代价。')
    body.append('[预登记](PREREG_CN.md) · [逐笔自审](SELF_REVIEW_CN.md) · [运行清单](manifest.json)')
    return '\n\n'.join(body)+'\n'


def review(ledger, original, context, panel, features, manifest, totals):
    arm, level, _, path = identity(ledger)
    old = {(t['code'], t['entry']): t for t in original['trades']}
    winners = [t for t in ledger['trades'] if t['why'] != 'end' and t['pnl'] > 0]

    def priority(t):
        ref = old.get((t['code'], t['entry']))
        changed = ref is not None and ref['why'] == 'ema21' and t['exit'] > ref['exit']
        return changed, t['pnl']

    winners = sorted(winners, key=priority, reverse=True)[:5]
    assert len(winners) == 5
    lines = Lines(context['days'], panel)
    di, ci = context['di'], context['ci']
    body = [
        '# E2E21 · 因果自审与五笔逐日记录',
        f'复核 {manifest["count"]} 个新账户的台账、区间和掩码。逐笔检查 {totals["entries"]:,} 笔首开、'
        f'{totals["events"]:,} 个可成交价格、{totals["stress"]:,} 笔当日保护退出和 '
        f'{totals["trail"]:,} 笔变体次开退出。E2E19 原读数和 AUD7 当日保护种子 0 均已复现。',
        '前夜确定池、候选和队列、挂单价和初始前日 Low。日内只用当日开盘与最高价确认成交，'
        '参考行遇 Low ≤ 前日 Low 按已买后触线记账，并在当日全部新开处理后入账。'
        '已持仓执行次开退出、原保护和加仓按原账顺序。入场日 Low 从下一交易日起保护。'
        '入场日仍只检查弱收盘规则。自次日开始在常规收盘管理中触达首开 2R 才换普通 21EMA 离场。'
        'T-D 优先，收盘信号在下一有效开盘执行。',
        '每周按 ISO 周分桶。任一交易日只查上一完整市场周的有效日 Low 最小值，短周和跨年按同一规则。'
        '周末缺日按市场日历，缺少有效上周低点时沿 21EMA。'
        '50EMA 取同日收盘后可得的缓存线。X-2c 需要启用后两个相邻且有效的市场收盘各低于本日 21EMA。',
        '数据使用冻结 2023 暖机及 2024–25 选择期，行情日历截至 2025-12-31。'
        '回放受选择期行情与离线守卫约束，测试启用专用选择期守卫。未解码或使用 2026 行情记录，未拉新数据。'
        '指数原文件含混期记录，旧校验曾对原文件做整文件 SHA。正式回放只解码选择期行情，'
        '按 E2E19 选期账本逐日核对指数闸门，用选期闸门摘要代替整文件 SHA。'
        '历史池带事后名单，PF1 权重来自合并选择期。v4 为历史拟合诊断。'
        '日 K 无法确定触发与止损的真实先后，也无法验证精确滑点。',
        '执行前置核验时修正了预检的信号归因，续持途中独立触发的 T-D 不计入变体信号，'
        '原卖出开盘即触硬保护也不计作续持。预登记及门禁规则未改，修正前输出另存，正式预检及回放重跑。',
        f'五笔取 {label(arm, path)} {level} 种子 0 的已平盈利交易，'
        '优先按原账曾以 21EMA 离场且变体实际延长持有选取，其次按含费账户盈利排序。',
    ]
    for trade in winners:
        j = ci[trade['code']]
        ref = old.get((trade['code'], trade['entry']))
        baseline = f'原账于 {ref["exit"]} 以 `{ref["why"]}` 退出。' if ref else '原账同股同日无首开。'
        daily = []
        for record in trade_days(trade, panel, features, context, ledger):
            d = di[record[0]]
            close = float(panel['close'][d, j])
            r = (close-trade['fill'])/(trade['fill']-trade['stop']) if isfinite(close) else None
            week = float(lines.week_lows[lines.week_slots[d], j])
            daily.append([*record[:7], show(float(panel['e50'][d, j]), '.4f'), show(week, '.4f'),
                          show(r, '+.2f'), *record[7:]])
        body.extend([f'## {trade["code"]} · {trade["entry"]} 至 {trade["exit"]}',
                     f'{baseline}本笔以 `{trade["why"]}` 退出，费后账户贡献 {trade["pnl"]:+.2%}，'
                     f'累计投入回报 {trade["ret_invested"]:+.2%}。',
                     table(['日期', 'O', 'H', 'L', 'C', 'EMA9', 'EMA21', 'EMA50', '上周低点',
                            '收盘 R', 'CLoc', '收盘仓位', '动作'], daily)])
    return '\n\n'.join(body)+'\n'


def main():
    base.require_systemd_limits()
    preflight, manifest = map(ea.reading, (PREFLIGHT, MANIFEST))
    assert all(ea.Q.sha(p) == h for p, h in manifest['inputs'].items())
    assert all(ea.Q.sha(OUT/p) == h for p, h in manifest['outputs'].items())
    rows = {identity(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    refs = references()
    groups = defaultdict(list)
    for arm, level in product((base.PRIOR, base.BASE), LEVELS):
        path = MAIN if arm == base.PRIOR else 'close'
        groups[arm, level, path] = [refs[case_key(arm, level, seed)] for seed in ea.SEEDS]
    for row in rows.values():
        arm, level, seed, path = identity(row)
        if arm != base.PRIOR or path == STRESS:
            groups[arm, level, path].append(row)
    expected = {(a, l, s, p) for a, decision in manifest['half_gate'].items() for l, p in product(LEVELS, PATHS)
                for s in (ea.SEEDS if decision['expanded'] else (0,))}
    assert set(rows) == expected | {(base.PRIOR, l, s, STRESS) for l, s in product(LEVELS, ea.SEEDS)} | {
        (base.PRIOR, l, 0, MAIN) for l in LEVELS}
    comparisons = {(tuple(r['candidate']), r['reference']) for r in ea.read_rows(OUT/COMPARISONS)
                   if all(m['kind'] == 'diagnostic' and m['delta'] is None for m in r['metrics'].values())}
    assert comparisons == set(product(expected, (base.PRIOR, base.BASE)))
    context, _, panel, features, _, _ = base.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == manifest['pins'] and context['days'][-1] == ea.PERIOD[-1]
    target = max(expected, key=lambda k: (len(groups[k[0], k[1], k[3]]), k[2] == 0, k[3] == MAIN,
                                        k[1] == 'L2.8', k[0]),
                 default=(base.PRIOR, 'L2.8', 0, MAIN))
    checked, example = set(), None
    totals = dict(entries=0, events=0, stress=0, trail=0)
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = identity(ledger)
        row = rows[k]
        assert k not in checked
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
        assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
        checked.add(k)
        fills = row['exit_audit']
        totals['entries'] += fills['open']+fills['intraday']
        totals['events'] += fills['executable_events']
        totals['stress'] += fills['first_day_stops']
        totals['trail'] += fills['trail']
        if k == target:
            example = ledger
    ref_key = case_key(base.PRIOR, target[1], target[2])
    _, original = next(archived_ledgers({ref_key: refs[ref_key]}))
    assert example is not None and checked == rows.keys() and len(checked) == manifest['count']
    (OUT/'REPORT_CN.md').write_text(render(groups, preflight, manifest), encoding='utf-8')
    (OUT/'SELF_REVIEW_CN.md').write_text(review(example, original, context, panel, features, manifest, totals), encoding='utf-8')
    base.pools.DUMP(OUT/'verification.json', dict(accounts=len(checked), comparisons=len(comparisons),
                    example=target, **totals, peak_rss_mib=base.pools.peak_rss(),
                    source_sha256=ea.Q.sha(__file__),
                    reports={p: ea.Q.sha(OUT/p) for p in ('REPORT_CN.md', 'SELF_REVIEW_CN.md')}))


if __name__ == '__main__':
    main()
