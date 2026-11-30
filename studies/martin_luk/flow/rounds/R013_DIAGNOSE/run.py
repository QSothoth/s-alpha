"""Retrospective oracle diagnostics only; never a strategy or promotion candidate."""
import inspect
import json
from pathlib import Path

import numpy as np

from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.workflow import adapter as D, capital
from studies.trader_replication import funnel
from studies.trader_replication.rflow import profile, rounds, scoring

FLOW = Path('studies/martin_luk/flow')
HERE = FLOW / 'rounds/R013_DIAGNOSE'
OLD = FLOW / 'rounds/R004_DIAGNOSE/work'
SNAP = FLOW / 'rounds/R004/inputs/selection-inputs.json'


def patched_simulator():
    # The oracle is injected in this diagnostic's private function only.
    source = inspect.getsource(wf05_engine.simulate)
    replacements = {
        'if allocation.slots_full(rules.max_open, pos, d, px.get(\'allocation_max_open\')):\n                return':
        'if not oracle_unlimited(d, j, side) and allocation.slots_full(rules.max_open, pos, d, px.get(\'allocation_max_open\')):\n                return',
        'reason = allocation.daily_reason(rules, side, kind, new_by_kind, new_longs, new_all, year_new)':
        'reason = None if oracle_unlimited(d, j, side) else allocation.daily_reason(rules, side, kind, new_by_kind, new_longs, new_all, year_new)',
        "if short_room or (allocation.slots_full(rules.max_open, pos, d, px.get('allocation_max_open'))):":
        "if short_room or (not oracle_unlimited(d, j, side) and allocation.slots_full(rules.max_open, pos, d, px.get('allocation_max_open'))):",
        'ordered = sorted(lst, key=lambda x: x[0])':
        "ordered = sorted(lst, key=lambda x: (not oracle_priority(d, x[1], x[2]), x[0])) if ("
        "rules.max_new_long > 0 and len({x[1] for x in lst if x[2] > 0 and x[1] not in pos}) > max(0, rules.max_new_long-new_longs) or "
        "rules.max_open > 0 and len({x[1] for x in lst if x[1] not in pos}) > max(0, rules.max_open-len(pos))) "
        "else sorted(lst, key=lambda x: x[0])",
    }
    for a, b in replacements.items():
        if source.count(a) != 1:
            raise ValueError('engine changed: diagnostic patch no longer unique')
        source = source.replace(a, b)
    namespace = dict(wf05_engine.__dict__)
    namespace.update(oracle_unlimited=lambda *args: False, oracle_priority=lambda *args: False)
    exec(compile(source, '<R013 diagnostic simulator>', 'exec'), namespace)
    return namespace['simulate'], namespace


def main():
    cfg = profile.load(FLOW, selection_only=True)
    snapshot = profile.read(SNAP)
    A = E.market(snapshot)
    picks = {snapshot['calendar'][int(k)]: v for k, v in snapshot['picks'].items()}
    rules = wf05_engine.Rules(**{k: v for k, v in snapshot['merge_rules'].items() if k in E.RULE_FIELDS})
    rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, rules, metadata = wf02_joint.build(A, picks, rules)
    longs = E.watch_book(A, longs, picks, snapshot.get('merge_watch_retry'))
    longs, traces = E.rflow_daily.entry_overlays(A, longs, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, rules = rflow_shorts.build(A, snapshot['panel'], longs, rules, snapshot['short_mode'],
                                     max_daily=snapshot.get('short_daily_limit', 1))
    if D.clean(book) != profile.read(OLD/'original-book.json'):
        raise ValueError('rebuilt v4 signal book differs from recorded G1')
    baseline, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    comparison = compare(profile.read(OLD/'original-account.json')['candidate'], baseline)
    if not comparison['matched']:
        raise ValueError(f'v4 account differs: {comparison["differences"][:3]}')
    print('v4 book and account match', comparison['leaves'], flush=True)
    legs = snapshot['legs']
    days = list(map(str, A['days']))
    codes = list(map(str, A['codes']))
    windows = {(d, codes.index(g['code'])) for g in legs if g['code'] in codes
               for d in range(g['first'], g['peak']+1)}
    def in_window(d, j, side):
        return side > 0 and (d, j) in windows
    def blocked(day):
        return day[:7] in {'2024-04', '2024-07', '2025-01', '2025-02', '2025-03', '2025-04', '2025-11', '2025-12'}
    simulator, namespace = patched_simulator()
    original = wf05_engine.simulate
    wf05_engine.simulate = simulator
    try:
        patched_baseline, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    finally:
        wf05_engine.simulate = original
    if not compare(baseline, patched_baseline)['matched']:
        raise ValueError('disabled oracle changes v4 execution')
    results = {}
    accounts = {'v4': baseline}
    for name in ('v4', 'O1', 'O2', 'O3', 'O4', 'O5'):
        if name != 'v4':
            priority = name in ('O1', 'O2', 'O4')
            namespace['oracle_priority'] = in_window if priority else lambda *args: False
            namespace['oracle_unlimited'] = in_window if name == 'O2' else lambda *args: False
            chosen = [[e for e in row if not (name in ('O3', 'O4') and e[2] > 0 and blocked(days[d]))
                       and not (name == 'O5' and (d, e[1]) not in windows)] for d, row in enumerate(book)]
            wf05_engine.simulate = simulator
            try:
                account, _ = E.simulate(A, chosen, rules, metadata, snapshot['end'])
            finally:
                wf05_engine.simulate = original
            accounts[name] = account
            if name in ('O3', 'O4') and any(t['side'] > 0 and blocked(t['entry']) for t in account['trades']):
                raise AssertionError('long opened during blocked months')
            if name == 'O5' and any((days.index(t['entry']), codes.index(t['code'])) not in windows for t in account['trades']):
                raise AssertionError('O5 traded outside a segment window')
        else:
            chosen, account = book, baseline
        record, _ = E.measured_record(A, snapshot, picks, rules, chosen, account, legs, cfg)
        score = scoring.match_score(record, cfg)
        curve = account['curve']; equity = curve['equity']; cd = curve['days']
        peak = 1.; drawdown = 0.
        for v in equity:
            peak = max(peak, v); drawdown = max(drawdown, 1-v/peak)
        periods = []
        for a, b in [('2025-01', '2025-04'), ('2025-05', '2025-10'), ('2025-11', '2025-12')]:
            ix = [i for i, day in enumerate(cd) if a <= day[:7] <= b]
            periods.append(equity[ix[-1]] / (equity[ix[0]-1] if ix[0] else 1.))
        results[name] = {'record': record, 'score': score, 'periods': periods, 'max_drawdown': drawdown}
        print(name, round(score['score'], 3), flush=True)
    A['turnover'] = np.load(Path(snapshot['panel'])/'turnover.npy', mmap_mode='r')
    rows = segment_rows(A, legs, book, accounts, rules, profile.read(OLD/'upstream-funnel.json')['daily'])
    sources = {str(path): rounds.digest(path) for path in (SNAP, OLD/'original-book.json',
               OLD/'original-account.json', OLD/'upstream-funnel.json')}
    output = {'source_sha256': sources, 'selection_source_sha256': snapshot['source_sha256'],
              'baseline_comparison': {k:v for k,v in comparison.items() if k != 'differences'},
              'results': results, 'segments': rows}
    profile.write(HERE/'results.json', output)
    report(output)


def segment_rows(A, legs, book, accounts, rules, daily):
    days = list(map(str, A['days'])); codes = list(map(str, A['codes'])); ci = {c:i for i,c in enumerate(codes)}
    covered = funnel.holding_coverage(A, accounts['v4'], rules, legs)
    rows = []
    for g, cov in zip(legs, covered):
        j = ci.get(g['code']); first, peak = g['first'], g['peak']
        signals = [(d, e) for d in range(first, peak+1) for e in book[d] if e[1] == j and e[2] > 0]
        fills = [t for t in accounts['v4']['trades'] if t['side'] > 0 and t['code'] == g['code']
                 and days[first] <= t['entry'] <= days[peak]]
        attempts = [t for t in accounts['v4']['attempts'] if t['code'] == g['code'] and days[first] <= t['day'] <= days[peak]]
        o2trades = [t for t in accounts['O2']['trades'] if t['side'] > 0 and t['code'] == g['code']
                    and days[first] <= t['entry'] <= days[peak]]
        filtered = sum(g['code'] in daily.get(days[d], {}).get('filtered', []) for d in range(first, peak))
        price_days = sum(j is not None and np.isfinite(A['close'][d, j]) and A['close'][d, j] > 0 for d in range(first, peak))
        warm = sum(j is not None and d >= 19 and all(
            np.all(np.isfinite(A[k][d-19:d+1, j])) for k in ('high', 'low', 'close', 'turnover'))
            for d in range(first, peak))
        if cov['peak_held']:
            reason = '峰前持有'
        elif fills:
            reason = '买晚' if not cov['covered'] else '买了被洗'
        elif signals:
            reason = '被名额挡' if any(a['reason'] in ('max_open', 'daily_long', 'same_code') for a in attempts) else '其他执行阻挡'
        elif not price_days or (not filtered and not warm):
            reason = '价格数据缺失/暖机不足'
        elif not filtered:
            reason = '当日不在过滤池'
        else:
            reason = '在池但无固定信号'
        # Express the signal fill price's progress from the segment anchor to its peak.
        position = None
        if signals:
            start = float(A['close'][first, j]); top = float(g['top']); fill = float(signals[0][1][3])
            if np.isfinite(start) and top > start:
                position = (fill-start)/(top-start)
        rows.append({'key':g['key'], 'signal_day':days[signals[0][0]] if signals else None,
                     'signal_position':position, 'first_fill':fills[0]['entry'] if fills else None,
                     'peak_held':cov['peak_held'], 'reason':reason, 'filtered_days':filtered,
                     'o2_pnl':sum(t['pnl'] for t in o2trades), 'o2_trades':len(o2trades),
                     'attempt_reasons':sorted({t['reason'] for t in attempts})})
    return rows


def report(output):
    from collections import Counter
    results, rows = output['results'], output['segments']
    missing = Counter(row['reason'] for row in rows if not row['peak_held'])
    r = results
    def score(name):
        return f"{r[name]['score']['score']:.2f}"
    def coverage(name, year):
        a = r[name]['record']['annual'][year]
        return f"{a['peak_held']}/{a['segments']}"
    lines = [
        '# R013：事后先知上限诊断', '',
        '本报告全部先知版本都使用事后信息，只作上限诊断，不可转正；没有开启正式候选轮，也不改变 v4。2024、2025 都是已用选择年，以下不是样本外结果。', '',
        '## 三个问题', '',
        f"1. **只改排序和名额**：O2 在本次机械放宽下覆盖 {coverage('O2', '2024')}、{coverage('O2', '2025')}，平均匹配度 **{score('O2')}**；O1 仅优先排序为 {coverage('O1', '2024')}、{coverage('O1', '2025')}，**{score('O1')}**。这不是数学最优解：已有持仓、资金和实际成交先后仍限制结果。",
        f"2. **指定逆风月完美收手**：O3 为 **{score('O3')}**；再加先知排序的 O4 为 **{score('O4')}**。停手减少亏损，也会错过该月的赢家，分数并不保证提高。",
        f"3. **只交易本人段内股票**：O5 为 **{score('O5')}**。2025 收益、覆盖、盈亏比、胜率、多空分项分别为 {parts('O5', '2025', r)}；2025 收益项很低，覆盖仍有缺口，多空项为零。O5 只有 8 / 20 笔，2025 没有空单，筛掉了所有段外交易；它量的是这组严格筛选加现有执行的联合结果，不能把距 80 的全部差距都归咎于执行，更不能当作所有可能完美选股的数学上限。", '',
        f"v4 的 14 个峰前未持有段，按每段直接原因只计一次：上游 **{missing['当日不在过滤池'] + missing['在池但无固定信号'] + missing['价格数据缺失/暖机不足']} 段**（不在过滤池 {missing['当日不在过滤池']}、在池但无固定信号 {missing['在池但无固定信号']}、价格缺失或 20 日基础行情暖机不足 {missing['价格数据缺失/暖机不足']}）；名额 **{missing['被名额挡']} 段**；执行 **{missing['买了被洗'] + missing['买晚']} 段**（被洗 {missing['买了被洗']}、买晚 {missing['买晚']}）。这是直接观察而非逐段反事实归因：一次完整账户重排会改变后续仓位、现金和资金路径。", '',
        '## 年度匹配度', '',
        '各分项是 0–100 分，年度总分按档案加权；2024 本人多空样本不足，故未计入该项并按现有规则重分配权重。覆盖使用峰前一日收盘持有，2025 的 3 个待定段不在分母。', '',
        '| 版本 | 两年平均 | 年份 | 年度分 | 收益 | 覆盖 | 盈亏比 | 胜率 | 多空 |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]
    for name in r:
        for year in ('2024', '2025'):
            a = r[name]['score']['annual'][year]
            vals = [a['parts'][k]['score'] for k in ('return', 'coverage', 'payoff', 'win', 'short')]
            text = ' | '.join('—' if v is None else f'{v:.2f}' for v in vals)
            lines.append(f"| {name} | {score(name)} | {year} | {a['score']:.2f} | {text} |")
    lines += ['', '## 账户及净值', '',
              '笔数按入场年；胜率和盈亏比按该入场年的已平仓交易。净值倍数为该段末权益除以段初前一交易日权益；最大回撤是整个两年连续账户的峰谷回撤。', '',
              '| 版本 | 年份 | 收益 | 覆盖 | 笔数 | 胜率 | 盈亏比 | 2025 1–4 月 | 5–10 月 | 11–12 月 | 两年最大回撤 |',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for name, result in r.items():
        p = result['periods']
        for year in ('2024', '2025'):
            a = result['record']['annual'][year]
            lines.append(f"| {name} | {year} | {a['return']:+.2%} | {coverage(name, year)} | {a['trades']} | {a['win']:.2%} | {a['payoff']:.2f} | {p[0]:.3f} | {p[1]:.3f} | {p[2]:.3f} | {result['max_drawdown']:.2%} |")
    lines += ['', '## 逐段：v4 信号和实际成交', '',
              '窗口为冻结段表起涨日到峰值日；信号位置 =（首个信号成交价 − 起涨日收盘价）/（峰值价 − 起涨日收盘价），0% 代表起涨日收盘价、100% 代表峰值价，不是按经过天数计算。缺少信号记 —。价格及暖机检查使用 20 日连续高低收及成交额，其他长期指标缺失仍可能归入过滤池；过滤池按独立重建的每晚名单；在池但无固定信号也可能是未被点名或点名后未通过收盘确认，不能简单归因于形态。这里仅统计 v4 的收盘确认固定信号，R012 的突破入场不是 v4 信号；例如 ACHR 的 v4 信号发生在窗口内，不能笼统归为不在池。', '',
              'v4 列显示窗口内首笔买入日期；峰前持有按全部实际成交和持仓计算。O2 盈亏是窗口内入场多头的总现金盈亏，以账户最初权益为 1；期末未平仓按期末标记，0 笔记 —。', '',
              '| 段（代码 / 起涨 / 峰值） | 首次信号 | 价格位置 | v4 买入 | 峰前持有 | 直接原因 | O2 盈亏（初始权益） |',
              '|---|---|---:|---|---|---|---:|']
    for row in rows:
        position = '—' if row['signal_position'] is None else f"{row['signal_position']:.1%}"
        pnl = '—' if not row['o2_trades'] else f"{row['o2_pnl']:+.4f}"
        lines.append(f"| {row['key']} | {row['signal_day'] or '—'} | {position} | {row['first_fill'] or '—'} | {'是' if row['peak_held'] else '否'} | {row['reason']} | {pnl} |")
    lines += ['', '## 口径与限制', '',
              '信号簿由选择期截断输入重建，与 R004 保存的 R003 G1 固定簿逐项一致；v4 账户与原凭据 89,007 个字段逐项一致。上游范围和过滤池使用 R004 已逐夜对账的重建结果。三段月份沿用任务书，停止新多头但保留持仓管理和空头。', '',
              'O1 只在同一成交时点优先处理段内多头，组内维持 v4 次序，不会倒流到较早时点或强制卖掉已持仓；先知排序不是穷举最优排序。O2 对段内多头绕开持仓数和日新多头限制，其他单仍受原限制，总风险、总敞口和仓位公式不变。引擎按代码维护唯一持仓，不能对已有同股再建立独立仓位；此处保留同股限制，是比任务书完整放宽更保守的近似。资金上限、换仓和持仓路径可能使结果既非数学最大值，也非可实际成交的保证。', '',
              'O5 对所有方向只保留段内同票信号，其余信号删除；它改变交易样本的收益、胜率和多空结构。两年最大回撤及收益按包含融资和成本的账户权益计算。脚本与精简结果可复算：`python -m studies.martin_luk.flow.rounds.R013_DIAGNOSE.run`；需要现有选择期输入及 R004 中间凭据，不拉取数据。', '']
    (HERE/'REPORT_CN.md').write_text('\n'.join(lines), encoding='utf-8')


def parts(name, year, results):
    values = results[name]['score']['annual'][year]['parts']
    return ' / '.join('—' if values[k]['score'] is None else f"{values[k]['score']:.2f}" for k in ('return', 'coverage', 'payoff', 'win', 'short'))


if __name__ == '__main__':
    main()
