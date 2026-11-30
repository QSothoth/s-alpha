"""Verify the run artifacts and render E2E20's report and trade review."""

from collections import Counter
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import score_lines, show, table
from studies.martin_luk.flow.rounds.E2E19.report import SPIRIT, metrics, trade_days
from studies.martin_luk.flow.rounds.LK1 import likeness

from .measure import LEVELS, MEASUREMENT, OUT, WEAK, aggregate, base, ea, key, references
from .preflight import ARMS, PREFLIGHT, weak_exit
from .run import ACCOUNTS, COMPARISONS, LEDGERS, MANIFEST, audit, case_key, e19

NAMES = {base.PRIOR: 'K-pre', base.BASE: 'E8-c 收盘代理', **{arm: arm for arm in ARMS}}
REASONS = {WEAK: 'CLoc < 0.60 次开', 'stop': '入场日 Low · 盘中触价', 'gap_stop': '入场日 Low · 跳空',
           'top_drawdown_ema9': 'T-D · 回撤期 9EMA', 'ema9': '9EMA', 'ema21': '21EMA',
           'stale': '试仓失效', 'signal_low': '收盘跌破入场日 Low', 'end': '期末合成盯市',
           'above': 'CLoc · 入场日浮盈', 'flat': 'CLoc · 入场日平手', 'below': 'CLoc · 入场日水下'}


def mean_part(stats, value, count):
    return stats.get(value, 0)/stats[count] if stats.get(count, 0) else None


def measurement_tables(data):
    rows = []
    for level in (*LEVELS, '合计'):
        accounts = [r for r in data['accounts'] if r['leverage'] == level or level == '合计']
        for field in ('outcomes', 'weak_groups'):
            totals = aggregate(accounts, field)
            for reason, r in sorted(totals.items(), key=lambda x: -x[1]['n']):
                rows.append([level, REASONS.get(reason, reason), r['n'], show(mean_part(r, 'actual', 'n'), '+.2%'),
                             f'{show(mean_part(r, "ret20", "n20"), "+.2%")}（{r.get("n20", 0)}）',
                             f'{show(mean_part(r, "reach2r", "n2r"), ".2%")}（{r.get("n2r", 0)}）'])
    public_rows = []
    for level in LEVELS:
        accounts = [r for r in data['accounts'] if r['leverage'] == level]
        by_segment = Counter()
        for account in accounts:
            by_segment.update(account['public'])
        seed0 = next(r['public_n'] for r in accounts if r['seed'] == 0)
        public_rows.append([level, seed0, sum(r['public_n'] for r in accounts), len(by_segment),
                            '、'.join(f'{k} ×{n}' for k, n in sorted(by_segment.items()))])
    return [
        table(['档位', '清仓原因或弱收盘子群', '笔数', '原账平均盈亏', '离场后 20 日均收益（样本）',
               '后 20 日达初始 +2R（样本）'], rows),
        table(['档位', '种子 0 段内离场笔数', '11 种子段内离场笔数', '涉及段数／28', '涉及公开段'], public_rows),
    ]


def entry_table(groups, stats):
    keys = list(groups)
    columns = [f'{NAMES[arm]} {level}（{len(groups[arm, level])} 种子）' for arm, level in keys]
    rows = []
    for name, label, target, fmt in likeness.metrics():
        reference = ('–'.join(show(v, fmt) for v in target) if isinstance(target, tuple)
                     else '未公开' if target is None else show(target, fmt))
        if name == 'holding_2025':
            reference += '（7 笔样本）'
        cells = []
        for pair in keys:
            values = [r['likeness'].get(name) for r in groups[pair]]
            value = fmean(values) if None not in values else None
            gap, direction = likeness.gap(value, target)
            cells.append(show(value, fmt) + (f'（{gap:.1%}，{direction}）' if gap is not None else ''))
        rows.append([label, reference, *cells])
    for i, (label, target, fmt, _, _) in enumerate(SPIRIT):
        cells = []
        for pair in keys:
            m = stats[pair]
            value = ('／'.join(show(a, fmt) for a in m['annual']) if i == 7 else show(m['spirit'][i], fmt))
            cells.append(value + (' ✓' if m['passes'][i] else ''))
        rows.append([f'神似 · {label}', target, *cells])
    return table(['LK1 指标', 'Martin Luk／标尺', *columns], rows)


def gate_tables(preflight, replay):
    rows, half = [], []
    for arm, gate in preflight['arms'].items():
        for level in LEVELS:
            s = gate['levels'][level]
            demand = s['demand']
            rows.append([arm, level, *(s.get(k, 0) for k in ('before', 'peak', 'after', 'outside', 'continued')),
                         show(s.get('original_pnl', 0)/11, '+.2%'), demand.get('additional_days', 0),
                         demand.get('additional_days_at_gross_cap', 0), demand.get('additional_days_at_15', 0),
                         show(mean_part(s, 'increment', 'extended_with_price'), '+.2%')])
        checks = replay.get(arm, {}).get('checks', {})
        half.append([arm, '可试' if gate['replay'] else '停止',
                     *(f'{checks[level]["candidate"]}／{checks[level]["reference"]}' if level in checks else '—'
                       for level in LEVELS), '11' if replay.get(arm, {}).get('expanded') else '1' if checks else '0'])
    return [
        table(['取值', '档位', '峰前', '峰日', '峰后', '段外略过信号', '段外实际续持', '原账已平贡献／种子',
               '额外收盘名额日', '贴毛敞口名额日', '满 15 仓名额日', '段外续持增量／笔'], rows),
        table(['取值', '固定账本预检', 'L1 半段（变体／底座）', 'L2.8 半段（变体／底座）', '每档种子数'], half),
    ]


def portfolio_table(groups, stats, refs):
    rows = []
    for (arm, level), accounts in groups.items():
        m = stats[arm, level]
        comparison = [refs[case_key(base.PRIOR, level, r['seed'])] for r in accounts]
        v4_delta = m['v4']-metrics(comparison)['v4'] if arm in ARMS else None
        outside = [r['expectation']['outside']['deployed_weight'] for r in accounts]
        hard = sum(all(r['hard'].values()) for r in accounts)
        taste = [winner for r in accounts for winner in r['taste']]
        cov = '／'.join(show(x) for x in m['coverage'])
        delta = show(v4_delta, '+.2f')
        if v4_delta is not None and abs(v4_delta) < 3:
            delta += '（噪声内）'
        rows.append([NAMES[arm], level, len(accounts), show(m['v4']), delta, cov,
                     show(m['half']), show(m['money_share'], '.2%'), show(m['compound'], '+.2%'),
                     show(m['drawdown'], '.2%'), show(fmean(outside), '+.2%'), f'{m["fit"]}/8',
                     f'{hard}/{len(accounts)}',
                     f'{sum(w["known_leg"] for w in taste)}/{len(taste)}',
                     show(median(w['turnover']/1e6 for w in taste), '.0f'),
                     show(median(w['adr'] for w in taste), '.2%')])
    return table(['取值', '档位', '种子数', 'v4', '相对同种子 K-pre', '覆盖分 2024／25', '半段', '段内资金',
                  '两年收益', '最大回撤', '段外投入加权期望', '神似', '硬线', '前三赢单碰到公开段',
                  '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位'], rows)


def result_lines(groups, stats, preflight):
    for arm in ARMS:
        for level in LEVELS:
            if (arm, level) not in groups:
                continue
            m = stats[arm, level]
            cover = '／'.join(show(v) for v in m['coverage'])
            passed = '、'.join(s[0] for s, ok in zip(SPIRIT, m['passes'], strict=True) if ok) or '无'
            scope = '种子 0' if len(groups[arm, level]) == 1 else '11 种子'
            yield f'{arm} {level}（{scope}）v4 {m["v4"]:.2f}、覆盖 {cover}、{m["fit"]}/8 项（{passed}）'
        if (arm, LEVELS[0]) not in groups:
            yield f'{arm} 停在固定账本预检' if arm in preflight['arms'] else f'{arm} 无回放'


def conclusion(groups, stats):
    qualifying = []
    for arm in ARMS:
        if not all(len(groups.get((arm, level), ())) == 11 for level in LEVELS):
            continue
        m = [stats[arm, level] for level in LEVELS]
        k = [stats[base.PRIOR, level] for level in LEVELS]
        hard = all(all(r['hard'].values()) for level in LEVELS for r in groups[arm, level])
        coverage = all(a['half'] >= b['half'] and all(x >= y for x, y in zip(a['coverage'], b['coverage']))
                       for a, b in zip(m, k))
        new_winner_mark = any(a['passes'][i] and not b['passes'][i] for a, b in zip(m, k) for i in (1, 3, 5))
        if hard and coverage and new_winner_mark:
            qualifying.append(arm)
    return qualifying


def report(groups, stats, refs, measurement, preflight, run):
    weak, other = (mean_part(measurement[k], 'ret20', 'n20') for k in ('weak', 'other'))
    exits, public = measurement_tables(measurement)
    tier_returns = []
    for level in LEVELS:
        totals = aggregate((r for r in measurement['accounts'] if r['leverage'] == level), 'outcomes')
        peers = Counter()
        for reason, outcome in totals.items():
            if reason not in (WEAK, 'end'):
                peers.update(outcome)
        tier_returns.append(f'{level} 的 CLoc 与其余离场分别为 {mean_part(totals[WEAK], "ret20", "n20"):+.2%} '
                            f'和 {mean_part(peers, "ret20", "n20"):+.2%}')
    qualified = conclusion(groups, stats)
    selection = ('按覆盖、硬线和赢单标尺，满足替换条件的取值为 ' + '、'.join(qualified) + '。'
                 if qualified else '保留 K-pre，三项取值均未满足替换条件。')
    scope = '优势只有' if weak > other else '差距为'
    body = [
        '# E2E20 · K-pre 入场日弱收盘离场',
        f'CLoc 次开离场后 20 日平均收益为 {weak:+.2%}，其他实际离场合计为 {other:+.2%}，'
        f'{scope} {abs(weak-other)*100:.2f} 个百分点。',
        '，'.join(result_lines(groups, stats, preflight)) + '。',
        selection,
        '## LK1 · 像不像他与神似标尺',
        entry_table(groups, stats),
        '括号内为与 Martin 公开数值或区间的相对差。✓ 表示对应的神似目标达标。'
        '单票收盘最大仓位含价格漂移。硬线沿冻结口径，按主动成交后的仓位计算。'
        '八项神似分数使用同档种子均值。两年都赚钱要求两年度均值均为正。'
        '选股审美另看全池表的前三赢单成交额、ADR 和公开段交叠。 '
        '[LK1 口径](/root/replication-jobs/e2e19/REPORT_CN.md)',
        '## 离场原因拆解',
        exits,
        '每笔实际盈亏为含费损益除以累计投入。前向收益从实际离场成交价到第 20 个市场交易日的收盘，'
        '模拟无新成交的价格变化。+2R 对照首开成交价加两倍初始前夜 Low 风险距离，'
        '看离场后第 1 至 20 日的最高价。该指标包含在离场前已经达过 +2R 的仓位。'
        '可用窗口数放在括号里。各账户共享同一段行情，种子是成交掩码扰动。',
        '。'.join(tier_returns) + '。合并续跑条件按可用笔数加权。',
        '### 28 个公开段内的 CLoc 次开离场',
        public,
        '计入平仓成交日落在同票锚定日至峰日的交易。段表计归属笔数，档内笔数按交易去重。',
        '## 前置预检与半段门禁',
        f'固定账本预检用时 {preflight["seconds"]:.1f} 秒。峰前、峰日、峰后用入场日信号计数，'
        '峰后窗口截止峰后第 10 个交易日。段外续持沿原 Low，碰到止损或到第 20 日结束。'
        '额外名额按同股同日去重，从原账实际收盘占用之外计算。续持增量已经计入卖出费用差，'
        '沿用原成交股份，不计加仓、融资和替换其他持仓的收益。',
        *gate_tables(preflight, run['half_gate']),
        '## 全池结果',
        portfolio_table(groups, stats, refs),
        '半段与覆盖分沿冻结 v4。段内资金是公开段内长仓权重日占比。'
        '段外投入加权期望只计持有区间全程在公开段外的已平交易。配对走 `contract.compare`，'
        'E19 冻结名单和 PF1 合并拟合使这些读数属于历史诊断。E8-c 收盘代理使用确认日收盘价。',
        table(['取值', '档位', '年', '合并 v4', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'],
              score_lines({(NAMES[arm], level, False): rows for (arm, level), rows in groups.items()})),
    ]
    if all((arm, level) in stats for arm in ('C-50', base.PRIOR) for level in LEVELS):
        l1, high = [stats['C-50', level] for level in LEVELS]
        k1, kh = [stats[base.PRIOR, level] for level in LEVELS]
        body.append(f'C-50 两档 v4 分别高 {l1["v4"]-k1["v4"]:.2f} 和 {high["v4"]-kh["v4"]:.2f} 分。'
                    f'2025 覆盖分别低 {k1["coverage"][1]-l1["coverage"][1]:.2f} 和 '
                    f'{kh["coverage"][1]-high["coverage"][1]:.2f} 分，L2.8 半段由 {kh["half"]:.2f} '
                    f'变为 {high["half"]:.2f}。L1 平均赢为 {l1["spirit"][1]:+.2%}，'
                    f'赢家收盘峰值仓位中位为 {l1["spirit"][5]:.2%}，距标尺分别还有 '
                    f'{(.18-l1["spirit"][1])*100:.2f} 和 {(.20-l1["spirit"][5])*100:.2f} 个百分点。')
    for (arm, level), accounts in groups.items():
        for row in accounts:
            failed = [label for name, label in (('win', '年度胜率 ≤35%'), ('entries', '年首开 ≥52 笔'),
                       ('simultaneous', '同时持仓 ≤15'), ('position', '主动单票 ≤30%'),
                       ('new', '单日首开 ≤5'), ('profitable', '两年累计非负')) if not row['hard'][name]]
            if failed:
                body.append(f'{NAMES[arm]} {level} 种子 {row["seed"]} 未达到{"、".join(failed)}的硬线。'
                            f'两年累计收益 {row["summary"]["compound"]:+.2%}。')
    body.append(f'核对了 {run["count"]} 个新账户和 {2*run["count"]} 个合同配对。 '
                '[预登记](PREREG_CN.md) · [逐笔自审](SELF_REVIEW_CN.md) · [运行清单](manifest.json)')
    return '\n\n'.join(body)+'\n'


def self_review(ledger, context, panel, features, checks):
    arm, level = ledger['arm'], ledger['leverage']
    body = [
        '# E2E20 · 逐笔自审',
        f'核验 {checks["accounts"]} 个变体账户，逐笔核对 {checks["entries"]:,} 笔首开、'
        f'{checks["weak"]:,} 笔弱收盘退场、{checks["resting"]:,} 笔入场日 Low 保护退场及 '
        f'{checks["executable_events"]:,} 个成交价范围，越界 0 个。另有 '
        f'{checks["terminal_mark"]} 笔期末合成盯市。',
        '入场名单、委托高点和初始风险低点取前夜日 K。挂单严格破前高，高开按开盘价成交。'
        '仅在入场日收盘后读取该日日 K 的收盘价、CLoc 和 Low，弱收盘退场最快次开成交。'
        'Low 从次日生效。加仓、T-D 与均线规则复用 E2E19。离场后 20 日的价格只用于账本诊断。',
        '研究数据为冻结缓存的 2023 暖机和 2024–25 选择期，日历截止 2025-12-31。'
        '测量、预检、回放和核验由选择期守卫限制行情路径与进程，未联网或读取 2026 留出行情。'
        'PF1 和事后冻结池沿用 E2E19，'
        '回测仍是历史拟合。日 K 能验证触价和时点，盘内先后、成交量和滑点无法从日线复原。',
        '首轮另跑的研究单元测试漏设选择期守卫，读取了既有全周期账户和留出报告。'
        '停止该次测试后，按选择期守卫重跑。测试读数未作为 E2E20 的输入。',
        f'取 {arm} {level} 种子 0，列含费账户盈利最大的五笔已平交易。'
        '优先取完成 11 种子的变体，逐日仓位取收盘权益。',
    ]
    winners = sorted((t for t in ledger['trades'] if t['why'] != 'end' and t['pnl'] > 0),
                     key=lambda t: t['pnl'], reverse=True)[:5]
    assert len(winners) == 5
    avoided = 0
    for trade in winners:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        cloc, close, fill = features.cloc[d, j], panel['close'][d, j], trade['fill']
        baseline_exits = weak_exit(base.PRIOR, cloc, close, fill)
        avoided += baseline_exits and not weak_exit(arm, cloc, close, fill)
        baseline_exit = '会' if baseline_exits else '不会'
        body.extend([
            f'## {trade["code"]} · {trade["entry"]} 至 {trade["exit"]}',
            f'含费账户贡献 {trade["pnl"]:+.2%}，投入回报 {trade["ret_invested"]:+.2%}，'
            f'退场原因 `{trade["why"]}`。按实际首开价 {fill:.4f} 与当日 CLoc {cloc:.3f}，'
            f'K-pre 的 0.60 规则{baseline_exit}安排次开离场。',
            table(['日', 'O', 'H', 'L', 'C', 'EMA9', 'EMA21', 'CLoc', '收盘仓位', '动作'],
                  trade_days(trade, panel, features, context, ledger)),
        ])
    body.insert(6, f'前五笔中有 {avoided} 笔会被原 0.60 规则安排次开离场且被本变体保留。')
    return '\n\n'.join(body)+'\n'


def main():
    base.require_systemd_limits()
    seal, measurement, preflight = map(ea.reading, (MANIFEST, MEASUREMENT, PREFLIGHT))
    refs = references()
    for p, sha in seal['inputs'].items():
        assert ea.Q.sha(p) == sha, p
    for name, sha in seal['outputs'].items():
        assert ea.Q.sha(OUT/name) == sha, name
    candidates = {key(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    assert len(candidates) == seal['count']
    comparisons = list(ea.read_rows(OUT/COMPARISONS))
    assert len(comparisons) == 2*len(candidates)
    for p in comparisons:
        assert ea.Q.digest(p['metrics']) == ea.Q.digest(e19.pair(candidates[tuple(p['candidate'])], refs[tuple(p['reference'])]))
    context, stages, panel, features, _, original = base.prepare()
    ea.Q.OUT = OUT
    assert context['days'][-1] == ea.PERIOD[-1] and context['pins'] == seal['pins']
    _, _, (orders, _) = base.supply(context, stages, panel, features, original)
    spans = e19.segment_days(context)
    sample_arm = next((arm for arm, g in seal['half_gate'].items() if g['expanded']), next(iter(seal['half_gate'])))
    sample_key = case_key(sample_arm, 'L1', 0)
    sample, seen = None, set()
    checks = Counter()
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        row = candidates[k]
        assert k not in seen
        seen.add(k)
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert likeness.measure(ledger, row) == row['likeness'] and e19.hard_lines(row) == row['hard']
        assert e19.closed_returns(ledger, spans, context) == row['expectation']
        assert all(row['cutoff'] == context['days'][context['di'][row['day']]-1] for row in ledger['gate'])
        verified = audit(ledger, panel, features, context, orders)
        assert verified == row['exit_audit']
        checks.update(verified['fills'])
        checks.update({k: v for k, v in verified['prices'].items() if k != 'outside_bar'})
        checks.update(accounts=1, entries=len(ledger['entries']))
        if k == sample_key:
            sample = ledger
    assert seen == candidates.keys() and sample is not None
    all_rows = {**refs, **candidates}
    groups = {(arm, level): result for arm in (base.PRIOR, *ARMS, base.BASE) for level in LEVELS
              if (result := [all_rows[k] for seed in ea.SEEDS if (k := case_key(arm, level, seed)) in all_rows])}
    stats = {k: metrics(v) for k, v in groups.items()}
    files = {'REPORT_CN.md': report(groups, stats, refs, measurement, preflight, seal),
             'SELF_REVIEW_CN.md': self_review(sample, context, panel, features, checks)}
    for name, content in files.items():
        (OUT/name).write_text(content, encoding='utf-8')
    base.pools.DUMP(OUT/'verification.json', dict(checks, comparisons=len(comparisons),
        sample=sample_key, report_hashes={name: ea.Q.sha(OUT/name) for name in files},
        generator_sha256=ea.Q.sha(__file__), peak_rss_mib=base.pools.peak_rss()))
    print(dict(checks), flush=True)


if __name__ == '__main__':
    main()
