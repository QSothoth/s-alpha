"""Independent fixed-1R trial costs. No account, leverage, slots, or compounding."""
from collections import Counter, defaultdict
import math

from . import common as C
import numpy as np


def summary(rows, exit_rule):
    valid = [r for r in rows if 'excluded' not in r['trial']]
    out = dict(signals=len(rows), valid=len(valid),
               exclusions=dict(Counter(r['trial'].get('excluded') for r in rows if 'excluded' in r['trial'])))
    if not valid:
        return out
    trials = [r['trial'] for r in valid]
    exits = [t[exit_rule] for t in trials]
    r = np.array([x['r'] for x in exits])
    ret = np.array([x['ret'] for x in exits])
    width = np.array([x['width'] for x in trials])
    stops = [x for x in exits if x['why'] == 'stop']
    wins, losses = r[r > 0], -r[r < 0]
    positive_ret, negative_ret = ret[ret > 0], -ret[ret < 0]
    total = float(r.sum())
    top_n = max(1, math.ceil(len(r)*.01))
    out.update(width_q25=float(np.quantile(width, .25)), width_median=float(np.median(width)),
               width_q75=float(np.quantile(width, .75)),
               position_median=float(np.median([x['position'] for x in trials])),
               position_ge10=float(np.mean([x['position'] >= .10-1e-12 for x in trials])),
               stop_d1=sum(x['days'] == 1 for x in stops)/len(exits),
               stop_d3=sum(x['days'] <= 3 for x in stops)/len(exits),
               stops=len(stops), gap_stop_share=sum(x['gap'] for x in stops)/len(stops) if stops else None,
               loss_mean_r=float(losses.mean()) if len(losses) else None,
               win_rate=float(np.mean(r > 0)), mean_r=float(r.mean()), median_r=float(np.median(r)),
               payoff=float(wins.mean()/losses.mean()) if len(wins) and len(losses) else None,
               payoff_invested=float(positive_ret.mean()/negative_ret.mean()) if len(positive_ret) and len(negative_ret) else None,
               actual_ge5=float(np.mean(r >= 5)), actual_ge10=float(np.mean(r >= 10)),
               mfe_ge5=float(np.mean([x['mfe_r'] >= 5 for x in trials])),
               mfe_ge10=float(np.mean([x['mfe_r'] >= 10 for x in trials])),
               hold_mean=float(np.mean([x['days'] for x in exits])), total_r=total,
               top1_count=top_n, top1_r=float(np.sort(r)[-top_n:].sum()),
               top1_contribution=float(np.sort(r)[-top_n:].sum()/total) if abs(total) > 1e-12 else None,
               end_count=sum(x['why'] == 'end' for x in exits),
               mfe_censored=sum(x['mfe_censored'] for x in trials))
    return out


def groups(rows, attempts, timely):
    result = {'all': rows, 'ie47_attempts': attempts,
              'his_timely': [rows[k] for k in sorted({k for s in timely for k in s['indices']})]}
    days = defaultdict(list)
    for r in rows:
        days[r['d']].append(r)
    for field in ('gain_adr', 'rvol'):
        for q in range(1, 6):
            result[f'{field}_Q{q}'] = []
        result[field+'_lt5'] = []
        for n in (4, 8):
            result[f'{field}_top{n}'] = []
        for daily in days.values():
            ordered = sorted(daily, key=lambda r: (r[field], r['code']))
            if len(ordered) < 5:
                result[field+'_lt5'].extend(ordered)
            else:
                for k, r in enumerate(ordered):
                    result[f'{field}_Q{1+k*5//len(ordered)}'].append(r)
            for n in (4, 8):
                result[f'{field}_top{n}'].extend(sorted(daily, key=lambda r: (-r[field], r['code']))[:n])
    return result, days


def measured_groups(grouped):
    return {year: {name: {x: summary([r for r in rows if year == 'all' or r['day'].startswith(year)], x)
                         for x in ('X9', 'X21')} for name, rows in grouped.items()} for year in C.YEARS}


def random_control(days):
    rng = np.random.default_rng(20261113)
    samples = {y: {x: [] for x in ('X9', 'X21')} for y in C.YEARS}
    for _ in range(200):
        picked = [daily[int(k)] for daily in days.values()
                  for k in rng.choice(len(daily), min(4, len(daily)), replace=False)]
        for y in C.YEARS:
            selected = [r for r in picked if y == 'all' or r['day'].startswith(y)]
            for x in ('X9', 'X21'):
                samples[y][x].append(summary(selected, x))
    return {y: {x: {field: dict(mean=float(np.mean(values)), p05=float(np.quantile(values, .05)),
                                     p95=float(np.quantile(values, .95)))
                   for field in samples[y][x][0] if field != 'exclusions'
                   and (values := [s[field] for s in samples[y][x] if s.get(field) is not None])}
                for x in ('X9', 'X21')} for y in C.YEARS}


def width_cost(p, grouped):
    result = {}
    for name in ('gain_adr_top4', 'gain_adr_top8', 'rvol_top4', 'rvol_top8'):
        rows = [r for r in grouped[name] if 'excluded' not in r['trial']]
        delta = np.zeros(len(p['days'])+1, int)
        for r in rows:
            delta[r['d']] += 1
            delta[r['trial']['X9']['exit']] -= 1
        count = np.cumsum(delta)[:-1]
        result[name] = {}
        for y in C.YEARS:
            ds = [d for d, day in enumerate(p['days']) if '2024-01-01' <= day <= '2025-12-31'
                  and (y == 'all' or str(day).startswith(y))]
            s = summary([r for r in rows if y == 'all' or r['day'].startswith(y)], 'X9')
            result[name][y] = dict(open_median=float(np.median(count[ds])),
                                   open_p90=float(np.quantile(count[ds], .9)),
                                   entry_cohort_total_r=s['total_r'], simple_return=.005*s['total_r'])
    return result


def run():
    C.guard()
    before = C.resources()
    p, f, overview = C.load()
    rows = C.signals(p, f)
    timely = C.timely(p, overview, rows)
    di = {str(d): k for k, d in enumerate(p['days'])}
    ci = {str(c): j for j, c in enumerate(p['codes'])}
    attempts = [dict(day=a['day'], code=a['code'], d=di[a['day']], j=ci[a['code']])
                for a in overview['account']['attempts'] if a['kind'].startswith('ie47')]
    results = {}
    for version in ('words', 'existing'):
        cache = {}
        for r in rows+attempts:
            key = r['d'], r['j']
            if key not in cache:
                cache[key] = C.trial(p, f, *key, version)
            r['trial'] = cache[key]
        grouped, by_day = groups(rows, attempts, timely)
        results[version] = dict(groups=measured_groups(grouped), random=random_control(by_day),
                                width_cost=width_cost(p, grouped))
        print(version, 'all X9', results[version]['groups']['all']['all']['X9'], flush=True)
    result = dict(task='read-only measurement; not a strategy round',
                  interval=['2024-01-01', '2025-12-31'], panel_shape=p['close'].shape,
                  signal_days=len(by_day), short_days=sum(len(x) < 5 for x in by_day.values()),
                  signal_count=len(rows), timely_segments=sum(bool(s['indices']) for s in timely),
                  attempt_kinds=dict(Counter(a['kind'] for a in overview['account']['attempts'])),
                  attempt_kind_reasons={k: dict(Counter(a['reason'] for a in overview['account']['attempts'] if a['kind'] == k))
                                        for k in {a['kind'] for a in overview['account']['attempts']}},
                  variants=results, resources_before=before, resources_after=C.resources(),
                  sources=C.provenance([C.FLOW/'overview-account-v5.json', C.CEIL,
                     *[C.PANEL/(n+'.npy') for n in p],
                     C.ROOT/'studies/martin_luk/rflow_focus.py', C.ROOT/'studies/martin_luk/wf05_engine.py',
                     C.ROOT/'studies/martin_luk/ie47_e1.py']))
    C.write('m1', result)


LABELS = {'all':'全部', 'ie47_attempts':'IE47 全部尝试', 'his_timely':'他的段内及时信号',
          **{f'{f}_Q{q}':f'{f} 日内 Q{q}' for f in ('gain_adr', 'rvol') for q in range(1, 6)},
          **{f'{f}_lt5':f'{f} 当日不足5只' for f in ('gain_adr', 'rvol')},
          **{f'{f}_top{n}':f'{f} 前{n}' for f in ('gain_adr', 'rvol') for n in (4, 8)}}
METRICS = [
    ('signals','原始数',False), ('valid','有效数',False),
    ('width_q25','止损 Q25',True), ('width_median','止损中位',True), ('width_q75','止损 Q75',True),
    ('position_median','隐含仓位中位',True), ('position_ge10','仓位≥10%',True),
    ('stop_d1','次日止损',True), ('stop_d3','3日内止损',True),
    ('gap_stop_share','止损中跳穿',True), ('loss_mean_r','亏损均值绝对R',False),
    ('win_rate','胜率',True), ('mean_r','平均R',False), ('median_r','中位R',False),
    ('payoff','盈亏比R',False), ('payoff_invested','投入盈亏比',False),
    ('actual_ge5','实际≥5R',True), ('actual_ge10','实际≥10R',True),
    ('mfe_ge5','MFE≥5R',True), ('mfe_ge10','MFE≥10R',True),
    ('hold_mean','持有日均值',False), ('top1_contribution','前1%/总R',True),
    ('end_count','期末结算数',False), ('mfe_censored','MFE窗口未满数',False)]


def render(result):
    lines = ['## 1. 日 K 试仓成本', '',
        '按每个入场信号独立计算，费用为零。X9、X21 均从入场次日起检查，止损优先。MFE 只看入场后最多60个交易日、首次触及原始止损之前的收盘，不随 EMA 离场截断。', '',
        f"宽池共 {result['signal_count']} 个信号，{result['signal_days']} 个有信号日，其中 {result['short_days']} 天不足5只。ADR 与成交额均沿用 wide.py 的固定20日分母，缺失项按0进入滚动和；EMA 从首次有效收盘递推，缺失日保留前值。", '',
        '现有 rflow_focus.close_stop 与 IE47 E6c 有1%最小止损距离；probe_stop_1r 只规定下一交易日起使用传入的 stop0，并不重新计算 stop0。原话版没有1%下限。下面两版分别计算；主表为原话版。', '',
        'IE47 尝试种类与数量：', '']
    lines += C.table(['kind','含义','数量','reason 数量'],
        [[k, 'IE47 点名后观察5日内收盘越前高' if k == 'ie47_close_pdh' else 'Z15 空头信号，未纳入IE47对照',
          n, '、'.join(f'{a}={b}' for a,b in sorted(result['attempt_kind_reasons'][k].items()))]
         for k,n in result['attempt_kinds'].items()])
    lines += ['Q1最低、Q5最高，每日按数值升序和代码稳定排序，按 floor(序号×5/当日数) 分档。少于5只另列。前4、前8按降序，数量不足时全取。他的及时信号按日和代码去重。统计比例以有效 R 信号为分母；原始数与有效数之差为剔除。', '',
              '前1%取 ceil(有效数×1%)，贡献率保留总R的符号；总R为负时，负百分比表示少数盈利单抵消了部分亏损。按投入盈亏比使用逐笔价格收益率。', '']
    blocks = (METRICS[:11], METRICS[11:16], METRICS[16:])
    for version in ('words','existing'):
        lines += [f"### 1.{1 if version == 'words' else 2} {'原话版主表' if version == 'words' else '现有止损版对照'}", '']
        groups = result['variants'][version]['groups']
        for year in C.YEARS:
            for x in ('X9','X21'):
                lines += [f"{year if year != 'all' else '两年合计'}，{x}。", '']
                for block in blocks:
                    lines += C.table(['分档']+[label for _,label,_ in block],
                        [[LABELS[name]]+[C.fmt(s[x].get(key), percent) for key,_,percent in block]
                         for name,s in groups[year].items()])
    lines += ['### 1.3 随机每天4只，200次', '',
              '固定种子20261113，每日无放回等概率抽取，少于4只全取。单元格为200次统计量的均值 [5%分位,95%分位]；这是重复抽样分布区间。', '']
    for version in ('words','existing'):
        lines += [f"{'原话版' if version == 'words' else '现有止损版'}。", '']
        for x in ('X9','X21'):
            lines += C.table(['指标 '+x]+list(C.YEARS),
                [[label]+['缺失' if key not in result['variants'][version]['random'][y][x] else
                    ' '.join([C.fmt(result['variants'][version]['random'][y][x][key]['mean'], percent),
                    '['+C.fmt(result['variants'][version]['random'][y][x][key]['p05'], percent)+',',
                    C.fmt(result['variants'][version]['random'][y][x][key]['p95'], percent)+']'])
                    for y in C.YEARS] for key,label,percent in METRICS])
    lines += ['### 1.4 宽度代价', '',
              '这是入场信号的逐笔加总，不是账户回测。年度按入场年归属整笔盈亏，允许跨年持有；简单收益=合计R×0.5%。未平仓数取每日收盘完成全部退出和入场后的存量，包含重复试仓，不合并同票。分位统计包含全部502个评测交易日。', '']
    lines += C.table(['止损版','选法','入场年','X9未平仓中位','X9未平仓P90','合计R','简单收益'],
        [[v,LABELS[name],y,C.fmt(s['open_median']),C.fmt(s['open_p90']),C.fmt(s['entry_cohort_total_r']),C.fmt(s['simple_return'],True)]
         for v in ('words','existing') for name,yearly in result['variants'][v]['width_cost'].items()
         for y,s in yearly.items()])
    return lines


if __name__ == '__main__':
    run()
