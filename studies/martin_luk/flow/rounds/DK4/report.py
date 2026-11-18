"""Render the segment diagnosis, five daily reviews and paired-account report."""
from collections import defaultdict
import json
import statistics

from studies.martin_luk.flow.rounds.DK2.report import FACTORS, FACTORS_CN, MODES, SETUP_NAMES, setup_mix
from studies.martin_luk.flow.rounds.DN1.report import mark, mean, num, pct, table

from .diagnose import OUT, ROOT
from .orders import BASE, POLICIES

RULES = {'width': '限宽', 'pending_cap': '预置名额', 'close_cap': '收盘名额', 'structure': '结构筛选',
         'gap_limit': '开盘追价线', 'data': '数据缺口', 'pool': '原池资格', 'zero_width': '零宽度',
         'legacy_stop': '旧草单保护无效', 'untriggered': '未触前高'}
SAMPLES = ('US.AMC:2024-05-13', 'US.QUBT:2024-12-16', 'US.IONQ:2025-05-08',
           'US.PL:2025-09-08', 'US.AMD:2025-10-01')
BUCKETS = ('long_in_segment', 'long_outside', 'short', 'unassigned_margin')
FACTOR_NAMES = dict(zip(FACTORS, FACTORS_CN, strict=True))


def tag(key):
    code, start, _ = key.split(':')
    return f'{code.removeprefix("US.")} {start}'


def joined(rules):
    return '＋'.join(RULES[k] for k in rules) or '—'


def rule_cells(segments, rule):
    def co_blocked(segment):
        for day in segment['days']:
            for lane in ('close', 'pending'):
                signal = day[lane]
                if signal and 'untriggered' not in signal['reasons'] and rule in signal['reasons'] and len(signal['reasons']) > 1:
                    return True
        return False

    def list_segments(predicate):
        names = [tag(k).split()[0] + (f' {k.split(":")[1][5:]}' if k.startswith('US.IONQ:') else '')
                 for k, v in segments.items() if predicate(v)]
        return f'{len(names)} · {"、".join(names)}' if names else '0'

    return (list_segments(lambda v: [rule] in v['minimal']), list_segments(co_blocked),
            list_segments(lambda v: rule in v['common']))


def daily_section(lines, key, segment):
    lines += [f'### {tag(key)}', '', f'及时窗至 {segment["midpoint"]}。']
    rows = []
    for record in segment['days']:
        p, pending, close = (record[k] for k in ('prices', 'pending', 'close'))
        ohlc = ' / '.join(num(p[k], 4) for k in ('open', 'high', 'low', 'close'))
        c = '—'
        if close:
            c = f'{"/".join(close["families"])} · {close["rank"]}/{close["limit"]} · {joined(close["reasons"])}'
        touched = '未触' if pending['resolution'] == 'untriggered' else '触价'
        if pending['resolution'] in ('missing_plan', 'missing_ohlc'):
            touched = '缺数据'
        elif pending['opening_above_trigger']:
            touched = '开盘越价，日低回到枢轴' if p['low'] <= pending['level'] else '开盘越价，全天未回枢轴'
        gap = ' / '.join(num(pending[k], 3) for k in ('gap', 'gap_adr', 'gap_atr'))
        deviation = p['close'] - p['pivot'] if p['pivot'] is not None and p['close'] is not None else None
        factor_note = []
        for bit, (name, value) in enumerate(record['factors'].items()):
            if not (record['structure_flags'] & (1 << bit)):
                factor_note.append(f'{FACTOR_NAMES[name]} {num(value, 4)}')
        rows.append((record['day'], '是' if record['raw'] else '—', ohlc, num(pending['level'], 4),
                     num(deviation, 4), gap, f'{num(p["previous_low"], 4)} / {num(p["width_adr"], 3)}', c,
                     f'{touched} · {pending["rank"]}/{pending["limit"]} · {joined(pending["reasons"])}',
                     '、'.join(factor_note) or '—'))
    table(lines, ('交易日', '实际及时', '开 / 高 / 低 / 收', '枢轴', '收−枢轴', '开−枢轴 $ / ADR / ATR',
                  '昨低 / 结构 ADR', '普通收盘形态 · 排名/上限 · 拒因', '预置事实 · 排名/上限 · 拒因', 'R 未过因子'), rows)
    lines.append('')


def daily_notes(diagnosis, *, review):
    lines = ['# DK4 五段逐日自审' if review else '# DK4 全部落差的逐日证据', '',
             '场内价格沿用冻结面板的复权尺度。枢轴是前日高。结构宽度以收盘为分母再除以前夜 ADR%。开盘跳幅的 ADR 单位用昨收乘前夜 ADR%，ATR 用前夜 ATR14。',
             'P 为越昨高，E 为触及并收回 9/21 EMA，I 为内包越昨高，N 为越十日高，EP 为旧跳空放量，V 为旧原生供单，H 为前夜前五。',
             '「实际及时」沿基线截断前定义。预置路径未触价时，名次与宽度仍供检查，规则归因只计可评估尝试。R 筛掉的票按原分插回当日已通过的队列计算所示名次。', '']
    bands = '、'.join(f'{FACTOR_NAMES[key]} [{lo:.5g}, {hi:.5g}]' for key, (lo, hi) in diagnosis['bands'].items())
    lines += [f'DK2-a 四项结构带为 {bands}。', '']
    if review:
        lines += ['按预登记取 DK2-a 五段。AMC 展示开盘越价与收盘限宽共存，QUBT 展示只有限宽，5 月 IONQ 展示前 10 边界，PL 展示 R 和限宽在不同日期分别拦截，AMD 展示宽度合格时仍排名靠后。', '']
        segments = diagnosis['traces']['DK2-a']['segments']
        for prefix in SAMPLES:
            key = next(k for k in segments if k.startswith(prefix+':'))
            daily_section(lines, key, segments[key])
    else:
        for arm, trace in diagnosis['traces'].items():
            lines += [f'## {arm}', '']
            for key, segment in trace['segments'].items():
                daily_section(lines, key, segment)
    return '\n'.join(lines).rstrip()+'\n'


def render(diagnosis, results, groups, audit):
    source = results['upstream']
    paired = results['comparisons']['original']
    base = groups['original', BASE]

    def money(rows):
        return mean(rows, lambda r: r['capital']['money_share'])

    def behavior(mode, arm):
        return source[arm]['fill'] > source[BASE]['fill'] and money(groups[mode, arm]) > money(groups[mode, BASE])

    fmt = lambda arm: f'{paired[arm]["mean"]:+.2f} ± {paired[arm]["se"]:.2f} SE'
    a, b = 'DK4-a', 'DK4-b'
    lines = ['# DK4 及时信号到可成交的漏斗', '',
             '逐日回放复现了 DN-b 的 **27→12** 和 DK2-a 的 **27→10**，DK2-a 的 17 个漏段都遇到限宽，13 段至少有一天只差这条规则。',
             f'把限宽放到 2 ADR、把预置名单从 10 扩到 20，分别让可成交段达到 **{source[a]["fill"]}／{source[b]["fill"]}**，'
             f'段内资金由 **{pct(money(base), 2)}** 变为 **{pct(money(groups["original", a]), 2)}／{pct(money(groups["original", b]), 2)}**，'
             f'行为门槛分别为**{mark(behavior("original", a))}／{mark(behavior("original", b))}**。',
             f'原版 v4 对 DK2-a 的配对差为 **{fmt(a)}** 和 **{fmt(b)}**，分数门槛分别为**{mark(paired[a]["passes"])}／{mark(paired[b]["passes"])}**。',
             '', '## 基线与逐段定位', '',
             '任务书中的 12 段和约 64% 来自 DK2-0（DN-b，30/47 个可提交本人股日进当天前四）。DK2-a 是 10 段和 20/32 股日（62.5%），额外漏掉 9 月的 PL 与 IONQ。两组逐日供单均已重建，并核对全部 28 段各阶段首日与股日数。两组均有 27 段及时。CRCL 无及时信号，位于此漏斗之前。',
             '及时窗从起涨日到交易日中点（含）。以下「最小解除条件」列出让段内至少一天获得供单所需的最小规则集合，「或」表示不同日期或批次能独立提供机会。集合按当时队列算，放宽后的实测仍由完整账户与上游回放给出。此处的「可成交」指能向账户提交，并经现有强制规则过滤。']
    for arm, trace in diagnosis['traces'].items():
        segments = trace['segments']
        lines += ['', f'### {arm} 的 {len(segments)} 个漏段']
        table(lines, ('段（代码与起涨日）', '及时窗末日', '窗内交易日', '最小解除条件', '出现过的拦截'), [
            (tag(key), v['midpoint'], len(v['days']), ' 或 '.join(joined(group) for group in v['minimal']), joined(v['all']))
            for key, v in segments.items()])
        table(lines, ('规则', '至少一天单独挡住', '至少一天与别条同单拦截', '所有可评估尝试均被此条挡住'), [
            (RULES[rule], *rule_cells(segments, rule)) for rule in RULES if rule != 'untriggered'])
    lines += ['', '「单独」和「同单拦截」可在同一段的不同日同时发生。未触价的预置只在逐日证据中显示。'
              '开盘越过枢轴在 DN-b 出现 14 段、41 股日，在 DK2-a 出现 16 段、51 股日。DK2-a 其中 41 股日仍在开盘追价线内。'
              '开盘超过枢轴加 1 个前夜金额 ADR 时才因追价拒绝，即使日内随后回到枢轴也不会补单。'
              '普通收盘路径用结构限宽约束入场价，放宽该上限也允许收盘价更远离结构低点。'
              '缺 OHLC、零宽度或无效旧保护在这两组漏段的可评估尝试中均为零。',
              '', '## 拦截的出处与日 K 适用性']
    table(lines, ('拦截', '出处', '日 K 判断'), [
        ('信号日与前日低点取较低者、1 ADR 限宽', '原话⑥的结构保护与分时数字，经 DN1 翻译。两日低点和 1 ADR 为工程译法。', '两根已完成日 K 提供可复算保护。1 ADR 作为上限会卡掉强收盘的两日宽结构，测试 2 ADR 并沿用风险缩仓。'),
        ('预置前 10', 'JS1 工程，普通收盘 20 的一半。原话④⑤支持突破，不给这一名额。', '前夜看盘容量具备市场解释，半额划分是工程值。扩到 20 仍用前夜分，账户容量照旧。'),
        ('普通收盘前 20', 'JS1 工程容量。', '可审视的收盘供单上限。DK2-a 中仅靠放宽它可挽回的尝试离前 20 至少 28 名。'),
        ('开盘追价线与开盘跳过', '原话⑤距盘中低点 3% 不追。R041／JS1 用前高加 1 个金额 ADR。', '跳过枢轴时按日 K 已知开盘及固定阈值校验，避免倒填枢轴成交。8 段出现追价线拦截，单独放宽可救 0 段。'),
        ('四因子结构筛选', 'DK2 工程联合筛选，阈值来自已冻结公开台账 31 个多头股日。', '因子截止于前一完整交易日，样本内区间可复算。硬交集会拒绝某些有触发的股票。'),
        ('数据、旧草单、零宽度、未触价', '执行假设与原话④⑤的前高代理。', '缺有效数据不能造价，正初始风险是定仓条件。未触价是该预置路径无信号。')])
    lines += ['', '[原话与字幕时间](../../../notes/RULES_CN.md) · [日 K 译法](../DN1/DAILY_TRANSLATION_CN.md) · [预登记](PREREG_CN.md) · '
              '[全部逐日证据](/root/replication-jobs/dk4/DAILY_CN.md) · [五段自审](SELF_REVIEW_CN.md)', '', '## 上游供单']
    table(lines, ('方案', '及时 /28', '可成交 /28', '前四 /28', '多头可提交股日', '本人可提交股日进前四'), [
        (arm, r['raw'], r['fill'], r['top'], r['totals']['fill'],
         f'{r["totals"]["own_top"]}/{r["totals"]["own_fill"]}') for arm, r in source.items()])
    lines.append('')
    for arm in (a, b):
        prev, current = source[BASE]['cases'], source[arm]['cases']
        for stage, note in (('fill', '可成交'), ('top', '前四')):
            added = [f'{tag(k)}（{v["first"][stage]}）' for k, v in current.items()
                     if stage in v['first'] and stage not in prev[k]['first']]
            dropped = [tag(k) for k, v in prev.items() if stage in v['first'] and stage not in current[k]['first']]
            lines.append(f'- {arm} {note}新增 {"、".join(added) or "0 段"}，失去 {"、".join(dropped) or "0 段"}。')
    lines += ['', '## 账户行为']
    table(lines, ('处理', '方案', '可成交 /28', '前四 /28', '实际及时买到 /28', '吃到≥半段 /28', '段内资金', '三日内止损',
                  '宽度 / ATR14', '毛敞口均值', '行为门槛'), [
        (MODES[mode], arm, source[arm]['fill'], source[arm]['top'], num(statistics.fmean(audit['timely_fills'][f'{mode}/{arm}'])),
         num(mean(rows, lambda r: r['capture_count'])),
         pct(money(rows), 2), pct(mean(rows, lambda r: r['daily_behavior']['long']['stop_rates'][3])),
         f'{pct(mean(rows, lambda r: r["daily_behavior"]["long"]["width"]), 2)} / '
         f'{num(mean(rows, lambda r: r["daily_behavior"]["long"]["width_atr"]))}',
         pct(mean(rows, lambda r: r['mean_gross'])), '—' if arm == BASE else mark(behavior(mode, arm)))
        for (mode, arm), rows in groups.items()])
    table(lines, ('处理', '方案', *SETUP_NAMES, '平均 >1 ADR 多头开仓', '2024／25 开仓', '2024／25 闭合胜率'), [
        (MODES[mode], arm, *(pct(v, 2) for v in setup_mix(rows)), num(statistics.fmean(audit['wide'][f'{mode}/{arm}']), 1),
         ' / '.join(num(mean(rows, lambda r: r['daily_behavior']['all']['years'][year]['entries']), 1) for year in ('2024', '2025')),
         ' / '.join(pct(mean(rows, lambda r: r['daily_behavior']['all']['years'][year]['win'])) for year in ('2024', '2025')))
        for (mode, arm), rows in groups.items()])
    lines += ['', '实际及时买到按账户在及时窗口内真实开多计。半段捕获沿 v4 计算，须曾达到 10% 权重。段内资金是全账户多头收盘权重日中落在目标段首至段峰的占比。三日止损按实际闭合多头从入场至止损成交的交易日差。宽度为多头初始成交价百分比及前夜 ATR14 倍数。形态分母为真实多空开仓。去单票行的供单与前四仍是无排除的事前口径。',
              '', '## v4 与收益']
    scores = []
    for (mode, arm), rows in groups.items():
        worst, month, seed = min((ret, month, r['seed']) for r in rows for month, ret in r['periods']['returns']['month'].items())
        valid = mode == 'original' and arm != BASE
        scores.append((MODES[mode], arm, num(mean(rows, lambda r: r['score']['score'])), fmt(arm) if valid else '—',
                       mark(paired[arm]['passes']) if valid else '—',
                       *(pct(mean(rows, lambda r: r['periods']['returns']['year'][year])) for year in ('2024', '2025')),
                       pct(mean(rows, lambda r: r['periods']['drawdown'])), f'{pct(worst)}（{month}，种子 {seed}）'))
    table(lines, ('处理', '方案', 'v4', '配对 Δ ± SE', '分数门槛', '2024', '2025', '最大回撤均值', '全路径最差月'), scores)
    lines += ['', '分数门槛须同时 Δ > +3 与 Δ > 2SE。去单票沿用 DK2-a 和 DK3 共用的事后排除名单，逐种子排除历史 DK2-0 每年净赚最多的一只非台账股票。按比较契约只作压力诊断。账户指标逐路径计算后等权平均，最差月取全部种子最差。v4 胜率和盈亏比分项带封顶，真实胜率见上表。',
              '', '## 资金来源与验证']
    table(lines, ('原版种子 0', 'L1 2024／25', 'L2.8 前三笔占正利润', '段内多头损益', '段外多头损益',
                  '空头损益', '融资成本', '同根路径未知', '止损净亏 >2R'), [
        (r['arm'], ' / '.join(pct(r['periods']['returns']['year'][y]) for y in ('2024', '2025')),
         pct(groups['original', r['arm']][0]['concentration']['trade_profit']['top_share']['3']),
         *(pct(audit['attribution'][r['arm']].get(k, 0)) for k in BUCKETS),
         groups['original', r['arm']][0]['execution']['paths_unknown'], groups['original', r['arm']][0]['stop_over_2r'])
        for r in results['L1']])
    lines += ['', '损益以期初权益为分母。d−1 冻结排序、结构和预置枢轴，d 开盘及日高校验预置路径。多头以完成日 K 同收代替收盘前观察期，保护从下一交易日生效。收盘破保护线在下一可成交开盘退出，多空同根歧义沿底座保守撮合。',
              f'冻结全池 {diagnosis["pool"]:,} 只，2024–25 均为已用选择期，快照缺期间退市股票。单进程 CPU 配额 80%，账户峰值 RSS '
              f'{max(r["rss_mib"] for rows in groups.values() for r in rows):.0f} MiB。复现 {len(results["parity"])} 套 DK2-a 账本摘要，'
              f'逐套重算 {audit["checks"]["accounts"]} 个账户的权益、资金与 v4，核对 {audit["checks"]["diagnosis_days"]} 条诊断股日证据，'
              f'净值最大绝对误差 {audit["max_equity_error"]:.2e}。', '',
              '[诊断原始数据](/root/replication-jobs/dk4/diagnosis.json) · [配置与配对](/root/replication-jobs/dk4/results.json) · '
              '[逐种子结果](/root/replication-jobs/dk4/runs.jsonl) · [复核数据](/root/replication-jobs/dk4/review.json)']
    return '\n'.join(lines)+'\n'


def main():
    diagnosis = json.loads((OUT/'diagnosis.json').read_text())
    results = json.loads((OUT/'results.json').read_text())
    audit = json.loads((OUT/'review.json').read_text())
    groups = defaultdict(list)
    with (OUT/'runs.jsonl').open() as file:
        for line in file:
            row = json.loads(line)
            if row['leverage'] == 'L2.8':
                groups[row['mode'], row['arm']].append(row)
    assert len(groups) == 2*len(POLICIES) and all(len(v) == 11 for v in groups.values())
    reports = {'REPORT_CN.md': render(diagnosis, results, groups, audit),
               'SELF_REVIEW_CN.md': daily_notes(diagnosis, review=True)}
    for filename, content in reports.items():
        (ROOT/filename).write_text(content)
    for filename in (*reports, 'PREREG_CN.md'):
        text = (ROOT/filename).read_text().replace('(../../../notes/', f'({ROOT.parents[2]}/notes/')
        for arm in ('DN1', 'DK2'):
            text = text.replace(f'(../{arm}/', f'({ROOT.parent}/{arm}/')
        (OUT/filename).write_text(text)
    (OUT/'DAILY_CN.md').write_text(daily_notes(diagnosis, review=False))


if __name__ == '__main__':
    main()
