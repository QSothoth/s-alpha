"""Same-day signal breadth in existing industry labels and causal direct-peer groups."""
from collections import Counter, defaultdict

from . import common as C
from . import m1_trial_cost as M1
import numpy as np


def grouping(p, f, rows):
    from studies.martin_luk.t1_research import peer_groups
    labels = C.read(C.ROOT/'data/martin-luk-cache/industry.json')
    daily = defaultdict(list)
    for r in rows:
        daily[r['d']].append(r)
    missing = Counter()
    for d, signals in daily.items():
        js = np.array([r['j'] for r in signals], dtype=int)
        counts = Counter(labels.get(r['code'], '') for r in signals if labels.get(r['code'], ''))
        pool = np.flatnonzero((f['adr'][d-1] >= .05) & (f['to20'][d-1] >= 1e8))
        peers, usable, _ = peer_groups(p['close'], pool, d-1, js)
        members = set(map(int, js))
        usable = set(map(int, usable))
        for r in signals:
            label = labels.get(r['code'], '')
            r['IND'] = counts[label] if label else 1
            r['PEER'] = 1+len(members.intersection(map(int, peers[r['j']])))
            if not label:
                missing['industry_missing_signals'] += 1
            if r['j'] not in usable:
                missing['peer_history_unusable_signals'] += 1
    return daily, dict(missing)


def distribution(values):
    count = len(values)
    return dict(n=count, **{str(k): sum(v == k for v in values)/count if count else None for k in (1,2,3)},
                ge4=sum(v >= 4 for v in values)/count if count else None)


def ranking(daily, rows, segments, theme):
    ranks = {}
    selected = {}
    ties = Counter()
    for name in ('S0a', 'S0b', 'S1', 'S2'):
        for d, signals in daily.items():
            eligible = [r for r in signals if name != 'S2' or r[theme] >= 2]
            def score(r):
                if name == 'S1':
                    return r[theme], r['rvol']
                return (r['gain_adr'] if name == 'S0b' else r['rvol'],)
            for r in signals:
                ranks[name,d,r['j']] = (1+sum(score(q) > score(r) for q in eligible)
                                       if r in eligible else None)
            for cap in (4,8):
                count = sum(ranks[name,d,r['j']] is not None and ranks[name,d,r['j']] <= cap for r in signals)
                selected[name,d,cap] = count
                ties[name] += count > min(cap,len(eligible))
    output = []
    detail = []
    for year in C.YEARS:
        subset = [s for s in segments if year == 'all' or s['key'].split(':')[1].startswith(year)]
        for name in ('S0a','S0b','S1','S2'):
            for cap in (4,8):
                for first_only in (False, True):
                    hits, expectation = 0, 0.
                    for s in subset:
                        indices = s['indices'][:1] if first_only else s['indices']
                        candidates = [rows[k] for k in indices]
                        hits += any(ranks[name,r['d'],r['j']] is not None
                                    and ranks[name,r['d'],r['j']] <= cap for r in candidates)
                        miss = 1.
                        for r in candidates:
                            miss *= 1-selected[name,r['d'],cap]/len(daily[r['d']])
                        expectation += 1-miss
                    output.append(dict(year=year, sort=name, cap=cap, first_only=first_only,
                                       hits=hits, denominator=len(subset), random_expectation=expectation))
    for s in segments:
        detail.append(dict(key=s['key'], signals=[dict(day=rows[k]['day'], k=rows[k][theme],
            ranks={n:ranks[n,rows[k]['d'],rows[k]['j']] for n in ('S0a','S0b','S1','S2')}) for k in s['indices']]))
    return output, detail, dict(ties)


def run():
    C.guard()
    before = C.resources()
    p, f, overview = C.load()
    rows = C.signals(p, f)
    segments = C.timely(p, overview, rows)
    daily, missing = grouping(p, f, rows)
    for r in rows:
        r['trial'] = C.trial(p, f, r['d'], r['j'])
    result = dict(missing=missing, resources_before=before, themes={})
    for theme in ('IND','PEER'):
        description = {}
        linked = {}
        for y in C.YEARS:
            chosen = [r for r in rows if y == 'all' or r['day'].startswith(y)]
            his = [rows[k][theme] for s in segments if y == 'all' or s['key'].split(':')[1].startswith(y)
                   for k in s['indices']]
            ds = [d for d,day in enumerate(p['days']) if '2024-01-01' <= day <= '2025-12-31'
                  and (y == 'all' or str(day).startswith(y))]
            description[y] = dict(all=distribution([r[theme] for r in chosen]), his=distribution(his),
                daily_ge2_median=float(np.median([sum(r[theme] >= 2 for r in daily.get(d,[])) for d in ds])),
                daily_ge3_median=float(np.median([sum(r[theme] >= 3 for r in daily.get(d,[])) for d in ds])))
            linked[y] = {label: {x: M1.summary([r for r in chosen if predicate(r[theme])], x) for x in ('X9','X21')}
                         for label,predicate in (('k1',lambda k:k == 1),('k2',lambda k:k == 2),('kge3',lambda k:k >= 3))}
        scores, detail, ties = ranking(daily,rows,segments,theme)
        result['themes'][theme] = dict(description=description, ranking=scores, per_segment=detail,
                                       linkage=linked, ties_over_cap=ties)
        print(theme, [r for r in scores if r['year'] == 'all' and r['cap'] == 4], flush=True)
    result['resources_after'] = C.resources()
    result['sources'] = C.provenance([C.ROOT/'data/martin-luk-cache/industry.json',
        C.ROOT/'studies/martin_luk/t1_research.py', C.ROOT/'studies/martin_luk/h1_policy.py'])
    C.write('m2',result)


def render(result):
    lines = ['## 2. 题材成组与宽度', '',
        'IND 使用2026年10月 OpenD 行业静态快照，缺失标签各自视为单只，不能把空标签合成题材。PEER 原样调用 t1_research.peer_groups(close, pool, d−1, centers)，前夜宽池为 pool，当日信号为 centers。每次只计算一个中心与池内成员的相关向量；不构造全市场相关矩阵。', '',
        'PEER 使用前夜截止的60日收益，相关系数≥0.6为直接同伴，k=1+当日同时触发的直接同伴数。沿用 H1 的调用方式，不使用事后段标签；不把直接同伴传递合并，也不叠加 active_groups 的月涨幅、watched 资格与互斥星组筛选。历史不可用时 k=1。此处的输入池是任务书宽池，非 H1 更宽的 night_pool。', '',
        '输入缺失计数：'+ '、'.join(f'{k}={v}' for k,v in result['missing'].items())+'。', '',
        '名次沿用 wide.py 的竞争名次，同分并列。随机对照每天在全部宽池信号里等概率抽取与该排序实际入选相同的只数；S2不足名额时按实际只数。任一及时日的期望使用 1−∏(1−当日入选数/当日信号数)，首日只算第一个宽池及时信号日。', '']
    for theme,t in result['themes'].items():
        lines += ['### 2.'+('1' if theme == 'IND' else '2')+' '+theme, '']
        lines += C.table(['年度','样本','信号数','k=1','k=2','k=3','k≥4','每天k≥2中位只数','每天k≥3中位只数'],
            [[y,label,d[which]['n'],*[C.fmt(d[which][k],True) for k in ('1','2','3','ge4')],
              C.fmt(d['daily_ge2_median']) if which == 'all' else '不适用',
              C.fmt(d['daily_ge3_median']) if which == 'all' else '不适用']
             for y,d in t['description'].items() for which,label in (('all','全部'),('his','他的段内及时信号'))])
        lines += ['S0a=rvol，S0b=gain_adr，S1=k降序后rvol，S2=只留k≥2后rvol。', '']
        lines += C.table(['年度','排序','前几','任一及时日段数','同数随机期望','首个及时日段数','同数随机期望'],
            [[y,n,cap,f"{a['hits']}/{a['denominator']}",C.fmt(a['random_expectation']),
              f"{b['hits']}/{b['denominator']}",C.fmt(b['random_expectation'])]
             for y in C.YEARS for n in ('S0a','S0b','S1','S2') for cap in (4,8)
             for a in t['ranking'] if a['year'] == y and a['sort'] == n and a['cap'] == cap and not a['first_only']
             for b in t['ranking'] if b['year'] == y and b['sort'] == n and b['cap'] == cap and b['first_only']])
        lines += ['与测量一联动，使用原话止损。', '']
        lines += C.table(['年度','k','离场','有效数','平均R','盈亏比R','实际≥5R','MFE≥5R','次日止损'],
            [[y,k,x,s['valid'],C.fmt(s.get('mean_r')),C.fmt(s.get('payoff')),
              C.fmt(s.get('actual_ge5'),True),C.fmt(s.get('mfe_ge5'),True),C.fmt(s.get('stop_d1'),True)]
             for y,ks in t['linkage'].items() for k,xs in ks.items() for x,s in xs.items()])
    return lines


if __name__ == '__main__':
    run()
