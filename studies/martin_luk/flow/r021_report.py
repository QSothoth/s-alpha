"""Render the R021 task tables from fixed selection accounts; no strategy evaluation."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

import numpy as np

from studies.martin_luk import rflow_credibility as C, rflow_focus as F
from studies.martin_luk.flow.rescore_v4 import read_account, sha
from studies.trader_replication import funnel
from studies.trader_replication.rflow import profile, rounds, scoring

FLOW = Path(__file__).resolve().parent
YEARS = ('2024', '2025')
STOPS = ('stop', 'gap_stop', 'close_stop')


def fmt(value, spec='.2f'):
    return format(value, spec) if value is not None else '—'


def trade_key(t):
    return t['code'], t['entry'], t['side']


def invested(trades):
    closed = [t for t in trades if t['why'] != 'end']
    wins = [t['ret_invested'] for t in closed if t['ret'] > 0]
    losses = [t['ret_invested'] for t in closed if t['ret'] < 0]
    mean = lambda rows: float(np.mean(rows)) if rows else None
    return dict(n=len(trades), closed=len(closed), win=len(wins)/len(closed) if closed else None,
                payoff=mean(wins)/abs(mean(losses)) if wins and losses else None,
                winner_mean=mean(wins), loser_mean=mean(losses),
                loser_median=float(np.median(losses)) if losses else None,
                pnl=sum(t['pnl'] for t in trades))


def annual_risk(account, year):
    curve = account['curve']
    pairs = [(d,v) for d,v in zip(curve['days'], curve['equity']) if d.startswith(year)]
    prior = [v for d,v in zip(curve['days'], curve['equity']) if d < year+'-01-01']
    eq = np.array([prior[-1] if prior else 1., *[v for d,v in pairs]])
    daily = eq[1:]/eq[:-1]-1
    worst = int(np.argmin(daily))
    return dict(drawdown=float(np.max(1-eq/np.maximum.accumulate(eq))),
                worst=float(daily[worst]), worst_day=pairs[worst][0])


def evidence(account, baseline, leg):
    code, start, end = leg['code'], leg['first_date'], leg['peak_date']
    own = [t for t in account['trades'] if t['side'] > 0 and t['code'] == code]
    base = {trade_key(t):t for t in baseline['trades'] if t['side'] > 0 and t['code'] == code}
    notes = []
    for t in own:
        if start <= t['entry'] <= end and t['kind'] in F.KINDS:
            before = [p for p in own if p['entry'] < t['entry'] and p['exit'] <= t['entry']]
            prior = max(before, key=lambda p:p['exit']) if before else None
            notes.append(('再买买回' if t['kind'] == F.K1 else '点名回调买入')+' '+t['entry']+
                         (f"（前次{prior['exit']} {prior['why']}）" if prior else ''))
        original = base.get(trade_key(t))
        if original and t['why'] in STOPS and start <= t['exit'] <= end and t['exit'] < original['exit']:
            notes.append(f"窄止损洗掉 {t['entry']}→{t['exit']} {t['why']}，v5至{original['exit']}")
    for a in account.get('attempts', []):
        if a['code'] != code or not start <= a['day'] <= end or a['reason'] not in ('daily_long','max_open','risk_or_gross'):
            continue
        earlier = []
        for b in account['attempts']:
            if b is a:
                break
            if b['day'] == a['day'] and b['kind'] in F.KINDS and b['reason'] == 'filled':
                earlier.append(b['code'])
        held = [h['code'] for h in a.get('held', []) if h['kind'] in F.KINDS]
        if earlier or held:
            notes.append(f"{a['day']} {a['reason']}；再买已成交/持有 {','.join(sorted(set(earlier+held)))}")
    return '；'.join(dict.fromkeys(notes)) or '无新增买回或提前止损凭据；变化来自原信号成交/仓位与账户路径'


def year_pnl(trade, year, A, days, columns, costs):
    code, side = trade['code'], trade['side']
    ydays = [i for i,d in enumerate(days) if d.startswith(year)]
    first, last = ydays[0], ydays[-1]
    shares, start_shares, cash = 0., 0., 0.
    for ex in trade['executions']:
        if ex['action'] == 'end':
            continue
        buy = ex['action'] in ('entry','add')
        change = ex['shares'] * (1 if buy else -1)
        if ex['time'] < days[first]:
            start_shares += change
        if ex['time'] <= days[last]:
            shares += change
        if not days[first] <= ex['time'] <= days[last]:
            continue
        actual_buy = buy if side > 0 else not buy
        cash += ex['price']*ex['shares']*(-(1+costs['buy_cost']) if actual_buy else 1-costs['sell_cost'])
    col = columns[code]
    mark = lambda quantity, d: 0. if abs(quantity) < 1e-12 else quantity*float(A['close'][d,col])*side
    return cash+mark(shares,last)-mark(start_shares,first-1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('round')
    args = parser.parse_args()
    folder, cfg = FLOW/'rounds'/args.round, profile.load(FLOW, selection_only=True)
    result, plan = profile.read(folder/'result.json'), profile.read(folder/'plan.json')
    state = rounds.state(FLOW)
    inputs = rounds.input_path(FLOW, state['rounds'][args.round])
    snapshot = profile.read(inputs/'selection-inputs.json')
    A = {k:np.load(Path(snapshot['panel'])/(k+'.npy'),mmap_mode='r') for k in ('days','codes','close')}
    days = list(map(str,A['days']))
    dates, columns = {d:i for i,d in enumerate(days)}, {str(c):j for j,c in enumerate(A['codes'])}
    base_path = FLOW/'rounds/R020/work/selection-account-M2.json'
    base = read_account(base_path,'candidate')
    accounts, records, paths = {'v5':base}, {}, {'v5':base_path}
    first = next(iter(result['candidates'].values()))
    records['v5'] = first['reference']
    for name, item in result['candidates'].items():
        path = folder/'work'/f'selection-account-{name}.json'
        accounts[name], records[name], paths[name] = read_account(path,'candidate'), item['record'], path
    for name, item in result['ablations'].items():
        records[name] = item['result']['record']
        if item.get('equivalent_to_reference'):
            accounts[name], paths[name] = base, base_path
        elif item.get('reused_from'):
            accounts[name], paths[name] = accounts[item['reused_from']], paths[item['reused_from']]
        else:
            path = folder/'work'/f'selection-account-{name}.json'
            accounts[name], paths[name] = read_account(path,'candidate'), path
    best = max(plan['candidates'],key=lambda n:scoring.match_score(records[n],cfg)['score'])
    selected = result['selected']
    scores = {n:scoring.match_score(v,cfg) for n,v in records.items()}
    robust = profile.read(folder/'work/robustness.json')
    candidate, base = accounts[best], accounts['v5']
    deltas = {n:robust[best][n]['score']['score']-robust['v5'][n]['score']['score'] for n in ('L1','L2','L2.8')}
    top = C.increments(candidate,base)
    net = candidate['curve']['equity'][-1]-base['curve']['equity'][-1]
    credible = all(v>0 for v in deltas.values()) and C.without_top(candidate,base)>0
    L = [f'# {args.round}：领涨股回调再买与试仓原止损', '',
         (f"{selected} 转正。" if selected else '三个候选均未转正，保留 v5。')+
         f"最高分为 {best} {scores[best]['score']:.2f}，相对 v5 {scores[best]['score']-scores['v5']['score']:+.2f} 分。"+
         f"三档分差同正：{'是' if all(v>0 for v in deltas.values()) else '否'}；去最大一笔增量后总增量仍正：{'是' if C.without_top(candidate,base)>0 else '否'}。", '',
         '本轮所有设计证据来自 2024–2025 同一选择期，是同段拟合。2025 三段待定不进入 19 段分母。R021 因原大文件的 live 字面量静态扫描中止，未运行候选；本轮为首次修复后重开，候选与判定未变。', '',
         '## 候选与全部逐叶消融', '',
         '| 配置 | v4两年分 | 年份 | 年度分 | 收益项 | 覆盖项 | 盈亏比项 | 胜率项 | 多空项 |',
         '|---|---:|---|---:|---:|---:|---:|---:|---:|']
    for name, record in records.items():
        for y in YEARS:
            s=scores[name]['annual'][y]
            L.append('| '+' | '.join([name,fmt(scores[name]['score']),y,fmt(s['score'])]+
                [fmt(s['parts'][k]['score']) for k in ('return','coverage','payoff','win','short')])+' |')
    L += ['', '2024 本人公开多空样本不足 30 笔，多空项不计，其余权重按标准放大。分项分数均为 0–100。', '',
          '| 配置 | 年份 | 收益 | 半段以上 | 有效覆盖均分 | 峰前持有旧口径 | 笔数/平仓 | 胜率 | 投入盈亏比 | 赢单平均 | 亏损平均 | 亏损中位 | 年内最大回撤 | 最差单日 |',
          '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|']
    summary = {}
    for name, record in records.items():
        summary[name] = {}
        for y in YEARS:
            row=record['annual'][y]
            stats=invested([t for t in accounts[name]['trades'] if t['entry'].startswith(y)])
            risk=annual_risk(accounts[name],y)
            summary[name][y]={'annual':row,'stats':stats,'risk':risk}
            L.append('| '+' | '.join([name,y,fmt(row['return'],'+.2%'),f"{row['capture_full_count']}/{row['segments']}",
                fmt(row['effective_coverage'],'.2%'),f"{row['peak_held']}/{row['segments']}",f"{stats['n']}/{stats['closed']}",
                fmt(stats['win'],'.2%'),fmt(stats['payoff']),fmt(stats['winner_mean'],'+.2%'),
                fmt(stats['loser_mean'],'+.2%'),fmt(stats['loser_median'],'+.2%'),fmt(risk['drawdown'],'.2%'),
                f"{risk['worst_day']} {risk['worst']:+.2%}"])+' |')
    L += ['', '| 消融 | 去掉 | 实际对应 |', '|---|---|---|']
    for n,r in result['ablations'].items():
        L.append(f"| {n} | {'.'.join(r['without'])} | {r.get('reused_from') or ('v5' if r.get('equivalent_to_reference') else '独立回放')} |")
    L += ['', '## K1、K1b 信号、阻挡和交易', '',
          '信号在本账户收盘时具备资格且同日原信号去重后计数；持有信号也计入。盈亏比、胜率只取已平仓交易，合计盈亏含期末持仓估值，以初始权益为单位；融资费用未分配到信号类型。占比按全部入场笔数。', '',
          '| 配置 | 来源 | 年份 | 信号 | 成交 | 被挡原因 | 占全部笔数 | 胜率 | 投入盈亏比 | 合计盈亏 |',
          '|---|---|---|---:|---:|---|---:|---:|---:|---:|']
    signal_summary={}
    for n,a in accounts.items():
        signal_summary[n]={}
        for kind in F.KINDS:
            signal_summary[n][kind]={}
            for y in YEARS:
                signals=[r for r in a.get('focus_signals',[]) if r['kind']==kind and r['day'].startswith(y)]
                attempts=[r for r in a.get('attempts',[]) if r['kind']==kind and r['day'].startswith(y)]
                trades=[t for t in a['trades'] if t['kind']==kind and t['entry'].startswith(y)]
                counts=Counter(r['reason'] for r in attempts)
                assert len(signals)==len(attempts),(n,kind,y,len(signals),len(attempts))
                assert counts['filled']==len(trades)
                stats=invested(trades)
                blocked={k:v for k,v in counts.items() if k!='filled'}
                value=dict(signals=len(signals),filled=len(trades),blocked=blocked,stats=stats,
                    fraction=len(trades)/records[n]['annual'][y]['trades'])
                signal_summary[n][kind][y]=value
                L.append('| '+' | '.join([n,kind,y,str(len(signals)),str(len(trades)),
                    '；'.join(f'{k} {v}' for k,v in sorted(blocked.items())) or '—',fmt(value['fraction'],'.2%'),
                    fmt(stats['win'],'.2%'),fmt(stats['payoff']),fmt(stats['pnl'],'+.6f')])+' |')
    L += ['', '## 28 段逐段对照', '',
          '下表列所有已完成段与三个候选。再买和提前止损给出实际日期；名额阻挡列当时已成交或持有的再买股票。后者是直接账户状态证据，不将全部资金路径变化都归给单个信号。没有这些凭据时明确记为原信号仓位与路径差异。全表只作评测，不据单段修改规则。', '',
          '| 段 | v5吃到比例 | 候选 | 吃到比例 | 变化 | 直接成交/阻挡证据 |', '|---|---:|---|---:|---:|---|']
    baseline_segments={r['key']:r for r in funnel.effective_coverage(A,accounts['v5'],snapshot['legs'])}
    for leg in snapshot['legs']:
        for n in plan['candidates']:
            row=next(r for r in records[n]['per_leg_diagnostic'] if r['key']==leg['key'])
            before=baseline_segments[leg['key']]['capture']; after=row['capture']
            reason=evidence(accounts[n],accounts['v5'],leg)
            if abs(after-before)<1e-12:
                reason='吃到比例未变。'+reason
            L.append(f"| {leg['key']} | {before:.2%} | {n} | {after:.2%} | {after-before:+.2%} | {reason} |")
    L += ['', '## 三档与利润集中度', '', '| 配置 | 档位 | v4两年分 | 2024收益 | 2025收益 | 相对v5分差 |',
          '|---|---|---:|---:|---:|---:|']
    for n in ('v5',best):
        for capital in ('L1','L2','L2.8'):
            r=robust[n][capital]
            L.append(f"| {n} | {capital} | {r['score']['score']:.2f} | {r['record']['annual']['2024']['return']:+.2%} | {r['record']['annual']['2025']['return']:+.2%} | {r['score']['score']-robust['v5'][capital]['score']['score']:+.2f} |")
    for n in ('v5',best):
        check=read_account(folder/'work'/f'robust-account-{n}.json','candidate')
        assert check==accounts[n], 'capital robustness replay differs from saved L2.8 account: '+n
    L += ['', f"最高分候选 {best} 相对 v5 的期末净利润增量为 {net:+.6f} 个初始权益；最大一笔增量占净增量 {fmt(top[0]['increment']/net if net else None,'.2%')}。去最大一笔后为 {C.without_top(candidate,base):+.6f}，去前三笔后为 {C.without_top(candidate,base,3):+.6f}。可信检查总判定：{'通过' if credible else '未通过'}。", '',
          '| 顺位 | 股票/入场/方向 | 净利润增量 |', '|---:|---|---:|']
    for i,r in enumerate(top[:10],1):
        L.append(f"| {i} | {r['code']} {r['entry']} {r['side']} | {r['increment']:+.6f} |")
    annual_contributions={}
    for r in top[:3]:
        key=r['code'],r['entry'],r['side']
        annual_contributions[key]=dict.fromkeys(YEARS,0.)
        for a,sign in ((candidate,1),(base,-1)):
            for t in a['trades']:
                if trade_key(t)!=key:
                    continue
                values={y:year_pnl(t,y,A,days,columns,snapshot['merge_rules']) for y in YEARS}
                values[t['exit'][:4]]+=t['pnl']-sum(values.values())
                for y in YEARS:
                    annual_contributions[key][y]+=sign*values[y]
        assert abs(sum(annual_contributions[key].values())-r['increment'])<1e-6
    L += ['', '扣除是固定账户路径上的利润算术扣除，不重跑仓位、排序或复利。按该笔成交现金流和年末持仓估值分年；借券费未逐日拆分时归平仓年。账户融资残差保留。', '',
          '| 扣除最大增量笔数 | 调整后2024收益 | 调整后2025收益 | 两年合计收益 | 相对v5净增量 |', '|---:|---:|---:|---:|---:|']
    concentration={}
    for count in (0,1,3):
        equities=[next(v for d,v in reversed(list(zip(candidate['curve']['days'],candidate['curve']['equity']))) if d.startswith(y)) for y in YEARS]
        for i,y in enumerate(YEARS):
            equities[i]-=sum(sum(annual_contributions[(r['code'],r['entry'],r['side'])][yy] for yy in YEARS[:i+1]) for r in top[:count] if r['increment']>0)
        values=[equities[0]-1,equities[1]/equities[0]-1,equities[1]-1,equities[1]-base['curve']['equity'][-1]]
        concentration[str(count)]=values
        L.append('| '+str(count)+' | '+' | '.join(fmt(v,'+.2%') for v in values[:3])+' | '+fmt(values[3],'+.6f')+' |')
    L += ['', '## K1 与 K4 的洗出、买回关系', '',
          '多洗掉指相同代码、入场日和方向仍成交，窄止损账户在原账户离场前以 stop、gap_stop 或 close_stop 离场。买回指从洗出当日至此后20交易日内出现同票 K1 新开仓。K4单独的集合另要求联用账户重现相同入场并提前止损，避免把不同账户路径误当成同笔交易。', '',
          '| 对照 | 年份 | 多洗掉 | 在F2重现洗出 | 其中K1买回 |', '|---|---|---:|---:|---:|']
    k4=next(n for n,r in result['ablations'].items() if r['parent']=='F2' and r['without']==['trade','focus_pullback'])
    washed={}
    for label,origin,narrow in (('v5→K4单独','v5',k4),('K1单独→K1+K4','F1','F2')):
        rows=[]
        before={trade_key(t):t for t in accounts[origin]['trades'] if t['side']>0}
        joint={trade_key(t):t for t in accounts['F2']['trades'] if t['side']>0}
        for t in accounts[narrow]['trades']:
            old=before.get(trade_key(t))
            if not old or t['why'] not in STOPS or t['exit']>=old['exit']:
                continue
            trial=joint.get(trade_key(t))
            repeated=bool(trial and trial['why'] in STOPS and trial['exit']<old['exit'])
            rebuy=next((p for p in sorted(accounts['F2']['trades'],key=lambda p:p['entry'])
                if repeated and p['code']==t['code'] and p['kind']==F.K1
                and p['entry']>trial['entry'] and 0<=dates[p['entry']]-dates[trial['exit']]<=20),None)
            rows.append(dict(code=t['code'],entry=t['entry'],exit=t['exit'],baseline_exit=old['exit'],
                             repeated=repeated,rebuy=rebuy['entry'] if rebuy else None))
        washed[label]=rows
        for y in YEARS:
            part=[r for r in rows if r['entry'].startswith(y)]
            L.append(f"| {label} | {y} | {len(part)} | {sum(r['repeated'] for r in part)} | {sum(bool(r['rebuy']) for r in part)} |")
    L += ['', '## 实现、边界与复现', '',
          'K1 与 K1b 使用当日收盘及此前数据，收盘价入场；当日不追溯盘中止损。领涨含 EMA50，未使用退化方案。多头成交包括 entry 与 add，最近成交日按账户实际成交更新；该日的资格取开盘前快照，排除同日成交。前20日按市场交易日编号计算。', '',
          'E6c 原有1%最小宽度及前一日ADR继续沿用。K4只开既有probe_stop_1r，未确认仓次日起用stop0盘中止损；probe_hard_mult=2仍参与定仓，确认后的confirmed_close_stop继续生效。跳空与交易成本仍可造成亏损超过1R。未改加仓、观察期、换仓、节流。', '',
          '上游只生成可能形态集合，供现有同伴与阶段定仓输入计算；实际K1资格、优先级与同票阻挡均由引擎内本账户路径决定。G1比较潜在入场集合、EMA9/21/50及原有上下游输入。默认v5逐笔重放与已记账账户完全一致，最大数值差0。', '',
          f"三个候选独立G1：{', '.join(n+'='+str(result['g1'][n]['passed']) for n in plan['candidates'])}。"+
          (f"流程选中后的一次性留出*收益 {result['holdout']['return']:+.2%}，仅报告，不用于设计或选择。" if result.get('holdout') else '没有候选选中，未运行本轮留出。'), '',
          'R021中止及原始v5路径信号描述见相邻报告与 `../../preflight-r021/REPORT_CN.md`。复现补充表：`OPENBLAS_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.r021_report '+args.round+'`。三档回放入口为 `studies.martin_luk.flow.r021_robust '+args.round+' '+best+'`。', '']
    audit=dict(highest=best,selected=selected,scores=scores,annual=summary,signals=signal_summary,
        capital_score_deltas=deltas,net_increment=net,without_top1=C.without_top(candidate,base),
        without_top3=C.without_top(candidate,base,3),concentration=concentration,top_increments=top[:10],
        washed=washed,sources={n:dict(path=str(p.relative_to(FLOW)),sha256=sha(p)) for n,p in paths.items()})
    profile.write(folder/'task-metrics.json',audit)
    context_path=folder/'CONTEXT_CN.md'
    if not context_path.exists():
        context_path.write_text((folder/'REPORT_CN.md').read_text(),encoding='utf-8')
    L += ['## 情境因素与月度对照', '', *context_path.read_text().splitlines()[2:]]
    (folder/'REPORT_CN.md').write_text('\n'.join(L)+'\n',encoding='utf-8')
    print(json.dumps(dict(best=best,selected=selected,score=scores[best]['score'],deltas=deltas,
                         without_top1=C.without_top(candidate,base)),ensure_ascii=False))


if __name__=='__main__':
    main()
