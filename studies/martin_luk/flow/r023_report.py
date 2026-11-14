"""Selection-only R023 report evidence, streamed by trade and capital profile."""
import argparse
from collections import defaultdict
from dataclasses import asdict
import json
import math
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk import rflow_credibility, rflow_evaluator as E, rflow_lifecycle as L, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.workflow import capital
from studies.trader_replication.rflow import profile, rounds, scoring
from .r023_audit import distribution

FLOW = Path(__file__).resolve().parent


def attribution(A, account, rules, legs):
    """Daily cash flows and marks; financing remains an explicit account residual."""
    days = list(map(str,A['days']))
    di = {d:i for i,d in enumerate(days)}
    ci = {str(c):j for j,c in enumerate(A['codes'])}
    segments = defaultdict(list)
    for leg in legs:
        segments[leg['code']].append((leg['first'],leg['peak']))
    contributions = {y:[] for y in ('2024','2025')}
    parts = {y:dict(inside=0.,outside=0.) for y in contributions}
    for t in account['trades']:
        events = defaultdict(list)
        for e in t['executions']:
            if e['action'] != 'end': events[e['time']].append(e)
        shares, last_mark, last_price = 0.,0.,None
        annual = dict.fromkeys(contributions,0.)
        j,side = ci[t['code']],t['side']
        for d in range(di[t['entry']],di[t['exit']]+1):
            day,cash = days[d],0.
            if side < 0 and shares:
                cash -= rules.get('borrow_rate',0.)/252*shares*last_price
            for e in events[day]:
                buy = e['action'] in ('entry','add')
                shares += e['shares'] if buy else -e['shares']
                fee = rules['buy_cost'] if (side > 0) == buy else rules['sell_cost']
                cash += (-side if buy else side)*e['shares']*e['price'] - fee*e['shares']*e['price']
            if abs(shares)<1e-10: shares=0.
            price = float(A['close'][d,j])
            if math.isfinite(price): last_price=price
            mark = side*shares*last_price if shares else 0.
            pnl = cash+mark-last_mark
            annual[day[:4]] += pnl
            inside = side > 0 and any(a<=d<=b for a,b in segments[t['code']])
            parts[day[:4]]['inside' if inside else 'outside'] += pnl
            last_mark=mark
        end_fee=sum(e['shares']*e['price']*(rules['sell_cost'] if side>0 else rules['buy_cost'])
                    for e in t['executions'] if e['action']=='end')
        if not math.isclose(sum(annual.values()),t['pnl']+end_fee,abs_tol=1e-8,rel_tol=1e-7):
            raise ValueError('trade attribution mismatch')
        for y,value in annual.items():
            contributions[y].append(dict(code=t['code'],entry=t['entry'],side=side,pnl=value))
    prior=1.
    for y,row in parts.items():
        eq=[v for day,v in zip(account['curve']['days'],account['curve']['equity']) if day.startswith(y)]
        net=eq[-1]-prior
        row['financing_residual']=net-row['inside']-row['outside']
        row['return']=net/prior
        row['inside_return']=row['inside']/prior
        row['outside_return']=row['outside']/prior
        row['residual_return']=row['financing_residual']/prior
        row['outside_share']=row['outside']/(row['inside']+row['outside']) if row['inside']+row['outside'] else None
        ordered=sorted(contributions[y],key=lambda t:-t['pnl'])
        row['top3_share']=sum(t['pnl'] for t in ordered[:3])/net if net else None
        row['without_top1_return']=(net-max(0.,ordered[0]['pnl']))/prior
        row['top3']=ordered[:3]
        prior=eq[-1]
    return parts


def behaviour(saved,A):
    rec=saved['candidate']
    risks={(r['code'],r['day']):r['requested_risk'] for r in saved['risk_track']['long_risks']}
    longs=[t for t in rec['trades'] if t['side']>0]
    fractions=defaultdict(list)
    for t in longs:
        risk=risks[t['code'],t['entry']]
        eq=t['risk_budget']/(2*risk)
        entry=next(e for e in t['executions'] if e['action']=='entry')
        fractions[t['entry'][:4]].append(entry['shares']*entry['price']/eq)
    by_code=defaultdict(list)
    for t in longs: by_code[t['code']].append(t)
    di={str(d):i for i,d in enumerate(A['days'])}
    rebuys,within10=0,0
    for trades in by_code.values():
        trades.sort(key=lambda t:(t['entry'],t['exit']))
        for i,t in enumerate(trades):
            if t['why'] not in ('stop','gap_stop','close_stop'): continue
            later=next((u for u in trades[i+1:] if u['entry']>t['exit']),None)
            if later:
                rebuys+=1
                within10+=di[later['entry']]-di[t['exit']]<=10
    window_rebuys,window_total=0,0
    for t in longs:
        if not (t['kind'].startswith('ie47') and t['why'] in ('stop','gap_stop','close_stop')):
            continue
        end=di[t['observed']]+10
        if di[t['exit']]<end<len(A['days']):
            window_total+=1
            window_rebuys+=any(t['exit']<u['entry']<=str(A['days'][end]) for u in by_code[t['code']])
    profitable,rotated=0,0
    for t in longs:
        if t['why']!='rotate': continue
        rotated+=1
        size,avg=0.,0.
        for e in t['executions']:
            if e['action'] in ('entry','add'):
                avg=(size*avg+e['shares']*e['price'])/(size+e['shares'])
                size+=e['shares']
            elif e['action']=='rotate': profitable+=e['price']>avg
            else: size-=e['shares']
    return dict(initial={y:distribution(v) for y,v in fractions.items()},
        stop_then_rebuy=rebuys,stop_then_rebuy_10=within10,
        window_rebuys=window_rebuys,window_total=window_total,
        rotated=rotated,currently_profitable_rotate=profitable,
        attempts=dict((reason,sum(a['reason']==reason for a in rec['attempts']))
                      for reason in sorted({a['reason'] for a in rec['attempts']})),
        native_max_open={y:sum(a['day'].startswith(y) and a['kind'].startswith('ie47') and a['reason']=='max_open'
                               for a in rec['attempts']) for y in ('2024','2025')})


def native_pressure(reference, account):
    original={(t['code'],t['entry'],t['side']):t for t in reference['trades']}
    result={}
    for year in ('2024','2025'):
        result[year]={}
        for reason in ('max_open','daily_long','risk_or_gross'):
            def select(rec):
                return [a for a in rec['attempts'] if a['day'].startswith(year)
                        and a['kind']=='ie47_close_pdh' and a['reason']==reason]
            left,right=select(reference),select(account)
            details=[]
            for a in right:
                t=original.get((a['code'],a['day'],1))
                retry=[h for h in a['held'] if h['kind'] in L.KINDS]
                details.append(dict(day=a['day'],code=a['code'],held=len(a['held']),
                    retry_held=len(retry),retry_positions=retry,
                    v5_pnl=t['pnl'] if t else None,v5_r=t['r'] if t else None))
            result[year][reason]=dict(v5=len(left),candidate=len(right),delta=len(right)-len(left),
                with_retry=sum(d['retry_held']>0 for d in details),
                v5_filled=sum(d['v5_pnl'] is not None for d in details),details=details)
    return result


def roster_economics(A,base,legs):
    eligible=A['_roster'] if '_roster' in A else L.roster(A)
    A['_roster']=eligible
    empty=[[] for _ in A['days']]
    rules=E.configured_rules(base,{'trade':{'historical_roster':True}})
    book=L.build(A,empty,{},rules)
    rows=defaultdict(list)
    for d,orders in enumerate(book):
        if not str(A['days'][d]).startswith(('2024','2025')): continue
        for e in orders:
            j,fill,stop=e[1],e[3],e[4]
            price,why=float(A['close'][-1,j]),'end'
            for k in range(d+1,len(A['days'])):
                if A['low'][k,j]<=stop:
                    price,why=min(float(A['open'][k,j]),stop),'stop';break
                if A['close'][k,j]<A['e9'][k,j]:
                    price,why=float(A['close'][k,j]),'ema9';break
            if why=='end':
                rows[str(A['days'][d])[:4]].append(dict(why='end'))
                continue
            if not math.isfinite(price):
                raise ValueError('unpriced roster trial')
            gross=(price-fill)/(fill-stop)
            net=(price*(1-base.sell_cost)-fill*(1+base.buy_cost))/(fill-stop)
            rows[str(A['days'][d])[:4]].append(dict(r=gross,net_r=net,why=why))
    facts={}
    for y,items in rows.items():
        closed=[r for r in items if r['why']!='end']
        n=max(1,math.ceil(len(closed)*.01))
        ranked=sorted(closed,key=lambda r:-r['net_r'])
        facts[y]=dict(signals=len(items),closed=len(closed),end=len(items)-len(closed),
            mean_r=float(np.mean([r['r'] for r in closed])),
            net_mean_r=float(np.mean([r['net_r'] for r in closed])),
            removed_top1pct=n,net_mean_without_top1pct=float(np.mean([r['net_r'] for r in ranked[n:]])))
    coverage=[]
    for leg in legs:
        j=list(map(str,A['codes'])).index(leg['code'])
        prior=A['_stage_panel']['turnover'][leg['first']-20:leg['first'],j]
        turnover=float(np.mean(prior,dtype=float)) if np.isfinite(prior).all() else None
        coverage.append(dict(key=leg['key'],in_roster=bool(eligible[leg['first'],j]),
            adr20=float(A['adr'][leg['first']-1,j]) if np.isfinite(A['adr'][leg['first']-1,j]) else None,turnover20=turnover))
    return dict(size=distribution([int(eligible[d].sum()) for d,day in enumerate(A['days'])
                                  if str(day).startswith(('2024','2025'))]),
                coverage=coverage,covered=sum(r['in_roster'] for r in coverage),trials=facts)


def run(rid):
    folder=FLOW/'rounds'/rid
    state=rounds.state(FLOW)
    cfg=profile.load(FLOW,selection_only=True)
    plan=profile.read(folder/'plan.json')
    snapshot=profile.read(rounds.input_path(FLOW,state['rounds'][rid])/'selection-inputs.json')
    if snapshot['end']!='2025-12-31' or not plan.get('selection_only'):
        raise ValueError('R023 evidence requires selection-only inputs')
    A=E.market(snapshot)
    picks=A['_focus_picks']
    base=capital.candidate_rules(wf05_engine.Rules(**snapshot['merge_rules']),cfg['capital'],'L2.8')
    native,_,base,metadata=wf02_joint.build(A,picks,base)
    native=E.watch_book(A,native,picks,snapshot.get('merge_watch_retry'))
    result=profile.read(folder/'result.json')
    accounts={}
    profile_evidence=[*result['candidates'].values(),*(row['result'] for row in result['ablations'].values())]
    baseline_profiles=next((row['record']['credibility']['profiles'] for row in profile_evidence
                            if row['record'].get('credibility',{}).get('profiles')), {})
    baseline_path=FLOW/'rounds/R020/work/selection-account-M2.json'
    for name,change in [('v5',{}),*plan['candidates'].items()]:
        saved=profile.read(baseline_path if name=='v5' else folder/'work'/f'selection-account-{name}.json')
        rules=E.configured_rules(base,change)
        book,policy=native,rules
        if snapshot.get('short_mode'):
            book,policy=rflow_shorts.build(A,snapshot['panel'],native,rules,snapshot['short_mode'],
                                            max_daily=snapshot.get('short_daily_limit',1))
        if name=='v5': reference=saved['candidate']
        facts=dict(attribution=attribution(A,saved['candidate'],asdict(policy),snapshot['legs']),
                   behaviour=behaviour(saved,A),profiles={},
                   native_pressure=native_pressure(reference,saved['candidate']),
                   increment_without_top1=rflow_credibility.without_top(saved['candidate'],reference))
        facts['behaviour']['reserve_violations']=sum(a['kind'] in L.KINDS and a['reason']=='filled'
            and a['positions']>=policy.max_open-1 for a in saved['candidate']['attempts'])
        for lev in ('L1','L2','L2.8'):
            if lev=='L2.8':
                measured=(result['candidates'][name]['record'] if name!='v5' else result['candidates']['L1']['reference'])
            elif name=='v5' and lev in baseline_profiles:
                measured=baseline_profiles[lev]['reference']
            elif lev in result['candidates'].get(name,{}).get('record',{}).get('credibility',{}).get('profiles',{}):
                measured=result['candidates'][name]['record']['credibility']['profiles'][lev]['candidate']
            else:
                trial_rules=capital.candidate_rules(policy,cfg['capital'],lev,'weakest_first')
                account,_=E.simulate(A,book,trial_rules,metadata,snapshot['end'])
                measured,_=E.measured_record(A,snapshot,picks,trial_rules,book,account,snapshot['legs'],cfg)
            facts['profiles'][lev]=dict(score=scoring.match_score(measured,cfg)['score'],annual=measured['annual'])
        accounts[name]=facts
        print('measured',name,flush=True)
    return dict(accounts=accounts,roster=roster_economics(A,base,snapshot['legs']),
                peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)


def render(rid, value):
    folder=FLOW/'rounds'/rid
    result=profile.read(folder/'result.json')
    accounts=value['accounts']
    def pc(v): return '缺失' if v is None else f'{v:+.2%}'
    def pair(facts,lev): return ' / '.join(pc(facts['profiles'][lev]['annual'][y]['return']) for y in ('2024','2025'))
    lines=['', '## 收益来源、集中度与资金档核对', '',
        '只用2024、2025。段内为这28个多头段的同票、起涨日至峰值逐日损益，其他日期与空头归段外。'
        '融资残差单列，各项严格回到年度权益变化。去最大笔为算术敏感度，不重放后续权益。', '',
        '|版本|无杠杆L1收益 2024 / 2025|验收L2.8收益 2024 / 2025|分差L1 / L2 / L2.8|三档均正|去最大单笔后的净利润增量|',
        '|---|---:|---:|---:|---|---:|']
    for name,facts in accounts.items():
        deltas=[facts['profiles'][lev]['score']-accounts['v5']['profiles'][lev]['score'] for lev in ('L1','L2','L2.8')]
        lines.append(f"|{name}|{pair(facts,'L1')}|{pair(facts,'L2.8')}|"+' / '.join(f'{d:+.2f}' for d in deltas)+f"|{'是' if all(d>0 for d in deltas) else '否'}|{facts['increment_without_top1']:+.5f}|")
    lines += ['', '净利润增量按代码、入场日、方向与v5逐笔配对，并保留融资影响。三档分差均正和去最大增量仍正为可信检查。', '',
        '|版本|年份|收益|吃到半段|有效覆盖|投入盈亏比|胜率|入场 / 已平|空单占比|',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for name,facts in accounts.items():
        for y,row in facts['profiles']['L2.8']['annual'].items():
            lines.append(f"|{name}|{y}|{pc(row['return'])}|{row['capture_full_count']}/{row['segments']}|{row['effective_coverage']:.2%}|{row['payoff_invested']:.4f}|{row['win']:.2%}|{row['trades']} / {row['closed']}|{row['short_share']:.2%}|")
    lines += ['', '吃到半段及有效覆盖均按冻结v4，选择期已完成28段，另有3段待定；未用留出补齐。', '',
        '|版本|年份|段内收益pp|段外收益pp|融资残差pp|段外占交易净利润|前3笔 / 全年净损益|去最大笔后收益|归类|',
        '|---|---|---:|---:|---:|---:|---:|---:|---|']
    for name,facts in accounts.items():
        for y,row in facts['attribution'].items():
            label='另一种策略' if row['outside_share'] is not None and row['outside_share']>.5 else '含本人段内来源'
            lines.append(f"|{name}|{y}|{row['inside_return']*100:+.2f}|{row['outside_return']*100:+.2f}|{row['residual_return']*100:+.2f}|{pc(row['outside_share'])}|{pc(row['top3_share'])}|{pc(row['without_top1_return'])}|{label}|")
    lines += ['', '段外占比超过一半即标“另一种策略”，这是预登记的描述阈值，不进计分。'
        '前3笔按日历年市值贡献，含跨年仓；正收益年超过100%意味着其他交易或融资抵消了头部利润。亏损年的比值保留符号，仅为损益算术比，不能解释为盈利占比。'
        '胜率项在不高于30%时按冻结v4得满分，这不是收益或复刻成功的证明。', '',
        '## 全台账行为与原生名额', '',
        '|版本|首仓中位 2024 / 2025|止损后再买 / 其中10日内|原生剩余冷却窗实际再买|当收浮盈rotate / 全部rotate|新来源留位违规|',
        '|---|---:|---:|---:|---:|---:|']
    for name,facts in accounts.items():
        b=facts['behaviour'];med=' / '.join(pc(b['initial'][y]['median']) for y in ('2024','2025'))
        lines.append(f"|{name}|{med}|{b['stop_then_rebuy']} / {b['stop_then_rebuy_10']}|{b['window_rebuys']}/{b['window_total']}|{b['currently_profitable_rotate']} / {b['rotated']}|{b['reserve_violations']}|")
    lines += ['', '再买是本账户一次止损后首次后续新开多头，不限原点名冷却；因此v5也可能非零。'
        '上方标准发生率表另按原生IE47止损的完整剩余冷却窗量后续信号，保持0/529的基线口径。'
        '首仓用保存的requested_risk与risk_budget还原批次权益，分母包括所有多头来源。'
        '浮盈换出按换仓当收相对当前平均成本；标准发生率按整笔净R，分批止盈后两者可以不同。', '',
        '|年份|原生max_open v5 → L1|差额|L1挡单中持有再观察仓|其中v5原来成交|',
        '|---|---:|---:|---:|---:|']
    for y,items in accounts['L1']['native_pressure'].items():
        r=items['max_open'];lines.append(f"|{y}|{r['v5']} → {r['candidate']}|{r['delta']:+d}|{r['with_retry']}|{r['v5_filled']}|")
    lines += ['', '原生仅ie47_close_pdh，沿PREWORK1.4按实际拒绝原因计数，快照逐项保留在report-evidence.json。'
        'M2保证新来源开仓前持仓少于max_open−1，给原生留一个空位；不保证同日多个原生机会都成交，也不保证资金、权益或原生仓位路径不变。', '',
        '## M3单独与R022对账', '']
    row=result['ablations']['L1__ablation_1']['result']['record']['annual']
    lines += ['L1去掉M1后只剩M2与M3。M2只作用于M1/M7信号，此时没有作用对象，等效v5+M3单独。该消融未单独运行独立G1，只重放并对账选择期读数。', '',
        '|年份|本轮按投入盈亏比|R022未核验读数|本轮收益|R022约数|', '|---|---:|---:|---:|---:|']
    for y,old,oldret in [('2024',5.38,'+336%'),('2025',4.61,'+161%')]:
        lines.append(f"|{y}|{row[y]['payoff_invested']:.4f}|{old:.2f}|{pc(row[y]['return'])}|{oldret}|")
    r=value['roster'];sz=r['size']
    lines += ['', '## 花名册经济学首次测量', '',
        f"502个选择期交易日，名册只数最小/中位/p90/最大为{sz['min']} / {sz['median']:.1f} / {sz['p90']:.1f} / {sz['max']}。"
        f"本人28段前夜在册{r['covered']}/28；逐段标记和完整规模分布见report-evidence.json。", '',
        '|信号入场年|全部原始信号|已平 / end未平|平均毛R|平均费后R|去最好1%笔数|去头部后费后每笔R|',
        '|---|---:|---:|---:|---:|---:|---:|']
    for y,x in r['trials'].items():
        lines.append(f"|{y}|{x['signals']}|{x['closed']} / {x['end']}|{x['mean_r']:+.4f}|{x['net_mean_r']:+.4f}|{x['removed_top1pct']}|{x['net_mean_without_top1pct']:+.4f}|")
    lines += ['', '|段|前夜在册|ADR20|20日均成交额 百万美元|', '|---|---|---:|---:|']
    for row in r['coverage']:
        money=f"{row['turnover20']/1e6:.2f}" if row['turnover20'] is not None else '缺失'
        adr=f"{row['adr20']:.2f}%" if row['adr20'] is not None else '缺失'
        lines.append(f"|{row['key']}|{'是' if row['in_roster'] else '否'}|{adr}|{money}|")
    lines += ['', '此表是无名额、无加仓、无复利的独立1R试单：收盘买，次日起原始止损、跳空取较低开盘、收盘破EMA9退出，沿用原费率。'
        '原始名册信号未与原生去重，账户里的M7会去重并受M2及每日上限。end未平单不进入期望均值；不读2026补齐。'
        '这是名单经济学测量，不能当成可实现账户收益。150%阈值看过本人票后确定，全部仍是选择期样本内。', '',
        '## 任务书勘误与执行边界', '',
        '1. 原生E6c是收盘确认，原生无9>21硬条件；M1/M7按任务书增加此条件。原始止损有1%下限，按前夜ADR一半和5%上限收窄。',
        '2. probe_stop_1r只改未确认仓次日起的实际止损，保留已确认仓confirmed_close_stop；收盘入场当日不回溯止损。M4只移除首仓两倍距离，后续proof现金风险预算2×requested_risk×权益保留。',
        '3. RULES第16行是3R或5R卖15%，不足以证明各卖15%。既有分批、加仓与已确认管理本轮不改。盈利仓绝不换出、无冷却等缺精确原话的内容已在same_name_style标证据不足。',
        '4. 250日记忆作用于爆发区间终点，[d−250,d−10]均包含；60日是固定区间。OBSERVE为最长60日、400日及更高流动性门槛，不能沿用其15/28为新定义验证。',
        '5. M7自身包含留一原生名额，D1不再额外开启M2。当前实现将其作为M1/M7共享留位规则，因此L4只移除显式M2开关仍有名额保护，不能解释为完全移除M2；L1至L3的M2消融不受此耦合。M2工程修正来自PREWORK拦截证据，不是本人原话。',
        '6. 原流程合格后自动跑留出。本轮selection_only明确禁止，若合格也延后晋升完整版本；不改v4、硬线或G1。', '',
        '预检与实现详情见[实现记录](../../R023_IMPLEMENTATION_CN.md)和[预检凭据](../../R023_PREFLIGHT.json)。'
        '两阶段隔离测试首次因报告单测导入flow目录被拒，分开报告测试后通过，守卫未放宽。', '',
        f"报告计算单线程，峰值RSS {value['peak_rss_mib']:.2f} MiB，进程scope上限850 MiB。选择期原面板只读，没有原地覆盖硬链接、新数据或留出运行。", '']
    return '\n'.join(lines)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('round');args=parser.parse_args()
    out=FLOW/'rounds'/args.round/'report-evidence.json'
    if out.exists(): raise ValueError('report evidence already exists')
    value=run(args.round)
    profile.write(out,value)
    (out.parent/'SUPPLEMENT_CN.md').write_text(render(args.round,value),encoding='utf-8')
    print('wrote',out,flush=True)


if __name__=='__main__':main()
