"""Four frozen daily-bar scans, independent trial costs, and timely ceilings."""
from collections import Counter

from . import common as C
from . import m1_trial_cost as M1
from . import p1_r004_watch as P1
import numpy as np

NAMES = ('P1', 'P5', 'G10', 'G5V')


def scan_signals(p, f):
    result = {name: [] for name in NAMES}
    pending = []
    for d in range(2, len(p['days'])):
        night = d-1
        pool = np.flatnonzero((f['adr'][night] >= .05) & (f['to20'][night] >= 1e8))
        eligible = [int(j) for j in pool if np.isfinite(p['close'][night, j])
                    and np.isfinite(p['close'][night-1, j]) and p['close'][night-1, j] > 0]
        ranked = sorted(eligible, key=lambda j: (
            -(float(p['close'][night, j])/float(p['close'][night-1, j])-1), str(p['codes'][j])))[:4]
        pending.extend((night, j) for j in ranked)
        trigger = p['close'][d] > p['high'][d-1]
        day = str(p['days'][d])
        in_period = '2024-01-01' <= day <= '2025-12-31'

        def row(j, **extra):
            return dict(d=d, j=int(j), day=day, code=str(p['codes'][j]), **extra)

        if in_period:
            result['P1'].extend(row(j, nominated=night) for j in ranked if trigger[j])
        active, hits = [], {}
        for nominated, j in pending:
            if d-nominated > 5:
                continue
            if trigger[j]:
                hits[j] = min(nominated, hits.get(j, nominated))
            else:
                active.append((nominated, j))
        pending = active
        if in_period:
            result['P5'].extend(row(j, nominated=n) for j, n in sorted(hits.items()))
            with np.errstate(all='ignore'):
                gap = p['open'][d].astype(float)/p['close'][night]-1
            green = p['close'][d] > p['open'][d]
            result['G10'].extend(row(j) for j in pool if gap[j] >= .10 and green[j])
            result['G5V'].extend(row(j) for j in pool if gap[j] >= .05 and green[j]
                                 and p['turnover'][d, j] >= 2*f['to20'][night, j])
    return result


def scan_group(key):
    code, start, _ = key.split(':')
    if code in {'US.AMC', 'US.GME', 'US.LMND', 'US.QUBT', 'US.BBAI', 'US.ACHR', 'US.ASTS'} or (
            code == 'US.COIN' and start.startswith('2024-11')):
        return '闪电8'
    if code in {'US.TSLA', 'US.AMPX', 'US.AMD'} or (code == 'US.IONQ' and start.startswith('2025-09')):
        return '快4'
    if code in {'US.UPST', 'US.CRCL', 'US.PL', 'US.RIVN'}:
        return '慢点名4'
    return '其余12'


def coverage(p, overview, rows, wide_first):
    timely = C.timely(p, overview, rows)
    result = []
    for s in timely:
        inside = [k for k, r in enumerate(rows) if r['j'] == s['j'] and s['first'] <= r['d'] <= s['peak']]
        first = min(inside, key=lambda k: rows[k]['d']) if inside else None
        result.append(dict(key=s['key'], group=scan_group(s['key']),
            timely_days=[rows[k]['day'] for k in s['indices']],
            first_signal=rows[first]['day'] if first is not None else None,
            any_timely=bool(s['indices']), first_signal_timely=first in s['indices'] if first is not None else False,
            wide_first_timely_day=wide_first.get(s['key']),
            hits_wide_first=any(rows[k]['day'] == wide_first.get(s['key']) for k in s['indices'])))
    return result


def extra_summary(rows, exit_rule):
    result = M1.summary(rows, exit_rule)
    n = result.get('valid', 0)-result.get('top1_count', 0)
    result['trimmed_mean_r'] = (result['total_r']-result['top1_r'])/n if n else None
    return result


def controls(baseline):
    result = {}
    for year in C.YEARS:
        group, random = baseline['groups'][year], baseline['random'][year]
        copied = dict(wide=group['all'], ie47=group['ie47_attempts'], random4=random)
        trimmed = {}
        for exit_rule in ('X9','X21'):
            source = random[exit_rule]
            # Every source signal is valid, so every daily-four draw has the same n.
            if group['all'][exit_rule]['valid'] != group['all'][exit_rule]['signals']:
                raise ValueError('random trimmed mean cannot be derived from saved aggregates')
            denominator = source['valid']['mean']-source['top1_count']['mean']
            trimmed[exit_rule] = (source['total_r']['mean']-source['top1_r']['mean'])/denominator
        copied['random4_trimmed_mean_r'] = trimmed
        result[year] = copied
    return result


def run():
    P1.guard()
    before = C.resources()
    p, f, overview = C.load()
    snapshot = C.read(C.INPUT/'selection-inputs.json')
    picks = {int(k): set(v) for k, v in snapshot['picks'].items()}
    rows = C.signals(p, f)
    wide_first = {s['key']: rows[s['indices'][0]]['day'] for s in C.timely(p, overview, rows) if s['indices']}
    scans = scan_signals(p, f)
    di = {str(day): d for d, day in enumerate(p['days'])}
    ci = {str(code): j for j, code in enumerate(p['codes'])}
    ie = [dict(day=a['day'], code=a['code'], d=di[a['day']], j=ci[a['code']])
          for a in overview['account']['attempts'] if a['kind'].startswith('ie47')]
    ie_segments = coverage(p, overview, ie, wide_first)
    ie_hits = {s['key'] for s in ie_segments if s['any_timely']}
    baseline = C.read(C.OUT/'m1.json')['variants']['existing']
    cache, output = {}, {}
    for name, signals in scans.items():
        for r in signals:
            key = r['d'], r['j']
            if key not in cache:
                cache[key] = C.trial(p, f, *key, 'existing')
            r['trial'] = cache[key]
        cov = coverage(p, overview, signals, wide_first)
        daily = Counter(r['d'] for r in signals)
        yearly = {}
        for year in C.YEARS:
            subset = [r for r in signals if year == 'all' or r['day'].startswith(year)]
            selected = [s for s in cov if year == 'all' or s['key'].split(':')[1].startswith(year)]
            ds = [d for d, day in enumerate(p['days']) if '2024-01-01' <= day <= '2025-12-31'
                  and (year == 'all' or str(day).startswith(year))]
            overlaps = sum(any(r['code'] in picks.get(n, ()) for n in range(max(0, r['d']-10), r['d']))
                           for r in subset)
            selected_ie = {k for k in ie_hits if year == 'all' or k.split(':')[1].startswith(year)}
            hits = {s['key'] for s in selected if s['any_timely']}
            yearly[year] = dict(signals=len(subset), days=len(ds),
                signals_median=float(np.median([daily[d] for d in ds])),
                signals_p90=float(np.quantile([daily[d] for d in ds], .9)),
                any_timely=len(hits), first_signal_timely=sum(s['first_signal_timely'] for s in selected),
                hits_wide_first=sum(s['hits_wide_first'] for s in selected), denominator=len(selected),
                union_ie47=len(selected_ie | hits), added_to_ie47=sorted(hits-selected_ie),
                recent_ie47=overlaps, recent_ie47_share=overlaps/len(subset) if subset else None,
                costs={x: extra_summary(subset, x) for x in ('X9', 'X21')})
        width = M1.width_cost(p, {key: signals for key in ('gain_adr_top4', 'gain_adr_top8', 'rvol_top4', 'rvol_top8')})
        output[name] = dict(yearly=yearly, segments=cov, width=width['rvol_top4'])
        print(name, 'signals', len(signals), 'timely', yearly['all']['any_timely'], flush=True)
    result = dict(task='read-only prework; no account replay or score', interval=['2024-01-01','2025-12-31'],
        scans=output, ie47_segments=ie_segments,
        controls=controls(baseline),
        resources_before=before, resources_after=C.resources(),
        sources=C.provenance([C.FLOW/'overview-account-v5.json', C.INPUT/'selection-inputs.json',
            C.OUT/'m1.json', C.OUT/'m2.json', *[C.PANEL/(n+'.npy') for n in p],
            C.HERE/'common.py', C.HERE/'m1_trial_cost.py', C.HERE/'p2_scans.py',
            C.ROOT/'studies/martin_luk/rflow_focus.py']))
    C.write('p2', result)


def render(result):
    lines = ['## 2. 另外两个扫描的日 K 直译', '',
        '四个定义按任务书固定。P1、P5 每夜在当夜宽名单内按当日涨幅降序取前4，同值按代码排序。'
        'P1 次日检查。P5 每次点名各观察5个交易日，第一次收盘越前高即结束该次观察；'
        '连续点名可以产生重叠观察，同票同日信号合并。P5 观察中不重新要求宽名单资格。'
        '2023年只维护暖机状态，信号只计2024至2025年。', '',
        'G10 用前夜宽名单、当日开盘跳空至少10%和阳线收盘。G5V 用至少5%跳空、'
        '当日成交额至少前夜20日均额的2倍和阳线收盘。成交额是整日累计，不能解释为盘前放量已被证实。', '',
        '共同止损调用 common.trial 的 existing 版，保留1%最小距离；X9、X21、MFE和随机对照均沿用测量一。'
        '宽名单、IE47、随机4只的对照直接读取已提交 m1.json 的 existing 版。', '',
        '### 2.1 信号量、及时覆盖和合并上限', '']
    lines += C.table(['扫描','年度','信号数','每日中位','每日P90','任一及时','自身首信号及时','宽池首日命中','与IE47并集','新增段'],
        [[name,year,s['signals'],C.fmt(s['signals_median']),C.fmt(s['signals_p90']),
          f"{s['any_timely']}/{s['denominator']}",s['first_signal_timely'],s['hits_wide_first'],s['union_ie47'],
          '、'.join(s['added_to_ie47']) or '无']
         for name,scan in result['scans'].items() for year,s in scan['yearly'].items()])
    lines += ['任一及时：段内任一信号日收盘买入，到峰值仍剩至少半段对数涨幅。'
        '自身首信号及时：只评该扫描在段内的第一个信号。本次两项相同。'
        '另列宽池首日命中，固定在上次宽名单的第一个及时突破日上检查，复用 M2 的首日口径。'
        '这能与上次 rvol 前4的14段、首日5段直接对照，不能把它和自身首信号口径混用。', '',
        'IE47 现状为2024年5段、2025年6段，共11/28。上次 rvol 前4为14/28。'
        '下表“有”按任一及时信号计；“无”包含没有信号及信号太晚。', '']
    for name, scan in result['scans'].items():
        lines += C.table([name+' 分组','有及时信号','没有及时信号'],
            [[group,'、'.join(s['key'] for s in scan['segments'] if s['group'] == group and s['any_timely']) or '无',
              '、'.join(s['key'] for s in scan['segments'] if s['group'] == group and not s['any_timely']) or '无']
             for group in ('闪电8','快4','慢点名4','其余12')])
    lines += ['逐段信号日期与各年新增段保存在 [p2.json](measure_20261113/out/p2.json)。'
        '四个扫描均没有及时覆盖快组4段，也没有及时覆盖 UPST、CRCL、PL、RIVN。', '',
        '### 2.2 独立逐笔成本', '',
        '各年按入场年归属整笔结果，允许跨年持有。平均R与合计R不考虑账户名额、杠杆和复利。'
        '去最好1%取 ceil(有效数×1%)。亏损均值列显示负R。MFE 为止损前最多60日的收盘最大浮盈，'
        '不因均线离场截断。本次四个新扫描信号均有效，没有止损距离剔除。', '']
    for year in C.YEARS:
        for exit_rule in ('X9','X21'):
            records = [(name,scan['yearly'][year]['costs'][exit_rule]) for name,scan in result['scans'].items()]
            for label,field in (('宽名单全部信号','wide'),('IE47全部尝试','ie47')):
                stats = dict(result['controls'][year][field][exit_rule])
                n = stats['valid']-stats['top1_count']
                stats['trimmed_mean_r'] = (stats['total_r']-stats['top1_r'])/n
                records.append((label,stats))
            random = result['controls'][year]['random4'][exit_rule]
            stats = {k:v['mean'] for k,v in random.items()}
            stats['trimmed_mean_r'] = result['controls'][year]['random4_trimmed_mean_r'][exit_rule]
            records.append(('每日随机4只，200次均值',stats))
            lines += [f'{year}，{exit_rule}。', '']
            lines += C.table(['扫描或对照','有效数','胜率','平均R','去最好1%均R','投入盈亏比','亏损均R','合计R'],
                [[label,C.fmt(s['valid'],digits=0),C.fmt(s['win_rate'],True),C.fmt(s['mean_r']),
                  C.fmt(s['trimmed_mean_r']),C.fmt(s['payoff_invested']),-round(s['loss_mean_r'],2),C.fmt(s['total_r'])]
                 for label,s in records])
            lines += C.table(['扫描或对照','次日止损','≥5R','MFE≥5R','平均持有交易日'],
                [[label,C.fmt(s['stop_d1'],True),C.fmt(s['actual_ge5'],True),C.fmt(s['mfe_ge5'],True),C.fmt(s['hold_mean'])]
                 for label,s in records])
    lines += ['随机行引用原200次抽样统计量的均值，没有重新抽取一组对照。'
        '原宽名单全部信号均有效，每次抽样有效数固定，所以随机行去头均R可以精确由'
        '（平均合计R−平均头部R）÷（固定有效数−固定头部笔数）得到。', '',
        '### 2.3 同时未平仓数与前10夜点名重合', '',
        '宽度沿用 M1.width_cost，按 X9 收盘完成退出和入场后的存量，重复试仓独立计数。'
        '每日分位包含无信号日。点名重合检查信号日之前第1至第10个交易日，排除信号当晚；'
        '使用缓存选择期 picks，没有重跑 IE47 点名。', '']
    lines += C.table(['扫描','年度','X9未平仓中位','X9未平仓P90','前10夜IE47点名数','占信号比例'],
        [[name,year,C.fmt(scan['width'][year]['open_median']),C.fmt(scan['width'][year]['open_p90']),
          s['recent_ie47'],C.fmt(s['recent_ie47_share'],True)]
         for name,scan in result['scans'].items() for year,s in scan['yearly'].items()])
    return lines


if __name__ == '__main__':
    run()
