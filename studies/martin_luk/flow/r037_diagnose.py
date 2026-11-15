"""R037 selection-only accounting; segment labels are diagnostic inputs only."""
from collections import Counter, defaultdict
from dataclasses import asdict
import math
import resource

from studies.martin_luk.flow import r036_benchmark as P

R = P.R
OUT = P.FLOW / 'rounds/R037'
BASE = P.OUT
CATEGORIES = dict(a='峰后原仓', b='峰后再买', c='段前入场', d='本人亏损笔',
                  e='空单', other='其他无段本人笔', f='费用')


def setup():
    P.OUT = OUT
    return P.setup()


def loss_keys(rows):
    # Same-day stop then winning retry (AMC/QUBT) cannot be separated with daily bars.
    return {(r['entry_date'], 'US.'+r['ticker']) for r in rows
            if r['entry_date'] and r['side']=='long' and (
                r['r_multiple'].startswith('-') or 'loss' in r['note'] or
                '(-10%)' in r['note'] or 'stopped' in r['note'])
            and not any(s['entry_date']==r['entry_date'] and s['ticker']==r['ticker'] and
                        s['id']!=r['id'] for s in rows)}


def category(t, d, legs, losses, di):
    if t['side'] < 0:
        return 'e'
    if (t['entry'],t['code']) in losses:
        return 'd'
    relevant = [g for g in legs if g['code']==t['code']]
    past = [g for g in relevant if g['peak']<d]
    if past:
        last = max(past,key=lambda g:g['peak'])
        return 'a' if di[t['entry']]<=last['peak'] else 'b'
    return 'c' if relevant else 'other'


def accounting(A, ac, rules, legs, rows):
    """Split gross price P&L first; book all real costs separately, once."""
    days = list(map(str,A['days']))
    di = {d:i for i,d in enumerate(days)}
    losses = loss_keys(rows)
    eq = dict(zip(ac['curve']['days'],ac['curve']['equity']))
    annual = {y:dict(inside=0., outside=0., fees_inside=0., fees_outside=0.,
                    borrow=0., financing=0., groups={}) for y in P.YEARS}
    details, cost_details = [], []
    for i,t in enumerate(ac['trades']):
        unit = t['executions'][0]['shares']*abs(t['fill']-t['stop'])
        fees = defaultdict(float)
        for e in t['executions']:
            if e['action']=='end':
                continue
            buy = e['action'] in ('entry','add')
            rate = rules['buy_cost'] if (t['side']>0)==buy else rules['sell_cost']
            fees[e['time']] += e['shares']*e['price']*rate
        trade_groups, trade_costs = defaultdict(float),defaultdict(float)
        held_previous = price_previous = 0.
        for d,day,pnl,exposure in P.D.daily_trade(A,t,rules):
            y = day[:4]
            if y not in annual:
                continue
            borrow = held_previous*price_previous*rules['borrow_rate']/252 if t['side']<0 else 0.
            inside = t['side']>0 and any(g['code']==t['code'] and g['first']<=d<=g['peak'] for g in legs)
            a = annual[y]
            a['inside' if inside else 'outside'] += pnl
            a['fees_inside' if inside else 'fees_outside'] += fees[day]
            a['borrow'] += borrow
            trade_costs[y,'all_fees']-=fees[day]
            trade_costs[y,'borrow']-=borrow
            if not inside:
                trade_costs[y,'outside_fees']-=fees[day]
            if not inside:
                arm = category(t,d,legs,losses,di)
                trade_groups[y,arm] += pnl+fees[day]+borrow
            # The daily helper returns market value; borrowing uses last close's shares.
            events = [e for e in t['executions'] if e['time']==day and e['action']!='end']
            held_previous += sum(e['shares']*(1 if e['action'] in ('entry','add') else -1) for e in events)
            if abs(held_previous)<1e-10:
                held_previous=0.
            if held_previous:
                price_previous=exposure/held_previous
        for (y,arm),amount in trade_groups.items():
            item = dict(id=i,code=t['code'],entry=t['entry'],exit=t['exit'],side=t['side'],
                        category=arm,year=y,amount=amount,r=amount/unit,unit=unit,final_r=t['r'])
            details.append(item)
            group = annual[y]['groups'].setdefault(arm,dict(n=0,amount=0.,r_sum=0.))
            group['n']+=1
            group['amount']+=amount
            group['r_sum']+=amount/unit
        for (y,kind),amount in trade_costs.items():
            if amount:
                cost_details.append(dict(code=t['code'],entry=t['entry'],exit=t['exit'],year=y,
                    kind=kind,amount=amount,r=amount/unit))
    occupancy_rows=occupancy(A,ac)
    exposure={r['day']:r for r in occupancy_rows}
    financing=[]
    previous=None
    for day in eq:
        if previous:
            # Long value rather than gross: subtract short holdings using the event book.
            longs=0.
            for t in ac['trades']:
                if t['side']>0 and t['entry']<=previous<=t['exit']:
                    held=sum(e['shares']*(1 if e['action'] in ('entry','add') else -1)
                        for e in t['executions'] if e['time']<=previous and e['action']!='end')
                    j=list(map(str,A['codes'])).index(t['code'])
                    longs+=max(0.,held)*float(A['close'][di[previous],j])
            fee=-max(0.,longs-eq[previous])*rules['margin_rate']/252
            if fee:
                financing.append(dict(day=day,amount=fee,year=day[:4]))
        previous=day
    for y,a in annual.items():
        initial=1. if y=='2024' else eq[max(d for d in eq if d.startswith('2024'))]
        ending=eq[max(d for d in eq if d.startswith(y))]
        a['initial']=initial
        a['financing']=ending-initial-a['inside']-a['outside']
        assert math.isclose(sum(r['amount'] for r in financing if r['year']==y),a['financing'],abs_tol=1e-8)
        for g in a['groups'].values():
            g['mean_r']=g['r_sum']/g['n']
            g['return']=g['amount']/initial
        a['outside_costs']=-a['fees_outside']-a['borrow']
        assert math.isclose(sum(g['amount'] for g in a['groups'].values())+a['outside_costs'],a['outside'],abs_tol=1e-8)
    return dict(annual=annual,trades=details,cost_details=cost_details,financing=financing)


def occupancy(A, ac):
    days = list(map(str,A['days']))
    eq = dict(zip(ac['curve']['days'],ac['curve']['equity']))
    count, gross, single = Counter(),defaultdict(float),defaultdict(float)
    for t in ac['trades']:
        for _,day,_,value in P.D.daily_trade(A,t,dict(buy_cost=0.,sell_cost=0.,borrow_rate=0.)):
            if value>1e-10:
                count[day]+=1
                gross[day]+=value
                single[day]=max(single[day],value/eq[day])
    rows=[]
    for day in eq:
        attempts=[a for a in ac['attempts'] if a['day']==day]
        rows.append(dict(day=day,positions=count[day],gross=gross[day]/eq[day],single=single[day],
            entries=sum(t['entry']==day for t in ac['trades']),
            offered=len({a['code'] for a in attempts}),reasons=dict(Counter(a['reason'] for a in attempts))))
    return rows


def main():
    A,snap,cfg,pins=setup()
    A=P.with_etf(A)
    rows,digest=P.ledger()
    original=R.P.read(BASE/'execution.json')
    old=R.P.read(P.FLOW/'rounds/R034_DIAG/diagnosis.json')['segments']['H4-L2.8-a']
    old={r['key']:r for r in old}
    result={}
    for name in ('D25','H4'):
        saved=R.P.read(BASE/f'work/{name}-L2.8-level0.json')
        ac,rules=saved['account'],saved['rules']
        a=accounting(A,ac,rules,snap['legs'],rows)
        for y in P.YEARS:
            for k in ('inside','outside'):
                assert math.isclose(a['annual'][y][k],original[name]['L2.8']['0']['attribution'][y][k],abs_tol=1e-8)
        seg=P.D.segments(A,snap,ac,R.wf05_engine.Rules(**rules))
        missing=[]
        for g in seg:
            if not g['passed']['capture']:
                if not g['passed']['daily']:
                    g['primary']='日K收盘不可达半段'
                g['R034_primary']=old[g['key']]['primary']
                g['R034_capture']=old[g['key']]['capture']
                missing.append(g)
        occ=occupancy(A,ac)
        result[name]=dict(accounting=a,missing=missing,occupancy=occ,
            annual_occupancy={y:dict(peak_positions=max(x['positions'] for x in occ if x['day'].startswith(y)),
                mean_positions=sum(x['positions'] for x in occ if x['day'].startswith(y))/sum(x['day'].startswith(y) for x in occ),
                peak_gross=max(x['gross'] for x in occ if x['day'].startswith(y)),
                max_entries=max(x['entries'] for x in occ if x['day'].startswith(y)),
                reasons=dict(Counter(a['reason'] for a in ac['attempts'] if a['day'].startswith(y)))) for y in P.YEARS},
            measured=original[name]['L2.8']['0']['measured'],score=original[name]['L2.8']['0']['score'])
    R.write(OUT/'diagnosis.json',dict(cases=result,frozen_inputs=pins,selection_ledger_sha256=digest,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    render(result)


def render(result):
    lines=['# R037 第1段：第0级段外拆账（只读诊断）','',
        '复用R036完整池与受限台账读取器，仅2024–2025。金额单位为初始权益1，年度贡献除以上年末真实权益。',
        '段外按损益发生日而非入场日定义。a–e及other为剥离实际费用后的价格损益，f单列费用与融资，以免重算费用；各类均含正负，按金额从小到大列前10笔。平均R为该类该年损益/各笔自身首仓风险的等权均值，不是完整交易R。',
        '本人亏损笔只按有日期的负R或明确亏损/止损原注认定，同日先亏后赚合并不可分的AMC/QUBT不贴亏单标签；d可与a机制重叠，主分类d优先，不能把本人止损笔偷偷删除。other保留无段且未明确亏损的本人笔，不能硬塞进d。','']
    summary=[]
    for name,data in result.items():
        for y,a in data['accounting']['annual'].items():
            for arm in ('a','b','c','d','e','other'):
                v=a['groups'].get(arm,{'n':0,'amount':0.,'mean_r':None,'return':0.})
                summary.append([name,y,arm+'/'+CATEGORIES[arm],v['n'],f"{v['amount']:+.6f}",f"{v['return']:+.2%}",v['mean_r']])
            summary.append([name,y,'f/段外成交费+借券', '见明细',f"{a['outside_costs']:+.6f}",f"{a['outside_costs']/a['initial']:+.2%}",'不可配对R'])
            summary.append([name,y,'f/账户融资', '按日',f"{a['financing']:+.6f}",f"{a['financing']/a['initial']:+.2%}",'无单笔R'])
    P.table(lines,['执行','年','类','笔数','金额','年度贡献','平均R'],summary)
    for name,data in result.items():
        lines+=['',f'## {name} 峰后原仓按票（分年价格损益）','']
        bycode=defaultdict(float)
        for t in data['accounting']['trades']:
            if t['category']=='a':
                bycode[t['code'],t['year']]+=t['amount']
        P.table(lines,['票','年','金额'],[[c,y,f'{v:+.6f}'] for (c,y),v in sorted(bycode.items())])
        lines+=['',f'## {name} 各类最差前10笔','']
        for y in P.YEARS:
            for arm in ('a','b','c','d','e','other'):
                selected=sorted((t for t in data['accounting']['trades'] if t['year']==y and t['category']==arm),key=lambda t:t['amount'])[:10]
                lines+=['',f'### {y} {arm} {CATEGORIES[arm]}','']
                P.table(lines,['票','入场','离场','金额','本段R','完整笔R'],[[t['code'],t['entry'],t['exit'],f"{t['amount']:+.6f}",f"{t['r']:+.3f}",f"{t['final_r']:+.3f}"] for t in selected])
            for kind in ('all_fees','outside_fees','borrow'):
                cs=[t for t in data['accounting']['cost_details'] if t['year']==y and t['kind']==kind]
                lines+=['',f'### {y} f/{kind}：{len(cs)}笔，金额{sum(t["amount"] for t in cs):+.6f}，平均R'+(f'{sum(t["r"] for t in cs)/len(cs):+.4f}' if cs else '不可算'),'']
                P.table(lines,['票','入场','离场','金额','费用R'],[[t['code'],t['entry'],t['exit'],f"{t['amount']:+.6f}",f"{t['r']:+.4f}"] for t in sorted(cs,key=lambda t:t['amount'])[:10]])
            fs=[t for t in data['accounting']['financing'] if t['year']==y]
            lines+=['',f'### {y} f/融资：{len(fs)}个计息日，无可归单笔R','']
            P.table(lines,['日','融资金额'],[[t['day'],f"{t['amount']:+.6f}"] for t in sorted(fs,key=lambda t:t['amount'])[:10]])
        lines+=['',f'## {name} 未吃到段及R034对照','']
        P.table(lines,['段','主类','R034→本次capture','峰仓','含峰日/峰前止损','持有路径'],
            [[g['key'],g['primary'],f"{g['R034_capture']:.3f}→{g['capture']:.3f}"+'；旧类'+str(g['R034_primary']),f"{g['max_weight']:.2%}",f"{g['stop_count']}/{g['pre_peak_stop_count']}",str([(t['entry'],t['exit'],t['why']) for t in g['trades']])] for g in data['missing']])
        lines+=['',f'## {name} 逐日持仓与限制摘要','', '逐日完整表见diagnosis.json/occupancy；positions为收盘仍持仓只数，entries为当日实际新开，拒单按真实attempt记录。','']
        P.table(lines,['年','平均/峰值只数','分年峰值敞口','最大每日新开','全部attempt理由'],[[y,f"{v['mean_positions']:.2f}/{v['peak_positions']}",f"{v['peak_gross']:.6f}",v['max_entries'],str(v['reasons'])] for y,v in data['annual_occupancy'].items()])
    lines+=['','胜率对照与机制结论、费用明细及v5参考在诊断补记中收口；此文件由脚本重建，不改历史R036报告。']
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(lines)+'\n')


if __name__=='__main__':
    main()
