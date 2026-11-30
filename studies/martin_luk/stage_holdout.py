"""Report 2026 context after the selection-year round is preregistered."""
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import resource

import numpy as np

from studies.trader_replication import stage, standard_indicators
from studies.martin_luk import stage_profile as S

FLOW = S.FLOW
ACCOUNT = FLOW/'rounds/R003/work/holdout-account-L2.8.json'
ETFS = ('US.GLD', 'US.SLV', 'US.USO', 'US.GDX', 'US.TQQQ')


def daily_csv(path, days):
    rows = {}
    with path.open(newline='', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            day = row['time_key'][:10]
            if day <= '2026-10-16':
                rows[day] = row
    out = {'days': np.asarray(days)}
    for key, field in (('o','open'),('h','high'),('l','low'),('c','close'),('v','volume'),('t','turnover')):
        out[key] = np.array([float(rows[day][field]) if day in rows else np.nan for day in days])
    return out


def run():
    from studies.trader_replication.rflow import rounds
    from studies.trader_data import FolderDataset, panel as panel_module

    current = rounds.state(FLOW)
    round5 = current['rounds'].get('R005', {})
    if round5.get('step') not in ('PREREGISTERED','RUNNING','RAN','VERIFIED','RECORDED'):
        raise ValueError('holdout report requires R005 preregistration')
    cap = 850*1024*1024
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(resource.RLIMIT_AS,(min(cap,hard) if hard != resource.RLIM_INFINITY else cap,hard))
    S.install_market_guard(ACCOUNT)
    etf_available = S.verify_inputs()
    panel = panel_module.assemble(FolderDataset(S.DATA/'trader-data-v1','us'))
    days = list(map(str,panel['days']))
    di = {d:i for i,d in enumerate(days)}
    original_count = len(panel['codes'])
    market = {'market':daily_csv(S.BENCH/'US.QQQ.csv',days), 'iwm':daily_csv(S.BENCH/'US.IWM.csv',days)}
    additional = {'US.QQQ':market['market']}
    if etf_available:
        additional.update({code:daily_csv(S.ETF/(code+'.csv'),days) for code in ETFS})
    etf_codes = set(ETFS) | {'US.QQQ'}
    extra = [(code,arr) for code,arr in additional.items() if code not in panel['codes']]
    for field,key in (('open','o'),('high','h'),('low','l'),('close','c'),('volume','v'),('turnover','t')):
        panel[field] = np.column_stack([panel[field],*(arr[key] for _,arr in extra)]).astype(np.float32,copy=False)
    panel['raw_close'] = np.column_stack([panel['raw_close'],*[np.full(len(days),np.nan) for _ in extra]]).astype(np.float32,copy=False)
    codes = list(map(str,panel['codes']))+[code for code,_ in extra]
    panel['codes'] = np.asarray(codes)
    ci = {code:j for j,code in enumerate(codes)}
    with S.LEDGER.open(newline='',encoding='utf-8') as stream:
        ledger=list(csv.DictReader(stream))
    with ACCOUNT.open(encoding='utf-8') as stream:
        account=json.load(stream)['record']
    his=[{'day':r['entry_date'],'code':'US.'+r['ticker'],'side':r['side'],'id':r['id'],
          'precision':r['precision'],'window_lo':r['window_lo'],'window_hi':r['window_hi'],
          'stop_pct':S.finite(r['stop_pct'])} for r in ledger if r['entry_date'].startswith('2026')]
    ours=[{'day':r['entry'],'code':r['code'],'side':'long' if r['side']>0 else 'short',
           'id':str(i),'trade':r,'owner':'v4'} for i,r in enumerate(account['trades']) if r['entry'].startswith('2026')]
    history=[{'day':r['entry'],'id':str(i),'trade':r} for i,r in enumerate(account['trades'])]
    filled={(a['day'],a['code'],a['kind']):a for a in account['attempts'] if a['reason']=='filled'}
    for row in ours:
        a=filled.get((row['day'],row['code'],row['trade']['kind']))
        row['held']=a['positions']+1 if a is not None else None
    for entries in (his,ours):
        previous={}
        for row in sorted(entries,key=lambda x:(x['day'],x['id'])):
            t=di.get(row['day'])
            row['interval']=t-previous[row['code']] if t is not None and row['code'] in previous else None
            if t is not None: previous[row['code']]=t
    pool_cache, values_cache, state_cache, peer_cache, factor_cache, feedback_cache = {},{},{},{},{},{}
    qqq=market['market']['c']

    def arrays(j):
        out={key:panel[field][:,j] for key,field in (('o','open'),('h','high'),('l','low'),('c','close'),('v','volume'),('t','turnover'))}
        out['days']=panel['days']
        return out

    def state(data,t,key,bench=qqq):
        if key not in values_cache:
            values_cache[key]=standard_indicators.indicators(data,bench,names=S.NAMES)
        cache=(key,t)
        if cache not in state_cache:
            v={name:S.finite(values[t]) for name,values in values_cache[key].items()}
            label=S.classify(v);stable=None
            if t>0 and label is not None and np.isfinite(data['c'][t-1:t+1]).all() and v['adr20_pct']:
                c=float(data['c'][t]);adr=v['adr20_pct']/100
                e21=c/(1+v['ext_ema21_adr']*adr);e50=c/(1+v['ext_ema50_adr']*adr)
                alternatives=[]
                for shift in (-.01,.01):
                    cp=c*(1+shift);a=e21+2/22*(cp-c);b=e50+2/51*(cp-c)
                    alternatives.append(S.LABELS[(0 if cp>=a else 1) if a>=b else (3 if cp>=a else 2)])
                stable=all(x==label for x in alternatives)
            state_cache[cache]=(v,label,stable)
        return state_cache[cache]

    def pool(t):
        if t not in pool_cache:
            a,b=S.completed_week(days,t)
            if b is None or b<21: pool_cache[t]=np.array([],dtype=int)
            else:
                with np.errstate(all='ignore'):
                    dollar=panel['close'][b,:original_count].astype(float)*panel['volume'][a:b+1,:original_count].astype(float).sum(0)
                    gain=panel['close'][b,:original_count]/panel['close'][b-21,:original_count]
                    close=panel['close'][t,:original_count]
                pool_cache[t]=np.flatnonzero((dollar>3e8)&np.isfinite(gain)&np.isfinite(close)&(close>0))
        return pool_cache[t]

    def factors(t):
        if t not in factor_cache:
            sl=slice(max(0,t-19),t+1)
            with np.errstate(all='ignore'):
                r=panel['high'][sl,:original_count].astype(float)/panel['low'][sl,:original_count]-1
                a=panel['turnover'][sl,:original_count].astype(float)
                x,y=np.isfinite(r),np.isfinite(a)
                adr=np.divide(np.where(x,r,0).sum(0),x.sum(0),out=np.full(original_count,np.nan),where=x.sum(0)>=15)*100
                amount=np.divide(np.where(y,a,0).sum(0),y.sum(0),out=np.full(original_count,np.nan),where=y.sum(0)>=15)/1e6
            factor_cache[t]=adr,amount
        return factor_cache[t]

    def rank(value,items):
        items=items[np.isfinite(items)]
        return float((sum(items<value)+.5*sum(items==value))/len(items)) if value is not None and len(items) else None

    def add(out,prefix,item):
        values,label,stability=item
        out.update({prefix+'_'+name:value for name,value in values.items()})
        out[prefix+'_stage'],out[prefix+'_stable']=label,stability

    def tag(entry):
        row={k:v for k,v in entry.items() if k!='trade'}
        day,code=entry['day'],entry['code']
        if not S.usable_day(entry) or day not in di or not di[day]:
            row['missing_reason']='day unknown or outside market calendar'
            return row
        d,t=di[day],di[day]-1
        scope=pool(t);row['scope_width']=len(scope)
        for name,series in market.items():add(row,name,state(series,t,name))
        j=ci.get(code);row['is_etf']=code in etf_codes;row['in_snapshot']=j is not None and j<original_count
        if j is None:
            row['missing_reason']='missing daily data'
            return row
        series=arrays(j);add(row,'stock',state(series,t,j))
        valid=np.flatnonzero(np.isfinite(panel['close'][:t+1,j]));row['listing_days']=int(t-valid[0]+1) if len(valid) else None
        row['warmed']=row['listing_days']>=201 if row['listing_days'] is not None else None
        row['adr20_pct'],row['dollar_vol20_M']=row.get('stock_adr20_pct'),row.get('stock_dollar_vol20_M')
        adr,amount=factors(t);row['adr_pct']=rank(row['adr20_pct'],adr[scope]);row['turnover_pct']=rank(row['dollar_vol20_M'],amount[scope])
        today=state(series,d,j)[0];row['gap_today_adr']=today['gap_today_adr'];row['gap_previous_adr']=row.get('stock_gap_today_adr')
        previous,volume,current_volume=row.get('stock_rvol20'),S.finite(series['v'][t]),S.finite(series['v'][d])
        row['relative_volume']=current_volume*previous/volume if current_volume is not None and previous and volume else None
        key=(t,j)
        if key not in peer_cache:
            basket,n=stage.peer_basket(panel,t,j,scope,**S.PEER)
            if basket is None:peer_cache[key]=(None,n)
            else:
                local=qqq[t-len(basket['c'])+1:t+1]
                vals=standard_indicators.indicators(basket,local,names=S.NAMES)
                v={name:S.finite(data[-1]) for name,data in vals.items()};label=S.classify(v);stable=None
                if label is not None and v['adr20_pct']:
                    c=float(basket['c'][-1]);adr0=v['adr20_pct']/100
                    e21=c/(1+v['ext_ema21_adr']*adr0);e50=c/(1+v['ext_ema50_adr']*adr0)
                    labels=[]
                    for shift in (-.01,.01):
                        cp=c*(1+shift);a=e21+2/22*(cp-c);b=e50+2/51*(cp-c)
                        labels.append(S.LABELS[(0 if cp>=a else 1) if a>=b else (3 if cp>=a else 2)])
                    stable=all(x==label for x in labels)
                peer_cache[key]=((v,label,stable),n)
        peer,row['peer_count']=peer_cache[key]
        if peer:add(row,'peer',peer)
        if entry.get('owner')=='v4':
            if t not in feedback_cache:
                prior=sorted((x for x in history if x['day'] in di and di[x['day']]<=t-2),key=lambda x:(x['day'],x['id']))[-5:]
                checks=[x['trade'].get('exit') in di and di[x['trade']['exit']]<=min(t,di[x['day']]+2)
                        and 'stop' in str(x['trade'].get('why','')) for x in prior]
                feedback_cache[t]=sum(checks)/len(checks) if checks else None
            row['recent_early_stop_rate']=feedback_cache[t]
        trade=entry.get('trade')
        if trade:
            fill,stop=S.finite(trade.get('fill')),S.finite(trade.get('stop'))
            if fill and stop and row.get('adr20_pct'):
                row['stop_adr']=abs(fill-stop)/fill/(row['adr20_pct']/100)
                low,high,close=(S.finite(panel[field][d,j]) for field in ('low','high','close'))
                if low is not None and high is not None and close is not None:
                    row['stop_touched']=low<=stop if row['side']=='long' else high>=stop
                    row['stop_recovered']=(close>stop if row['side']=='long' else close<stop) if row['stop_touched'] else None
            end=trade.get('exit')
            if 'stop' in str(trade.get('why','')) and end in di:
                row['reentered_10']=any(x['code']==code and end<x['day'] and x['day'] in di and di[x['day']]<=di[end]+10 for x in ours)
        elif entry.get('stop_pct') is not None and row.get('adr20_pct'):
            row['stop_adr']=entry['stop_pct']/row['adr20_pct']
        return row

    def paired(entries,label):
        observed,baseline=[],[]
        for i,entry in enumerate(entries):
            observed.append(tag(entry));d=di.get(entry['day'])
            eligible=pool(d-1) if S.usable_day(entry) and d is not None and d>0 else []
            if len(eligible):
                key=f"{label}|{entry['id']}|{entry['day']}".encode();index=int.from_bytes(hashlib.sha256(key).digest()[:8],'big')%len(eligible)
                baseline.append(tag({'day':entry['day'],'code':codes[eligible[index]],'side':entry['side'],
                                     'id':label+'-'+entry['id'],'owner':entry.get('owner')}))
            else:baseline.append({'day':entry['day'],'side':entry['side']})
            if (i+1)%100==0:print(label,i+1,'/',len(entries),flush=True)
        return observed,baseline
    h,hb=paired(his,'trader');o,ob=paired(ours,'v4')
    groups={}
    for half in ('year','H1','H2'):
        for side in ('long','short'):
            def keep(rows):return [r for r in rows if r['side']==side and (half=='year' or (int(r['day'][5:7])<=6)==(half=='H1'))]
            groups['2026/'+half+'/'+side]={name:S.summarise(keep(rows)) for name,rows in (('trader',h),('trader_base',hb),('v4',o),('v4_base',ob))}
    returns=S.equity_months(account['curve'])
    return {'groups':groups,'monthly':{'trader':S.monthly(h),'v4':S.monthly(o),
                                        'v4_equity_return':{k:v for k,v in returns.items() if k.startswith('2026')}},
            'sample':{'trader':len(his),'v4':len(ours),'precision':dict(Counter(r['precision'] for r in his)),
                      'etf_trades':dict(Counter(r['code'] for r in his if r['code'] in etf_codes))},
            'sources':{'ledger_sha256':S.sha(S.LEDGER),'account_sha256':S.sha(ACCOUNT),
                       'daily_manifest_sha256':S.sha(S.DAILY.parent/'CHECKSUMS.sha256'),
                       'benchmark_manifest_sha256':S.sha(S.BENCH/'CHECKSUMS.sha256'),
                       'etf_manifest_sha256':S.sha(S.ETF/'CHECKSUMS.sha256') if etf_available else None},
            'max_rss_kib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}


def render(summary):
    lines=['# 2026 情境画像（留出*）','',
           'R005 预登记后计算。2026 已反复查看，不是独立样本外，不用于候选设计。'
           '本人公开交易并不完整；日线配对每笔抽一只同池同日股票。','',
           f"公开本人 {summary['sample']['trader']} 笔、v4 {summary['sample']['v4']} 笔；"
           f"ETF 本人记录 {summary['sample']['etf_trades']}。",'',
           '| 多空 | 样本 | 笔数 | 个股上升 | 同伴覆盖 / 上升 | 个股延伸中位 | 成交额分位 | ADR 分位 |',
           '|---|---|---:|---:|---:|---:|---:|---:|']
    for side in ('long','short'):
        for key,title in (('trader','本人'),('trader_base','本人配对'),('v4','v4'),('v4_base','v4 配对')):
            r=summary['groups'][f'2026/year/{side}'][key];s,p=r['stock'],r['peer']
            def med(v):return '缺失' if v['median'] is None else f"{v['median']:.2f}（{v['available']}）"
            lines.append(f"| {side} | {title} | {r['n']} | {s['stages']['上升']}/{s['available']} | "
                         f"{p['available']}/{r['n']}，{p['stages']['上升']}/{p['available']} | "
                         f"{med(s['ext_ema21_adr'])} | {med(r['turnover_pct'])} | {med(r['adr_pct'])} |")
    lines += ['', 'F0 公开样本有偏；F1 同伴为相关走势代理，不是行业；F2 半年分布见摘要。'
              'F3 以 2024 年初为 1，按此前公开年度收益估算 2026 年初约 40.97 倍，不是实际资金流水。'
              'F4 日 K 无法证明止损先后；F5 月度笔数、重复及间隔见摘要。'
              + ('F6 补充 ETF 有获批日线，但仍不属于原股票名单；' if summary['sources']['etf_manifest_sha256']
                 else 'F6 补充 ETF 日线未取得，相关标的记为数据不可达；')
              + 'F7 只用跳空和相对量代理。'
              'F8 本人月收益无出处，以下只报 v4。','',
              '| 月份 | v4 笔数 | 月收益 |','|---|---:|---:|']
    for month,ret in summary['monthly']['v4_equity_return'].items():
        lines.append(f"| {month} | {summary['monthly']['v4'].get(month,{}).get('trades',0)} | {ret:+.1%} |")
    lines += ['', '空头、多头、半年和同池同日分布、止损触及、重入与缺失数见 '
              '[留出摘要](stage-profile-holdout.json)。个股或同伴四档的扰动稳定性也在摘要内。'
              'R004 的选择期逐段原因仍以选择期画像为准。',
              f"单进程峰值 RSS {summary['max_rss_kib']/1024:.1f} MiB。",'']
    return '\n'.join(lines)


if __name__=='__main__':
    summary=run()
    path=FLOW/'stage-profile-holdout.json'
    with path.open('x',encoding='utf-8') as out:
        json.dump(summary,out,ensure_ascii=False,indent=2,allow_nan=False);out.write('\n')
    (FLOW/'STAGE_HOLDOUT_CN.md').write_text(render(summary),encoding='utf-8')
    print('wrote holdout context; peak RSS KiB',summary['max_rss_kib'],flush=True)
