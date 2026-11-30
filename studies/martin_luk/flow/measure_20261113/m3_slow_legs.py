"""Reconstruct five layers from saved v5 executions; never run the account engine."""
from collections import Counter, defaultdict, deque
import json
import math
import re
import sys
from unittest.mock import patch

from . import common as C
import numpy as np

MISSED = {'US.SMR','US.CRCL','US.TEM','US.UPST','US.PL','US.RIVN','US.SOFI','US.FUTU',
          'US.SOUN','US.SMCI','US.OKLO','US.IONQ','US.COIN'}
CONTROL = {'US.HOOD','US.QBTS','US.RGTI'}
OLD = {'无信号': {'US.SMR','US.CRCL'}, '信号晚': {'US.TEM','US.UPST','US.PL','US.RIVN'},
       '没买到': {'US.SOFI','US.FUTU'}, '仓位小': {'US.COIN','US.SOUN'},
       '没拿住': {'US.SMCI','US.OKLO','US.IONQ'}}


def selection_picks(path):
    """Read only the chronological selection prefix of the explicitly supplied picks file."""
    out, day, lines = {}, None, []
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            match = re.match(r'\s*"(\d{4}-\d\d-\d\d)":', line)
            if match:
                if day is not None:
                    out[day] = json.loads(''.join(lines).strip().rstrip(','))
                day = match[1]
                if day > '2025-12-31':
                    break
                lines = [line.split(':',1)[1]]
            elif day is not None:
                if line.strip() == '}':
                    out[day] = json.loads(''.join(lines).strip().rstrip(','))
                    day = None
                    break
                lines.append(line)
        else:
            if day is not None:
                out[day] = json.loads(''.join(lines).strip().rstrip(','))
    return out


def rebuild_selection(p, snapshot, picks):
    from studies.martin_luk import ie47_e1 as IE
    from studies.trader_data.dataset import FolderDataset
    profile = snapshot['selection_profile']
    option = np.load(C.FLOW/'selection_support/options.npy', mmap_mode='r')
    qqq = np.array(snapshot['qqq'],float)
    if option.shape != p['close'].shape:
        raise ValueError('selection-only option input shape differs')
    ds = FolderDataset(C.INPUT/'daily','us')
    with patch.object(IE.SP,'benchmark',return_value=(qqq,{})), \
         patch.object(IE.SP,'option_volume',return_value=(option,{})):
        selected = IE.selection(p,ds,profile=profile,
            progress=lambda message: print('IE47:',message,flush=True))
    differences = [d for d,names in picks.items() if d >= profile['first_signal']
                   and selected['picks'].get(d) != names]
    if differences:
        raise ValueError('unchanged IE47 selection does not reproduce v5 picks: '+str(differences[:10]))
    return selected


def nightly_details(selected,p,picks,profile):
    from studies.martin_luk import ie47_e1 as IE
    codes = list(map(str,p['codes']))
    recent = deque(maxlen=10)
    details = {}
    totals = Counter()
    offset = 0
    for t,indices,scope,raw in zip(selected['night_indices'],selected['kept'],selected['scopes'],selected['raw']):
        day = str(p['days'][t])
        if day not in picks:
            offset += len(indices)
            continue
        values = {name:selected['values'][name][offset:offset+len(indices)] for name in IE.INDICATORS}
        scores = selected['scores'][offset:offset+len(indices)]
        components = {}
        for name in IE.INDICATORS:
            tiny = {'tables':{part:[item for item in profile['tables'][part] if item['name'] == name]
                              for part in ('shared','up','pullback')}}
            components[name] = IE.profile_scores(values,np.full(len(indices),selected['regime'][t]),tiny)
        order = np.argsort(-scores,kind='stable')
        blocked = set().union(*recent) if recent else set()
        eligible = [int(k) for k in order if codes[int(indices[k])] not in blocked]
        ranks = {int(indices[k]): rank+1 for rank,k in enumerate(order)}
        eligible_ranks = {int(indices[k]):rank+1 for rank,k in enumerate(eligible)}
        third = eligible[min(2,len(eligible)-1)] if eligible else None
        _, pct = IE.filter_night(raw)
        by_scope = {int(j):k for k,j in enumerate(scope)}
        by_pool = {}
        for k,j in enumerate(indices):
            component = {name:float(v[k]) for name,v in components.items()}
            gap = {name:float(v[third]-v[k]) for name,v in components.items()} if third is not None else {}
            by_pool[int(j)] = dict(rank=ranks[int(j)], eligible_rank=eligible_ranks.get(int(j)),
                score=float(scores[k]), components=component, third_gap=gap,
                values={name:float(v[k]) for name,v in values.items()},
                third_code=codes[int(indices[third])] if third is not None else None)
        details[t] = dict(pool=by_pool, scope=by_scope, gate_pct=pct,
                          cooldown=blocked.copy(), picked=picks.get(day,[]))
        totals['pool_nights'] += 1
        totals['pool_name_nights'] += len(indices)
        totals['scope_name_nights'] += len(scope)
        totals['uncooldown_pool_not_picked'] += sum(codes[int(j)] not in blocked and codes[int(j)] not in picks[day] for j in indices)
        totals['top3_raw_in_cooldown'] += sum(codes[int(indices[k])] in blocked for k in order[:3])
        recent.append(set(selected['picks'][day]))
        offset += len(indices)
    return details,dict(totals)


def shares_at(trade,day):
    return sum(e['shares']*(1 if e['action'] in ('entry','add') else -1)
               for e in trade['executions'] if e['time'] <= day and e['action'] != 'end')


def remaining(p,leg,d):
    return max(0.,math.log(float(p['close'][leg['peak'],leg['j']])/float(p['close'][d,leg['j']]))/leg['gain'])


def ledger_inputs(overview):
    diagnosis = C.read(C.FLOW/'rounds/R020_DIAGNOSE_V4/results.json')
    if diagnosis['baseline_account']['sha256'] != overview['account_sha256'] or C.sha(C.ACCOUNT) != overview['account_sha256']:
        raise ValueError('full selection account is not the recorded v5 account')
    saved = C.read(C.ACCOUNT)
    account = saved['candidate']
    if account['curve'] != overview['account']['curve'] or account['attempts'] != overview['account']['attempts']:
        raise ValueError('full account differs from v5 overview')
    if len(account['trades']) != len(overview['account']['trades']):
        raise ValueError('full account trade count differs from v5 overview')
    for full,short in zip(account['trades'],overview['account']['trades']):
        for key in ('entry','why','pnl','ret_invested','r','days'):
            if full[key] != short[key]:
                raise ValueError('overview trade fields differ: '+key)
    if any(t['exit'] > '2025-12-31' for t in account['trades']):
        raise ValueError('account exceeds selection period')
    return account,saved['risk_track']


def sizing(p,A,account,track,rules,snapshot):
    ci = {str(c):j for j,c in enumerate(p['codes'])}
    di = {str(d):i for i,d in enumerate(p['days'])}
    lookup = {(t['code'],t['entry']):t for t in account['trades']}
    risk = {(r['code'],r['day']):r for r in track['long_risks']}
    output = {}
    for attempt_index,attempt in enumerate(account['attempts']):
        if not attempt['kind'].startswith('ie47') or attempt['reason'] != 'filled':
            continue
        key = attempt['code'],attempt['day']
        trade = lookup[key]
        r = risk[key]
        equity = trade['risk_budget']/(2*r['requested_risk'])
        gross = 0.
        following = (account['attempts'][attempt_index+1]
                     if attempt_index+1 < len(account['attempts']) else None)
        following_held = ({(h['code'],h['entry']) for h in following['held']}
                          if following and following['day'] == attempt['day'] else set())
        rotated = []
        for held in attempt['held']:
            t = lookup[held['code'],held['entry']]
            quantity = shares_at(t,attempt['day'])
            # The held snapshot is before this attempt. A later same-close rotation
            # has already disappeared from the end-of-day execution sum.
            if t['exit'] == attempt['day'] and t['executions'][-1]['action'] != 'end':
                quantity += t['executions'][-1]['shares']
            if t['exit'] == attempt['day'] and t['why'] == 'rotate' and (held['code'],held['entry']) not in following_held:
                rotated.append(held['code'])
                quantity = 0.
            gross += abs(quantity)*float(p['close'][di[attempt['day']],ci[held['code']]])
        width = trade['risk_pct']
        room = rules['max_gross']*equity-gross
        risk_value = r['requested_risk']*equity/(rules['probe_hard_mult']*width)
        cap_value = rules['max_position']*equity
        entry = next(e for e in trade['executions'] if e['action'] == 'entry')
        actual = entry['price']*entry['shares']
        expected = min(risk_value,cap_value,room)
        scale = float(A['e8_scale'][di[attempt['day']]])
        calculated = rules['risk']*scale*r['multiplier']
        if not math.isclose(expected,actual,rel_tol=1e-7,abs_tol=1e-10):
            raise ValueError(f'saved sizing cannot be reconstructed without engine replay: {key} {expected} != {actual}')
        if not math.isclose(calculated,r['requested_risk'],rel_tol=1e-10):
            raise ValueError('sizing risk decomposition differs: '+str(key))
        limits = {'risk':risk_value,'stock_cap':cap_value,'gross_room':room}
        output[key] = dict(equity_before=equity, risk_fraction=r['requested_risk'],
            risk_cash=r['requested_risk']*equity, stop_width=width, sizing_width=2*width,
            scale=scale, feedback=r['feedback'], stock_stage=r['stage'], multiplier=r['multiplier'],
            market_state=str(snapshot['states'][di[attempt['day']]]),
            risk_position=risk_value/equity, stock_cap=rules['max_position'], gross_room=room/equity,
            actual_position=actual/equity, limiting=min(limits,key=limits.get), rotated=rotated, exact=True)
    return output


def nomination_events(p,picks,book,events):
    di = {str(d):i for i,d in enumerate(p['days'])}
    ci = {str(c):j for j,c in enumerate(p['codes'])}
    triggers = {(int(e[0][1]),int(e[1])):d for d,row in enumerate(book) for e in row}
    nominations = []
    by_code = defaultdict(list)
    for day,names in picks.items():
        for code in names:
            item = dict(night=di[day], code=code, j=ci[code], triggered=triggers.get((di[day],ci[code])))
            nominations.append(item)
            by_code[code].append(item)
    for group in by_code.values():
        for k,item in enumerate(group):
            born,j = item['night'],item['j']
            end = group[k+1]['night'] if k+1 < len(group) else len(p['days'])-1
            breaks = [d for d in range(born+1,end+1) if p['close'][d,j] > p['high'][d-1,j]]
            item.update(first_break=breaks[0] if breaks else None, next_nomination=end,
                        complete=born+5 < len(p['days']))
    return nominations


def global_rates(p,account,nominations,details,nom_stats,sizes,overview):
    attempts = account['attempts']
    ie = [a for a in attempts if a['kind'].startswith('ie47')]
    completed = [n for n in nominations if n['complete']]
    expired = [n for n in completed if n['triggered'] is None]
    late = [n for n in expired if n['first_break'] is not None and n['first_break'] > n['night']+5]
    stop_trades = [t for t in account['trades'] if t['side'] > 0 and t['why'] in ('stop','gap_stop','close_stop')]
    by_code = defaultdict(list)
    for a in ie:
        by_code[a['code']].append(a['day'])
    no_more = [t for t in stop_trades if not any(day > t['exit'] for day in by_code[t['code']])]
    cooldown, no_cooldown_signal = [], []
    di = {str(d):i for i,d in enumerate(p['days'])}
    for t in stop_trades:
        if not t.get('observed') or t['observed'] not in di:
            continue
        end = di[t['observed']]+10
        if di[t['exit']] < end < len(p['days']):
            cooldown.append(t)
            if not any(t['exit'] < day <= str(p['days'][end]) for day in by_code[t['code']]):
                no_cooldown_signal.append(t)
    rows = []
    def add(label,n,d,definition):
        rows.append(dict(mechanism=label,n=n,denominator=d,rate=n/d if d else None,definition=definition))
    add('点名后5日内未形成原生入场信号',len(expired),len(completed),'全部观察窗完整的点名；包括未突破和原生输入/止损不合格')
    add('观察期后才首次突破',len(late),len(completed),'5日内未触发，首次收盘越前高在第6日起、下次点名前；末次截至选择期末')
    add('原始前三名处于10日冷却',nom_stats['top3_raw_in_cooldown'],
        sum(min(3,len(v['pool'])) for v in details.values()),'每个池夜按未排冷却的原始分数前3名逐个计数')
    add('比较范围名夜未通过过滤',nom_stats['scope_name_nights']-nom_stats['pool_name_nights'],
        nom_stats['scope_name_nights'],'实际点名夜的完整周比较范围，以代码和夜逐项计数')
    add('过滤池名夜非冷却仍未点名',nom_stats['uncooldown_pool_not_picked'],
        nom_stats['pool_name_nights'],'实际点名夜的全部过滤池名夜；表示分数和每日3名预算')
    for reason,count in Counter(a['reason'] for a in ie).items():
        add('IE47尝试 '+reason,count,len(ie),'全部IE47入场尝试，不限他的股票')
    add('首笔仓位小于10%',sum(s['actual_position'] < .1 for s in sizes.values()),len(sizes),'全部IE47实际新开多头，以引擎该批次定仓权益计')
    add('首笔由2R风险定仓约束',sum(s['limiting'] == 'risk' for s in sizes.values()),len(sizes),'与30%单票上限、2.8倍杠杆余量同时比较')
    add('首笔由单票上限约束',sum(s['limiting'] == 'stock_cap' for s in sizes.values()),len(sizes),'同上')
    add('首笔由杠杆余量约束',sum(s['limiting'] == 'gross_room' for s in sizes.values()),len(sizes),'同上')
    add('多头止损后至样本末无后续信号',len(no_more),len(stop_trades),'逐笔止损为分母，区间末右删失，后续信号为实际台账IE47尝试')
    add('多头止损后剩余冷却期无后续信号',len(no_cooldown_signal),len(cooldown),'止损发生在点名后第10日以前、且完整剩余冷却期可观察的多头止损')
    longs = [t for t in account['trades'] if t['side'] > 0]
    for reason,count in sorted(Counter(t['why'] for t in longs).items()):
        add('多头整笔终止 '+reason,count,len(longs),'全部实际多头新开交易；end为期末标记')
    add('盈利时换出',sum(t['why'] == 'rotate' and t['r'] > 0 for t in longs),len(longs),'整笔净R为正、终止原因为rotate')
    return rows


def build_legs(p,overview,ceil,details,picks,nominations,account,sizes):
    di = {str(d):i for i,d in enumerate(p['days'])}
    ci = {str(c):j for j,c in enumerate(p['codes'])}
    equity = dict(zip(account['curve']['days'],account['curve']['equity']))
    lookup = {(t['code'],t['entry']):t for t in account['trades']}
    result = []
    for saved in ceil:
        if saved['half'] < 6:
            continue
        code,first,peak = saved['key'].split(':')
        start,end,j = di[first],di[peak],ci[code]
        leg = dict(key=saved['key'],first=start,peak=end,j=j,gain=math.log(float(p['close'][end,j])/float(p['close'][start-1,j])))
        half = max(d for d in range(start,end+1) if remaining(p,leg,d) >= .5)
        if half-start != saved['half']:
            raise ValueError('ceil half-day differs: '+saved['key'])
        begin = start-10
        window_trades = [t for t in account['trades'] if t['code'] == code and t['side'] > 0
                  and t['entry'] <= peak and t['exit'] >= str(p['days'][begin])]
        trades = [t for t in window_trades if t['exit'] >= first]
        attempts = [a for a in account['attempts'] if a['code'] == code and str(p['days'][begin]) <= a['day'] <= peak]
        timeline = []
        for d in range(begin,end+1):
            night = details.get(d)
            score = night['pool'].get(j) if night else None
            gate = None
            if night and j in night['scope']:
                gate = night['gate_pct'][night['scope'][j]].tolist()
            row = dict(day=str(p['days'][d]), offset=d-start, remaining=remaining(p,leg,d),
                       pool=None if night is None else score is not None,
                       rank=score['rank'] if score else None,
                       eligible_rank=score['eligible_rank'] if score else None,
                       cooldown=code in night['cooldown'] if night else False,
                       picked=code in picks.get(str(p['days'][d]),[]),
                       components=score['components'] if score else None,
                       values=score['values'] if score else None,
                       third_gap=score['third_gap'] if score else None,
                       score=score['score'] if score else None,gate_percentiles=gate,
                       break_pdh=bool(p['close'][d,j] > p['high'][d-1,j]),
                       attempts=[a['kind']+':'+a['reason'] for a in attempts if a['day'] == str(p['days'][d])],
                       events=[])
            for t in window_trades:
                for e in t['executions']:
                    if e['time'] == row['day']:
                        row['events'].append(dict(action=e['action'],price=e['price'],shares=e['shares']))
            timeline.append(row)
        leg_noms = []
        for n in nominations:
            if n['code'] != code or not begin <= n['night'] <= end:
                continue
            leg_noms.append(dict(night=str(p['days'][n['night']]),remaining=remaining(p,leg,n['night']),
                trigger=str(p['days'][n['triggered']]) if n['triggered'] is not None else None,
                expiry=str(p['days'][min(n['night']+5,len(p['days'])-1)]),
                complete=n['complete'],first_break=str(p['days'][n['first_break']]) if n['first_break'] is not None else None))
        attempt_detail = []
        for a in attempts:
            held = []
            for h in a['held']:
                t = lookup[h['code'],h['entry']]
                held.append(dict(code=h['code'],entry=h['entry'],exit=t['exit'],r=t['r'],why=t['why'],kind=t['kind'],side=t['side']))
            attempt_detail.append(dict(day=a['day'],kind=a['kind'],reason=a['reason'],positions=a['positions'],held=held))
        trade_detail = []
        for t in trades:
            later = [a for a in attempts if a['kind'].startswith('ie47') and t['exit'] < a['day'] <= str(p['days'][half])]
            trade_detail.append(dict(entry=t['entry'],exit=t['exit'],why=t['why'],r=t['r'],
                exit_remaining=remaining(p,leg,di[t['exit']]) if t['exit'] <= peak else 0.,
                exit_after_peak=t['exit'] > peak,
                executions=t['executions'],size=sizes.get((t['code'],t['entry'])),
                observed=t.get('observed'),confirmed_day=t.get('confirmed_day'),proof_adds=t.get('proof_adds',0),
                future_to_half=[dict(day=a['day'],reason=a['reason']) for a in later]))
        weights = []
        for d in range(start,end+1):
            day = str(p['days'][d])
            shares = sum(shares_at(t,day) for t in trades if t['entry'] <= day <= t['exit'])
            weights.append(shares*float(p['close'][d,j])/equity[day])
        max_weight = max(weights,default=0.)
        if not math.isclose(max_weight*100,saved['w'],abs_tol=.051):
            raise ValueError('saved maximum segment weight differs: '+saved['key'])
        original = next(s for s in overview['segments'] if s['key'] == saved['key'])
        if saved['cap'] >= 50:
            category = '走通'
        elif original['signal_day'] is None:
            category = '无信号'
        elif remaining(p,leg,di[original['signal_day']]) < .5:
            category = '信号晚'
        elif original['first_fill'] is None or remaining(p,leg,di[original['first_fill']]) < .5:
            category = '没买到'
        elif max_weight < .1:
            category = '仓位小'
        else:
            category = '没拿住'
        old = next((k for k,v in OLD.items() if code in v),'走通')
        result.append(dict(key=saved['key'],first=first,peak=peak,half_day=str(p['days'][half]),half_offset=saved['half'],
            capture=saved['cap']/100,max_weight=max_weight,start_pool=overview['start_pools'][saved['key']],
            signal=original['signal_day'],fill=original['first_fill'],category=category,old_category=old,
            timeline=timeline,nominations=leg_noms,attempts=attempt_detail,trades=trade_detail))
    return result


def run():
    C.guard()
    before = C.resources()
    p, f, overview = C.load()
    ceil = C.read(C.CEIL)
    slow = [r for r in ceil if r['half'] >= 6]
    if len(slow) != 16 or {r['key'].split(':')[0] for r in slow} != MISSED|CONTROL:
        raise ValueError('brief slow-group identity differs; stop measurement three')
    snapshot = C.read(C.INPUT/'selection-inputs.json')
    if snapshot['end'] != '2025-12-31' or max(snapshot['calendar']) > '2025-12-31':
        raise ValueError('snapshot exceeds selection cutoff')
    picks = {snapshot['calendar'][int(k)]:v for k,v in snapshot['picks'].items() if snapshot['calendar'][int(k)] >= '2023-12-29'}
    reference = selection_picks(C.ROOT/'studies/martin_luk/reports/s0_work/picks/IE47.json')
    if any(reference.get(d,[]) != v for d,v in picks.items()):
        raise ValueError('supplied IE47 picks differ from actual v5 picks')
    account,track = ledger_inputs(overview)
    from studies.martin_luk import rflow_evaluator as E, ie47_e1 as IE
    A = E.market(snapshot)
    book,_,events = IE.entry_book(A,picks,**IE.E6['E6c'])
    offered = [(str(p['days'][d]),str(p['codes'][e[1]])) for d,row in enumerate(book) for e in row
               if str(p['days'][d]) >= '2024-01-01']
    actual = [(a['day'],a['code']) for a in account['attempts'] if a['kind'].startswith('ie47')]
    if Counter(offered) != Counter(actual):
        raise ValueError('unchanged E6c offers differ from v5 IE47 attempts')
    rules = C.read(C.FLOW/'frozen/merge/R020_M2.json')['rules']
    sizes = sizing(p,A,account,track,rules,snapshot)
    print('v5 offers and sizing matched',len(offered),len(sizes),flush=True)
    selected = rebuild_selection(p,snapshot,picks)
    details,nom_stats = nightly_details(selected,p,picks,snapshot['selection_profile'])
    nominations = nomination_events(p,picks,book,events)
    legs = build_legs(p,overview,ceil,details,picks,nominations,account,sizes)
    result = dict(slow_identity_matched=True,picks_matched=True,full_account_matched=True,
                  offers_matched=True,sizing_matched=len(sizes),nominations=len(nominations),
                  average_filter_pool=nom_stats['pool_name_nights']/nom_stats['pool_nights'],
                  legs=legs,counts=dict(Counter(x['category'] for x in legs)),
                  rates=global_rates(p,account,nominations,details,nom_stats,sizes,overview),
                  resources_before=before,resources_after=C.resources(),
                  sources=C.provenance([C.ACCOUNT,C.INPUT/'selection-inputs.json',C.FLOW/'overview-account-v5.json',
                    C.FLOW/'rounds/R020_DIAGNOSE_V4/results.json',C.FLOW/'overview-diagnosis.json',C.CEIL,
                    C.FLOW/'selection_support/options.npy',C.INPUT/'daily/us/bars_raw.csv.gz',
                    C.INPUT/'daily/us/actions.csv.gz',C.FLOW/'frozen/merge/R020_M2.json',
                    C.ROOT/'studies/martin_luk/ie47_e1.py',C.ROOT/'studies/trader_replication/standard_indicators.py']))
    C.write('m3',result)
    print('M3',result['counts'],'sizing checked',len(sizes),'peak RSS',result['resources_after']['peak_rss_mib'],flush=True)


def factor_reason(row):
    if row['pool'] is None:
        return 'IE47 尚未启用'
    if not row['pool']:
        if row['gate_percentiles'] is None:
            return '不在完整周比较范围'
        gates = ('历史','ADR','期权量','离20日低点')
        cutoff = (.6,.7,.8,.5)
        failed = [f'{name} {C.fmt(x)}<{limit}' if x is not None and x < limit else name+'缺失'
                  for k,(name,x,limit) in enumerate(zip(gates,row['gate_percentiles'],cutoff))
                  if (x is None and k != 0) or (x is not None and x < limit)]
        return '；'.join(failed) or '过滤未通过'
    if row['picked']:
        return '点名'
    positive = sorted(((k,v) for k,v in row['third_gap'].items() if v > 1e-6),key=lambda item:-item[1])
    text = '；'.join(f'{k}差{v:.3f}' for k,v in positive) or '同分稳定次序/资格'
    return ('10日冷却；' if row['cooldown'] else '')+text


def mechanism(leg):
    code = leg['key'].split(':')[0]
    if code in ('US.SMR','US.TEM'):
        return '触发层', '点名时间、5日观察窗和冷却', '点名后的有效观察窗口与突破时点衔接机制'
    if leg['category'] == '走通':
        return '点名、触发和入场均来得及，仓位达到10%，实际持有覆盖半段', '后续仍有退出和再试', '不适用，作为走通对照'
    if leg['category'] == '无信号':
        return '点名层', '完整周比较范围与历史过滤门槛', '及时窗口内获得过滤资格和点名的机制'
    if leg['category'] == '信号晚':
        return '点名层', '过滤资格、排序与点名后才能开始触发观察', '及时获得点名和后续入场资格的机制'
    if leg['category'] == '没买到':
        reasons = Counter(a['reason'] for a in leg['attempts'] if a['day'] <= leg['half_day'])
        return '名额层', '、'.join(f'{k}={v}' for k,v in reasons.items()), '已有及时信号进入账户的名额和每日入场许可机制'
    if leg['category'] == '仓位小':
        return '仓位层', '窄风险预算、2R定仓与确认加仓链；具体限制见定仓表', '试仓后形成足够有效仓位的机制'
    secondary = {'US.SMCI':'首笔止损，第二笔climax退出',
                 'US.OKLO':'首笔止损，第二次及时入场仓位很小',
                 'US.IONQ':'盈利持仓被rotate换出，下一次触发已晚'}
    return '持有层', secondary.get(code,'退出后的点名和触发空窗'), '退出、重新点名和重新入场之间的衔接机制'


def leg_evidence(leg):
    """Describe observed dates and amounts, without proposing a new rule."""
    before = [r for r in leg['timeline'] if r['day'] <= leg['half_day']]
    pool = [r for r in before if r['pool']]
    eligible = [r for r in pool if r['eligible_rank'] is not None]
    text = [f"到半段截止日，窗口内有{len(pool)}个夜晚在过滤池，"
            + (f"最佳原始名次{min(r['rank'] for r in pool)}，" if pool else '')
            + (f"最佳可点名名次{min(r['eligible_rank'] for r in eligible)}。" if eligible else '没有可用点名名次。')]
    code = leg['key'].split(':')[0]
    if code == 'US.SMR':
        text.append('1月6日已点名，5日观察最后一天是1月14日；首次收盘突破在1月15日，已过期且仍在冷却。后面1月23日再点名，原生触发在峰日之后。旧分类“无信号”是结果状态，主要卡点在触发观察窗。')
    elif code == 'US.CRCL':
        text.append('起涨日尚不在完整周比较范围，后续进入比较范围后仍未过历史分位门槛，整个窗口没有点名。')
    elif code == 'US.TEM':
        text.append('1月27日首次点名时还剩55.9%，收盘突破在1月30日；仍在5日观察内，却已晚于1月29日的半段截止。没有发生观察期过期。')
    elif code in ('US.UPST','US.PL','US.RIVN'):
        first = leg['nominations'][0] if leg['nominations'] else None
        if first:
            text.append(f"本窗口首次点名{first['night']}，还剩{C.fmt(first['remaining'],True)}，原生触发{first['trigger'] or '无'}。")
        if code == 'US.RIVN':
            text.append('点名恰在半段截止日收盘，观察从次日开始。窗口内11月21日的filled是s_Z15空头，不能计成这段多头买到。')
    elif leg['category'] == '没买到':
        attempts = [a for a in leg['attempts'] if a['kind'].startswith('ie47') and a['day'] <= leg['half_day']]
        text.append('及时窗口的原生尝试为'+ '；'.join(f"{a['day']} {a['reason']}，当时{a['positions']}个持仓" for a in attempts)+'。')
    if leg['trades']:
        first = min(leg['trades'],key=lambda t:t['entry'])
        if first['size']:
            s=first['size']
            text.append(f"段内首笔{first['entry']}投入{C.fmt(s['actual_position'],True)}，请求风险{C.fmt(s['risk_fraction'],True)}，"
                        f"止损距离{C.fmt(s['stop_width'],True)}，按两倍距离定仓；限制项为{s['limiting']}。"
                        f"段内最大收盘仓位{C.fmt(leg['max_weight'],True)}。")
        for t in leg['trades']:
            if t['exit'] <= leg['half_day']:
                later = t['future_to_half']
                text.append(f"{t['exit']}因{t['why']}退出，整笔{t['r']:+.2f}R，段还剩{C.fmt(t['exit_remaining'],True)}；"
                            + ('半段截止前后续信号为'+ '；'.join(a['day']+' '+a['reason'] for a in later)+'。' if later else '此后至半段截止没有原生买入信号。'))
        if leg['category'] == '走通':
            winning = max(leg['trades'],key=lambda t:t['r'])
            text.append(f"主要持仓{winning['entry']}入场，{winning['confirmed_day'] or '未确认'}确认，"
                        f"后续成功金字塔加仓{winning['proof_adds']}次，至{winning['exit']}以{winning['why']}离场，"
                        f"整笔{winning['r']:.2f}R；按段内现金流和仓位计算吃到{C.fmt(leg['capture'],True)}。")
    return ' '.join(text)


def render(result):
    lines = ['## 3. 慢组16段的逐层时间线', '',
        'ceil.json 的 half≥6 恰好16段，名单完全一致。half 为他买入日后第0日起的交易日偏移。概览省略了交易代码和离场字段，因此读取指定 R020_DIAGNOSE_V4/results.json 指向的完整选择期账户；文件 SHA256 与概览 account_sha256 一致，逐笔已有字段、权益和尝试全部核对。没有运行账户引擎。', '',
        f"实际 v5 点名与指定 IE47.json 的选择期前缀逐晚一致。使用冻结 profile、选择期 QQQ、期权量和日线支持文件原样调用 IE47.selection，逐晚点名再次完全一致。平均过滤池 {result['average_filter_pool']:.1f} 只；原样调用 E6c entry_book 与全部1124次IE47尝试对应。{result['sizing_matched']} 笔实际开多的定仓公式全部与成交额逐笔相符。", '',
        '原始池名次尚未排除冷却票；可点名名次排除前10个交易夜已点名的票，前3名点名。差项为该票与当晚第三个可点名者之间的正向加权分数差，全部七项的原值、贡献和差额保存在 out/m3.json。差项不表示因果归因。', '',
        '定仓按原引擎该次入场批次的权益计算。权益由已保存 risk_budget / (2×requested_risk) 还原；成交额=min(请求风险额 / (2×原始止损百分比), 30%×权益, 2.8×权益−当时已占总仓位)。同批次的权益基数固定，持仓和杠杆余量随逐笔成交变化；按尝试快照及实际rotate成交还原先后。请求风险比例=0.5%×E8市况缩放×min(3,反馈档×个股阶段档)。B4标签另列，未把它当作E8缩放。', '',
        '逐夜表覆盖起涨日前10个交易日到峰日。半段截止日之后仍列示，但不能把之后的信号算及时。收盘突破只表示当日价格条件；要有前夜有效观察名单才会形成我们的入场尝试。', '']
    lines += C.table(['段','最晚仍剩半段','第几天','已有分类','重建分类','实际吃到','段内最大仓位'],
        [[x['key'],x['half_day'],x['half_offset'],x['old_category'],x['category'],C.fmt(x['capture'],True),C.fmt(x['max_weight'],True)]
         for x in result['legs']])
    missed = [x for x in result['legs'] if x['category'] != '走通']
    lines += C.table(['主要损失分类','梳理文档2.2','本次'],
        [[k,len(v),sum(x['category'] == k for x in missed)] for k,v in OLD.items()])
    lines += ['上表复现旧的到达状态。按机制归到五层后如下，不能把“无信号”一律归给点名。', '']
    lines += C.table(['主要损失层','段数','段'],
        [[layer,len(items),'、'.join(x['key'].split(':')[0] for x in items)]
         for layer in ('点名层','触发层','名额层','仓位层','持有层')
         if (items := [x for x in missed if mechanism(x)[0] == layer])])
    lines += ['口径对应：SMR虽然段内没有原生信号，但1月6日已经点名，1月15日突破晚于1月14日观察截止，归触发层；CRCL无过滤资格归点名层。TEM已及时点名但突破慢一天，归触发层；UPST、PL、RIVN归点名层。因此旧的“无信号2、信号晚4”在机制上变成“点名4、触发2”，其余三层计数一致。', '']
    differences = [x for x in missed if x['category'] != x['old_category']]
    lines += [('分类差异：'+ '；'.join(x['key']+' '+x['old_category']+'→'+x['category'] for x in differences))
              if differences else '13段分类计数与梳理文档2.2一致。', '',
              '### 3.1 整份 v5 台账的机制频率', '']
    lines += C.table(['机制','发生/分母','比例','分母与观察窗'],
        [[r['mechanism'],f"{r['n']}/{r['denominator']}",C.fmt(r['rate'],True),r['definition']] for r in result['rates']])
    lines += ['“段内再无机会”只有28段有预先给定的段窗口，不能把其他票虚构成段。全台账分别报告止损后至选择期末、以及完整剩余10日冷却期内的后续信号率；前者有右删失。各段止损后至半段截止日的实际机会逐笔列在下文。', '']
    for number,leg in enumerate(result['legs'],2):
        primary,secondary,needed = mechanism(leg)
        lines += [f"### 3.{number} {leg['key']}", '',
            f"他买入日 {leg['first']}，半段截止 {leg['half_day']}，峰日 {leg['peak']}。起涨日在过滤池：{'是' if leg['start_pool'] else '否'}。首个原生信号 {leg['signal'] or '无'}，首次成交 {leg['fill'] or '无'}。", '',
            f"主要损失层：{primary}。次要层：{secondary}。所涉及机制类别：{needed}。", '',
            leg_evidence(leg), '',
            '点名与5日观察：', '']
        lines += C.table(['点名夜','当时剩余','原生触发日','观察最后一天','观察结果','到下次点名前首次价格突破'],
            [[n['night'],C.fmt(n['remaining'],True),n['trigger'] or '无',n['expiry'],
              '已触发' if n['trigger'] else '过期' if n['complete'] else '样本末未满5日',n['first_break'] or '无'] for n in leg['nominations']])
        if leg['nominations']:
            n=leg['nominations'][0]
            lines += [f"本窗口首次点名 {n['night']}，当时剩余 {C.fmt(n['remaining'],True)}。", '']
        else:
            lines += ['本窗口没有点名。', '']
        lines += ['逐夜点名、触发和持有事件：', '']
        lines += C.table(['夜/日','相对起涨日','还剩','过滤池','原始/可点名名次','冷却','越前高','点名差项或过滤失败项','尝试/成交事件'],
            [[r['day'],r['offset'],C.fmt(r['remaining'],True),
              '未启用' if r['pool'] is None else '是' if r['pool'] else '否',
              f"{r['rank'] or '—'}/{r['eligible_rank'] or '—'}",'是' if r['cooldown'] else '否',
              '是' if r['break_pdh'] else '否',factor_reason(r),
              '；'.join(r['attempts']+[e['action']+'@'+C.fmt(e['price']) for e in r['events']]) or '—'] for r in leg['timeline']])
        lines += ['每次尝试和当时名额：', '']
        lines += C.table(['尝试日','kind','reason','已开仓数','当时占位及最终整笔R'],
            [[a['day'],a['kind'],a['reason'],a['positions'],
              '；'.join(f"{h['code']}({'多' if h['side'] > 0 else '空'}，{h['entry']}→{h['exit']}，{h['r']:+.2f}R，{h['why']})" for h in a['held']) or '无']
             for a in leg['attempts']])
        lines += ['实际交易及止损后到半段截止日的后续机会。R为 v5 已保存的整笔净R，包含加减仓与费用；与测量一独立1R试仓不同。', '']
        lines += C.table(['入场','确认','金字塔加仓次数','离场','原因','整笔R','退出时段还剩','之后至半段截止的实际信号'],
            [[t['entry'],t['confirmed_day'] or '无',t['proof_adds'],t['exit'],t['why'],C.fmt(t['r']),C.fmt(t['exit_remaining'],True)+('，峰后' if t['exit_after_peak'] else ''),
              '；'.join(a['day']+' '+a['reason'] for a in t['future_to_half']) or '无'] for t in leg['trades']])
        lines += ['首笔和后续每次新开仓的定仓分解。风险额以初始账户权益=1为单位，权益分母为引擎当批次定仓基数：', '']
        lines += C.table(['入场','请求风险/权益','风险额','止损距离','定仓距离','E8缩放','反馈/个股阶段','B4档','风险允许仓位','杠杆余量/权益','单票上限','实开仓位','限制项'],
            [[t['entry'],C.fmt(s['risk_fraction'],True),C.fmt(s['risk_cash'],digits=6),
              C.fmt(s['stop_width'],True),C.fmt(s['sizing_width'],True),C.fmt(s['scale']),
              f"{s['feedback']}/{s['stock_stage']}",s['market_state'],
              C.fmt(s['risk_position'],True),C.fmt(s['gross_room'],True),C.fmt(s['stock_cap'],True),
              C.fmt(s['actual_position'],True),s['limiting']]
             for t in leg['trades'] if (s := t['size']) is not None])
    return lines


def report():
    from . import m1_trial_cost as M1, m2_theme as M2
    one,two,three = (C.read(C.OUT/(name+'.json')) for name in ('m1','m2','m3'))
    checks = C.read(C.OUT/'verification.json')
    x=one['variants']['words']['groups']['all']['all']['X9']
    y=one['variants']['existing']['groups']['all']['all']['X9']
    lines = ['# Martin 搜索空间的三个只读测量（2026-11-13）','',
        '## 0. 三个问题的结论','',
        f"日K小试仓的失败很频繁。原话止损下，X9次日止损 {C.fmt(x['stop_d1'],True)}，3日内止损 {C.fmt(x['stop_d3'],True)}，亏损单平均 {x['loss_mean_r']:.2f}R；平均 {x['mean_r']:.2f}R，但前1%贡献总R的 {C.fmt(x['top1_contribution'],True)}。现有1%最小止损版平均 {y['mean_r']:.2f}R。0.5%权益风险对应的隐含仓位中位 {C.fmt(x['position_median'],True)}，这里的“小风险”并不等于小投入。这些逐笔结果没有回答账户能否承受同时试仓的宽度。", '',
        '同组票一起出现，没有在这28段上改善及时覆盖。rvol前4名覆盖14段、gain_adr前4名覆盖13段；行业成组优先为10段，相关同伴成组优先为11段。只看各段第一个及时信号日，原基线都是5段，行业成组为4段、相关同伴为3段。', '',
        '慢组16段核对无误。13个未吃到的段仍分为无信号2段、信号晚4段、没买到2段、仓位小2段、没拿住3段。完整台账能追到过滤、冷却、5日观察、入场拒绝、2R风险定仓和退出后的信号空窗；HOOD、QBTS、RGTI三段在同一链条上走通。逐夜和逐笔证据见第3节。', '',
        '本次仅用2023年暖机和2024—2025年评测数据，没有开策略轮、改候选或判定转正。没有读取2026账户、段表或行情，没有访问OpenD或联网。', '']
    lines += M1.render(one)+M2.render(two)+render(three)
    lines += ['## 4. 保留意见','',
        '- 排序指标是在同一批28段上从9个指标中看出来的，排序优势可能偏乐观。这次没有寻找新指标或参数。',
        '- 行业分类是2026年10月静态快照，含事后信息，缺失分类较多。相关同伴使用前夜60日收益，只代表价格同行。',
        '- 逐笔加总不是账户回测，没有名额、杠杆上限和复利。0.5%风险是机械换算，隐含投入可以很高。',
        '- 日K假设从入场次日起，最低价触及止损即成交，价格取min(开盘,止损)。它忽略盘中路径、停牌、流动性、手续费和额外滑点；跳空可亏超过1R。EMA退出含当天收盘并按当天收盘成交。',
        '- 原话没有最小止损距离，很窄的R会把个别普通价格涨幅放大成很高的R。前1%贡献率与现有1%最小距离版并列报告，没有以账户约束压缩这些单子。',
        '- 样本只有28段，2024年9段；他的及时信号对照数量很少，重复信号彼此相关。',
        '- 2025年末未平仓按12月31日结算，60日MFE窗口不足的信号单独计数。止损后至样本末的信号缺失率有右删失。',
        '- 当晚第三名的因子差只是分数拆解，不是反事实或因果证明；占位者最终R不等于当日换仓的增量收益。', '',
        '## 5. 定义偏差与任务书错误','',
        '1. 原话止损与现有算法不同。现有 close_stop/E6c 带1%最小距离，probe_stop_1r 使用传入 stop0。已按要求两种都算，原话版为主表。',
        '2. overview-account-v5.json 的 trades 省略代码、exit、完整 executions 等字段。按其 account_sha256 和指定诊断文件的路径引用，补读完全相同的选择期完整账户。不是重跑账户。',
        '3. “前3才点名”还要排除10日冷却票。逐夜表同时列原始池名次和可点名名次；低于原始前3仍可能因前排冷却而被点名。',
        '4. PEER 复用原始 peer_groups 函数和 H1 的逐中心调用方式，以本题前夜宽池为输入。直接同伴关系可重叠，没有复刻 active_groups 的月强度资格和互斥星组筛选；任务书指定函数与所引用的上层筛选不是同一个输出。这里按“相关同伴组”的最接近原话读法执行。',
        '5. IE47 first_signal 为2023-12-29。SMCI时间线前10个交易日中更早的夜晚不在系统启用期，池与名次标“未启用”，没有更改 first_signal 补造历史点名。',
        '6. “段内再无机会”在全台账的非28段股票上没有给定段边界。没有自造段；全台账用明确的剩余冷却期和样本末两个窗口描述，原28段的半段截止窗口逐笔列出。',
        '7. 每年合计R按入场年归属，允许跨年持有；未平仓宽度按收盘处理后存量统计。分位档采用稳定序位等分，同值按代码排定。原话未指定这些边界，均已固定后运行。',
        '8. 整份台账包含118次s_Z15空头尝试。逐段尝试表保留kind和多空属性，不把空头filled当成该段多头买到。仓位使用原引擎同批次固定的定仓权益基数，非扣完该批次所有费用后的日终权益。', '',
        '## 6. 验证与复现','']
    lines += C.table(['检查','测试数','失败','错误','结果'],
        [[k,v['tests'],v['failures'],v['errors'],'通过' if v['ok'] else '未通过'] for k,v in checks['suites'].items()])
    lines += C.table(['测量','线程数','峰值RSS MiB'],
        [[name,data['resources_after']['threads'],C.fmt(data['resources_after']['peak_rss_mib'])]
         for name,data in (('M1',one),('M2',two),('M3',three))])
    lines += ['所有输入面板均 np.load(..., mmap_mode="r")，只读映射。计算按股票块或日期进行，没有全市场N×N矩阵。脚本审计钩子禁止网络、子进程以及交付目录之外的写入，数据读入只允许指定选择期路径。输入SHA256见各结果JSON。', '',
        '代码与结果位于 `measure_20261113/` 和其 `out/`。结果JSON单文件均小于5MB，逐信号明细不落盘；M3只保留任务指定16段的时间线。以下命令均在仓库根目录运行。', '',
        '```bash',
        'export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.common --verify',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.m1_trial_cost',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.m2_theme',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.m3_slow_legs',
        '/opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.measure_20261113.m3_slow_legs --report',
        '```','']
    C.REPORT.write_text('\n'.join(lines),encoding='utf-8')


if __name__ == '__main__':
    try:
        report() if sys.argv[1:] == ['--report'] else run()
    except Exception as error:
        print('MEASURE_BLOCKED: '+str(error),flush=True)
        raise
