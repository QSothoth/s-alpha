"""R035 read-only source accounting and execution residual diagnosis."""
from collections import Counter, defaultdict
from dataclasses import asdict
import math
import resource
import sys

from studies.martin_luk.flow import r034_diagnose as D
from studies.martin_luk.flow.r033_render import table

R, FLOW = D.R, D.FLOW
OUT = FLOW / 'rounds/R035_DIAG'
LEVS = ('L1', 'L2', 'L2.8')
SOURCES = ('native', 'likelihood', 'both', 'short')


def segments(A, snap, ac, rules):
    rows = D.segments(A, snap, ac, rules)
    for row in rows:
        _, first, peak = row['key'].split(':')
        stops = [t for t in ac['trades'] if t['code'] == row['key'].split(':')[0] and t['side'] > 0
                 and t['why'] in D.STOPS and first <= t['exit'] <= peak]
        row['stop_count'] = len(stops)
        row['pre_peak_stop_count'] = sum(t['exit'] < peak for t in stops)
    return rows


def source_maps(A, snap, cfg):
    native, _, _ = D.native_book(A, snap, D.configuration(snap, cfg, 'v5', 'L2.8'), 'v5')
    likelihood, _, _ = D.native_book(A, snap, D.configuration(snap, cfg, 'H4', 'L2.8'), 'H4')
    return tuple({(str(A['days'][d]), str(A['codes'][e[1]]))
                  for d, row in enumerate(book) for e in row if e[2] > 0}
                 for book in (native, likelihood))


def source(trade, maps):
    if trade['side'] < 0:
        return 'short'
    key = trade['entry'], trade['code']
    n, l = (key in s for s in maps)
    if not (n or l):
        raise ValueError('Unclassified entry: ' + str(key))
    return 'both' if n and l else 'native' if n else 'likelihood'


def daily_trade(A, t, rules):
    """Yield marked P&L and actual close exposure; virtual end liquidation excluded."""
    di = {str(d): i for i, d in enumerate(A['days'])}
    j = list(map(str, A['codes'])).index(t['code'])
    events = defaultdict(list)
    for e in t['executions']:
        if e['action'] != 'end':
            events[e['time']].append(e)
    held = previous = 0.
    price = None
    for d in range(di[t['entry']], di[t['exit']] + 1):
        day, cash = str(A['days'][d]), 0.
        if t['side'] < 0 and held:
            cash -= held * price * rules.get('borrow_rate', 0.) / 252
        for e in events[day]:
            buy = e['action'] in ('entry', 'add')
            held += e['shares'] * (1 if buy else -1)
            fee = rules['buy_cost'] if (t['side'] > 0) == buy else rules['sell_cost']
            cash += ((-t['side'] if buy else t['side']) - fee) * e['shares'] * e['price']
        if abs(held) < 1e-10:
            held = 0.
        close = float(A['close'][d, j])
        if math.isfinite(close):
            price = close
        mark = t['side'] * held * price if held else 0.
        yield d, day, cash + mark - previous, held * price if held else 0.
        previous = mark


def source_accounting(A, ac, rules, legs, maps, allow_memory=False):
    di = {str(d): i for i, d in enumerate(A['days'])}
    eq = dict(zip(ac['curve']['days'], ac['curve']['equity']))
    groups, details = {}, []
    for t in ac['trades']:
        if allow_memory and t['side']>0 and (t['entry'],t['code']) not in maps[0]:
            arm = 'memory'
        else:
            arm = source(t, maps)
        unit = t['executions'][0]['shares'] * abs(t['fill'] - t['stop'])
        byyear = defaultdict(lambda: dict(inside=0., outside=0., slot_days=0, capital_days=0., equity_days=0.))
        relevant = [g for g in legs if g['code'] == t['code'] and t['side'] > 0]
        entry_inside = any(g['first'] <= di[t['entry']] <= g['peak'] for g in relevant)
        for d, day, pnl, exposure in daily_trade(A, t, rules):
            r = byyear[day[:4]]
            inside = any(g['first'] <= d <= g['peak'] for g in relevant)
            r['inside' if inside else 'outside'] += pnl
            r['slot_days'] += exposure > 1e-10
            r['capital_days'] += exposure
            r['equity_days'] += exposure / eq[day]
        end_fee = sum(e['shares'] * e['price'] * (rules['sell_cost'] if t['side'] > 0 else rules['buy_cost'])
                      for e in t['executions'] if e['action'] == 'end')
        assert math.isclose(sum(r['inside'] + r['outside'] for r in byyear.values()), t['pnl'] + end_fee,
                            abs_tol=1e-8, rel_tol=1e-7)
        for y in ('2024', '2025', 'all'):
            row = groups.setdefault(y, {}).setdefault(arm, dict(n=0, closed=0, wins=0,
                inside=0., outside=0., inside_r=0., outside_r=0., slot_days=0, capital_days=0., equity_days=0.))
            if y == 'all' or t['entry'].startswith(y):
                row['n'] += 1
                if t['why'] != 'end':
                    row['closed'] += 1
                    row['wins'] += t['pnl'] > 0
            for ty, a in byyear.items():
                if y not in (ty, 'all'):
                    continue
                for k in ('inside', 'outside', 'slot_days', 'capital_days', 'equity_days'):
                    row[k] += a[k]
                row['inside_r'] += a['inside'] / unit
                row['outside_r'] += a['outside'] / unit
        details.append(dict(code=t['code'], entry=t['entry'], side=t['side'], exit=t['exit'], why=t['why'],
            source=arm, r=t['r'], pnl=t['pnl'], unit=unit, entry_inside=entry_inside,
            inside=sum(a['inside'] for a in byyear.values()), outside=sum(a['outside'] for a in byyear.values()),
            annual=dict(byyear), end_fee=end_fee,
            above_prior_high=bool(float(A['close'][di[t['entry']], list(map(str,A['codes'])).index(t['code'])]) >
                float(A['high'][di[t['entry']]-1, list(map(str,A['codes'])).index(t['code'])]))))
    attr = R.attribution(A, ac, rules, legs)
    for y in ('2024', '2025'):
        for k in ('inside', 'outside'):
            assert math.isclose(sum(r[k] for r in groups[y].values()), attr[y][k], abs_tol=1e-8)
        prior = next(eqv for day,eqv in reversed(list(eq.items())) if day.startswith('2024')) if y == '2025' else 1.
        for row in groups[y].values():
            row['outside_return'] = row['outside'] / prior
    return dict(groups=groups, trades=details)


def metrics(A, snap, cfg, ac, rules, book=None):
    picks = A['_focus_picks']
    measured, _ = R.E.measured_record(A, snap, picks, rules, book or [[] for _ in A['days']], ac, snap['legs'], cfg)
    return dict(measured=measured, score=R.scoring.match_score(measured, cfg),
        layers=R.layers.measure(A, ac, snap['legs']), attribution=R.attribution(A, ac, asdict(rules), snap['legs']))


class WObserver(D.Observer):
    def __call__(self, frame, event, arg):
        super().__call__(frame, event, arg)
        if event != 'return' or frame.f_code.co_filename != R.wf05_engine.simulate.__code__.co_filename or frame.f_code.co_name != 'try_proof':
            return
        row, v = self.rows[-1], frame.f_locals
        if 'eq' in v:
            row['desired'] = v['rules'].winner_target_weight * float(v['eq']) / row['price'] - row['size']
            cap = min(row['desired'], row['single_cap'], row['gross_cap'])
            row['binding'] = [k for k,x in (('target_30pct',row['desired']), ('single_30pct',row['single_cap']),
                ('total_gross',row['gross_cap'])) if math.isclose(x,cap,rel_tol=1e-8,abs_tol=1e-10)]
            if row['shares'] < cap - 1e-10:
                row['binding'].append('trade_risk_budget')
        row['net_before'] = row['cash'] + row['size'] * row['price'] * (1-v['rules'].sell_cost)


def main():
    D.OUT = OUT
    snap, cfg, pins = D.setup()
    A = R.E.market(snap)
    maps = source_maps(A, snap, cfg)
    results, upper, u = {}, {}, {}
    for label in ('H4', 'v5'):
        saved = R.P.read(FLOW / f'rounds/R034_DIAG/work/{label}-L2.8-a.json')
        rules = R.wf05_engine.Rules(**saved['rules'])
        upper[label] = metrics(A,snap,cfg,saved['account'],rules)
    old = R.P.read(FLOW/'rounds/R034_DIAG/diagnosis.json')['segments']
    aa, bb = ({r['key']:r for r in old[f'H4-L2.8-{m}']} for m in ('a','b'))
    missing = [dict(key=k, a_capture=a['capture'], b_capture=bb[k]['capture'],
                    b_signal=bb[k]['signal_day']) for k,a in aa.items()
               if a['passed']['capture'] and not bb[k]['passed']['capture']]
    assert len(missing) == 7 and all(r['b_signal'] is None for r in missing)
    for lev in LEVS:
        rules = D.configuration(snap,cfg,'v5',lev)
        rules = R.E.configured_rules(rules,dict(trade=dict(stop_sizing_1r=True,probe_hard_mult=1)))
        book, meta, rules = D.native_book(A,snap,rules,'v5')
        ac,track = R.E.simulate(A,book,rules,meta,snap['end'])
        if lev == 'L2.8':
            expected = R.P.read(FLOW/'rounds/R033/work/selection-account-U__ablation_1.json')['candidate']
            assert not list(D.D.Q.differences(ac,expected))
        results[lev] = metrics(A,snap,cfg,ac,rules,book)
        R.write(OUT/f'work/N-{lev}.json',dict(account=ac,track=track,rules=asdict(rules)))
        path = FLOW/('rounds/R033/work/selection-account-U.json' if lev=='L2.8'
                    else f'rounds/R033/work/report-account-U-{lev}.json')
        saved=R.P.read(path)
        u[lev]=source_accounting(A,saved['candidate' if lev=='L2.8' else 'account'],asdict(rules),snap['legs'],maps)
        print('diagnosed native/H4 and U',lev,flush=True)
    ac = R.P.read(FLOW/'rounds/R033/work/selection-account-U.json')['candidate']
    lookup = {(t['code'],t['entry'],t['kind']):t for t in ac['trades']}
    blockers=[]
    for g in snap['legs']:
        if g['code'] not in ('US.SOFI','US.SOUN','US.QUBT'):
            continue
        j=list(map(str,A['codes'])).index(g['code'])
        gain=math.log(float(A['close'][g['peak'],j])/float(A['close'][g['first']-1,j]))
        for attempt in ac['attempts']:
            if attempt['code'] != g['code'] or not g['first_date']<=attempt['day']<=g['peak_date']:
                continue
            d=snap['calendar'].index(attempt['day'])
            if math.log(float(A['close'][g['peak'],j])/float(A['close'][d,j]))/gain < .5:
                continue
            held=[]
            for h in attempt['held']:
                t=lookup[h['code'],h['entry'],h['kind']]
                held.append(dict(**h,source=source(t,maps),final_r=t['r'],final_pnl=t['pnl']))
            blockers.append(dict(key=g['key'], **{**attempt, 'held': held}))
    rules = R.E.configured_rules(D.configuration(snap,cfg,'v5','L2.8'),
        R.P.read(FLOW/'rounds/R034/plan.json')['candidates']['W'])
    book,meta,rules=D.native_book(A,snap,rules,'H4')
    book,meta=D.oracle_book(A,snap,book,meta,'a')
    obs=WObserver(A)
    sys.setprofile(obs)
    try:
        w,track=R.E.simulate(A,book,rules,meta,snap['end'])
    finally:
        sys.setprofile(None)
    assert not list(D.D.Q.differences(w,R.P.read(FLOW/'rounds/R034/work/oracle-W-L2.8-a.json')['account']))
    wsegments=segments(A,snap,w,rules)
    residual=[]
    original=[r for r in aa.values() if r['primary'] in ('仓位太小','仓位达标太晚')]
    for row in original:
        g=next(g for g in snap['legs'] if g['key']==row['key'])
        orders=[r for r in obs.rows if r['code']==g['code'] and g['first_date']<=r['day']<=g['peak_date']]
        new=next(r for r in wsegments if r['key']==g['key'])
        residual.append(dict(key=g['key'],original=row, W=new,
            constraints=dict(Counter(k for r in orders for k in r['binding'])),orders=orders))
    R.write(OUT/'work/W-a.json',dict(account=w,track=track,adds=obs.rows,rules=asdict(rules)))
    result=dict(upper=upper,missing_seven=missing,native_H4=results,U=u,blockers=blockers,W_residual=residual,
        frozen_inputs=pins,holdout_used=False,peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    R.write(OUT/'diagnosis.json',result)
    render(result)


def render(data):
    lines=['# R035 第1段：收益上限、U来源与执行残差','',
        '只读诊断，固定日K至2025-12-31、共同28段（2024/25为9/19），不读2026、不拉数据、不改v4、IE47或历史。a为本人买入日收盘注入，后续只保留该段原信号，不在峰日强平。', '',
        '## 只做他的票的分数上限','']
    table(lines,['入口/执行','v4','收益24/25','吃到','分年：收益/覆盖/盈亏比/胜率/空头分'],
        [[f'a+{n}/L2.8',f"{v['score']['score']:.4f}",'/'.join(f"{v['measured']['annual'][y]['return']:+.2%}" for y in ('2024','2025')),
          sum(r['passed']['capture'] for r in v['layers']['segments']),
          '；'.join(y+':'+ '/'.join('缺失' if v['score']['annual'][y]['parts'][k]['score'] is None else f"{v['score']['annual'][y]['parts'][k]['score']:.2f}" for k in D.D.PARTS) for y in ('2024','2025'))]
          for n,v in data['upper'].items()])
    lines += ['',('光吃到他的段不够达标，收益要靠段外不亏甚至赚；本轮首要诊断指标改为段外净收益，接受仍调用冻结v4。' if all(v['score']['score']<57.5666 for v in data['upper'].values()) else
        '只做他的票的上述指定执行有一项超过v5，但不是所有因果策略的数学上限；正式候选仍同时比较段外净收益和冻结v4。'),'',
        'a吃到而b没吃到的7段逐条核实如下；b无及时信号，不能将其当作买入后执行失败。','']
    table(lines,['段','a capture','b capture','b及时信号'],[[r['key'],f"{r['a_capture']:.3f}",r['b_capture'],r['b_signal']] for r in data['missing_seven']])
    lines += ['', '## U按实际首仓来源拆账','',
        '来源按冻结原生实际触发book与H4有效K5入场book的同日交集判定，不按票名或最终收益。both互斥于native/likelihood；short单列。胜率=已平赢笔/已平笔。R为各笔逐日损益除自身实际首仓风险后相加；期末end虚拟清仓费不从标记利润扣，另存逐笔end_fee。段外金额含全部发生于段外的损益（含段内入场后峰外回吐），融资在账户残差不硬分组。名额天数为真实收盘持仓日，资金天数=收盘市值累加，权益天数=每日市值/权益之和，金额单位为初始权益1。', '']
    table(lines,['档/年/来源','笔/已平/胜率','段内R','段外R','段外金额/年收益贡献','名额天数','资金天数','权益天数'],
        [[l+'/'+y+'/'+s,f"{a['n']}/{a['closed']}/"+(f"{a['wins']/a['closed']:.1%}" if a['closed'] else '—'),
          f"{a['inside_r']:+.2f}",f"{a['outside_r']:+.2f}",f"{a['outside']:+.5f}/"+(f"{a['outside_return']:+.2%}" if y!='all' else '—'),
          a['slot_days'],f"{a['capital_days']:.3f}",f"{a['equity_days']:.3f}"]
          for l,v in data['U'].items() for y in ('2024','2025','all') for s,a in v['groups'][y].items()])
    lines += ['', '验收档似然独立入场的段外金额两年−0.91735，原生−0.01610、重合−0.46358；似然是最大净负来源，但不是唯一负来源。2024似然−78.38个百分点抵消原生+64.15；2025原生−39.22、重合−20.57，均比似然−7.97更差。不能把两个年度都概括成“只有似然亏钱”。L1似然两年反而+0.23950，说明损益同时依赖本金、仓位、名额和成交路径。', '']
    lines += ['', '### 三个及时信号的每次实际占位','']
    for a in data['blockers']:
        lines += ['',f"{a['key']}，{a['day']}：{a['reason']}；持仓{a['positions']}，今日已新多{a['new_longs']}。",'']
        table(lines,['占位票','入场','来源','最终R'],[[h['code'],h['entry'],h['source'],f"{h['final_r']:+.2f}"] for h in a['held']])
    lines += ['', '## 原生选股+H4执行（N）账户构成','',
        'N与R033 U去似然消融在L2.8完整账户逐字段相同。与v5仅共用冻结点名/触发，定仓与硬保护使用H4的1R；不能称成v5原样复写。是否仍主要赚段外钱须按下表标签判断；原生不等于本人保真。', '']
    table(lines,['系统/档','v4','年','收益','段内','段外','前3笔/净利','去最大单笔','吃到','标签'],
        [['N/'+l,f"{v['score']['score']:.2f}",y,f"{a['return']:+.2%}",f"{a['inside_return']:+.2%}",f"{a['outside_return']:+.2%}",
          f"{a['top3_share']:.2%}",f"{a['without_top1_return']:+.2%}",v['layers']['annual'][y]['counts']['capture'],
          '另一种策略' if a['inside']+a['outside']>0 and a['outside_share']>.5 else '段内为主' if a['inside']+a['outside']>0 else '交易净利润为负']
          for l,v in data['native_H4'].items() for y,a in v['attribution'].items()])
    old=R.P.read(FLOW/'rounds/R034/evidence.json')['v5']
    table(lines,['v5档/年','v4','收益','段内','段外','前3笔/净利','去最大单笔','吃到'],
        [[l+'/'+y,f"{v['score']['score']:.2f}",f"{a['return']:+.2%}",f"{a['inside_return']:+.2%}",f"{a['outside_return']:+.2%}",f"{a['top3_share']:.2%}",
          f"{a['without_top1_return']:+.2%}",v['layers']['annual'][y]['counts']['capture']]
         for l in LEVS for v in [old if l=='L2.8' else old['profiles'][l]] for y,a in v['attribution'].items()])
    lines += ['', 'N的2024收益比v5多5.71个百分点、去最大单笔多16.28；2025收益却少220.08个百分点，段内贡献少253.84，去最大单笔也由188.58%降到47.78%。吃到仍1+3=4段，不能说更接近整体目标。N两年458/490笔与v5的415/440笔分别重合402/429个入场身份，原生选股形态高度相同；但亏损多头平均R从v5的−3.67/−4.33变为−1.90/−2.15，完整账户不同，执行不是恒等换皮。N仍不是新点名法，2024仍标另一种策略；若以它作执行底座，必须同时保留这个标签和H4对照。', '']
    lines += ['', '## W下原七个仓位残差','',
        '用R034固定W重新回放a/L2.8并逐字段核对原账户，只读观察try_proof调用。确认4×K2/后续1×K2已被W的30%权益目标替换，因此不能把这两项旧股数目标继续称为W约束；次数与触发前提仍在。原七段逐段列主类与重叠标记；具体每日股数、是否净浮盈、目标/费用修正/整笔预算见diagnosis.json/W_residual。', '']
    table(lines,['段','H4/W capture','W峰仓','W主类/标记','绑定/未触发调用计数','成功加仓日期'],
        [[r['key'],f"{r['original']['capture']:.3f}/{r['W']['capture']:.3f}",f"{r['W']['max_weight']:.2%}",str(r['W']['attribution']),
          str(r['constraints']),str([(a['day'],a['shares']) for a in r['orders'] if a['status']=='filled'])] for r in data['W_residual']])
    lines += ['',
        '- LMND：11月20日才首次确认到约30%，此前大涨未以≥10%仓位承接，目标/30%费用上限绑定；后续两日未有加仓触发。放宽次数本身不能补回首日涨幅。',
        '- SMR：1月3日和21日确认达到30%，但1月8日止损、10日重开后13日跳空止损；不是确认目标股数不够，主要是达标时点与洗出。',
        '- BBAI：2月5日确认到30%后6日被预算保护止损，再买7日、10日再确认、11日又止损，capture反而0；目标已足，抬高保护线丢了后半段。',
        '- UPST：W已救回0.345→0.798，6月5日/9日加仓，随后34次次数耗尽；不能继续将它列为W丢段。',
        '- CRCL：首仓约5%，次日止损之前没有一个后续收盘proof调用；首次确认条件根本没发生，不是30%或整笔预算卡股数。',
        '- PL：首仓4.59%，次日开盘跳空止损，同样没有确认调用；次数和目标均未到作用时点。',
        '- IONQ：W已救回0.274→0.802，9月11日/12日加仓，后21次次数耗尽；次数约束真实存在但未阻止吃到。', '',
        'W先知a总数仍15，因为救回UPST/IONQ的同时丢了SOUN（0.919→0.457）和AMPX（0.814→0）。不是原七段一个都没改善。上述七段没有一次由固定确认股数或整笔预算截小；W已用30%目标与抬止损替代它们，剩下是时点、触发、止损与路径互换。段内止损包含峰日，另存pre_peak_stop_count；主类互斥、attribution保留重叠。', '']
    lines += ['', '## 似然独立入场的段外形态','',
        '按首仓当日是否收盘越前高分组；似然入场book没有要求越前高，所以其中恰好越前高也只是观测形态，不是已执行触发。以下限定段外入场，胜率/平均R按整笔（含期末标记），另列该组段外金额，避免把负段外贡献与负整笔混同。', '']
    rows=[]
    for lev,v in data['U'].items():
        for arm in ('native','likelihood','both'):
            for shape in (False,True):
                trades=[t for t in v['trades'] if t['source']==arm and not t['entry_inside'] and t['above_prior_high']==shape]
                if not trades:
                    continue
                rows.append([lev+'/'+arm,str(shape),len(trades),f"{sum(t['r']>0 for t in trades)/len(trades):.1%}",
                    f"{sum(t['r'] for t in trades)/len(trades):+.3f}",sum(t['outside']<0 for t in trades),
                    f"{sum(t['outside'] for t in trades):+.5f}"])
    table(lines,['档/来源','越前高','笔数','胜率','平均R','段外负贡献笔','段外金额'],rows)
    lines += ['',f"冻结21项输入摘要核对通过；W先知账户与历史一致；峰值RSS {data['peak_rss_mib']:.2f}MiB。此阶段没有运行新策略候选，下一段在本报告提交后才固定≤5个候选。",'']
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    main()
