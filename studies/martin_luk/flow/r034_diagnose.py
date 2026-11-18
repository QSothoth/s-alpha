"""Selection-only oracle execution diagnosis; never supplies strategy selections."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import argparse
import csv
import math
import mmap
from pathlib import Path
import resource
import sys

import numpy as np

from studies.martin_luk.flow import r033_diagnose as D
from studies.martin_luk.flow.r033_render import table

R, FLOW = D.R, D.FLOW
OUT = FLOW / 'rounds/R034_DIAG'
STOPS = {'stop', 'gap_stop', 'close_stop'}


def setup(etf=False):
    OUT.mkdir(exist_ok=True)
    (OUT / 'work').mkdir(exist_ok=True)
    directory, snap = D.Q.D.inputs()
    D.OUT = OUT
    if etf:
        from studies.martin_luk.flow import r031_diagnose
        r031_diagnose.OUT = OUT
        r031_diagnose.guard(directory)
    else:
        D.guard(directory)
    pins = R.P.read(FLOW / 'rounds/R028/verification.json')['frozen_inputs']
    for name, digest in pins.items():
        assert R.B.sha(directory / name) == digest, name
    return snap, R.profile.load(FLOW, selection_only=True), pins


def configuration(snap, cfg, label, lev):
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    change = R.P.read(FLOW / 'rounds/R029/plan.json')['candidates']['H4'] if label == 'H4' else {}
    return R.capital.candidate_rules(R.E.configured_rules(base, change), cfg['capital'], lev)


def native_book(A, snap, rules, label):
    selected = (R.P.read(FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
                if label == 'H4' else snap['picks'])
    picks = {snap['calendar'][int(k)]: v for k, v in selected.items()}
    if label == 'H4':
        book, meta = D.L.entry_book(A, picks, rules)
    else:
        book, _, rules, meta = R.wf02_joint.build(A, picks, rules)
        book = R.E.watch_book(A, book, picks, snap.get('merge_watch_retry'))
        book, traces = R.E.rflow_daily.entry_overlays(A, book, snap.get('merge_entry_overlay', {}), snap)
        if 'entry-extension' in traces:
            A['_entry_rank'] = traces['entry-extension']
    A['_focus_picks'] = picks
    if snap.get('short_mode'):
        book, rules = R.rflow_shorts.build(A, snap['panel'], book, rules, snap['short_mode'],
                                          max_daily=snap.get('short_daily_limit', 1))
    return book, meta, rules


def oracle_book(A, snap, book, meta, mode):
    """O5 filter, optionally replace first entry with specified diagnostic close."""
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    windows = {(d, ci[g['code']]) for g in snap['legs'] for d in range(g['first'], g['peak'] + 1)}
    chosen = [[e for e in row if (d, e[1]) in windows] for d, row in enumerate(book)]
    if mode == 'O5':
        return chosen, deepcopy(meta)
    result = [[] for _ in book]
    metadata = deepcopy(meta)
    for g in snap['legs']:
        j, first, peak = ci[g['code']], g['first'], g['peak']
        gain = math.log(float(A['close'][peak, j]) / float(A['close'][first - 1, j]))
        if math.log(float(A['close'][peak, j]) / float(A['close'][first, j])) / gain < .5:
            continue
        if mode == 'a':
            start = first
            day = str(A['days'][start])
            forced, _ = D.L.entry_book(A, {day: [g['code']]})
            if not forced[start]:
                # Diagnostic injection only: an IPO without ADR still has today's low.
                fill, low = float(A['close'][start,j]), float(A['low'][start,j])
                assert math.isfinite(fill+low) and 0 < low <= fill
                width = min(.05, max(.01, (fill-low)/fill))
                forced[start] = [((0,start,g['code']),j,1,fill,fill*(1-width),
                                  'ie47_close_pdh',None,None,.30)]
            result[start].extend(((0,e[0]),*e[1:]) if snap.get('short_mode') else e for e in forced[start])
            metadata[g['code'], day] = dict(origin=day, observed=day, attempt=1)
        else:
            start = next((d for d in range(first, peak + 1)
                          if any(e[1] == j and e[2] > 0 for e in chosen[d])
                          and math.log(float(A['close'][peak, j]) / float(A['close'][d, j])) / gain >= .5), None)
            if start is None:
                continue
        for d in range(start if mode == 'b' else start + 1, peak + 1):
            result[d].extend(e for e in chosen[d] if e[1] == j)
    for row in result:
        row.sort(key=lambda e: e[0])
    return result, metadata


class Observer:
    """Observe every proof call, including failed prerequisites and exhausted count."""
    def __init__(self, A):
        self.A, self.pending, self.rows = A, {}, []

    def __call__(self, frame, event, arg):
        if frame.f_code.co_filename != R.wf05_engine.simulate.__code__.co_filename or frame.f_code.co_name != 'try_proof':
            return
        v = frame.f_locals
        q, d, rules = v['q'], v['d'], v['rules']
        if event == 'call':
            self.pending[id(frame)] = dict(day=str(self.A['days'][d]), code=str(self.A['codes'][q.j]),
                entry=str(self.A['days'][q.d0]), size=q.size, k2=q.k2_size, cash=q.cash,
                stop=q.stop, confirmed=q.confirmed, later_adds=q.proof_adds, adds=q.adds)
        elif event == 'return':
            row = self.pending.pop(id(frame))
            price = float(self.A['close'][d, q.j])
            row.update(price=price, status=v.get('status', 'prerequisite'),
                shares=float(max(0., v.get('shares', 0.))), stop_after=q.stop)
            if 'eq' in v:
                eq = float(v['eq'])
                desired = (rules.proof_target_mult or 2) * row['k2'] - row['size'] if not row['confirmed'] else row['k2']
                single = (q.management.max_position * eq - row['size'] * price) / (price * (1 + q.management.max_position * rules.buy_cost))
                gross = (v['add_gross'] * eq - v['gross'](d) + (q.size-row['size']) * price) / (price * (1+v['add_gross']*rules.buy_cost))
                cap = min(desired, single, gross)
                row.update(equity=eq, desired=desired, single_cap=single, gross_cap=gross,
                    risk_budget=q.risk_budget, weight_before=row['size']*price/eq,
                    weight_after=q.size*price/(eq-(q.size-row['size'])*price*rules.buy_cost),
                    binding=[k for k, x in [('target', desired), ('single_30pct', single), ('total_gross', gross)]
                             if math.isclose(x, cap, rel_tol=1e-8, abs_tol=1e-10)])
                if row['shares'] < cap - 1e-10:
                    row['binding'].append('trade_risk_budget')
            elif row['confirmed'] and row['later_adds'] >= rules.proof_add_max:
                row['binding'] = ['add_count']
            else:
                row['binding'] = ['entry_day' if d == q.d0 else 'confirmation_or_add_signal']
            self.rows.append(row)


def segments(A, snap, account, rules):
    layers = R.layers.measure(A, account, snap['legs'])
    unweighted = {r['key']:r['capture'] for r in R.E.funnel.effective_coverage(
        A,account,snap['legs'],min_weight=1e-12)}
    no_trim=deepcopy(account)
    for trade in no_trim['trades']:
        if trade['side']<0:
            continue
        held=0.
        events=[]
        for e in trade['executions']:
            if e['action']=='trim':
                continue
            if e['action'] in ('entry','add'):
                held+=e['shares']
            elif e['time']==trade['exit'] and e['action'] in (trade['why'],'end'):
                e['shares']=held
                held=0.
            else:
                held-=e['shares']
            events.append(e)
        trade['executions']=events
    without_trim={r['key']:r['capture'] for r in R.E.funnel.effective_coverage(A,no_trim,snap['legs'])}
    output = []
    for g, row in zip(snap['legs'], layers['segments']):
        assert g['key'] == row['key']
        first, peak = str(A['days'][g['first']]), str(A['days'][g['peak']])
        trades = [t for t in account['trades'] if t['side'] > 0 and t['code'] == g['code']
                  and t['entry'] <= peak and t['exit'] >= first]
        details, net_r = [], 0.
        for t in trades:
            parts = D.Q.D.trade_parts(A, t, asdict(rules), snap['legs'])
            unit = t['executions'][0]['shares'] * abs(t['fill']-t['stop'])
            value = parts.get(g['key'], 0.) / unit
            net_r += value
            details.append(dict(entry=t['entry'], exit=t['exit'], why=t['why'], r=t['r'], segment_r=value,
                exits=[e for e in t['executions'] if first <= e['time'] < peak and e['action'] not in ('entry', 'add', 'end')],
                adds=sum(e['action'] == 'add' and first <= e['time'] <= peak for e in t['executions'])))
        stops = [t for t in details if t['why'] in STOPS and t['exit'] < peak]
        rebought = [t for t in details if any(s['exit'] <= t['entry'] and s['entry'] < t['entry'] for s in stops)]
        flags = []
        if not row['passed']['capture'] and row['passed']['daily']:
            if stops and not rebought:
                flags.append('首仓后止损未再买')
            if rebought:
                j = list(map(str, A['codes'])).index(g['code'])
                gain = math.log(float(A['close'][g['peak'],j])/float(A['close'][g['first']-1,j]))
                di = {str(d): i for i,d in enumerate(A['days'])}
                if all(math.log(float(A['close'][g['peak'],j])/float(A['close'][di[t['entry']],j]))/gain < .5 for t in rebought):
                    flags.append('再买太晚')
            actions = sorted({t['why'] for t in details if t['exit']<peak and t['why'] not in STOPS})
            trimmed = any(e['action']=='trim' for t in details for e in t['exits'])
            if without_trim[g['key']] >= .5 and trimmed:
                actions.append('分批后有效仓位不足')
            if actions:
                flags.append('持有中提前卖:' + ','.join(actions))
            if row['max_weight'] < .1:
                flags.append('仓位太小')
            if not row['passed']['fill']:
                flags.append('入场本身已晚' if trades else '未成交或无及时信号')
            if not flags:
                flags.append('仓位达标太晚' if unweighted[g['key']]>=.5 else '止损反复洗出/持有缺口')
            if row['max_weight']<.1 and trades:
                flags.remove('仓位太小')
                flags.insert(0,'仓位太小')
        j = list(map(str, A['codes'])).index(g['code'])
        gain = math.log(float(A['close'][g['peak'],j])/float(A['close'][g['first']-1,j]))
        output.append(dict(**row, segment_r=net_r, stop_count=len(stops), rebuy_count=len(rebought),
            trades=details, attribution=flags, primary=flags[0] if flags else None,
            capture_ignoring_weight=unweighted[g['key']],
            capture_without_trims_fixed_curve=without_trim[g['key']],
            lost_log_gain=gain*(1-row['capture']), lost_gain=math.expm1(gain*(1-row['capture']))))
    return output


def replay(label, lev, mode):
    snap, cfg, pins = setup()
    A = R.E.market(snap)
    rules = configuration(snap, cfg, label, lev)
    book, meta, rules = native_book(A, snap, rules, label)
    if mode == 'native':
        expected = D.load(label, lev)['account']
    else:
        book, meta = oracle_book(A, snap, book, meta, mode)
    observer = Observer(A)
    sys.setprofile(observer)
    try:
        account, track = R.E.simulate(A, book, rules, meta, snap['end'])
    finally:
        sys.setprofile(None)
    if mode == 'native':
        assert not list(D.Q.differences(expected, account))
    rows = segments(A, snap, account, rules)
    if label == 'v5' and lev == 'L2.8' and mode == 'O5':
        old = R.P.read(FLOW / 'rounds/R020_DIAGNOSE_V4/results.json')['results']['O5']
        measured, _ = R.E.measured_record(A, snap, A['_focus_picks'], rules, book, account, snap['legs'], cfg)
        assert not list(D.Q.differences(old['record']['annual'], measured['annual']))
        assert sum(r['passed']['capture'] for r in rows) == 8
    R.write(OUT / f'work/{label}-{lev}-{mode}.json', dict(account=account, track=track,
        segments=rows, adds=observer.rows, rules=asdict(rules), frozen_inputs=pins,
        native_matches=mode == 'native', o5_matches=label == 'v5' and lev == 'L2.8' and mode == 'O5',
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    print(label, lev, mode, 'capture', sum(r['passed']['capture'] for r in rows), flush=True)


def supply():
    snap, _, pins = setup(etf=True)
    cube = np.load(D.FEATURES, mmap_mode='r')
    plan = R.P.read(FLOW / 'rounds/R033/plan.json')
    models = plan['preference_likelihood']['crossfit']
    targets = R.P.read(R.P.OUT / 'result.json')['target_buys']
    ci = {c:j for j,c in enumerate(snap['codes'])} if 'codes' in snap else None
    A = R.E.market(snap)
    ci = {str(c):j for j,c in enumerate(A['codes'])}
    di = {d:i for i,d in enumerate(snap['calendar'])}
    etf_rows={}
    with R.P.ETF.open(newline='') as stream:
        for r in csv.DictReader(stream):
            if r['time_key'][:10]>snap['end']:
                break
            etf_rows[r['time_key'][:10]]=r
    arrays={k:np.array([float(etf_rows[d][f]) if d in etf_rows else np.nan for d in snap['calendar']])
        for k,f in (('o','open'),('h','high'),('l','low'),('c','close'),('v','volume'),('t','turnover'))}
    arrays.update(raw_c=np.full(len(di),np.nan),days=snap['calendar'])
    etf=R.P.stock_features(arrays,np.asarray(snap['qqq']))
    previous=R.P.read(FLOW/'rounds/R031_LOOKALIKES/diagnosis.json')
    result = {}
    for year, modelset in models.items():
        train = '2025' if year == '2024' else '2024'
        model = modelset['10']
        values=[]
        for t in targets:
            if not t['day'].startswith(train):
                continue
            d=di[t['day']]
            if t['code'] in ci:
                score=float(D.L.score_rows(cube[d],cube[d-1],model)[ci[t['code']]])
            else:
                score=0.
                for c in model['dimensions']:
                    x=float(etf.get(c['name'],np.full(len(di),np.nan))[d+c['offset']])
                    if math.isfinite(x):
                        score+=math.log(c['ratio'][np.searchsorted(c['edges'],x,side='left')])
            values.append(score)
        threshold = float(np.quantile(values, .25))
        assert math.isclose(threshold,previous['score_thresholds'][year],abs_tol=1e-6)
        picked, counts = {}, []
        for d, day in enumerate(snap['calendar']):
            if not day.startswith(year):
                continue
            scores = D.L.score_rows(cube[d], cube[d-1], model)
            ids = np.flatnonzero((cube[d,:,D.L.FI['basic']]==1) & (scores >= threshold))
            picked[day] = {str(A['codes'][j]) for j in ids}
            counts.append(len(ids))
            cube._mmap.madvise(mmap.MADV_DONTNEED)
        hit = []
        for g in snap['legs']:
            if not g['first_date'].startswith(year):
                continue
            j = ci[g['code']]
            gain = math.log(float(A['close'][g['peak'],j])/float(A['close'][g['first']-1,j]))
            timely = [snap['calendar'][d] for d in range(g['first'],g['peak']+1)
                      if math.log(float(A['close'][g['peak'],j])/float(A['close'][d,j]))/gain >= .5
                      and g['code'] in picked.get(snap['calendar'][d], set())]
            hit.append(dict(key=g['key'], timely_day=min(timely, default=None)))
        result[year] = dict(train=train, training_n=len(values), training_p25=threshold,
            training_p50=float(np.median(values)), daily_n=len(counts),
            daily_quantiles=np.quantile(counts,[0,.25,.5,.75,.9,1]).tolist(),
            days_over5=sum(n>5 for n in counts), hits=hit,
            prior_measurement='R031_LOOKALIKES measured width at entry dates; no threshold account candidate in R028–R031')
    R.write(OUT / 'supply.json', dict(folds=result, frozen_inputs=pins))
    print({y:(r['training_p25'], r['daily_quantiles'], sum(bool(g['timely_day']) for g in r['hits'])) for y,r in result.items()})


def report():
    snap, cfg, pins = setup()
    A = R.E.market(snap)
    data, summary, winners, order_rows = {}, [], [], []
    for label in ('v5','H4'):
        for lev in ('L1','L2.8'):
            for mode in ('native','a','b'):
                name = f'{label}-{lev}-{mode}'
                saved = R.P.read(OUT / f'work/{name}.json')
                rows=segments(A,snap,saved['account'],R.wf05_engine.Rules(**saved['rules']))
                data[name] = rows
                summary.append(dict(name=name, capture=sum(r['passed']['capture'] for r in rows),
                    capture24=sum(r['passed']['capture'] for r in rows if r['year']=='2024'),
                    capture25=sum(r['passed']['capture'] for r in rows if r['year']=='2025'),
                    stops=sum(r['stop_count'] for r in rows), rebuys=sum(r['rebuy_count'] for r in rows),
                    rss=saved['peak_rss_mib']))
                if mode != 'native' or lev != 'L2.8':
                    continue
                ac = saved['account']
                di = {str(d):i for i,d in enumerate(A['days'])}
                ci = {str(c):j for j,c in enumerate(A['codes'])}
                eq = dict(zip(ac['curve']['days'],ac['curve']['equity']))
                for t in ac['trades']:
                    if t['side']<0:
                        continue
                    unit=t['executions'][0]['shares']*abs(t['fill']-t['stop'])
                    p=D.Q.D.trade_parts(A,t,saved['rules'],snap['legs'])
                    sr=sum(v for k,v in p.items() if k!='outside')/unit
                    if not ((label=='H4' and sr>=5) or (label=='v5' and t['code'] in ('US.OPEN','US.RGTI','US.SNDK','US.QBTS') and t['r']>=5)):
                        continue
                    events=defaultdict(list)
                    for e in t['executions']:
                        events[e['time']].append(e)
                    held=peak=0.
                    for d in range(di[t['entry']],di[t['exit']]+1):
                        day=str(A['days'][d])
                        for e in events[day]:
                            if e['action']!='end':
                                held+=e['shares']*(1 if e['action'] in ('entry','add') else -1)
                        if label=='v5' or any(g['code']==t['code'] and g['first']<=d<=g['peak'] for g in snap['legs']):
                            peak=max(peak,held*float(A['close'][d,ci[t['code']]])/eq[day])
                    orders=[r for r in saved['adds'] if r['code']==t['code'] and r['entry']==t['entry']]
                    for r in orders:
                        order_rows.append(dict(system=label,**r))
                    winners.append(dict(system=label,code=t['code'],entry=t['entry'],exit=t['exit'],
                        r=t['r'],segment_r=sr,peak_weight=peak,
                        successful_adds=sum(e['action']=='add' for e in t['executions']),
                        binding=dict(Counter(k for r in orders for k in r['binding'])),
                        executions=t['executions']))
    o5 = R.P.read(OUT/'work/v5-L2.8-O5.json')
    assert o5['o5_matches']
    supply_data=R.P.read(OUT/'supply.json')
    plan=R.P.read(FLOW/'rounds/R033/plan.json')
    results=R.P.read(FLOW/'rounds/R033/result.json')
    ablations={}
    base=configuration(snap,cfg,'v5','L2.8')
    for name,change in plan['candidates'].items():
        ac=R.P.read(FLOW/f'rounds/R033/work/selection-account-{name}.json')['candidate']
        ab=R.P.read(FLOW/f'rounds/R033/work/selection-account-{name}__ablation_2.json')['candidate']
        assert ac==ab
        c=deepcopy(change)
        c['trade'].pop('stop_sizing_1r')
        rules=R.E.configured_rules(base,c)
        assert rules.probe_hard_mult==1 and not rules.stop_sizing_1r
        selected=deepcopy(change)
        selected.pop('selection')
        ablations[name]=dict(stop_sizing_account_identical=True,hard_mult=rules.probe_hard_mult,
            selection_removed_effective_change=selected,
            selection_ablation_record=results['ablations'][name+'__ablation_1']['result']['record'])
    assert ablations['U']['selection_removed_effective_change']==ablations['M']['selection_removed_effective_change']
    main=data['H4-L2.8-a']
    classes=defaultdict(list)
    for r in main:
        if r['primary']:
            classes[r['primary']].append(r)
    lines=['# R034 第1段：他的票 + 我们的执行','',
        'H4直接喂买入日，L1/L2.8吃到13/15段；喂自身首个及时信号两档均9段。v5对应10/14与7/7，O5原口径复现8段。a+H4/L2.8的11个漏段主要是仓位太小或达标太晚7段，其余EMA/放量提前离场3段、再买太晚1段；恢复分批股数仍不能救回那4个晚达标段，不能将它们归罪于分批卖。', '',
        '本段只读诊断；冻结v4、IE47及历史结果不变。只使用2024–2025选择期，2026未读，无新数据、候选、G1或后台采集。完整账户保留于work，下面的diagnosis.json与TSV保存逐段和加仓可审查凭据。', '',
        '## 先知中间层与O5对账','',
        'O5严格复现R020原过滤、年度读数及8/28（2024为4/9、2025为4/19）。它只过滤已有信号，不注入他的买入日；因此8段不是准时喂票后的执行上限。a/b只保留26个日K可达段，但分母仍为冻结28段，AMC/GME记0；a直接喂买入日收盘，b喂各自首个及时信号、无及时信号不造订单，后续沿用该底座原段内订单，资金、名额、反馈、加仓与离场照旧，不在峰值强平。', '',
        'a的CRCL买入日不足20根，没有完整ADR，注入使用当日已知低点并夹到1%–5%止损宽度，其余25个可达段按原E6c。这个输入边界只属于喂票诊断，不能称为原策略可达信号。b允许首个较晚信号之后回落再变及时，故可能比旧逐层表的“第一笔”及时计数多。', '']
    table(lines,['系统/档/情景','吃到24/25/合计','段内止损次数','止损后再买次数'],
        [[r['name'],f"{r['capture24']}/9、{r['capture25']}/19、{r['capture']}/28",r['stops'],r['rebuys']] for r in summary])
    lines+=['','以下每段均列最大收盘仓位、段内净R、止损/再买；R各除该笔实际首仓风险后再求和，不等于账户等额收益。完整入场退出及各笔R见diagnosis.json。']
    for mode in ('a','b'):
        lines+=['',f'### 情景{mode}逐段','']
        table(lines,['段',*[f'{l}/{v}：capture；峰仓；段R；止损/再买' for l in ('v5','H4') for v in ('L1','L2.8')]],
            [[g['key'],*[f"{r['capture']:.3f}；{r['max_weight']:.1%}；{r['segment_r']:+.2f}；{r['stop_count']}/{r['rebuy_count']}"
                for l in ('v5','H4') for v in ('L1','L2.8')
                for r in data[f'{l}-{v}-{mode}'] if r['key']==g['key']]] for g in snap['legs']])
    lines+=['','## a+H4/L2.8逐段丢失归因','',
        '主类互斥；原始机制标记可重叠。峰仓不足10%优先归仓位，其余按止损未再买、再买晚、完整提前离场或分批路径分配。trail为EMA，trim为3R/5R分批，climax为高位放量，time为时间；stop/close_stop/gap_stop为止损。分批类额外核对：固定原账户权益、入场/加仓及最终退出，只恢复被trim卖出的股数后，capture能过0.5；这是路径敏感度，不是重新模拟账户。忽略10%门槛的捕获也另存，不能把仅出现过trim就判成分批造成。损失对数涨幅=G×(1−capture)，其指数还原为未吃到的段涨幅；不同段的百分比之和仅作描述，另列可相加的log总量。','']
    table(lines,['主类','段数','损失log总量','各段未吃到涨幅之和'],
        [[k,len(v),f"{sum(r['lost_log_gain'] for r in v):.3f}",f"{sum(r['lost_gain'] for r in v):.1%}"] for k,v in classes.items()])
    lines+=['','首仓止损未再买作为重叠机制有CRCL/PL两段，但两段峰仓均不足10%，主类归仓位；纯分批提前卖、时间退出、确认失败和首仓入场已晚作为主类均为0。仓位达标太晚指峰仓虽≥10%，忽略仓位门槛时捕获≥0.5、原门槛下未达，并非修改计分。','']
    table(lines,['未吃到段','主类/全部标记','capture','峰仓','止损后入场/退出规则','未吃到涨幅'],
        [[r['key'],' / '.join(r['attribution']),f"{r['capture']:.3f}",f"{r['max_weight']:.1%}",
          str([(t['entry'],t['exit'],t['why']) for t in r['trades']]),f"{r['lost_gain']:.1%}"] for r in main if r['primary']])
    lines+=['','## ≥5R赢家加仓约束','',
        'H4用实际段内净R≥5筛选，v5另列OPEN/RGTI/SNDK/QBTS所有整笔≥5R交易。峰仓为H4段内、v5整笔最大收盘仓位；30%是买入时上限，涨价后可超过。proof调用的完整逐日目标、各约束、未触发原因与成功股数见add-orders.tsv；次数耗尽、没有新确认/加仓信号都保留，不能只数成功订单。target是确认4×K2或后续1×K2目标本身；trade_risk_budget为整笔2×请求风险限制股数；总敞口与单票限制分开。','']
    table(lines,['系统','票/入场','段内R/整笔R','峰仓（对25–30%）','成功加仓数','各限制/未触发调用次数'],
        [[r['system'],r['code']+'/'+r['entry'],f"{r['segment_r']:+.2f}/{r['r']:+.2f}",f"{r['peak_weight']:.1%}",r['successful_adds'],str(r['binding'])] for r in winners])
    lines+=['','v5与H4的确认目标同为4×K2、后续1×K2、后续最多1次、30%上限及整笔2×请求风险预算；没有一套只给v5的大仓位权限。v5两倍宽度首仓但K2仍按1R参考股数，确认目标相对实际首仓更大；H4首仓已按1R，确认前后倍率不同。真实入场价、止损宽度、反馈/阶段风险、权益和止损约束导致各次可加股数不同；同票早买并保住加仓后的路径才使v5的集中赢家放大，不能把H4利润下降解释为总敞口不够。逐笔峰仓和约束以上表及原始订单为准。','',
        '## 入场供给与消融接线','',
        'R028–R031没有运行“总分≥拟合折本人P25替代固定K”的账户候选。R031_LOOKALIKES已测相同门槛（严格大于）在各组买入日的宽度：本人2024/25中位22/12，H4亏损组20/5；本段只补全年每日≥门槛分布与段命中，未重跑旧候选。阈值从训练年本人分数取得，P50同时保留；2024反向训练仅迁移诊断，均非样本外。','']
    table(lines,['应用年/训练年','本人n/P25/P50','每日min/P25/P50/P75/P90/max','>5日数/全年','及时段命中'],
        [[y+'/'+s['train'],f"{s['training_n']}/{s['training_p25']:.3f}/{s['training_p50']:.3f}",
          '/'.join(f'{x:g}' for x in s['daily_quantiles']),f"{s['days_over5']}/{s['daily_n']}",
          str(sum(bool(r['timely_day']) for r in s['hits']))] for y,s in supply_data['folds'].items()])
    lines+=['','门槛宽度由本人分布测得，固定K5没有该来源；门槛未必缩量，2024可能显著扩宽，不能预称其能降低1179笔多头。及时命中也不等于实际成交或吃到。','',
        'R033 U/M去selection.likelihood的实际配置完全相同：冻结v5原生选股/触发 + stop_sizing_1r=true + probe_hard_mult=1，即原生选股+H4执行，分数56.78、2024/25收益+260.47%/+124.66%；P/UP/UMP还保留winner_only_leverage，故不等于同一配置。', '',
        '五个stop_sizing_1r消融的完整账户均与原候选逐字段相同，非漏传开关：代码在probe_hard_mult>0且stop_sizing_1r=false时令width=max(width,risk×probe_hard_mult)，H4倍数已为1，width不变。该开关在倍数2时才可独立改变定仓；本轮把这个冗余叶从新候选显式变更中去掉，历史消融数字保留。','',
        '## 对账、复算与边界','',
        '原v5/H4×L1/L2.8四账户逐字段一致，O5年度完整记录及8段核对，21项冻结输入逐一校验。sys.setprofile仅观察调用与返回，不改订单；FIFO资本利润继续引用R033已核验批次。原始账户和观察器记录在work，汇总与源码指纹在diagnosis.json。密钥安装器遇到既有绝对hooksPath拒绝覆盖；已核对pre-commit/pre-push调用本checkout的secret_guard.py，沿用保护。', '',
        f"峰值RSS最高{max(r['rss'] for r in summary):.2f}MiB，所有运行限850MiB；未改计分、冻结输入或历史报告。a构造CRCL首单时首次因ADR缺失停止，补记上述因果fallback后重跑，无候选结果或指纹重开。", '',
        '复算：按PLAN_CN.md以单进程依次运行`python -m studies.martin_luk.flow.r034_diagnose replay --label v5|H4 --lev L1|L2.8 --mode native|a|b`，另跑v5/L2.8/O5、supply、report；必须使用项目虚拟环境与850MiB scope。第2段须在本诊断提交后预登记，不根据新账户收益改参数。','']
    keys=list(dict.fromkeys(k for r in order_rows for k in r))
    D.tsv('add-orders.tsv', [{k:r.get(k) for k in keys} for r in order_rows])
    R.write(OUT/'diagnosis.json',dict(summary=summary,segments=data,winners=winners,
        ablations=ablations,supply=supply_data,classes={k:dict(n=len(v),lost_log=sum(r['lost_log_gain'] for r in v)) for k,v in classes.items()},
        checks=dict(o5_8_and_annual_match=True,native_four_accounts_match=True,frozen_inputs=pins,
                    source_sha256=R.B.sha(__file__),engine_sha256=R.B.sha(R.wf05_engine.simulate.__code__.co_filename),holdout_used=False)))
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(lines))
    print('R034 diagnostic rendered', {k:len(v) for k,v in classes.items()}, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('replay','supply','report'))
    parser.add_argument('--label', choices=('v5','H4'))
    parser.add_argument('--lev', choices=('L1','L2.8'))
    parser.add_argument('--mode', choices=('native','O5','a','b'))
    args = parser.parse_args()
    if args.action == 'report':
        report()
    elif args.action == 'supply':
        supply()
    else:
        replay(args.label, args.lev, args.mode)
