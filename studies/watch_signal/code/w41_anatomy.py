"""W41 Discovery anatomy. Frozen descriptive contrasts, with no parameter search."""
from __future__ import annotations

from array import array
from collections import Counter, defaultdict
from datetime import date
import json
from pathlib import Path
import resource
import sys

import w41_data as w

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'scripts'))
from heavy_compute_lock import heavy_compute_lock

NOTES = Path(__file__).resolve().parents[1] / 'notes'
Q = (50, 75, 85, 90, 95, 98, 99)
FIELD_Q = (0, 10, 25, 50, 75, 90, 100)
HORIZONS = ('ret_close', 'ret_1d', 'ret_2d', 'ret_3d', 'ret_4d')


def quant(values, levels=Q):
    """Linear empirical quantiles, percent scale in levels."""
    a = sorted(values)
    if not a:
        return [None] * len(levels)
    out = []
    for p in levels:
        x = p * (len(a) - 1) / 100
        i = int(x)
        out.append(round(a[i] + (x - i) * (a[min(i + 1, len(a) - 1)] - a[i]), 5))
    return out


def samples():
    return defaultdict(lambda: array('d'))


def dist(values):
    return {'n': len(values), 'q': quant(values)}


def field_stats(values, total):
    return {'n': len(values), 'missing': total - len(values), 'negative': sum(v < 0 for v in values),
            'zero': values.count(0), 'positive': sum(v > 0 for v in values), 'q': quant(values, FIELD_Q)}


def skew(row):
    c, p = row.get('iv_c5'), row.get('iv_p5')
    return c - p if c is not None and p is not None else None


def rank60(rows, current):
    if current is None or len(rows) != 60 or any(v is None for v in rows):
        return None
    return sum(v <= current for v in rows) / 60


def finite_gt(a, b):
    return a is not None and b is not None and a > b


def elevated(row, baseline, key):
    band = baseline[key]
    value = row.get(key)
    return band is not None and value is not None and value > band[1]


# Each pair is (option-stripped price/flow eligibility, additional option filters).
def contrasts(side, daily, morning, options, baseline, features, rank, atr, market, breadth):
    prev = daily[-1]
    up = side == 1
    own, other = ('c', 'p') if up else ('p', 'c')
    row, last = options[-1], options[-2]
    v = row.get('otm_' + own + 'v')
    opp = row.get('otm_' + other + 'v')
    short = 's_otm_' + own + 'v'
    oi = 'tot_oi_' + own
    change = row.get('otm_' + own + 'd')
    high_activity = elevated(row, baseline, short)
    heavy = elevated(row, baseline, 'otm_' + own + 'v')
    expiry = row.get('has_1dte') == 1 and high_activity and finite_gt(v, opp) and finite_gt(change, 0)
    now, old = skew(row), skew(last)
    shift = now - old if now is not None and old is not None else None
    skew_ok = now is not None and side * now > 0
    shift_ok = shift is not None and side * shift > 0
    earlier = skew(options[-3])
    accelerating = (shift_ok and earlier is not None and side * (shift - (old - earlier)) > 0)
    growth = finite_gt(row.get(oi), last.get(oi))
    iv, hv = features.get('iv'), features.get('hv')
    cheap = finite_gt(hv, iv) or (rank is not None and rank <= .25)
    confirm = breakout = reclaim = False
    if len(morning) == 15:
        first, end = morning[:5], morning[-1].close
        confirm = end > max(b.high for b in first) if up else end < min(b.low for b in first)
        breakout = confirm and (end > max(b.high for b in daily[-3:]) if up else end < min(b.low for b in daily[-3:]))
        reclaim = confirm and side * (end - prev.close) > 0
    squeeze = sum(b.high - b.low for b in daily[-3:]) / 3 < min(atr, sum(b.high - b.low for b in daily[-8:-3]) / 5)
    accumulation = all(finite_gt(b.get(oi), a.get(oi)) for a, b in zip(options[-4:-1], options[-3:]))
    turnover = prev.close * prev.volume
    flow = [features.get(k) for k in ('main_in_flow', 'super_in_flow')]
    flow_ok = turnover > 0 and all(x is not None and side * x / turnover > 0 for x in flow)
    resonance = flow_ok and confirm and ((up and market in ('UP', 'RANGE') and breadth >= .5)
                                         or (not up and market == 'DOWN' and breadth <= .4))
    expensive_spot = prev.close >= max(b.close for b in daily[-5:])
    drawdown = daily[-5].close - prev.close >= 2 * atr
    put_activity = elevated(row, baseline, 'otm_pv')
    put_growth = finite_gt(row.get('tot_oi_p'), last.get('tot_oi_p'))
    put_easing = finite_gt(last.get('tot_oi_p'), row.get('tot_oi_p'))
    return {
        'expiry_raw': (True, expiry), 'expiry_skew': (True, expiry and skew_ok),
        'expiry_morning': (confirm, expiry), 'expiry_both': (confirm, expiry and skew_ok),
        'vcp': (squeeze and breakout, accumulation),
        'cheap_sweep': (confirm, cheap and heavy and growth and shift_ok),
        'overwrite_proxy': (up and expensive_spot and confirm, heavy and shift is not None and shift <= 0),
        'flow': (resonance, growth and shift_ok),
        'washout' if up else 'cascade': (drawdown and reclaim, put_activity and accelerating and (put_easing if up else put_growth))
    }


class Probe:
    def __init__(self):
        self.fails = Counter()
        self.net = array('d')
        self.mfe = array('d')
        self.attempts = 0

    def add(self, reason, label):
        self.attempts += 1
        if reason:
            self.fails[reason] += 1
        if label and label.ret_4d is not None:
            self.net.append(10000 * label.ret_4d - w.HK_COST_BP)
        if label and label.mfe_atr is not None:
            self.mfe.append(label.mfe_atr)

    def summary(self):
        def rate(n, d):
            return round(n / d, 5) if d else None
        r, m = self.net, self.mfe
        return dict(attempts=self.attempts, unfillable_rate=rate(sum(self.fails.values()), self.attempts),
                    reasons=dict(self.fails), n=len(r), hit=rate(sum(x > 0 for x in r), len(r)),
                    mean_net_bp=round(sum(r) / len(r), 3) if r else None, n_mfe=len(m),
                    median_mfe=quant(m, [50])[0], tail25=rate(sum(x >= 2.5 for x in m), len(m)),
                    tail40=rate(sum(x >= 4 for x in m), len(m)))


def audit_pair(row, prev, side, algebra):
    field = 'tot_oi_' + side
    a, b = prev.get(field), row.get(field)
    if a is None or b is None:
        return
    delta = b - a
    sign = 'rise' if delta > 0 else 'fall' if delta < 0 else 'flat'
    for name in ('tot_' + side + 'd', 'otm_' + side + 'd'):
        v = row.get(name)
        if v is None:
            continue
        c = algebra[name + '/' + sign]
        c['n'] += 1
        c['eq_signed'] += int(v == delta)
        c['eq_abs'] += int(v == abs(delta))
        c['eq_positive_part'] += int(v == max(0, delta))
        c['positive'] += int(v > 0)
        c['negative'] += int(v < 0)


def run():
    symbols, indices = w.manifest()
    if len(set(symbols)) != 166 or set(indices) != {'HK.800000', 'HK.800700'}:
        raise ValueError('Unexpected manifest universe')
    idx = {s: list(w.bars(s, 'index_daily', stage='discovery')) for s in indices}
    calendar = [b.ts for b in w.bars(indices[0], 'index_daily', stage='discovery', forward_prices=True)]
    calset = set(calendar)
    active = [d for d in calendar if w.DISCOVERY_SIGNAL_START <= d <= w.DISCOVERY_END]
    days_index = {d: i for i, d in enumerate(calendar)}
    if len(active) != 97:
        raise ValueError('Discovery calendar changed')
    expected = defaultdict(set)
    for b in w.bars('HK.800000', 'index_minute', stage='discovery', forward_prices=True):
        if w.session(b.ts) in ('am', 'pm'):
            expected[b.ts[:10]].add(b.ts)
    panel = {s: list(w.bars(s, 'daily', stage='discovery')) for s in symbols}
    hk = defaultdict(dict)
    for s, d, row in w.records('hkex', stage='discovery'):
        hk[s][d] = row
    market = {}
    block_counts = defaultdict(Counter)
    for d in active:
        state = w.market_regime(d, calendar, idx, panel)
        market[d] = state
        block = next(k for k, (lo, hi) in w.BLOCKS.items() if lo <= d <= hi)
        block_counts[block][state.label] += 1
    fields, paths, iv_groups = samples(), samples(), samples()
    algebra = defaultdict(Counter)
    volume_checks = defaultdict(Counter)
    expiry = defaultdict(Counter)
    probes = defaultdict(Probe)
    execution = Counter()
    for s in symbols:
        f = {d: r for _, d, r in w.records('features', symbol=s, stage='discovery')}
        opts = hk[s]
        history = panel[s]
        by_day = {b.ts: b for b in history}
        closes = {b.ts: b.close for b in w.bars(s, 'daily', stage='discovery', forward_prices=True)}
        iv = {d: r['iv'] for d, r in f.items()}
        minutes = defaultdict(list)
        for b in w.bars(s, 'minute', stage='discovery', forward_prices=True):
            if b.ts[:10] >= w.DISCOVERY_SIGNAL_START and w.session(b.ts):
                minutes[b.ts[:10]].append(b)
        for day in active:
            i = days_index[day]
            prior = calendar[i - 1]
            # Fields audit uses the observation date. Probe inputs below use T-1.
            row = opts.get(day, {})
            for key, val in (row | f.get(day, {})).items():
                if val is not None:
                    fields[key].append(val)
            for check, legs in [('total_call_put', ('tot_vol', 'tot_cv', 'tot_pv')),
                                ('otm_call_put', ('tot_vol', 'otm_cv', 'otm_pv'))]:
                total, call, put = (row.get(key) for key in legs)
                if None not in (total, call, put):
                    volume_checks[check]['n'] += 1
                    volume_checks[check]['equal'] += int(total == call + put)
                    volume_checks[check]['exceeds_total'] += int(call + put > total)
            for side in ('c', 'p'):
                audit_pair(row, opts.get(prior, {}), side, algebra)
            if row.get('has_1dte') is not None:
                expiry[day]['observed'] += 1
                expiry[day]['flagged'] += int(row['has_1dte'] == 1)
            w.require_available(prior, day + ' 09:45:00', calset)
            h = [by_day.get(d) for d in calendar[i - 8:i]]
            atr = w.atr14(history, day, calendar)
            morning = [b for b in minutes.get(day, ()) if '09:31:00' <= b.ts[11:] <= '09:46:00']
            signal = next((b for b in morning if b.ts[11:] == '09:45:00'), None)
            following = next((b for b in morning if b.ts[11:] == '09:46:00'), None)
            reason = 'missing_signal'
            entry = None
            if signal:
                fill = w.next_open(signal, following, atr or 0)
                reason, entry = fill.reason, fill.bar
            execution[reason or 'filled'] += 1
            obs = f.get(prior, {})
            initial = obs.get('iv')
            rank = rank60([iv.get(d) for d in calendar[i - 61:i - 1]], initial)
            spread = (initial - obs['hv']) if initial is not None and obs.get('hv') is not None else None
            option_window = [opts.get(d, {}) for d in calendar[i - 4:i]]
            baseline = w.hkex_baselines(prior, calendar, opts)
            for side, tag in [(1, 'B'), (-1, 'S')]:
                label = None
                if entry:
                    label = w.forward_path(entry, side, atr, calendar[i:i + 5], minutes, closes, iv, initial,
                                         stage='discovery', expected_minutes=expected)
                    for j, key in enumerate(HORIZONS):
                        ret = getattr(label, key)
                        prefix = tag + '/' + key + '/'
                        if ret is not None:
                            paths[prefix + 'pct'].append(100 * ret)
                            paths[prefix + 'atr'].append(entry.open * ret / atr)
                        excursion = label.excursions[j]
                        if excursion:
                            mfe, mae = excursion
                            paths[prefix + 'mfe'].append(mfe)
                            for threshold in (2, 3.5):
                                if mfe >= threshold:
                                    paths[prefix + 'mfe_ge' + str(threshold)].append(mfe)
                                    paths[prefix + 'mae_ge' + str(threshold)].append(mae)
                    if side == 1 and label.delta_iv is not None and spread is not None and rank is not None:
                        group = ('discount' if spread < 0 else 'premium') + '/' + ('low' if rank <= .25 else 'high' if rank >= .75 else 'middle')
                        iv_groups[group].append(label.delta_iv)
                if None in h or not atr:
                    continue
                state = market[day]
                rules = contrasts(side, h, [b for b in morning if b is not following], option_window, baseline, obs, rank, atr, state.label, state.breadth)
                for name, (base, option) in rules.items():
                    if name == 'overwrite_proxy' and side == -1:
                        continue
                    for group, ok in [('baseline', base), ('with_options', base and option)]:
                        probe = probes[name + '/' + tag + '/' + group]
                        if ok:
                            probe.add(reason, label)
    weekdays = defaultdict(Counter)
    months = defaultdict(Counter)
    flagged = {}
    for d, counts in expiry.items():
        wd = date.fromisoformat(d).strftime('%a')
        for group in (weekdays[wd], months[d[:7]]):
            group.update(counts)
            group['days'] += 1
            group['flag_days'] += int(counts['flagged'] > 0)
        if counts['flagged']:
            flagged[d] = counts['flagged']
    n = len(active) * len(symbols)
    return dict(stage='discovery', signal_dates=[active[0], active[-1]], price_end=w.INTERNAL_PURGE_END,
                symbol_days=n, n_symbols=len(symbols), n_days=len(active), cost_bp=w.HK_COST_BP,
                field_q=FIELD_Q, quantiles=Q, fields={k: field_stats(fields[k], n) for k in w.HKEX + w.FEATURES},
                oi_algebra=algebra, volume_algebra=volume_checks, expiry=dict(weekdays=weekdays, months=months, flagged_symbol_counts=flagged),
                execution=dict(execution), unfillable_rate=round(1 - execution['filled'] / n, 6),
                paths={k: dist(v) for k, v in paths.items()}, delta_iv={k: dist(v) for k, v in iv_groups.items()},
                regimes=block_counts, breadth_denominator_range=[min(v.coverage for v in market.values()), max(v.coverage for v in market.values())],
                probes={k: v.summary() for k, v in probes.items()},
                ru_maxrss_mb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1))


def report(r):
    fields = r['fields']
    lines = ['# W41 港股期权信号 · Discovery 实测', '',
           f"166 只标的，{r['signal_dates'][0]} 至 {r['signal_dates'][1]} 共 97 个信号日。09:45 确认，09:46 以标的开盘价模拟成交。五个交易日含入场日，价格路径最晚读至 5 月 20 日。收益按标的方向计算，IV 变化单位为波动率百分点。", '',
           '## 字段与持仓变动', '',
           f"分母为 {r['symbol_days']:,} 个标的日。下表按观测日期统计，完整分位数及正、零、负计数见同目录 JSON。", '',
           '|字段|有效数|负值数|中位数|P90|', '|---|---:|---:|---:|---:|']
    for key, rec in fields.items():
        lines.append(f"|{key}|{rec['n']}|{rec['negative']}|{rec['q'][3]}|{rec['q'][5]}|")
    lines += ['', '相邻交易日按同标的配对。表中相等数使用逐条精确比较。', '',
            '|Call 字段|总 Call OI 变化|配对数|等于有符号变化|等于变化绝对值|字段为正|', '|---|---|---:|---:|---:|---:|']
    for key in ['tot_cd', 'otm_cd']:
        for state in ['rise', 'fall', 'flat']:
            a = r['oi_algebra'].get(key + '/' + state, Counter())
            lines.append(f"|{key}|{state}|{a['n']}|{a['eq_signed']}|{a['eq_abs']}|{a['positive']}|")
    volume = r['volume_algebra']['total_call_put']
    lines += ['', f"总成交量等于 Call 与 Put 总量之和的记录为 {volume['equal']:,}/{volume['n']:,}。总 Call OI 下降时，tot_cd 仍有 {r['oi_algebra']['tot_cd/fall']['positive']:,} 条为正，otm_cd 有 {r['oi_algebra']['otm_cd/fall']['positive']:,} 条为正。需要实际净增仓时使用相邻交易日总 OI 差分。"]
    lines += ['', '按星期统计出现过 1DTE 的交易日数及该日历组的总天数。' + '、'.join(f"{k} {v['flag_days']}/{v['days']}" for k, v in r['expiry']['weekdays'].items()) + '。各月触发日如下。', '']
    for month in sorted(r['expiry']['months']):
        dates = [d[-2:] for d in sorted(r['expiry']['flagged_symbol_counts']) if d.startswith(month)]
        counts = r['expiry']['flagged_symbol_counts']
        peak = max(counts[month + '-' + d] for d in dates)
        peak_days = '、'.join(d for d in dates if counts[month + '-' + d] == peak)
        lines.append(f"- {month} 出现于 " + '、'.join(dates) + f" 日。其中 {peak_days} 日各有 {peak} 只标的触发，为该月样本最高值。")
    lines += ['', '## 标的收益、途中回撤与 IV', '', f"全池尝试 {r['symbol_days']:,} 次，成交 {r['execution']['filled']:,} 次，未成交率 {r['unfillable_rate']:.2%}。原因计数为 {dict((k,v) for k,v in r['execution'].items() if k!='filled')}。表内收益为成本前百分比，MFE 与到达峰值前的 MAE 均以入场前 ATR14 为单位。", '',
            '|方向|持有交易日|收益 N|收益 P50 / P90 (%)|MFE P90|MFE ≥ 2 的 MAE P90|MFE ≥ 3.5 的 MAE P90|', '|---|---:|---:|---:|---:|---:|---:|']
    for tag in ('B', 'S'):
        for i, k in enumerate(HORIZONS, 1):
            pre = tag + '/' + k + '/'
            def q(name, j):
                return r['paths'].get(pre + name, {'q': [None] * 7})['q'][j]
            lines.append(f"|{tag}|{i}|{r['paths'][pre+'pct']['n']}|{q('pct',0)} / {q('pct',3)}|{q('mfe',3)}|{q('mae_ge2',3)}|{q('mae_ge3.5',3)}|")
    lines += ['', '下表是第五个交易日收盘 IV 减去入场前一交易日 IV。折价指 IV < HV，低位和高位分别为相对于此前 60 个交易日的百分位 ≤25% 和 ≥75%。缺失任一条件时排除该项。', '',
            '|IV-HV / IV 排位|N|ΔIV P50|ΔIV P90|', '|---|---:|---:|---:|']
    for k, v in sorted(r['delta_iv'].items()):
        lines.append(f"|{k}|{v['n']}|{v['q'][0]}|{v['q'][3]}|")
    lines += ['', '## 市况', '',
            '以前一交易日两指数收盘与各自 MA20 的关系投票。两者均在均线上方且宽度 ≥60% 归 UP，两者均未高于均线且宽度 ≤40% 归 DOWN，其余归 RANGE。宽度分母为有前日收盘及 20 根日线的股票，实际范围为 ' + str(r['breadth_denominator_range']) + '。', '',
            '|时间块|UP|RANGE|DOWN|', '|---|---:|---:|---:|']
    for k, v in r['regimes'].items():
        lines.append(f"|{k}|{v.get('UP',0)}|{v.get('RANGE',0)}|{v.get('DOWN',0)}|")
    lines += ['', '## 五组探针', '',
            '固定描述性比较，无参数寻优。对照保留相同方向、价格、资金流及市况条件，移除期权条件。命中指第五个交易日收盘方向收益扣 12 bp 后为正。尾部比率仅以分钟路径完整的成交为分母，各组未成交原因及分母详见 JSON。', '',
            '- 到期窗口取前日 1DTE、近端同向 OTM 量超过此前 15 日 P75、同向 OTM 量大于对侧且同向 OTM 持仓变化字段为正。分别加入同向 IV 偏斜、早盘确认及两者。',
            '- VCP 取近三日平均日内振幅小于此前五日均值及 ATR14，早盘突破前三日极值，叠加同向总 OI 连增三日。',
            '- 低波动组取 IV 折价或低位，同向 OTM 量超过此前 15 日 P75，同向 OI 增长且偏斜同向移动。备兑代理取五日收盘高位、Call 放量且偏斜持平或下降。日汇总无法识别交易发起方。',
            '- 资金共振要求主力、超大单净额除以前日收盘价乘成交量的近似成交额后均同向，叠加同向 OI 增长及偏斜移动。多方要求 UP/RANGE 且宽度 ≥50%，空方要求 DOWN 且宽度 ≤40%。',
            '- 洗盘与下跌延续均要求近五日首尾收盘跌幅达到 2 ATR、Put 放量。多方要求收复前收、Put OI 下降及偏斜加速上移，空方要求跌破前收、Put OI 增长及偏斜加速下移。',
            '', '早盘确认取 09:45 收盘穿越 09:31–09:35 高低区间。偏斜取 Call IV 减 Put IV。每格按「含期权 / 对照」排列。', '',
            '|探针及方向|N|命中率 %|平均净 bp|MFE 中位|≥2.5 ATR %|≥4 ATR %|', '|---|---:|---:|---:|---:|---:|---:|']
    for name in sorted(k.removesuffix('/with_options') for k in r['probes'] if k.endswith('/with_options')):
        pair = [r['probes'][name + '/' + g] for g in ('with_options', 'baseline')]
        cells = []
        for key, mult in [('n', 1), ('hit', 100), ('mean_net_bp', 1), ('median_mfe', 1), ('tail25', 100), ('tail40', 100)]:
            cells.append(' / '.join('—' if p[key] is None else str(round(mult * p[key], 2)) for p in pair))
        lines.append('|' + name + '|' + '|'.join(cells) + '|')
    cheap = r['probes']['cheap_sweep/B/with_options']
    base = r['probes']['cheap_sweep/B/baseline']
    vcp = r['probes']['vcp/B/with_options']
    vcp_base = r['probes']['vcp/B/baseline']
    lines += ['', f"低波动同向增仓多头共 {cheap['n']} 笔，达到 2.5 ATR 的比例为 {cheap['tail25']:.1%}，早盘价格对照为 {base['tail25']:.1%}。VCP 多头加入连续增仓后，平均净收益从 {vcp_base['mean_net_bp']:.1f} bp 降至 {vcp['mean_net_bp']:.1f} bp。洗盘多头的完整条件仅覆盖 {r['probes']['washout/B/with_options']['n']} 笔，可用于逐笔复核。"]
    lines += ['', '逐标的持有分钟数据。MAE 取首次达到 MFE 之前的最深逆向波动，同分钟按逆向极值先出现计算。路径分钟覆盖对齐恒指交易时钟，09:30 竞价快照单列在原始输入，波幅仅计连续交易分钟，半日市随时钟缩短。各期末收益独立使用官方日收盘。多日标签和标的间存在重叠，成交次数不能视作独立试验。', '',
            f"峰值 RSS 为 {r['ru_maxrss_mb']} MiB。"]
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    with heavy_compute_lock('w41-anatomy'):
        result = run()
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
        if len(encoded.encode('utf-8')) >= 45000 or result['ru_maxrss_mb'] >= 450:
            raise RuntimeError('Anatomy output exceeds size or RSS budget')
        md = report(result)
        (NOTES / 'W41_DISCOVERY_ANATOMY_SUMMARY.json').write_text(encoded, encoding='utf-8')
        (NOTES / 'W41_DISCOVERY_ANATOMY.md').write_text(md, encoding='utf-8')
