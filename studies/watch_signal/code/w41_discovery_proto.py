"""Discovery-only experiment for the five frozen W41 hypotheses."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import resource
import sys
import time

import numpy as np

import w41_data as w
import w41_signals as s

HERE = Path(__file__).resolve().parent
NOTES = HERE.parent / 'notes'
sys.path.insert(0, str(HERE.parents[2] / 'scripts'))
from heavy_compute_lock import heavy_compute_lock

REGIMES = ('UP', 'RANGE', 'DOWN')
BLOCKS = ('D1', 'D2', 'D3')
N_PERM = 500
SEED = 41


@dataclass
class Panel(s.CheckpointPanel):
    labels: np.ndarray
    filled: np.ndarray
    blocks: np.ndarray
    regimes: np.ndarray


def day_iv(row):
    value = row.get('iv')
    return np.nan if value is None else value


def minute_matrix(symbol, ticks, first_day):
    """Parse one bounded symbol at a time. bar_fields rejects dates before exposing payloads."""
    locations, rows = [], []
    for ts, payload in w.bar_fields(symbol, 'minute', stage='discovery',
                                    forward_prices=True, min_date=first_day):
        loc = ticks.get(ts)
        if loc is not None:
            if locations and locations[-1] >= loc:
                raise ValueError(f'Out-of-order minute for {symbol} at {ts}')
            locations.append(loc)
            rows.append(payload)
    result = np.full((len(ticks), 5), np.nan)
    if locations:
        values = np.fromstring(b','.join(rows), sep=',')
        result[locations] = values.reshape(len(locations), 5)
    return result


def prepare(*, round_two=False):
    symbols, indices = w.manifest()
    index_daily = {k: list(w.bars(k, 'index_daily', stage='discovery')) for k in indices}
    calendar = [b.ts for b in w.bars('HK.800000', 'index_daily', stage='discovery', forward_prices=True)]
    active = [d for d in calendar if w.DISCOVERY_SIGNAL_START <= d <= w.DISCOVERY_END]
    if len(active) != 97 or len(symbols) != 166:
        raise ValueError('Unexpected Discovery panel')
    indices_by_day = {d: i for i, d in enumerate(calendar)}
    calendar_set = set(calendar)
    histories = {k: list(w.bars(k, 'daily', stage='discovery')) for k in symbols}
    market = [w.market_regime(d, calendar, index_daily, histories) for d in active]
    hk = defaultdict(dict)
    for k, d, row in w.records('hkex', stage='discovery'):
        hk[k][d] = row
    ticks = {}
    ends = {}
    for b in w.bars('HK.800000', 'index_minute', stage='discovery', forward_prices=True, min_date=active[0]):
        if b.ts[:10] >= active[0] and w.session(b.ts) in ('am', 'pm'):
            ticks[b.ts] = len(ticks)
            ends[b.ts[:10]] = len(ticks)
    stamps = list(ticks)
    starts = {d: ticks[d + ' 09:31:00'] for d in ends}
    if round_two:
        predicates, spot_builder, checkpoints = s.r2_options, s.r2_prepare_spot, s.r2_checkpoint_arrays
        sides, modes_count, slots = s.R2_SIDES, 4, 1
    else:
        predicates, spot_builder, checkpoints = s.option_masks, s.prepare_spot, s.checkpoint_arrays
        sides, modes_count, slots = s.SIDES, 3, 2
    shape = (modes_count, len(active), len(symbols), 5, slots)
    masks = np.zeros(shape, dtype=np.uint8)
    clocks = np.full(shape, 99, dtype=np.uint8)
    events = np.zeros(shape, dtype=np.int32)
    options = np.zeros(shape[1:4], dtype=np.uint8)
    empty = np.full((4, 5, 4) if round_two else (3, 5, 3), np.nan)
    labels, filled, blocks, regimes = [empty], [False], [-1], [-1]
    for col, symbol in enumerate(symbols):
        history = histories[symbol]
        daily = {b.ts: b for b in history}
        close = {b.ts: b.close for b in w.bars(symbol, 'daily', stage='discovery', forward_prices=True)}
        features = {d: row for _, d, row in w.records('features', symbol=symbol, stage='discovery')}
        spot_opts = hk[symbol]
        ohlcv = minute_matrix(symbol, ticks, active[0])
        prices = ohlcv[:, :3].T
        for j, day in enumerate(active):
            i = indices_by_day[day]
            prior = calendar[i-1]
            obs = features.get(prior, {})
            options[j, col] = s.prior_options(day, i, calendar, spot_opts, features, predicates=predicates)
            atr = w.atr14(history, day, calendar)
            spot = spot_builder(day, calendar, i, daily, atr, obs, market[j])
            if not spot:
                continue
            day_slice = slice(starts[day], ends[day])
            forward = calendar[i:i+5]
            boundaries = [ends[d] for d in forward]
            exit_close = [close.get(d, np.nan) for d in forward]
            exit_iv = [day_iv(features.get(d, {})) if d <= w.DISCOVERY_END else np.nan for d in forward]
            block = next(n for n, k in enumerate(BLOCKS) if w.BLOCKS[k][0] <= day <= w.BLOCKS[k][1])
            cache = {}
            for modes, bar, votes in checkpoints(spot, stamps[day_slice], ohlcv[day_slice], calendar_set):
                t = s.CHECKPOINTS.index(bar.ts[11:])
                for f, vote in enumerate(votes):
                    if not vote:
                        continue
                    for mode in modes:
                        cell = (mode, j, col, f)
                        pair = masks[cell]
                        if vote in pair:
                            continue
                        slot = int(pair[0] != 0)
                        if slot >= slots or pair[slot]:
                            raise AssertionError('Unexpected third checkpoint predicate')
                        side = sides[f]
                        key = (t, side)
                        if key not in cache:
                            loc = ticks[bar.ts] + 1
                            nxt = (w.Bar(stamps[loc], *ohlcv[loc])
                                   if loc < ends[day] and np.isfinite(ohlcv[loc, 0]) else None)
                            fill = w.next_open(bar, nxt, atr)
                            cache[key] = len(labels)
                            filled.append(not fill.unfillable)
                            blocks.append(block)
                            regimes.append(REGIMES.index(spot.regime))
                            labels.append(empty if fill.unfillable else
                                          s.stop_paths(nxt.open, side, atr, prices, loc, boundaries,
                                                       exit_close, exit_iv, day_iv(obs), round_two=round_two))
                        masks[cell + (slot,)] = vote
                        events[cell + (slot,)] = cache[key]
                        clocks[cell + (slot,)] = t
    return Panel(masks, clocks, events, options, np.asarray(labels), np.asarray(filled),
                 np.asarray(blocks), np.asarray(regimes))


def trades(p, mode, families, **kwargs):
    chunks = []
    for event, family, grade, raw_grade in s.replay(p, mode, families, **kwargs):
        present = event > 0
        chunks.append(np.column_stack([x[present] for x in (event, family, grade, raw_grade)]))
    return np.concatenate(chunks)


def mean(values):
    good = values[np.isfinite(values)]
    return float(good.mean()) if len(good) else None


def metrics(p, rows, horizon, stop):
    ids = rows[:, 0]
    fills = p.filled[ids]
    net, mfe, iv = p.labels[ids, stop, horizon-1, :3].T
    usable = np.isfinite(net)
    scores = net[usable]
    peaks = mfe[np.isfinite(mfe)]
    n = len(scores)
    wins, losses = scores[scores > 0], scores[scores < 0]
    win = len(wins) / n if n else None
    z = 1.645
    wilson = ((win + z*z/(2*n) - z*np.sqrt(win*(1-win)/n + z*z/(4*n*n))) / (1+z*z/n)
              if n else None)
    def breakdown(groups, names):
        return {name: [int(sum_mask.sum()), mean(net[sum_mask])] for i, name in enumerate(names)
                for sum_mask in [(groups[ids] == i) & usable]}
    return dict(attempts=len(ids), filled=int(fills.sum()), n=n,
                unfillable=1-float(fills.mean()) if len(ids) else None,
                hit=win, wilson95_lower=wilson, mean_bp=mean(scores),
                payoff=float(wins.mean() / -losses.mean()) if len(wins) and len(losses) else None,
                median_mfe=float(np.median(peaks)) if len(peaks) else None,
                burst=float((peaks >= 2.5).mean()) if len(peaks) else None, n_mfe=len(peaks),
                mean_delta_iv=mean(iv), n_iv=int(np.isfinite(iv).sum()), weekly=int(fills.sum())/(97/5),
                blocks=breakdown(p.blocks, BLOCKS), regimes=breakdown(p.regimes, REGIMES),
                risk_adjusted=float(scores.mean()/scores.std()) if n > 1 and scores.std() else None)


def admission(f, m, base):
    enough = 10 <= m['filled'] <= 85 and m['unfillable'] <= .15
    convex = (f == 2 and m['n'] > 0 and m['hit'] >= .52 and
              (m['payoff'] or 0) >= 1.35 and (m['burst'] or 0) >= .20)
    profitable = m['n'] > 0 and (m['hit'] >= .54 or convex) and m['mean_bp'] >= 25
    incremental = False
    if m['n'] and base['n']:
        lift = m['mean_bp'] - base['mean_bp']
        incremental = lift >= 20 or (m['hit'] - base['hit'] >= .04 and lift > 0)
    stable = sum(bp is not None and bp > 0 for _, bp in m['blocks'].values()) >= 2
    return [enough, profitable, incremental, stable]


def collapse(low, high):
    return (high['n'] < 5 or
            (low['n'] > 0 and high['hit'] < low['hit'] and low['burst'] is not None
             and high['burst'] is not None and high['burst'] < low['burst']))


def grade_metrics(p, tr, h, stop):
    return [metrics(p, tr[tr[:, 2] == g], h, stop) for g in (1, 2)]


def candidates(p):
    results = {}
    all_families = tuple(range(5))
    for mode in range(3):
        joint = trades(p, mode, all_families)
        for f in all_families:
            real = joint[joint[:, 1] == f]
            base_rows = trades(p, mode, all_families, ablated=[f])
            stripped = base_rows[base_rows[:, 1] == f]
            single_rows = trades(p, mode, all_families, merged=[f])
            single = single_rows[single_rows[:, 1] == f]
            for h in s.HORIZONS[f]:
                for stop in range(3):
                    base = metrics(p, stripped, h, stop)
                    low, high = grade_metrics(p, real, h, stop)
                    merge = collapse(low, high)
                    m = metrics(p, single if merge else real, h, stop)
                    gates = admission(f, m, base)
                    results[mode, f, h, stop] = dict(metrics=m, baseline=base, grades=[low, high],
                                                      merge=merge, gates=gates)
    return results


def rank_configs(group):
    eligible = [x for x in group if x['gates'][0] and x['metrics']['n'] and x['baseline']['n']]
    return (sum(all(x['gates']) for x in group), len(eligible),
            sum(x['metrics']['mean_bp'] - x['baseline']['mean_bp'] for x in eligible),
            sum(x['metrics']['risk_adjusted'] or 0 for x in eligible))


def choose(results):
    # Common horizon within each engine. Ties favor earlier enumerated modes,
    # shorter horizons and HOLD, then fixed protection, then ATR protection.
    by_mode = []
    for mode in range(3):
        config = {}
        for families in [(0, 1), (2,), (3, 4)]:
            horizons = []
            for h in s.HORIZONS[families[0]]:
                keys = [(mode, f, h, max(range(3), key=lambda t: rank_configs([results[mode, f, h, t]])))
                        for f in families]
                horizons.append(keys)
            for key in max(horizons, key=lambda keys: rank_configs([results[k] for k in keys])):
                config[key[1]] = key
        by_mode.append(config)
    mode = max(range(3), key=lambda e: rank_configs([results[k] for k in by_mode[e].values()]))
    return mode, by_mode


def joint_replay(p, mode, config, results):
    admitted = list(config)
    merged = {f for f in admitted if results[config[f]]['merge']}
    history = []
    while admitted:
        real = trades(p, mode, admitted, merged=merged)
        remove, new_merges = [], []
        comparisons = {}
        for f in admitted:
            _, _, h, stop = config[f]
            cohort = real[real[:, 1] == f]
            grades = grade_metrics(p, cohort, h, stop)
            if f not in merged and collapse(*grades):
                new_merges.append(f)
            # One-family intervention keeps all other competing branches active.
            base_rows = trades(p, mode, admitted, ablated=[f], merged=merged)
            base = metrics(p, base_rows[base_rows[:, 1] == f], h, stop)
            actual = metrics(p, cohort, h, stop)
            gates = admission(f, actual, base)
            comparisons[s.FAMILIES[f]] = dict(metrics=actual, grades=grades, baseline=base, gates=gates)
            if not all(gates):
                remove.append(f)
        history.append(dict(families=[s.FAMILIES[f] for f in admitted],
                            gates={k:v['gates'] for k,v in comparisons.items()},
                            merged_now=[s.FAMILIES[f] for f in new_merges]))
        if new_merges:
            merged.update(new_merges)
        elif remove:
            admitted = [f for f in admitted if f not in remove]
        else:
            return admitted, merged, comparisons, history
    return [], merged, {}, history


def permutation(p, mode, config, families, merged, reference):
    """Joint shuffle of all five option masks on each date, receiver spot and labels fixed."""
    rng = np.random.default_rng(SEED)
    nd, ns = p.options.shape[:2]
    exceed = np.zeros((5, 3, 3), dtype=int)  # valid draws, mean exceedances, hit exceedances
    for start in range(0, N_PERM, 32):
        batch = min(32, N_PERM-start)
        perm = rng.permuted(np.broadcast_to(np.arange(ns, dtype=np.int16), (batch, nd, ns)), axis=2)
        totals = np.zeros((5, 3, 3, batch))
        for ids, family, grade, _ in s.replay(p, mode, families, permutations=perm, merged=merged):
            for f in families:
                _, _, h, stop = config[f]
                values = p.labels[ids, stop, h-1, 0]
                usable = (family == f) & np.isfinite(values)
                for g in (0, 1, 2):
                    chosen = usable if not g else usable & (grade == g)
                    totals[f, g, 0] += chosen.sum(axis=1)
                    totals[f, g, 1] += np.where(chosen, values, 0.).sum(axis=1)
                    totals[f, g, 2] += (chosen & (values > 0)).sum(axis=1)
        for f in families:
            for g, actual in enumerate(reference[f]):
                if not actual['n']:
                    continue
                count, total, wins = totals[f, g]
                ok = count > 0
                exceed[f, g] += (ok.sum(),
                                 (total[ok]/count[ok] >= actual['mean_bp']-1e-9).sum(),
                                 (wins[ok]/count[ok] >= actual['hit']-1e-12).sum())
    return {s.FAMILIES[f]: [dict(valid=int(n), p_mean=(1+a)/(1+n) if n else None,
                                 p_hit=(1+b)/(1+n) if n else None)
                             for n,a,b in exceed[f]] for f in families}


def rounded(value):
    if isinstance(value, dict):
        return {k:rounded(v) for k,v in value.items()}
    if isinstance(value, (list, tuple)):
        return [rounded(v) for v in value]
    if isinstance(value, (np.floating, float)):
        return round(float(value), 6)
    if isinstance(value, np.integer):
        return int(value)
    return value


def experiment():
    before = time.monotonic()
    p = prepare()
    prepared = time.monotonic()
    results = candidates(p)
    mode, by_mode = choose(results)
    config = by_mode[mode]
    families = list(range(5))
    merged = {f for f, k in config.items() if results[k]['merge']}
    selected = trades(p, mode, families, merged=merged)
    raw_joint = trades(p, mode, families)
    all_stripped = trades(p, mode, families, ablated=families)
    reference, raw_ref, details = {}, {}, {}
    for f, key in config.items():
        _, _, h, stop = key
        outcome = (h, stop)
        rows = selected[selected[:, 1] == f]
        base_rows = trades(p, mode, families, ablated=[f], merged=merged)
        base = metrics(p, base_rows[base_rows[:, 1] == f], *outcome)
        m = metrics(p, rows, *outcome)
        grads = grade_metrics(p, rows, *outcome)
        raw_rows = raw_joint[raw_joint[:, 1] == f]
        raw_grades = grade_metrics(p, raw_rows, *outcome)
        raw_ref[f] = [metrics(p, raw_rows, *outcome), *raw_grades]
        reference[f] = [m, *grads]
        details[s.FAMILIES[f]] = dict(
            horizon=h, stop=s.STOPS[stop], metrics=m, baseline=base,
            grades=raw_grades, merge=f in merged, gates=admission(f, m, base), emitted_grades=grads,
            all_stripped=metrics(p, all_stripped[all_stripped[:, 1] == f], *outcome),
            standalone=metrics(p, trades(p, mode, [f], merged=merged), *outcome),
            standalone_stripped=metrics(p, trades(p, mode, [f], ablated=[f]), *outcome))
    prob = permutation(p, mode, config, families, merged, reference)
    raw_p = permutation(p, mode, config, families, set(), raw_ref) if merged else prob
    for f in families:
        detail = details[s.FAMILIES[f]]
        # Raw grades use the same competing raw families in their intervention.
        base_rows = trades(p, mode, families, ablated=[f]) if merged else None
        base = (metrics(p, base_rows[base_rows[:, 1] == f], *config[f][2:])
                if merged else detail['baseline'])
        detail['raw_grade_p'] = raw_p[s.FAMILIES[f]][1:]
        detail['raw_grade_baseline'] = [base['n'], base['hit'], base['mean_bp']]
        detail['raw_grade_ablation'] = [
            dict(lift_bp=g['mean_bp'] - base['mean_bp'], lift_hit=g['hit'] - base['hit'])
            if g['n'] and base['n'] else None for g in detail['grades']]
    admitted, final_merged, final, history = joint_replay(p, mode, config, results)
    joint_p = {}
    if admitted:
        joint_ref = {f:[final[s.FAMILIES[f]]['metrics'], *final[s.FAMILIES[f]]['grades']] for f in admitted}
        joint_p = permutation(p, mode, config, admitted, final_merged, joint_ref)
    forks = {}
    for m in range(3):
        forks[s.MODES[m]] = {}
        for f in families:
            cells = []
            for h in s.HORIZONS[f]:
                for stop in range(3):
                    item = results[m,f,h,stop]
                    actual, base = item['metrics'], item['baseline']
                    lift = actual['mean_bp']-base['mean_bp'] if actual['n'] and base['n'] else None
                    cells.append([h, s.STOPS[stop], actual['n'], actual['hit'], actual['mean_bp'], lift,
                                  actual['risk_adjusted'], ''.join(str(int(x)) for x in item['gates']),
                                  int(item['merge'])])
            forks[s.MODES[m]][s.FAMILIES[f]] = cells
    timing = {s.MODES[m]: {s.FAMILIES[f]: [k[2],s.STOPS[k[3]], all(results[k]['gates'])]
                            for f,k in by_mode[m].items()} for m in range(3)}
    fingerprint = {file.name: hashlib.sha256(file.read_text(encoding='utf-8').encode('utf-8')).hexdigest()
                   for file in [HERE/'w41_signals.py', HERE/'w41_discovery_proto.py', HERE/'w41_data.py',
                                NOTES/'W41_PREREGISTRATION_CN.md']}
    return rounded(dict(stage='discovery', signal_start=w.DISCOVERY_SIGNAL_START,
                        signal_end=w.DISCOVERY_END, price_cap=w.INTERNAL_PURGE_END,
                        active_days=97, cost_bp=w.HK_COST_BP, cooldown_sessions=s.COOLDOWN_SESSIONS,
                        permutations=N_PERM, seed=SEED, sha256=fingerprint,
                        fork_columns=['sessions','stop','n','hit','mean_bp','lift_bp','mean_over_sd','G1-G4','merge'],
                        forks=forks, best_by_mode=timing,
                        timing_scores={s.MODES[e]: rank_configs([results[k] for k in c.values()])
                                       for e, c in enumerate(by_mode)},
                        mode=s.MODES[mode], families=details,
                        option_permutation=prob, joint_rounds=history, joint_metrics=final, joint_permutation=joint_p,
                        frozen={s.FAMILIES[f]:dict(mode=s.MODES[mode], sessions=config[f][2],
                                stop=s.STOPS[config[f][3]], codes=[s.signal_code(s.FAMILIES[f],1)] +
                                ([] if f in final_merged else [s.signal_code(s.FAMILIES[f],2)]))
                                for f in admitted}, prepare_seconds=prepared-before,
                        elapsed_seconds=time.monotonic()-before,
                        ru_maxrss_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def fmt(x, digits=1, scale=1):
    return '—' if x is None else f'{x*scale:.{digits}f}'


def report(r):
    frozen = r['frozen']
    lines = ['# W41 港股期权信号 · Discovery 原型', '',
             f"在 166 只股票、97 个活跃交易日内比较 5 个家族。统一入场采用 {r['mode']}，共享冷却重放后保留 {len(frozen)} 个家族。每笔标的方向收益扣除 12 bp，信号截至 2026-05-13，价格闭合上限为 2026-05-20。", '',
             '## 执行分叉', '',
             '每种入场时钟下，X、V、W 各自共用持有期，各家族独立选止损。依次比较四项门槛全过数、满足频数与可成交率的家族数、这些家族的净增益之和、每笔平均净收益除以标准差之和。平手时依预登记顺序取较早时钟、较短持有期及靠前止损方式。', '',
             '|入场时钟|H1|H2|H3|H4|H5|满足 G1|全部通过|','|---|---|---|---|---|---|---:|---:|']
    for mode, choices in r['best_by_mode'].items():
        cells = [f"{choices[f][0]}日 {choices[f][1]}" for f in s.FAMILIES]
        lines.append('|'+mode+'|'+'|'.join(cells)+f"|{r['timing_scores'][mode][1]}|{sum(v[2] for v in choices.values())}|")
    lines += ['', f"三种时钟按表内顺序分别有 {'、'.join(str(r['timing_scores'][mode][1]) for mode in s.MODES)} 个家族满足成交数及未成交率要求。本轮保留 {r['mode']} 作为比较其余分叉的时钟。", '',
              '## 家族准入与期权消融', '',
              'G1 为成交数与未成交率，G2 为净胜率、收益及 BV 例外，G3 为消融增益，G4 为至少两个正收益时间块。G5 按预登记第四条的分级规则处理，2 档不足五笔或胜率、爆发率同时倒挂时，压为 1 档并重放冷却。五个家族从首个检查点起共用同股日内名额与方向冷却。消融逐一移除被考察家族的期权条件，其余家族继续按相同规则竞争。', '',
              '|家族|尝试 / 成交|净胜率 / Wilson 下界 %|净 bp / 消融 bp|消融胜率 %|增益 bp|D1 / D2 / D3 净 bp|门槛 G1–G4|档位|置换 p（净收益）|',
              '|---|---:|---:|---:|---:|---:|---:|---|---|---:|']
    for f in s.FAMILIES:
        a = r['families'][f]
        m, b = a['metrics'], a['baseline']
        block = ' / '.join(fmt(m['blocks'][k][1]) for k in BLOCKS)
        gates = ' '.join('✓' if v else '×' for v in a['gates'])
        lift = m['mean_bp']-b['mean_bp'] if m['n'] and b['n'] else None
        lines.append(f"|{f}|{m['attempts']} / {m['filled']}|{fmt(m['hit'],1,100)} / {fmt(m['wilson95_lower'],1,100)}|"
                     f"{fmt(m['mean_bp'])} / {fmt(b['mean_bp'])}|{fmt(b['hit'],1,100)}|{fmt(lift)}|{block}|"
                     f"{gates}|{'合并' if a['merge'] else '保留两档'}|{fmt(r['option_permutation'][f][0]['p_mean'],3)}|")
    lines += ['', '入选时钟下，各止损方式使用相同目标持有期。右侧三个数字固定所选止损，按该引擎的短、中、长窗口排列，均为平均净 bp。','',
              '|家族|目标日数|持有|固定 2.5%|1 ATR|短 / 中 / 长窗口|','|---|---:|---:|---:|---:|---:|']
    for f in s.FAMILIES:
        detail = r['families'][f]
        versions = r['forks'][r['mode']][f]
        stop_cells = [fmt(x[4]) for x in versions if x[0] == detail['horizon']]
        horizon_cells = [fmt(x[4]) for x in versions if x[1] == detail['stop']]
        lines.append('|'+f+'|'+str(detail['horizon'])+'|'+'|'.join(stop_cells)+'|'+' / '.join(horizon_cells)+'|')
    lines += ['', '## 原始强度分档', '',
              '|代码|成交 N|净胜率 %|净 bp|盈亏比|MFE 中位 ATR|≥2.5 ATR %|平均 ΔIV|周频|置换 p|',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for f in s.FAMILIES:
        for grade,m in enumerate(r['families'][f]['grades'],1):
            lines.append(f"|{s.signal_code(f,grade)}|{m['n']}|{fmt(m['hit'],1,100)}|{fmt(m['mean_bp'])}|"
                         f"{fmt(m['payoff'],2)}|{fmt(m['median_mfe'],2)}|{fmt(m['burst'],1,100)}|"
                         f"{fmt(m['mean_delta_iv'],2)}|{fmt(m['weekly'],2)}|{fmt(r['families'][f]['raw_grade_p'][grade-1]['p_mean'],3)}|")
    lines += ['', '## 冻结配置', '']
    if not frozen:
        lines.append('本轮可冻结家族为零。')
    floor = r['families']['H4']
    ceiling = r['families']['H5']
    lines += ['', f"H4 加入期权后的平均净收益为 {fmt(floor['metrics']['mean_bp'])} bp，消融对照为 {fmt(floor['baseline']['mean_bp'])} bp。三个时间块中有 {sum(v[1] is not None and v[1] > 0 for v in floor['metrics']['blocks'].values())} 块为正。H5 的净收益置换 p 为 {fmt(r['option_permutation']['H5'][0]['p_mean'],3)}，成交 {ceiling['metrics']['n']} 笔，预登记频数上限为 85 笔。"]
    for f,c in frozen.items():
        m = r['joint_metrics'][f]['metrics']
        b = r['joint_metrics'][f]['baseline']
        lines.append(f"- {f}（{'、'.join(c['codes'])}）按 {c['mode']}、{c['sessions']} 个交易日、"
                     f"{c['stop']} 冻结。统一系统中保留 {m['n']} 笔，平均净收益 {fmt(m['mean_bp'])} bp，"
                     f"单独剥离该家族期权后的对照为 {fmt(b['mean_bp'])} bp。")
    lines += ['', '同一标的先取最早可发的检查点，同一分钟先取有效高档，再按 H1 至 H5 排序。发出即开始同向五个后续交易日冷却，1→2 可升级一次并重置。同股当日只有一次尝试。消融保留接收标的的价格、资金流、市况、成交与冷却，强度固定为 1。统一重放中的消融只移除被考察家族的期权条件。',
              '', 'VWAP 按连续分钟的典型价（高、低、收均值）乘成交量计算。午间累计量延续，成交取同一连续时段的下一分钟。止损从成交分钟起按实际开盘跳空或盘中触线退出，MFE 截至退出。止损分钟只计已知开盘价。ΔIV 使用退出交易日收盘 IV 相对入场前日的变化，触发盘中止损时为当日收盘代理。隔离带 IV 与缺失路径保持空值。JSON 分列尝试数、成交数、有效标签数及各指标分母。',
              '', '同日横截面置换 500 次，按股票成组交换全部期权谓词和缺失状态，保留接收股票的现货资金、价格、市况及收益，每次重放触发、分级、冲突和冷却。以实测或更高的净收益、胜率分别计算加一校正单侧 p。无该档成交的置换单列。此检验固定 Discovery 已选配置。原始分档的置换保留升级规则。合档后另行重放。原始各档均与同家族单档消融池比较。各档增益、三个市况、全部 135 个分叉，以及五族同时剥离和家族单独运行两种对照见 JSON。',
              '', f"实测总耗时 {r['elapsed_seconds']:.1f} 秒，其中准备数据 {r['prepare_seconds']:.1f} 秒，峰值 RSS {r['ru_maxrss_mb']:.1f} MiB。"]
    return '\n'.join(lines)+'\n'


if __name__ == '__main__':
    with heavy_compute_lock('w41-discovery-proto'):
        result = experiment()
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':'))+'\n'
        if len(payload.encode('utf-8')) >= 48000 or result['ru_maxrss_mb'] >= 450:
            raise RuntimeError(f"Summary size {len(payload)} bytes, RSS {result['ru_maxrss_mb']} MiB")
        md = report(result)
        (NOTES/'W41_DISCOVERY_PROTOTYPE_SUMMARY.json').write_text(payload, encoding='utf-8')
        (NOTES/'W41_DISCOVERY_PROTOTYPE.md').write_text(md, encoding='utf-8')
