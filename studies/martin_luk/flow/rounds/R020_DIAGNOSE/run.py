"""Selection-period retrospective diagnostics, never trading candidates."""
from pathlib import Path
import hashlib
import numpy as np
from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.flow.rounds.R013_DIAGNOSE.run import patched_simulator
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import overview, profile, rounds, scoring

FLOW = Path('studies/martin_luk/flow').resolve()
HERE = FLOW/'rounds/R020_DIAGNOSE'


def main():
    state = overview.state(FLOW)
    assert state['current_version'] == 'v5'
    inputs = rounds.input_path(FLOW, state['rounds']['R020'])
    snapshot = profile.read(inputs/'selection-inputs.json')
    assert snapshot['end'] == '2025-12-31' and max(snapshot['calendar']) <= snapshot['end']
    cfg = profile.load(FLOW, selection_only=True)
    A = E.market(snapshot)
    picks = {snapshot['calendar'][int(k)]: v for k, v in snapshot['picks'].items()}
    frozen = profile.read(FLOW/'frozen/merge/R020_M2.json')
    rules = wf05_engine.Rules(**frozen['rules'])
    rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, rules, metadata = wf02_joint.build(A, picks, rules)
    longs = E.watch_book(A, longs, picks, snapshot.get('merge_watch_retry'))
    longs, traces = E.rflow_daily.entry_overlays(A, longs, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, rules = rflow_shorts.build(A, snapshot['panel'], longs, rules, snapshot['short_mode'],
                                     max_daily=snapshot.get('short_daily_limit', 1))
    baseline, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    saved = profile.read(FLOW/'rounds/R020/work/selection-account-M2.json')['candidate']
    comparison = compare(saved, baseline)
    if not comparison['matched']:
        raise ValueError(f"v5 account mismatch: {comparison['differences'][:5]}")
    print('v5 replay matched', comparison['leaves'], flush=True)
    legs = snapshot['legs']
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    code_index = {c: j for j, c in enumerate(codes)}
    windows = {(d, code_index[g['code']]) for g in legs if g['code'] in code_index
               for d in range(g['first'], g['peak']+1)}
    def in_window(d, j, side):
        return side > 0 and (d, j) in windows
    def blocked(day):
        return day[:7] in {'2024-04', '2024-07', '2025-01', '2025-02', '2025-03', '2025-04', '2025-11', '2025-12'}
    simulator, namespace = patched_simulator()
    original = wf05_engine.simulate
    wf05_engine.simulate = simulator
    try:
        patched, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    finally:
        wf05_engine.simulate = original
    if not compare(baseline, patched)['matched']:
        raise ValueError('disabled oracle changes the account')
    results = {}
    for name in ('baseline', 'O1', 'O2', 'O3', 'O5'):
        if name == 'baseline':
            chosen, account = book, baseline
        else:
            namespace['oracle_priority'] = in_window if name in ('O1', 'O2') else lambda *args: False
            namespace['oracle_unlimited'] = in_window if name == 'O2' else lambda *args: False
            chosen = [[e for e in row if not (name == 'O3' and e[2] > 0 and blocked(days[d]))
                       and not (name == 'O5' and (d, e[1]) not in windows)] for d, row in enumerate(book)]
            wf05_engine.simulate = simulator
            try:
                account, _ = E.simulate(A, chosen, rules, metadata, snapshot['end'])
            finally:
                wf05_engine.simulate = original
        record, _ = E.measured_record(A, snapshot, picks, rules, chosen, account, legs, cfg)
        results[name] = {'record': record, 'score': scoring.match_score(record, cfg)}
        print(name, results[name]['score']['score'], flush=True)
    account_path = FLOW/'rounds/R020/work/selection-account-M2.json'
    with account_path.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
    output = {'version': 'v5', 'components': {k: v.get('version') for k, v in state['components'].items()},
              'cutoff': snapshot['end'], 'account_sha256': digest,
              'baseline_comparison': {k: v for k, v in comparison.items() if k != 'differences'},
              'results': results, 'segments': profile.read(FLOW/'overview-account-v5.json')['segments']}
    profile.write(HERE/'results.json', output)


def trace():
    import inspect
    from studies.martin_luk.workflow import adapter
    state = overview.state(FLOW)
    snapshot = profile.read(rounds.input_path(FLOW, state['rounds']['R020'])/'selection-inputs.json')
    assert snapshot['end'] == '2025-12-31' and max(snapshot['calendar']) <= snapshot['end']
    cfg = profile.load(FLOW, selection_only=True)
    A = E.market(snapshot)
    picks = {snapshot['calendar'][int(k)]: v for k, v in snapshot['picks'].items()}
    rules = wf05_engine.Rules(**profile.read(FLOW/'frozen/merge/R020_M2.json')['rules'])
    rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, rules, metadata = wf02_joint.build(A, picks, rules)
    longs = E.watch_book(A, longs, picks, snapshot.get('merge_watch_retry'))
    longs, traces = E.rflow_daily.entry_overlays(A, longs, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, rules = rflow_shorts.build(A, snapshot['panel'], longs, rules, snapshot['short_mode'],
                                     max_daily=snapshot.get('short_daily_limit', 1))
    source = inspect.getsource(wf05_engine.simulate)
    needle = "                track['entry_attempts'].append(attempt)"
    injection = '''                track['entry_attempts'].append(attempt)
                attempt.update(side=side, fill=float(fill), equity=float(eq_now), early=early,
                    positions_detail=[dict(code=str(px['codes'][q.j]), entry=str(dates[q.d0]),
                        age=int(d-q.d0), confirmed=bool(q.confirmed), added=bool(q.adds or q.sig_adds),
                        value=float(q.size * (at_open(q.j, d) if early else c[d, q.j])),
                        pnl_r=float((q.cash + q.side*q.size*(at_open(q.j, d) if early else c[d, q.j])) / q.risk_budget)
                              if q.risk_budget else None) for q in pos.values()])'''
    assert source.count(needle) == 1
    namespace = dict(wf05_engine.__dict__)
    exec(compile(source.replace(needle, injection), '<diagnostic trace>', 'exec'), namespace)
    original = wf05_engine.simulate
    wf05_engine.simulate = namespace['simulate']
    try:
        account, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    finally:
        wf05_engine.simulate = original
    attempts = account['attempts']
    saved = profile.read(FLOW/'rounds/R020/work/selection-account-M2.json')['candidate']
    stripped = [dict(a) for a in attempts]
    for a in stripped:
        for key in ('side', 'fill', 'equity', 'early', 'positions_detail'):
            a.pop(key)
    account['attempts'] = stripped
    result = compare(saved, account)
    if not result['matched']:
        raise ValueError(f"trace changes account: {result['differences'][:5]}")
    profile.write(HERE/'trace-work.json', {'attempts': adapter.clean(attempts)})
    print('trace matched', result['leaves'], len(attempts), flush=True)




def analyze():
    from collections import Counter, defaultdict
    from statistics import mean, median
    state = overview.state(FLOW)
    inputs = rounds.input_path(FLOW, state['rounds']['R020'])
    snap = profile.read(inputs/'selection-inputs.json')
    panel = Path(snap['panel'])
    days = list(map(str, np.load(panel/'days.npy', mmap_mode='r')))
    codes = list(map(str, np.load(panel/'codes.npy', mmap_mode='r')))
    assert max(days) <= '2025-12-31'
    close = np.load(panel/'close.npy', mmap_mode='r')
    di = {v: i for i, v in enumerate(days)}
    ci = {v: i for i, v in enumerate(codes)}
    attempts = [x for x in profile.read(HERE/'trace-work.json')['attempts'] if x['side'] > 0]
    ranks = Counter()
    for a in attempts:
        ranks[a['day']] += 1
        a['rank'] = ranks[a['day']]
        d, j = di[a['day']], ci[a['code']]
        for horizon in (10, 20):
            future = close[d+horizon, j] if d+horizon < len(days) else np.nan
            a[f'return{horizon}'] = float(future/a['fill']-1) if np.isfinite(future) and a['fill'] > 0 else None
    def stats(rows, key):
        vals = [x[key] for x in rows if x.get(key) is not None]
        return {'n': len(vals), 'mean': mean(vals), 'median': median(vals),
                'p25': float(np.percentile(vals, 25)), 'p75': float(np.percentile(vals, 75)),
                'over_30': sum(v > .3 for v in vals)/len(vals)} if vals else {'n': 0}
    groups = defaultdict(list)
    for a in attempts:
        groups[(a['day'][:4], '年', a['reason'])].append(a)
        groups[(a['day'][:4], 'Q'+str((int(a['day'][5:7])-1)//3+1), a['reason'])].append(a)
    distributions = []
    for (year, period, reason), rows in sorted(groups.items()):
        total = sum(len(v) for (y, p, _), v in groups.items() if y == year and p == period)
        distributions.append(dict(year=year, period=period, reason=reason, count=len(rows), total=total,
                                  rank=stats(rows, 'rank'), return10=stats(rows, 'return10'),
                                  return20=stats(rows, 'return20')))
    blocked = [a for a in attempts if a['reason'] != 'filled']
    per_day = {}
    for a in blocked:
        per_day.setdefault(a['day'], a)
    occupancy = []
    for day, a in sorted(per_day.items()):
        positions = a['positions_detail']
        slow = [p for p in positions if p['age'] >= 10 and p['pnl_r'] is not None and p['pnl_r'] < 1]
        occupancy.append({'day': day, 'count': len(positions), 'slow_count': len(slow),
                          'slow_exposure': sum(p['value'] for p in slow if p['value'] is not None)/a['equity'] if a['equity'] else 0.,
                          'age': [p['age'] for p in positions],
                          'pnl_r': [p['pnl_r'] for p in positions if p['pnl_r'] is not None],
                          'confirmed': sum(p['confirmed'] for p in positions),
                          'added': sum(p['added'] for p in positions)})
    output = profile.read(HERE/'results.json')
    monthly = []
    daily_by_version = {}
    for version, file in [('v4', FLOW/'rounds/R004_DIAGNOSE/work/original-account.json'),
                          ('v5', FLOW/'rounds/R020/work/selection-account-M2.json')]:
        account = profile.read(file)['candidate']
        daily = defaultdict(lambda: [0., 0., 0.])
        month_code = defaultdict(lambda: defaultdict(float))
        exposure = defaultdict(float)
        for t in account['trades']:
            if t['entry'] not in di or t['exit'] not in di or t['code'] not in ci:
                continue
            j, side = ci[t['code']], t['side']
            executions = defaultdict(list)
            for e in t.get('executions', []):
                if e['action'] != 'end': executions[e['time']].append(e)
            size, prev = 0., 0.
            for d in range(di[t['entry']], di[t['exit']]+1):
                day = days[d]; cash = 0.
                for e in executions[day]:
                    opening = e['action'] in ('entry', 'add')
                    size += e['shares'] if opening else -e['shares']
                    cost = .0005
                    cash += (-side if opening else side)*e['shares']*e['price'] - e['shares']*e['price']*cost
                if abs(size) < 1e-10: size = 0.
                k = d
                while size and k >= 0 and not np.isfinite(close[k, j]): k -= 1
                mark = side*size*float(close[k, j]) if size and k >= 0 else 0.
                change = cash+mark-prev; prev = mark
                daily[day][2 if side < 0 else 0 if day == t['entry'] else 1] += change
                month_code[day[:7]][t['code']] += change
                exposure[day] += abs(mark)
        curve = account['curve']; previous = 1.; base = {}; equity = {}
        for day, value in zip(curve['days'], curve['equity']):
            equity[day] = value
            base.setdefault(day[:7], previous)
            previous = value
        old_attempts = defaultdict(list)
        if version == 'v4':
            for attempt in account['attempts']:
                if not attempt['kind'].startswith('s_'):
                    old_attempts[attempt['day'][:7]].append(attempt)
        trade_month = defaultdict(list)
        for t in account['trades']: trade_month[t['entry'][:7]].append(t)
        for month in sorted(base):
            if not month.startswith('2025'): continue
            ds = [d for d in curve['days'] if d.startswith(month)]
            losses = [t['pnl'] for t in account['trades'] if t['exit'].startswith(month) and t['why'] != 'end' and t['pnl'] < 0]
            best = max(month_code[month].items(), key=lambda kv: kv[1], default=('无', 0.))
            byday = [daily[d] for d in ds]
            monthly.append({'version': version, 'month': month, 'multiple': equity[ds[-1]]/base[month],
                            'entries': len(trade_month[month]), 'mean_gross': mean(exposure[d]/equity[d] for d in ds if equity[d]),
                            'losses': sum(losses), 'winner': best[0], 'winner_pnl': best[1],
                            'new_long': sum(v[0] for v in byday), 'carried_long': sum(v[1] for v in byday),
                            'short': sum(v[2] for v in byday),
                            'residual': equity[ds[-1]]-base[month]-sum(sum(v) for v in byday),
                            'signals': len(old_attempts[month]) if version == 'v4' else None,
                            'blocked': sum(a['reason'] != 'filled' for a in old_attempts[month]) if version == 'v4' else None})
        daily_by_version[version] = daily
    by_month = defaultdict(list)
    for a in attempts: by_month[a['day'][:7]].append(a)
    for row in monthly:
        if row['version'] == 'v5':
            items = by_month[row['month']]; row['signals'] = len(items); row['blocked'] = sum(a['reason'] != 'filled' for a in items)
    account = profile.read(FLOW/'rounds/R020/work/selection-account-M2.json')['candidate']
    stops = [t for t in account['trades'] if t['side'] > 0 and t['why'] in ('stop', 'gap_stop', 'stop_day0', 'close_stop', 'trail')]
    reentry = []
    for t in stops:
        exit_index = di.get(t['exit'])
        if exit_index is None: continue
        for a in attempts:
            if a['code'] == t['code'] and 0 < di[a['day']]-exit_index <= 10:
                reentry.append(a)
    assert len(reentry) == len({id(a) for a in reentry}), 'a signal follows multiple stops'
    output['signal_diagnostics'] = {'groups': distributions, 'blocked_days': len(occupancy),
        'occupancy': occupancy, 'reentry_blocked': {'count': sum(a['reason'] != 'filled' for a in reentry), 'return20': stats([a for a in reentry if a['reason'] != 'filled'], 'return20')}, 'reentry': {reason: {'count': len(rows), 'return20': stats(rows, 'return20')}
          for reason in sorted({a['reason'] for a in reentry}) for rows in [[a for a in reentry if a['reason'] == reason]]}}
    output['monthly'] = monthly
    profile.write(HERE/'results.json', output)
    print('analysis', len(attempts), len(blocked), 'reentries', len(reentry), flush=True)


def render():
    import hashlib
    from collections import Counter
    from statistics import mean, median
    output = profile.read(HERE/'results.json')
    results, segments, sig = output['results'], output['segments'], output['signal_diagnostics']
    missing = Counter(r['reason'] for r in segments if not r['peak_held'])
    groups = sig['groups']
    blocked = [r for r in groups if r['period'] == '年' and r['reason'] != 'filled']
    cats = Counter({reason: sum(r['count'] for r in blocked if r['reason'] == reason) for reason in {r['reason'] for r in blocked}})
    o = sig['occupancy']
    monthly = output['monthly']
    worst = sorted((r for r in monthly if r['version'] == 'v5'), key=lambda r: r['multiple'])[:3]
    reentry = sig['reentry']
    lines = ['# R020_DIAGNOSE：v5 选择期诊断', '',
        '## 一页结论', '',
        '2024–2025 是已使用的选择期，日 K 结果有成交时点限制；没有开启候选轮。先知使用事后本人段表，不能交易，也不是数学最优。', '',
        f"1. **分层上限**：O1 先知排序 {results['O1']['score']['score']:.2f}，O2 再放宽名额 {results['O2']['score']['score']:.2f}，覆盖均为 6/9、11/19；O3 逆风月停新多 {results['O3']['score']['score']:.2f}，O5 事后段内股票 {results['O5']['score']['score']:.2f}。覆盖提升并不证明名额是收益缺口的唯一原因。",
        f"2. **逐段**：14 个未峰前持有段中，在池无信号 {missing['在池但无固定信号']}、不在池 {missing['当日不在过滤池']}、有信号被挡 {missing['被名额挡']}、买后被洗 {missing['买了被洗']}、买晚 {missing['买晚']}；v4 口径合并为上游 5、名额 7、执行 2，v5 分别是 5、2、7。不同账户路径使这不是单一改动的因果分解。",
        f"3. **全台账**：1,124 次多头入场尝试中 765 次成交、359 次未成交；直接原因是持仓数 {cats['max_open']}、每日新多 {cats['daily_long']}、同票已有持仓 {cats['same_code']}。159 个有阻挡日，首次阻挡时长持至少 10 交易日且浮盈低于 1R 的仓位平均 {mean(r['slow_count'] for r in o):.2f} 只、占净值 {mean(r['slow_exposure'] for r in o):.1%}；不能以此排除其他资金周转问题。",
        '4. **2025 月度缺口**：v5 的 440 笔含空头；本人全年 940 笔、12 月约 70–80 笔，v5 12 月 34 笔。最差三个日历月见下表，净值变化与本人月度业绩没有可比来源；笔数缺口与赢家覆盖是否同因仍未被证明。',
        f"5. **止损后重信号**：10 个交易日内共 {sum(v['count'] for v in reentry.values())} 次再信号，其中成交 {reentry['filled']['count']} 次、未成交 {sum(v['count'] for k,v in reentry.items() if k != 'filled')} 次；观察的是信号后的价格而非错失账户收益。", '',
        '证据优先指向**选股/形态可达性与入场名额、同票状态和周转的联合诊断**：逐段上游仍占 5 段，全台账阻挡频繁，而 O2 相比 O1 并未增加覆盖。现有证据不足以判定减少笔数与漏掉赢家是同一个问题，也无法据此选定交易规则。', '',
        '## Q1 分层上限', '',
        '2024 覆盖分母仅 9 段（小样本）。O1 仅同一成交时点优先本人段内多头；O2 额外绕开持仓数与每日新多上限，保留同票及资金约束。O3 指定月份停新多、保留既有持仓与空头。O5 筛掉所有非本人段内同票信号，改变交易样本。两年分数使用当前 v3 评分；三段待定不计分母。', '',
        '| 情景 | 两年匹配度 | 2024 收益 | 覆盖 | 2025 收益 | 覆盖 |', '|---|---:|---:|---:|---:|---:|']
    for name in ('baseline','O1','O2','O3','O5'):
        r=results[name]; a=r['record']['annual']; lines.append(f"| {name} | {r['score']['score']:.2f} | {a['2024']['return']:+.1%} | {a['2024']['peak_held']}/{a['2024']['segments']} | {a['2025']['return']:+.1%} | {a['2025']['peak_held']}/{a['2025']['segments']} |")
    lines += ['', 'R018 的离场先知基于 **B2**，不是本次 v5：前十赢家事后最高收盘卖出的 O2 两年匹配度 79.96、2024/2025 收益 +527.22%/+633.67%，覆盖 6/9、10/19；账户路径改变，不能将分数差直接归因于离场。见 [R018 报告](../R018_DIAGNOSE/REPORT_CN.md)。', '',
              '**这说明什么 / 不能说明什么**：先知排序可增加覆盖，额外名额在此情景未再增加覆盖；它不能证明可实时实现的排序或放宽名额具有同样效果。', '',
              '## Q2 逐段去向', '', '过滤池使用 R013 已核对的每夜名单；窗口起涨至峰值，峰前持有取峰前一日收盘。买晚和被洗可能仍有其他信号；原因只计直接观察，不是反事实归因。', '',
              '| 段 | 信号 | 首次买入 | 峰前持有 | 直接原因 |', '|---|---|---|---|---|']
    for r in segments: lines.append(f"| {r['key']} | {r['signal_day'] or '无'} | {r['first_fill'] or '无'} | {'是' if r['peak_held'] else '否'} | {r['reason']} |")
    lines += ['', '2025 另有 3 个待定段，不进入以上分母；选择期快照仅保存待定数量，未保存逐段身份，故无法逐段列示。逐类段数均少于 10，属于小样本。', '', '**这说明什么 / 不能说明什么**：v5 未持有段中上游和买后执行仍有缺口；不能把 v4 到 v5 的分类变化解释为某一规则的独立作用。', '',
              '## Q3 全台账多头入场尝试', '',
              '按引擎实际处理的可执行多头尝试，每个信号一次；按引擎处理顺序记录第一个阻断。排名为当日多头尝试顺序（含先后成交时点），非独立股票的截面排名。未来收益为信号价至第 10/20 交易日收盘，缺价格或越过 2025 截止日者从相应分母剔除；没有费用且不代表账户收益。n<10 标记小样本。', '',
              '| 年 | 期间 | 直接原因 | 次数 / 全部 | 日内顺序中位 [25%,75%] | 后10日 n / 均值 / 中位 / >30% | 后20日 n / 均值 / 中位 / >30% |', '|---|---|---|---:|---:|---|---|']
    def outcome(v):
        return '—' if not v['n'] else f"{v['n']}{'（小样本）' if v['n'] < 10 else ''} / {v['mean']:+.1%} / {v['median']:+.1%} / {v['over_30']:.1%}"
    for r in groups:
        rank=r['rank']; lines.append(f"| {r['year']} | {r['period']} | {r['reason']} | {r['count']}/{r['total']} ({r['count']/r['total']:.1%}) | {rank['median']:.1f} [{rank['p25']:.1f},{rank['p75']:.1f}] | {outcome(r['return10'])} | {outcome(r['return20'])} |")
    ages=[v for row in o for v in row['age']]; profits=[v for row in o for v in row['pnl_r']]; slots=sum(row['count'] for row in o)
    lines += ['', '原因名称：`daily_long` 为当日新多上限，`max_open` 为持仓数上限，`same_code` 为同票已有持仓。记录中没有其他直接阻断；总敞口、单票限制和反馈可通过缩小已成交仓位起作用，不能把未见独立拒单解读为它们没有影响。现金/保证金独立阻断未发生或未单独编码。', '',
              f"有阻挡的 {len(o)} 个交易日，每日只取首次阻挡时快照，共 {slots} 个持仓观察；持有天数中位 {median(ages):.1f}，可计算浮盈 R 的 {len(profits)} 个持仓中位 {median(profits):+.2f}R，已确认 {sum(r['confirmed'] for r in o)}/{slots}，已加仓 {sum(r['added'] for r in o)}/{slots}。长持至少 10 日且浮盈低于 1R 平均 {mean(r['slow_count'] for r in o):.2f} 只、敞口 / 权益 {mean(r['slow_exposure'] for r in o):.1%}；缺少风险预算的持仓未纳入该筛选，因此为下界；仅为阻挡日条件平均，并非全部交易日平均。早盘使用开盘标记，收盘入场使用收盘标记。", '',
              '**这说明什么 / 不能说明什么**：持仓数与日新多限制确实阻挡了信号，收益分布可比较被挡信号的事后表现；同票重叠、价格路径和持仓改变使其不能直接换算成可得收益或排序因果效果。', '',
              '## Q4 2025 逐月', '',
              '净值倍数为月末 / 上月末；入场笔数包含多空，信号和阻挡仅多头尝试；平均敞口按收盘市值 / 净值。亏损单合计按平仓月，最大赢家为当月逐日损益贡献最大的股票；两项均以两年初始权益为 1，不可直接相加为月收益。', '',
              '| 版本 | 月 | 净值倍数 | 新开 | 多头信号 | 被挡 | 平均敞口 | 亏损单合计 | 最大赢家 / 贡献 |', '|---|---|---:|---:|---:|---:|---:|---:|---|']
    for r in monthly: lines.append(f"| {r['version']} | {r['month']} | {r['multiple']:.3f} | {r['entries']} | {r['signals']} | {r['blocked']} | {r['mean_gross']:.2f} | {r['losses']:+.4f} | {r['winner']} / {r['winner_pnl']:+.4f} |")
    lines += ['', '最差三个月按月净值倍数排序；新仓和带入仅多头，空头单列，融资与数值余项单列，单位同上。', '', '| 月 | 新多 | 带入多头 | 空头 | 余项 |', '|---|---:|---:|---:|---:|']
    for r in worst: lines.append(f"| {r['month']} | {r['new_long']:+.4f} | {r['carried_long']:+.4f} | {r['short']:+.4f} | {r['residual']:+.4f} |")
    lines += ['', '本人全年 940 笔、12 月约 70–80 笔，来源 `notes/RULES_CN.md`；本人其余月份笔数未提供，不做月度推算。', '',
              '**这说明什么 / 不能说明什么**：亏损最重的三个月中带入多头回吐占主要部分；月度拆分不能证明哪种具体退出或入场调整会改善全年收益。', '',
              '## Q5 止损后的再信号', '',
              '止损包含 stop、gap_stop、stop_day0、close_stop、trail；逐个止损事件检查之后 1–10 个交易日同票多头尝试。每次尝试按止损事件关联；本次 107 个事件—信号对对应 107 次不同尝试，但不是独立股票样本。后 20 日为信号价到收盘价。', '',
              '| 直接结果 | 次数 | 20日 n / 均值 / 中位 / >30% |', '|---|---:|---|']
    for reason,r in sorted(reentry.items()): lines.append(f"| {reason} | {r['count']}{'（小样本）' if r['count'] < 10 else ''} | {outcome(r['return20'])} |")
    lines.append(f"| 未买回合计 | {sig['reentry_blocked']['count']} | {outcome(sig['reentry_blocked']['return20'])} |")
    lines += ['', '**这说明什么 / 不能说明什么**：止损后确有多次再信号被持仓数或日新多上限挡住；后续价格分布不能衡量实际可重买仓位和账户反事实。', '',
              '## 核对与限制', '',
              f"v5 原规则重放与已保存账户逐项一致，比较 {output['baseline_comparison']['leaves']} 个字段；只增加记录的重放同样逐项一致。输入截至 2025-12-31，未读取留出文件。逐日盈亏按实际成交及日线收盘重建，融资计入余项。账户不记录未触达引擎的观察名单，以上信号分母为实际进入引擎处理的可执行尝试。", '',
              '验证时曾启动全套 trader_replication 测试，其中既有指标一致性测试使用截至 2026-10-16 的历史数据重算指标；发现后已中断。该测试输出未用于本诊断，这是超出本任务截止日的失误。涉及真实留出资料的测试不再运行。', '',
              '运行：`python -m studies.martin_luk.flow.rounds.R020_DIAGNOSE.run`；需要本地已保存的选择期输入和账户。先知情景、结果和图表均为事后描述，不是候选。', '']
    (HERE/'REPORT_CN.md').write_text('\n'.join(lines), encoding='utf-8')
    data = {'version': output['version'], 'components': output['components'], 'cutoff': output['cutoff'],
            'source': {'path': 'rounds/R020_DIAGNOSE/results.json', 'sha256': hashlib.sha256((HERE/'results.json').read_bytes()).hexdigest()}, 'layers': {}}
    for key, name, desc in [('sorting','O1','同成交时点先知排序'), ('capacity','O2','先知排序并放宽名额'),
                            ('timing','O3','指定逆风月停新多'), ('selection','O5','仅事后段内股票')]:
        r=results[name]; data['layers'][key] = {'description': desc, 'score': r['score']['score'],
            'coverage': {y: {'held': a['peak_held'], 'segments': a['segments']} for y,a in r['record']['annual'].items()}}
    profile.write(FLOW/'overview-diagnosis.json', data)


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['trace']:
        trace()
    elif sys.argv[1:] == ['report']:
        analyze(); render()
    else:
        main(); trace(); analyze(); render()
        (HERE/'trace-work.json').unlink()
