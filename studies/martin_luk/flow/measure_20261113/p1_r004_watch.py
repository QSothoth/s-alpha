"""Read saved R004 accounts only; reconcile paths without executing a strategy."""
from collections import Counter, defaultdict
import math
import os
from pathlib import Path
import sys

from . import common as C
import numpy as np

ROUND = C.FLOW/'rounds/R004'
BASE = C.FLOW/'rounds/R003/work/selection-account-S1.json'
ACCOUNTS = {'v4': BASE, **{n: ROUND/f'work/selection-account-{n}.json' for n in ('W1','W2')}}
REPORT = C.FLOW/'PREWORK_20261113_CN.md'
CLASSES = {'same':'共有同结果', 'changed':'共有不同结果', 'v4_only':'仅v4', 'watch_only':'仅观察版'}


def guard():
    allowed = {*ACCOUNTS.values(), ROUND/'risk-audit.json', ROUND/'result.json',
               ROUND/'plan.json', ROUND/'inputs/selection-inputs.json',
               C.FLOW/'rounds/R003/work/selection-S1.json', C.FLOW/'overview-account-v5.json',
               C.INPUT/'selection-inputs.json', C.OUT/'m1.json', C.OUT/'m2.json',
               C.OUT/'p1.json', C.OUT/'p2.json'}
    writes = {C.OUT/'p1.json', C.OUT/'p2.json', REPORT}

    def audit(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen',
                     'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('prework is offline and single-process')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and path not in writes:
            raise PermissionError('prework write boundary: '+str(path))
        if not writing and path.is_relative_to(C.ROOT) and path.suffix in ('.json','.jsonl','.npy','.npz','.gz','.csv'):
            if path not in allowed and not path.is_relative_to(C.PANEL):
                raise PermissionError('prework input boundary: '+str(path))
    sys.addaudithook(audit)


def key(t):
    return t['code'], t['entry'], t['side']


def reconcile(base, watch):
    left, right = {key(t): t for t in base}, {key(t): t for t in watch}
    if len(left) != len(base) or len(right) != len(watch):
        raise ValueError('ambiguous duplicate code/entry/side in saved ledger')
    result = {k: [] for k in CLASSES}
    fields = ('exit','fill','stop','pnl','r','ret','ret_invested','why','executions')
    for k in sorted(left.keys() | right.keys()):
        a, b = left.get(k), right.get(k)
        category = ('watch_only' if a is None else 'v4_only' if b is None else
                    'same' if all(a.get(f) == b.get(f) for f in fields) else 'changed')
        result[category].append((a, b))
    return result


def annual_marks(p, trade, rules):
    """Cash flows plus daily marks, with end events treated as valuations, not sales."""
    di = {str(d): i for i, d in enumerate(p['days'])}
    j = next(j for j, code in enumerate(p['codes']) if str(code) == trade['code'])
    events = defaultdict(list)
    for e in trade['executions']:
        if e['action'] != 'end':
            events[e['time']].append(e)
    size, last_mark, last_price = 0., 0., None
    totals = {'2024': 0., '2025': 0.}
    side = trade['side']
    for d in range(di[trade['entry']], di[trade['exit']]+1):
        day, cash = str(p['days'][d]), 0.
        if side < 0 and size:
            cash -= rules.get('borrow_rate', 0.)/252*size*last_price
        for e in events[day]:
            buy = e['action'] in ('entry', 'add')
            q, price = e['shares'], e['price']
            size += q if buy else -q
            fee = rules['buy_cost'] if (side > 0) == buy else rules['sell_cost']
            cash += (-side if buy else side)*q*price-q*price*fee
        if abs(size) < 1e-10:
            size = 0.
        price = float(p['close'][d, j])
        if math.isfinite(price):
            last_price = price
        if size and last_price is None:
            raise ValueError('unpriced holding: '+str(key(trade)))
        mark = side*size*last_price if size else 0.
        totals[day[:4]] += cash+mark-last_mark
        last_mark = mark
    end_fee = sum(e['shares']*e['price']*(rules['sell_cost'] if side > 0 else rules['buy_cost'])
                  for e in trade['executions'] if e['action'] == 'end')
    if not math.isclose(sum(totals.values()), trade['pnl']+end_fee, abs_tol=1e-8, rel_tol=1e-7):
        raise ValueError('saved trade P&L does not reconcile to executions: '+str(key(trade)))
    return totals


def trade_stats(trades):
    n = len(trades)
    if not n:
        return dict(n=0, pnl=0., total_r=0., win_rate=None, mean_r=None, sides={})
    returns = [t['ret_invested'] for t in trades]
    wins, losses = [v for v in returns if v > 0], [-v for v in returns if v < 0]
    return dict(n=n, pnl=sum(t['pnl'] for t in trades), total_r=sum(t['r'] for t in trades),
        sides=dict(Counter(t['side'] for t in trades)),
        win_rate=sum(t['pnl'] > 0 for t in trades)/n, mean_r=sum(t['r'] for t in trades)/n,
        payoff_invested=float(np.mean(wins)/np.mean(losses)) if wins and losses else None,
        ge5=sum(t['r'] >= 5 for t in trades)/n,
        stop_d1=sum(t['days'] == 1 and 'stop' in t['why'] for t in trades)/n,
        end_count=sum(t['why'] == 'end' for t in trades))


def annual_account(account):
    result, previous = {}, 1.
    curve = account['curve']
    if min(curve['days']) < '2024-01-01' or max(curve['days']) > '2025-12-31':
        raise ValueError('account is outside the selection interval')
    for year in ('2024','2025'):
        last = max(d for d in curve['days'] if d.startswith(year))
        end = curve['equity'][curve['days'].index(last)]
        result[year] = dict(start=previous, end=end, net=end-previous, return_=end/previous-1)
        previous = end
    return result


def pressure(base, watch, year):
    reasons = ('max_open','daily_long','risk_or_gross')
    original = {key(t): t for t in base['trades']}
    result = {}
    for reason in reasons:
        def select(account):
            return [a for a in account['attempts'] if a['day'].startswith(year)
                    and a['kind'] == 'ie47_close_pdh' and a['reason'] == reason]
        left, right = select(base), select(watch)
        details, seen = [], set()
        for a in right:
            t = original.get((a['code'], a['day'], 1))
            if t:
                seen.add(key(t))
            retry = [h for h in a['held'] if h['kind'] == 'ie47_close_retry']
            details.append(dict(day=a['day'], code=a['code'], held=len(a['held']),
                retry_held=len(retry), retry_positions=retry,
                v4_r=t['r'] if t else None, v4_pnl=t['pnl'] if t else None))
        result[reason] = dict(v4=len(left), watch=len(right), extra=len(right)-len(left),
            with_retry=sum(d['retry_held'] > 0 for d in details),
            held_snapshots=sum(d['held'] for d in details), retry_held_snapshots=sum(d['retry_held'] for d in details),
            v4_filled=len(seen), v4_total_r=sum(original[k]['r'] for k in sorted(seen)), details=details)
    return result


def layers(p, overview, account):
    from studies.trader_replication.funnel import effective_coverage
    di = {str(day): d for d, day in enumerate(p['days'])}
    ci = {str(code): j for j, code in enumerate(p['codes'])}
    legs = [dict(key=s['key'], code=s['key'].split(':')[0], first=di[s['key'].split(':')[1]],
                 peak=di[s['key'].split(':')[2]]) for s in overview['segments']]
    effective = effective_coverage(p, account, legs, min_weight=.10, full_capture=.5)
    offers = [dict(d=di[a['day']], j=ci[a['code']], day=a['day'], code=a['code'])
              for a in account['attempts'] if a['kind'].startswith('ie47')]
    fills = [dict(d=di[t['entry']], j=ci[t['code']], day=t['entry'], code=t['code'])
             for t in account['trades'] if t['side'] > 0]
    signals = C.timely(p, overview, offers)
    bought = C.timely(p, overview, fills)
    rows = []
    for e, s, b in zip(effective, signals, bought):
        if e['capture'] is None:
            raise ValueError('existing effective coverage cannot read old account: '+str(e))
        signal_days = sorted({offers[k]['day'] for k in s['indices']})
        fill_days = sorted({fills[k]['day'] for k in b['indices']})
        rows.append(dict(key=e['key'], signal=bool(signal_days), filled=bool(fill_days),
            weight10=bool(fill_days) and e['max_weight'] >= .10,
            captured=e['capture'] >= .5,
            capture_raw=e['capture'], max_weight=e['max_weight'], signal_days=signal_days, fill_days=fill_days))
    return dict(rows=rows, yearly={year: {field: sum(r[field] for r in rows
        if year == 'all' or r['key'].split(':')[1].startswith(year))
        for field in ('signal','filled','weight10','captured')} for year in C.YEARS})


def sizing_detail(p, trade, account, rules, scale):
    if trade is None:
        return None
    from .m3_slow_legs import shares_at
    di = {str(day): d for d, day in enumerate(p['days'])}
    ci = {str(code): j for j, code in enumerate(p['codes'])}
    d = di[trade['entry']]
    result = {k: trade[k] for k in ('code','entry','exit','kind','why','pnl','r','risk_budget')}
    result['executions'] = trade['executions']
    if trade['side'] < 0:
        return result
    equity = trade['risk_budget']/(2*rules['risk']*float(scale[d]))
    entry = next(e for e in trade['executions'] if e['action'] == 'entry')
    actual = entry['price']*entry['shares']
    attempt = next(a for a in account['attempts'] if a['day'] == trade['entry'] and a['code'] == trade['code']
                   and a['kind'] == trade['kind'] and a['reason'] == 'filled')
    lookup = {(t['code'],t['entry']): t for t in account['trades']}
    gross, rotated = 0., []
    # The snapshot precedes this attempt; restore same-close exits that happened later.
    for h in attempt['held']:
        t = lookup[h['code'],h['entry']]
        quantity = shares_at(t, trade['entry'])
        if t['exit'] == trade['entry'] and t['executions'][-1]['action'] != 'end':
            quantity += t['executions'][-1]['shares']
        if t['exit'] == trade['entry'] and t['why'] == 'rotate':
            rotated.append((t, quantity*float(p['close'][d, ci[t['code']]])))
        gross += quantity*float(p['close'][d, ci[t['code']]])
    limits = dict(risk=rules['risk']*float(scale[d])*equity/(rules['probe_hard_mult']*trade['risk_pct']),
                  stock_cap=rules['max_position']*equity, gross_room=rules['max_gross']*equity-gross)
    exact = math.isclose(min(limits.values()), actual, abs_tol=1e-9, rel_tol=1e-7)
    for t, value in rotated:
        if exact:
            break
        limits['gross_room'] += value
        exact = math.isclose(min(limits.values()), actual, abs_tol=1e-9, rel_tol=1e-7)
    result.update(entry_equity=equity, entry_notional=actual, entry_fraction=actual/equity,
                  limits=limits, limiting=min(limits,key=limits.get), sizing_exact=exact,
                  retry_held=sum(h['kind'] == 'ie47_close_retry' for h in attempt['held']))
    return result


def run():
    guard()
    before = C.resources()
    result_doc = C.read(ROUND/'result.json')
    audit = C.read(ROUND/'risk-audit.json')
    plan = C.read(ROUND/'plan.json')
    evaluation = C.read(C.FLOW/'rounds/R003/work/selection-S1.json')
    snapshot = C.read(ROUND/'inputs/selection-inputs.json')
    if plan['compare'] != 'v4' or max(snapshot['calendar']) > '2025-12-31':
        raise ValueError('R004 reference or input interval differs')
    accounts = {}
    annual = {}
    for name, path in ACCOUNTS.items():
        if not path.is_file() or C.sha(path) != audit[name]['account_sha256']:
            raise ValueError('missing or fingerprint-mismatched saved full account: '+str(path))
        accounts[name] = C.read(path)['candidate']
        annual[name] = annual_account(accounts[name])
        expected = result_doc['candidates']['W1']['reference'] if name == 'v4' else result_doc['candidates'][name]['record']
        for year in ('2024','2025'):
            if not math.isclose(annual[name][year]['return_'], expected['annual'][year]['return'], abs_tol=1e-12):
                raise ValueError('saved account annual return differs from R004 report')
    if evaluation['record']['annual'] != result_doc['candidates']['W1']['reference']['annual']:
        raise ValueError('v4 evaluation differs from R004 reference')
    p, _, overview = C.load()
    # The common panel is the required input, also checked against R004's frozen panel.
    if list(map(str,p['days'])) != snapshot['calendar']:
        raise ValueError('R004 calendar differs from required common panel')
    from studies.martin_luk import rflow_shorts
    from studies.trader_replication import shorts
    rules = dict(snapshot['merge_rules'], borrow_rate=rflow_shorts.SHORT_CONFIG.get('borrow',shorts.BORROW))
    from studies.martin_luk import ie47_e1 as IE
    scale = IE.regime_scale(snapshot['qqq'], snapshot['counts'], IE.E8['E8c'])
    marks = {name: {key(t): annual_marks(p,t,rules) for t in a['trades']} for name,a in accounts.items()}
    output = {}
    base = accounts['v4']
    for name in ('W1','W2'):
        account = accounts[name]
        pairs = reconcile(base['trades'], account['trades'])
        cohort, attribution = {}, {}
        for year in ('2024','2025'):
            cohort[year] = {}
            for category, items in pairs.items():
                selected = [(a,b) for a,b in items if (a or b)['entry'].startswith(year)]
                cohort[year][category] = dict(pairs=len(selected),
                    v4=trade_stats([a for a,b in selected if a]), watch=trade_stats([b for a,b in selected if b]))
            contributions, rows = {}, []
            for category, items in pairs.items():
                deltas = []
                for a,b in items:
                    am = marks['v4'][key(a)][year] if a else 0.
                    bm = marks[name][key(b)][year] if b else 0.
                    delta = bm/annual[name][year]['start']-am/annual['v4'][year]['start']
                    deltas.append(delta)
                    if abs(delta) > 1e-14:
                        rows.append(dict(code=(a or b)['code'], entry=(a or b)['entry'], side=(a or b)['side'],
                            category=category, delta=delta, v4_mark_pnl=am, watch_mark_pnl=bm,
                            v4_r=a['r'] if a else None, watch_r=b['r'] if b else None))
                contributions[category] = sum(deltas)
            residuals = {}
            for n in ('v4',name):
                residuals[n] = (annual[n][year]['net']-sum(v[year] for v in marks[n].values()))/annual[n][year]['start']
            delta = annual[name][year]['return_']-annual['v4'][year]['return_']
            residual = residuals[name]-residuals['v4']
            if not math.isclose(sum(contributions.values())+residual, delta, abs_tol=1e-10):
                raise ValueError('annual four-class attribution does not close')
            ordered = sorted(rows,key=lambda r: -abs(r['delta']))
            attribution[year] = dict(delta=delta, classes=contributions, residuals=residuals,
                residual_delta=residual, top10=ordered[:10],
                remove_top1=delta-sum(r['delta'] for r in ordered[:1]),
                remove_top3=delta-sum(r['delta'] for r in ordered[:3]), rows=rows)
        retry = {}
        nearest = defaultdict(list)
        for night, names in snapshot['picks'].items():
            for code in names:
                nearest[code].append(int(night))
        di = {str(day): d for d, day in enumerate(p['days'])}
        retry_rows = []
        for t in account['trades']:
            if t['kind'] != 'ie47_close_retry':
                continue
            nights = [d for d in nearest[t['code']] if d < di[t['entry']]]
            age = di[t['entry']]-max(nights) if nights else None
            retry_rows.append(dict(code=t['code'],entry=t['entry'],r=t['r'],ret_invested=t['ret_invested'],
                pnl=t['pnl'],days=t['days'],why=t['why'],age=age,
                added=key(t) not in {key(a) for a in base['trades']}))
        for year in C.YEARS:
            selected = [t for t in account['trades'] if year == 'all' or t['entry'].startswith(year)]
            retried = [t for t in selected if t['kind'] == 'ie47_close_retry']
            retry[year] = dict(retry=trade_stats(retried),
                native=trade_stats([t for t in selected if t['kind'] == 'ie47_close_pdh']),
                ages={label: trade_stats([t for t in retried if lower <= di[t['entry']]-max(
                    d for d in nearest[t['code']] if d < di[t['entry']]) <= upper])
                    for label,lower,upper in (('1-5_outside',1,5),('6-10',6,10),('11-20',11,20),('21+',21,10000))})
        largest = sorted(base['trades'],key=lambda t: -marks['v4'][key(t)]['2024'])[:5]
        lookup = {key(t):t for t in account['trades']}
        big_winners = []
        for t in largest:
            matched = lookup.get(key(t))
            attempts = [a for a in account['attempts'] if a['day'] == t['entry'] and a['code'] == t['code']]
            big_winners.append(dict(v4=sizing_detail(p,t,base,rules,scale),
                watch=sizing_detail(p,matched,account,rules,scale),
                v4_2024_mark_pnl=marks['v4'][key(t)]['2024'], attempts=attempts,
                other_entries=[dict(entry=a['entry'],kind=a['kind'],exit=a['exit'],why=a['why'],r=a['r'],pnl=a['pnl'])
                               for a in account['trades'] if a['code'] == t['code'] and a['entry'].startswith('2024')]))
        output[name] = dict(cohorts=cohort, attribution=attribution, retry=retry,retry_rows=retry_rows,
            pressure={year: pressure(base,account,year) for year in ('2024','2025')}, big_winners=big_winners)
    result = dict(task='read-only saved-account diagnosis; no strategy round or score',
        interval=['2024-01-01','2025-12-31'], reference_verified=True, annual=annual, comparisons=output,
        layers={name: layers(p,overview,account) for name,account in accounts.items()},
        resources_before=before, resources_after=C.resources(),
        sources=C.provenance([*ACCOUNTS.values(), ROUND/'risk-audit.json',ROUND/'result.json',ROUND/'plan.json',
            ROUND/'inputs/selection-inputs.json',C.FLOW/'rounds/R003/work/selection-S1.json',
            C.FLOW/'overview-account-v5.json',*[C.PANEL/(n+'.npy') for n in ('days','codes','open','high','low','close','turnover')],
            C.ROOT/'studies/trader_replication/funnel.py',C.ROOT/'studies/trader_replication/rflow/scoring.py',
            C.ROOT/'studies/trader_replication/shorts.py',C.ROOT/'studies/martin_luk/rflow_shorts.py',
            C.ROOT/'studies/martin_luk/rflow_evaluator.py',C.ROOT/'studies/martin_luk/wf05_engine.py',
            C.ROOT/'studies/martin_luk/ie47_e1.py',C.HERE/'m3_slow_legs.py',
            C.ROOT/'studies/martin_luk/tests/test_prework_20261113.py',
            C.HERE/'common.py',C.HERE/'p1_r004_watch.py']))
    C.write('p1',result)
    print('R004 reference verified; annual differences', {n:output[n]['attribution']['2024']['delta'] for n in output}, flush=True)


def render(result):
    lines = ['## 1. R004 持续观察的收益差在哪一层', '',
        '对照从 R004 plan.compare=v4、result.reference 和 risk-audit 的账户指纹定位到 '
        '`rounds/R003/work/selection-account-S1.json`。已核对 SHA256、完整逐笔成交和年度权益曲线。'
        'v4 的2024年收益为282.5606%，2025年为65.1623%，与 R004 报告一致。'
        '这里只读取 candidate 账户，没有运行账户引擎。输入指纹保存在 [p1.json](measure_20261113/out/p1.json)。', '',
        '### 1.1 按代码、入场日、方向逐笔对账', '',
        '配对键不含 kind。共有同结果要求成交时间、价格、数量、退出和结果字段完全相同；'
        '只要仓位或离场有差别就进共有不同结果。仅v4表示原交易缺失，是否直接被名额挡住另查尝试快照。'
        '本表按入场年归属整笔净盈亏，净盈亏除以各账户该年期初权益。JSON保留两年账户最初权益为1的原始金额。'
        '含佣金、空头借券费，end 笔保留原账末日估值与假设平仓费，不把它冒充已平仓。', '']
    for name, comparison in result['comparisons'].items():
        rows = []
        for year, groups in comparison['cohorts'].items():
            for category, group in groups.items():
                for field,label in (('v4','v4'),('watch',name)):
                    s = group[field]
                    rows.append([year,CLASSES[category],label,s['n'],
                                 C.fmt(s['pnl']/result['annual'][label][year]['start'],True),C.fmt(s['total_r']),
                                 C.fmt(s['win_rate'],True),C.fmt(s['mean_r'])])
        lines += C.table([name+' 入场年','类别','账户','笔数','净盈亏/该年期初权益','合计R','胜率','平均R'],rows)
    lines += ['R004 报告的“W1少64笔、多157笔”和“W2少59笔、多135笔”是2025年多头口径，核对一致。'
        '本表同时计入空头，2025年仅v4因此为66笔和61笔。2024年W1缺61笔原多头、新增187笔多头；'
        'W2缺64笔原多头、新增161笔多头。原报告的134笔、116笔再试成交也仅指2025年。', '',
        '### 1.2 年度收益差额必须按逐日市值拆', '',
        '上一表的入场年整笔盈亏不等于日历年收益。这里逐笔累加成交现金流和每日持仓市值变化，'
        '将跨年仓位在12月31日切开，分别除以各账户该年期初权益。'
        '四类再加账户层融资残差，严格回到报告收益差。2025年的两个分母不同，不能解释为固定同一资本的反事实。'
        '最大差额按绝对值排序并保留正负，移除1笔、3笔只是算术敏感度，不重放后续权益。', '']
    lines += C.table(['账户','年份','v4收益','观察版收益',*[CLASSES[k]+'差额pp' for k in CLASSES],
                      '融资残差差额pp','收益差额pp','移除最大1笔后pp','移除最大3笔后pp'],
        [[name,year,C.fmt(result['annual']['v4'][year]['return_'],True),
          C.fmt(result['annual'][name][year]['return_'],True),
          *[C.fmt(a['classes'][k]*100) for k in CLASSES],C.fmt(a['residual_delta']*100),
          C.fmt(a['delta']*100),C.fmt(a['remove_top1']*100),C.fmt(a['remove_top3']*100)]
         for name,c in result['comparisons'].items() for year,a in c['attribution'].items()])
    for name,c in result['comparisons'].items():
        lines += [f'{name}，2024年绝对差额最大的10笔。', '']
        lines += C.table(['代码','入场日','方向','类别','v4当年盈亏/初始权益','观察版当年盈亏/初始权益','差额pp'],
            [[r['code'],r['entry'],'多' if r['side'] > 0 else '空',CLASSES[r['category']],
              C.fmt(r['v4_mark_pnl'],True),C.fmt(r['watch_mark_pnl'],True),C.fmt(r['delta']*100)]
             for r in c['attribution']['2024']['top10']])
    held_notes = []
    for name,c in result['comparisons'].items():
        rgti = next(b for b in c['big_winners'] if b['v4']['code'] == 'US.RGTI')
        attempt = rgti['attempts'][0]
        retry = [h for h in attempt['held'] if h['kind'] == 'ie47_close_retry']
        held_notes.append(f"{name}当时{len(attempt['held'])}个持仓里{len(retry)}个再试仓为"+
                          '、'.join(h['code']+' '+h['entry'] for h in retry))
    lines += ['RGTI 2024-12-06 这笔在v4当年贡献159.46个百分点，到2025-01-08退出后整笔只剩82.67个百分点。'
        'W1、W2都没有这笔。2024-12-06的原生信号被max_open拦住。'+'；'.join(held_notes)+'。'
        'W1 同票随后12月10日、11日再试均止损，12月23日原生买入也以亏损结束。'
        '快照证明当时有再试仓占位，不证明删掉其中任意一笔就一定买得到RGTI。', '',
        'v4当年利润最大的5笔，以下核对入场权益基数、实际入场金额、权益占比与最终离场。'
        '权益和仓位直接用保存的risk_budget、E8风险缩放和成交重建。min(风险定仓额,30%权益,杠杆余量)'
        '与实际入场额逐笔一致；金额仍以最初权益为单位。', '']
    rows = []
    for name,c in result['comparisons'].items():
        for b in c['big_winners']:
            for field,label in (('v4','v4'),('watch',name)):
                t = b[field]
                rows.append([name,b['v4']['code'],b['v4']['entry'],label,
                    C.fmt(t.get('entry_equity')) if t else '缺失', C.fmt(t.get('entry_notional'),digits=4) if t else '缺失',
                    C.fmt(t.get('entry_fraction'),True) if t else '缺失',t['exit'] if t else '缺失',
                    t['why'] if t else b['attempts'][0]['reason'],t.get('limiting','未量') if t else '未入场'])
    lines += C.table(['比较','代码','入场日','账户','定仓权益','入场金额','入场占比','退出日','退出或拦截','最紧定仓项'],rows)
    lines += ['RKLB、APP、UAL在两个观察版都仍有，入场比例和离场日相同，金额缩小来自账户权益基数较低。'
        '这几笔首仓由风险项定仓，没有被杠杆余量截小。SMCI 2024-01-24的首仓没有变小，'
        '但W1、W2在1月29日被rotate换出，v4持有至3月19日；观察版1月30日再以retry买回。'
        '这说明共有交易中的差额还包含离场与重新入场路径。', '',
        '### 1.3 再试成交与原生点名成交', '',
        'R沿用原账户保存的r，包含原引擎加仓和退出的影响，不改为测量二的独立固定1R。'
        '投入盈亏比=盈利笔的平均ret_invested÷亏损笔平均ret_invested的绝对值。'
        '次日止损包括stop、gap_stop、close_stop等最终止损原因，分母为该行全部成交。'
        '年龄为入场交易日减去该票入场前最近一次IE47点名交易日。', '']
    rows = []
    labels = {'retry':'全部retry kind','native':'原生点名','1-5_outside':'1至5日，三档以外',
              '6-10':'6至10日','11-20':'11至20日','21+':'21日以上'}
    for name,c in result['comparisons'].items():
        for year, data in c['retry'].items():
            for label,s in [(k,data[k]) for k in ('retry','native')]+list(data['ages'].items()):
                rows.append([name,year,labels[label],s['n'],C.fmt(s['win_rate'],True),C.fmt(s['mean_r']),
                    C.fmt(s.get('payoff_invested')),C.fmt(s.get('ge5'),True),C.fmt(s.get('stop_d1'),True),s.get('end_count',0)])
    lines += C.table(['账户','入场年','类别或年龄','笔数','胜率','平均R','投入盈亏比','≥5R','次日止损','end估值笔数'],rows)
    lines += ['逐笔R与年龄保存在p1.json的retry_rows。retry kind表示额外观察通道，不能自动解释为'
        '“刚止损后再次买入”，也不能解释为“点名第6天以后”。'
        'W1共有95笔、W2共有83笔在最近点名后1至5日内，已单列，不塞进任务书的三个年龄档。', '',
        '### 1.4 原生信号被挡与再试仓占位', '',
        '只计ie47_close_pdh，按原始reason分组。占位笔数是每个被挡尝试的held快照相加，'
        '同一持仓在不同尝试中会重复出现。v4有成交的原生信号按代码、日期去重后加总完整交易R。'
        'max_open先命中可能遮住其他原因，所以risk_or_gross为0不等于杠杆从未影响账户。', '']
    lines += C.table(['账户','年','reason','v4次数','观察版次数','增量','其中有再试仓次数',
                      '占位快照笔次','其中再试笔次','v4成交数','这些成交合计R'],
        [[name,year,reason,s['v4'],s['watch'],s['extra'],s['with_retry'],s['held_snapshots'],
          s['retry_held_snapshots'],s['v4_filled'],C.fmt(s['v4_total_r'])]
         for name,c in result['comparisons'].items() for year,pressure_rows in c['pressure'].items()
         for reason,s in pressure_rows.items()])
    lines += ['W1在2024年max_open多50次，2025年多56次；daily_long反而少16次和12次。'
        '不能把新增retry尝试自身的daily_long拦截混进原生信号增量。'
        '全部被挡日期、占位再试仓和v4逐笔R保存在pressure.details。', '',
        '### 1.5 同一28段的逐层表', '',
        '信号层读账户中的全部多头尝试，含被拒绝信号；成交层读实际多头首笔入场。'
        '前两层都只在段起日至峰值之间检查，按该日收盘到峰值的剩余对数涨幅至少半段判断。'
        '第三层还要求成交及时且段内最大收盘仓位达到10%。'
        '第四层直接调用funnel.effective_coverage(min_weight=.10, full_capture=.5)的capture≥.5，'
        '这正是现行计分v4由rflow_evaluator调用的实现；本次没有调用计分函数。'
        '旧账户有完整executions和curve，28段全部可计算。', '']
    lines += C.table(['账户','段起年','及时出信号','及时成交','且最大仓位≥10%','实际吃到≥半段'],
        [[name,year,*[s[k] for k in ('signal','filled','weight10','captured')]]
         for name,l in result['layers'].items() for year,s in l['yearly'].items()])
    focus = {'US.SMR:2025-01-02','US.TEM:2025-01-02','US.SOFI:2024-11-05','US.FUTU:2025-07-07',
             'US.COIN:2024-02-07','US.SOUN:2024-11-21','US.SMCI:2024-01-05','US.OKLO:2025-05-01','US.IONQ:2025-05-08'}
    for special in (True,False):
        lines += ['SMR、TEM及指定另外7段。' if special else '其余19段。', '',
                  '每格依次为及时信号、及时成交、仓位层、实际吃到，1为是、0为否；随后是段内最大仓位和有效capture。', '']
        rows = []
        for i,r in enumerate(result['layers']['v4']['rows']):
            if (':'.join(r['key'].split(':')[:2]) in focus) != special:
                continue
            cells = []
            for name in ('v4','W1','W2'):
                s = result['layers'][name]['rows'][i]
                cells.append(' / '.join(str(int(s[k])) for k in ('signal','filled','weight10','captured'))+
                             f"；{C.fmt(s['max_weight'],True)}；{C.fmt(s['capture_raw'],True)}")
            rows.append([r['key'],*cells])
        lines += C.table(['段','v4','W1','W2'],rows)
    lines += ['W1、W2没有给SMR或TEM补上段内及时信号。及时信号总数只从11增到12，'
        '有效吃到从4段变成3段、2段。这与旧报告按峰前是否持有记6/9、8/19的口径不同。'
        '这里只陈述当时账户的交易与持有路径，不据此提出修法。', '']
    return lines


def verify():
    """Replay existing measurements into a temporary directory, preserving tracked results."""
    import gc
    import hashlib
    import json
    import re
    import subprocess
    import tempfile
    from . import m1_trial_cost, m2_theme, m3_slow_legs

    saved = C.read(C.OUT/'p1.json')
    tests = {}
    for label, path in (('prework_and_measure',Path('/tmp/prework_20261113-unit.log')),
                        ('custody',Path('/tmp/prework_20261113-custody.log'))):
        log = path.read_text()
        count = re.search(r'Ran (\d+) tests? in ',log)
        if not count or not re.search(r'^OK(?: \(.*\))?$',log,re.M) or 'FAILED (' in log:
            raise ValueError('required unittest did not pass: '+str(path))
        tests[label] = dict(tests=int(count[1]),ok=True,log_sha256=C.sha(path))
    originals = {name: json.loads(subprocess.check_output(
        ['git','show','HEAD:'+str((C.OUT/(name+'.json')).relative_to(C.ROOT))],cwd=C.ROOT))
        for name in ('m1','m2','m3')}
    original_hashes = {name:C.sha(C.OUT/(name+'.json')) for name in originals}
    original_streams = {name:(C.OUT/(name+'.json')).open('rb') for name in originals}
    previous = C.OUT
    replay = {}
    with tempfile.TemporaryDirectory(prefix='martin-prework-') as temporary:
        C.OUT = Path(temporary)
        for name,module in (('m1',m1_trial_cost),('m2',m2_theme),('m3',m3_slow_legs)):
            print('replay',name,flush=True)
            module.run()
            actual = C.read(C.OUT/(name+'.json'))
            expected = originals[name]
            fields = [k for k in expected if k not in ('resources_before','resources_after')]
            if set(actual) != set(expected) or any(actual[k] != expected[k] for k in fields):
                raise ValueError('committed measurement statistics changed: '+name)
            replay[name] = dict(statistics_identical=True,compared_top_level_fields=fields,
                resources=actual['resources_after'])
            del actual
            gc.collect()
        C.OUT = previous
        # Open descriptors predate the old scripts' stricter input allowlists.
        if any(hashlib.file_digest(original_streams[name],'sha256').hexdigest() != digest
               for name,digest in original_hashes.items()):
            raise ValueError('existing measurement output was modified')
        for stream in original_streams.values():
            stream.close()
        saved['verification'] = dict(tests=tests,replays=replay,old_output_sha256=original_hashes)
        C.write('p1',saved)
    print('required tests and all three committed measurements verified',flush=True)


def report():
    from . import p2_scans
    guard()
    a, b = C.read(C.OUT/'p1.json'), C.read(C.OUT/'p2.json')
    verification = a['verification']
    lines = ['# Martin 下一轮开轮前的两项只读工作（2026-11-13）', '',
        '## 0. 两件事的白话结论', '',
        'R004的2024年收益下降主要落在原生好单缺失。W1比v4少198.54个百分点，'
        '仅v4有的交易解释162.34个百分点，其中RGTI 2024-12-06一笔解释159.46个百分点。'
        '共有交易的仓位和离场变化再减少37.54个百分点，新增交易按当年市值反而合计增加1.19个百分点。'
        'W2相应少173.06个百分点。直接证据见1.2的四类归因、RGTI拦截快照和前5大盈利笔核对。'
        '这次主要不是再试单自身净亏，而是再试持仓进入账户后，原生机会、定仓权益与离场路径发生变化。', '',
        '另两个扫描的日K直译只能补到部分及时信号。P1、P5、G10、G5V各覆盖6、9、3、9段，'
        '与IE47合并后为13、14、13、15段。四个定义均未及时点到快组4段和慢组UPST、CRCL、PL、RIVN。'
        'X9下两年平均每笔分别约0.05R、0.11R、−0.13R、0.17R，去掉最好的1%后全部为负。'
        '这些是相同28段上的时点上限和逐笔加总，没有给新规则或转正判定。', '']
    lines += render(a)+p2_scans.render(b)
    lines += ['## 3. 保留意见', '',
        '- 同一批28段已被反复查看，覆盖数字偏乐观，不能解释为未见样本的效果。',
        '- 逐笔加总不是账户回测；独立试仓的盈亏没有名额、资金、复利或多通道冲突约束。',
        '- R004的对照是当时完整版本v4，现行是v5，组件不同；结论只说明当时那个版本。'
        '“计分v4”是另一概念，本次只复用其有效覆盖实现，没有计算匹配度分。',
        '- 日K信号假设按信号日收盘成交。整日成交额和收盘均线在收盘时才确定，实盘下单有时间与滑点差。'
        '试仓止损从次日检查，触及按min(开盘价,止损价)成交；止损优先于同日均线离场。'
        '无法还原盘中路径、排队、停牌或流动性，测量二没有手续费。',
        '- 原账户使用自己的止损、加仓、费用和日K执行假设，其记录R不能与独立试仓R作同一风险单位解释。'
        '原账户某笔的最终R也不等于当日让出一个名额的增量收益。',
        '- 年度归因按保存的权益路径闭合，不是删掉某交易后重跑。移除最大1笔、3笔保留其余路径不变。'
        '2025年收益差还受到2024年末两个权益分母不同的影响。',
        '- 年末独立试仓按2025-12-31收盘估值，MFE窗口未满有右删失。段内信号相互相关，不能当独立样本。', '',
        '## 4. 定义偏差与任务书错误', '',
        '1. R004报告的少64笔、多157笔，以及再试134笔都是2025年口径，并非两年合计。'
        '本次按代码、入场日、方向配对，另保留空头，已在1.1解释总笔数差异。',
        '2. R004额外通道kind不是严格的止损后再试，也不是“5日观察结束后才触发”。'
        '原生entry_book在第一次突破时就消耗该次观察，即使随后被账户拒绝；persistent_book对后续突破仍继续给信号。'
        'W1有95笔、W2有83笔距最近点名仅1至5日，不符合任务书三档的下界，已单列且没有改信号。',
        '3. 年度收益与入场年整笔盈亏口径不同。RGTI跨年是最大差异。'
        '账户curve在末日假设平仓前记录，end交易pnl却扣了假设退出费；年度市值归因不扣这项费，'
        '每笔核账时单独加回，原交易表仍保留原值。Z15借券费由short_rules补为年化3%，已按每日前收市值计入。',
        '4. “只算每段第一个信号日”可能指扫描自身首信号，上次M2实际固定在宽池首个及时信号日。'
        '本次同时列自身首信号及时与宽池首日命中，前者回答字面问题，后者保持14段、首日5段的可比性。'
        '没有增加扫描定义或参数。',
        '5. P5按每次每夜点名独立计时，不因再次点名延后旧观察的截止；同票同日合并。'
        '观察期间即使跌出宽名单，也维持原5日观察。并列按代码，未添加冷却、去重周期间隔或排名优化。',
        '6. G10、G5V只能观察开盘缺口和整日成交额，不能证明盘前成交量。'
        'G10按任务书不另加放量条件。信号当日收盘前仍不知道最终成交额和收盘阳线是否成立。',
        '7. “点名层卡住16段”是沿用分组，不代表16段全部没有及时信号。'
        '闪电组的QUBT已有IE47及时信号并吃到，TEM则是原触发层问题。新增并集逐段列明，没有将这两者改归组。',
        '8. 新P1/P2只读取指定选择期面板和2024至2025账户。按任务书重跑旧M2时，'
        '旧代码仍读取industry.json的2026年10月静态行业映射，只用于复现已提交结果，不进入新扫描。'
        '旧M3只流式核对IE47文件的选择期前缀。没有读取2026行情、账户或段表，没有联网或连接OpenD。', '',
        '## 5. 验证与复现', '',
        '只新增本任务两个脚本、一个测试文件、p1.json、p2.json和本报告。'
        '原账户、硬链接面板、既有报告与m1/m2/m3输出均未改写。旧脚本的OUT仅在该验证进程内指向临时目录。', '']
    lines += C.table(['检查','数量或字段','结果'],
        [[label,s['tests'],'通过'] for label,s in verification['tests'].items()]+
        [[name,'除resources_before/resources_after外全部字段','与HEAD已提交结果完全一致']
         for name in verification['replays']])
    lines += C.table(['进程','线程数','峰值RSS MiB'],
        [[name,data['resources_after']['threads'],C.fmt(data['resources_after']['peak_rss_mib'])] for name,data in (('P1',a),('P2',b))]+
        [[name,s['resources']['threads'],C.fmt(s['resources']['peak_rss_mib'])] for name,s in verification['replays'].items()])
    lines += ['Python为`/opt/opend-us-options/.venv/bin/python`。面板用mmap_mode="r"只读打开，'
        '特征按32个标的分块，扫描按日期，逐笔账户按交易处理。运行单进程单线程，峰值RSS均低于900 MiB。'
        '输入摘要、逐笔归因、逐段日期及资源记录见两个结果JSON，单文件均小于5MB。', '',
        '在仓库根目录顺序运行。--verify读取前两条测试的日志并在同一进程依次重跑原三个脚本，'
        '将统计字段逐项对照HEAD；不执行旧脚本的--report。', '', '```bash',
        'export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.p1_r004_watch',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.p2_scans',
        '/opt/opend-us-options/.venv/bin/python -m unittest studies.martin_luk.tests.test_prework_20261113 studies.martin_luk.tests.test_measure_20261113 > /tmp/prework_20261113-unit.log 2>&1',
        '/opt/opend-us-options/.venv/bin/python -m unittest discover -s custody/tests > /tmp/prework_20261113-custody.log 2>&1',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.p1_r004_watch --verify',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.p1_r004_watch --report',
        '```', '']
    REPORT.write_text('\n'.join(lines),encoding='utf-8')
    print(REPORT,flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--verify']:
        verify()
    elif sys.argv[1:] == ['--report']:
        report()
    elif not sys.argv[1:]:
        run()
    else:
        raise SystemExit('usage: p1_r004_watch [--verify|--report]')
