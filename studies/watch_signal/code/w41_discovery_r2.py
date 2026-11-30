"""Round 2 Discovery selection, joined cooldown replay and content-addressed freeze."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import resource
import time

import numpy as np

import w41_data as w
import w41_discovery_proto as proto
import w41_signals as s
from heavy_compute_lock import heavy_compute_lock

HERE, NOTES = proto.HERE, proto.NOTES
CONFIG = NOTES / 'W41_FROZEN_DISCOVERY_CONFIG.json'
SUMMARY = NOTES / 'W41_DISCOVERY_R2_SUMMARY.json'
REPORT = NOTES / 'W41_DISCOVERY_R2.md'


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def digest(obj):
    return hashlib.sha256(canonical(obj).encode('utf-8')).hexdigest()


def key(f):
    return s.R2_FAMILIES[f]


def simulate(panel, mode, families, *, merged=(), ablated=(), permutations=None):
    return s.replay(panel, mode, families, merged=merged, ablated=ablated, permutations=permutations,
                    sides=s.R2_SIDES, priority=s.R2_PRIORITY)


def observed(panel, mode, families, **kwargs):
    chunks = []
    for ids, family, grade, raw in simulate(panel, mode, families, **kwargs):
        mask = ids > 0
        chunks.append(np.column_stack([x[mask] for x in (ids, family, grade, raw)]))
    return np.concatenate(chunks)


def shuffled(panel, mode, families, merged):
    """Retain sparse attempted signals per draw. Every outcome fork uses identical donors."""
    rng = np.random.default_rng(proto.SEED)
    days, stocks = panel.options.shape[:2]
    chunks = []
    for start in range(0, proto.N_PERM, 32):
        n = min(32, proto.N_PERM-start)
        donor = rng.permuted(np.broadcast_to(np.arange(stocks, dtype=np.int16), (n, days, stocks)), axis=2)
        for ids, family, _, _ in simulate(panel, mode, families, merged=merged, permutations=donor):
            draw, stock = np.nonzero(ids)
            if len(draw):
                chunks.append(np.column_stack((draw+start, ids[draw,stock], family[draw,stock])).astype(np.int32))
    return np.concatenate(chunks) if chunks else np.empty((0,3), np.int32)


def permutation_test(panel, ledger, config, actual):
    n = np.zeros(proto.N_PERM)
    total, wins = n.copy(), n.copy()
    for f, (h, stop) in config.items():
        rows = ledger[ledger[:,2] == f]
        values = panel.labels[rows[:,1], stop, h-1, 0]
        ok = np.isfinite(values)
        draws, values = rows[ok,0], values[ok]
        n += np.bincount(draws, minlength=proto.N_PERM)
        total += np.bincount(draws, weights=values, minlength=proto.N_PERM)
        wins += np.bincount(draws, weights=values > 0, minlength=proto.N_PERM)
    valid = n > 0
    count = int(valid.sum())
    def pvalue(numerators, observed_value):
        if not count or observed_value is None:
            return None
        exceed = np.count_nonzero(numerators[valid]/n[valid] >= observed_value-1e-10)
        return (1 + int(exceed))/(1 + count)
    return dict(draws=proto.N_PERM, valid=count, p_mean=pvalue(total, actual['mean_bp']),
                p_hit=pvalue(wins, actual['hit']))


def metrics(panel, rows, h, stop):
    m = proto.metrics(panel, rows, h, stop)
    labels = panel.labels[rows[:,0], stop, h-1]
    for col, name in [(1, 'atr'), (3, 'pct')]:
        vals = labels[:,col]
        vals = vals[np.isfinite(vals)]
        m['mfe_'+name+'_p50_p75_p90'] = np.percentile(vals, (50,75,90)).tolist() if len(vals) else [None]*3
    m['burst2'] = float((labels[np.isfinite(labels[:,1]),1] >= 2).mean()) if m['n_mfe'] else None
    return m


def portfolio_metrics(panel, rows, config):
    """Reuse the exact family accounting on one heterogeneous list of realized exits."""
    chosen = [panel.labels[r[:,0], stop, h-1] for f,(h,stop) in config.items()
              for r in [rows[rows[:,1] == f]]]
    ids = np.concatenate([rows[rows[:,1] == f,0] for f in config])
    view = proto.Panel(None, None, None, None, np.concatenate(chosen)[:,None,None,:],
                       panel.filled[ids], panel.blocks[ids], panel.regimes[ids])
    return metrics(view, np.arange(len(ids))[:,None], 1, 0)


def grade_pair(panel, rows, h, stop):
    return [metrics(panel, rows[rows[:,2] == g], h, stop) for g in (1,2)]


def keep_grades(low, high):
    return high['filled'] >= 5 and any(s.gt(high[k], low[k]) for k in ('hit','mean_bp','burst2','burst'))


def evaluate(actual, baseline, perm, flat, grades):
    lift = s.difference(actual['mean_bp'], baseline['mean_bp'])
    significant = any(s.ge(.05, perm[k]) for k in ('p_mean','p_hit'))
    positive = sum(s.gt(v[1], 0) for v in actual['blocks'].values())
    gates = [15 <= actual['filled'] <= 90 and s.ge(.15, actual['unfillable']),
             s.ge(actual['hit'], .55) and s.ge(actual['mean_bp'], 40),
             s.ge(lift, 30) and s.gt(actual['hit'], baseline['hit']) and significant,
             positive >= 2, flat or keep_grades(*grades)]
    return dict(metrics=actual, baseline=baseline, perm=perm, merged=flat, grades=grades,
                positive_blocks=positive, lift_bp=lift, gates=gates)


def rank(item):
    return (all(item['gates']), sum(item['gates']), item['positive_blocks'],
            item['lift_bp'] if item['lift_bp'] is not None else -np.inf,
            item['metrics']['mean_bp'] if item['metrics']['n'] else -np.inf)


def standalone(panel, mode, f):
    fs = [f]
    tr = observed(panel, mode, fs)
    base = observed(panel, mode, fs, ablated=fs)
    collapsed = observed(panel, mode, fs, merged=fs)
    ledgers = {}
    results = {}
    for h in s.R2_HORIZONS[f]:
        for stop in range(len(s.R2_STOPS)):
            pair = grade_pair(panel, tr, h, stop)
            flat = not keep_grades(*pair)
            if flat not in ledgers:
                ledgers[flat] = shuffled(panel, mode, fs, fs if flat else ())
            actual = metrics(panel, collapsed if flat else tr, h, stop)
            permutation = permutation_test(panel, ledgers[flat], {f:(h,stop)}, actual)
            results[h,stop] = evaluate(actual, metrics(panel,base,h,stop), permutation, flat, pair)
    return results


def join(panel, mode, config, picked):
    families = [f for f, item in picked.items() if all(item['gates'])]
    merged = {f for f in families if picked[f]['merged']}
    rounds = []
    while families:
        rows = observed(panel, mode, families, merged=merged)
        pairs = {f:grade_pair(panel, rows[rows[:,1] == f], *config[f]) for f in families}
        new_merges = [f for f in families if f not in merged and not keep_grades(*pairs[f])]
        if new_merges:
            merged.update(new_merges)
            rounds.append(dict(flatten=[key(f) for f in new_merges]))
            continue
        ledger = shuffled(panel, mode, families, merged)
        results = {}
        for f in families:
            h, stop = config[f]
            m = metrics(panel, rows[rows[:,1] == f], h, stop)
            base = observed(panel, mode, families, merged=merged, ablated=[f])
            b = metrics(panel, base[base[:,1] == f], h, stop)
            perm = permutation_test(panel, ledger, {f:(h,stop)}, m)
            results[f] = evaluate(m, b, perm, f in merged, pairs[f])
        kept = [f for f in families if all(results[f]['gates'])]
        rounds.append({key(f): dict(gates=x['gates'], n=x['metrics']['filled'],
                                    lift_bp=x['lift_bp'], perm=x['perm']) for f,x in results.items()})
        if kept == families:
            joint = {f:config[f] for f in kept}
            actual = portfolio_metrics(panel, rows, joint)
            stripped = observed(panel, mode, families, ablated=families)
            baseline = portfolio_metrics(panel, stripped, joint)
            return results, dict(metrics=actual, baseline=baseline,
                                 perm=permutation_test(panel, ledger, joint, actual)), rounds
        families = kept
    return {}, None, rounds


def compact(h, stop, item):
    m = item['metrics']
    return [h, stop, m['filled'], m['hit'], m['mean_bp'], item['lift_bp'], item['perm']['p_mean'],
            item['perm']['p_hit'], ''.join(str(int(v)) for v in item['gates']), int(item['merged'])]


def experiment():
    start = time.monotonic()
    panel = proto.prepare(round_two=True)
    cache, clocks = {}, []
    for mode in range(len(s.R2_MODES)):
        config, picked, forks = {}, {}, {}
        for f in range(5):
            # A single family sees exactly one clock in either split or uniform mode.
            effective = (2 if s.R2_SIDES[f] == 1 else 3) if mode == 0 else mode
            if (effective,f) not in cache:
                cache[effective,f] = standalone(panel, effective, f)
            choices = cache[effective,f]
            config[f] = max(choices, key=lambda k:rank(choices[k]))
            picked[f] = choices[config[f]]
            forks[key(f)] = [compact(*k, v) for k,v in choices.items()]
        surviving, combined, rounds = join(panel, mode, config, picked)
        clocks.append((config, picked, forks, surviving, combined, rounds))
    def clock_rank(run):
        _, picked, _, joint, _, _ = run
        return (len(joint), sum(x['positive_blocks'] for x in joint.values()),
                sum(x['lift_bp'] for x in joint.values()),
                sum(x['metrics']['mean_bp'] for x in joint.values()),
                sum(all(x['gates']) for x in picked.values()))
    mode = max(range(4), key=lambda i:clock_rank(clocks[i]))
    config, picked, _, joint, combined, rounds = clocks[mode]
    source_files = [Path(__file__).resolve(), HERE/'w41_signals.py', HERE/'w41_data.py',
                    HERE/'w41_discovery_proto.py', NOTES/'W41_PREREG_R2_CN.md']
    hashes = {str(p.relative_to(HERE.parent)):hashlib.sha256(p.read_bytes()).hexdigest() for p in source_files}
    frozen = dict(round='W41-R2', discovery_start=w.DISCOVERY_SIGNAL_START, discovery_end=w.DISCOVERY_END,
                  price_cap=w.INTERNAL_PURGE_END, clock_mode=s.R2_MODES[mode], timezone='Asia/Hong_Kong',
                  cooldown_sessions=s.COOLDOWN_SESSIONS, priority=['SX','SW','BV','BF','BX'],
                  cost_bp=w.HK_COST_BP, source_sha256=hashes, permutation_draws=proto.N_PERM, seed=proto.SEED,
                  families={})
    for f,x in joint.items():
        h, stop = config[f]
        time_idx = (1 if s.R2_SIDES[f] == 1 else 2) if mode == 0 else mode-1
        frozen['families'][key(f)] = dict(checkpoint=s.R2_TIMES[time_idx], side=s.R2_SIDES[f],
            horizon_sessions=h, stop=s.R2_STOPS[stop], merged=x['merged'],
            codes=[s.signal_code(key(f), g) for g in ((1,) if x['merged'] else (1,2))])
    frozen['config_sha256'] = digest(frozen)
    summary = dict(stage='discovery', round='W41-R2', symbol_count=166, days=97,
                   config_sha256=frozen['config_sha256'], mode=s.R2_MODES[mode],
                   stop_order=s.R2_STOPS, gate_order=['G1','G2','G3','G4','G5'],
                   fork_columns=['sessions','stop_index','filled','hit','mean_bp','lift_bp','p_mean','p_hit','gates','merged'],
                   clocks={}, standalone={key(f):v for f,v in picked.items()},
                   joint={key(f):v for f,v in joint.items()}, combined=combined, joint_rounds=rounds)
    for i,(cfg, individual, forks, survivors, portfolio, round_log) in enumerate(clocks):
        summary['clocks'][s.R2_MODES[i]] = dict(
            selected={key(f):[h,s.R2_STOPS[stop]] for f,(h,stop) in cfg.items()},
            standalone_pass=[key(f) for f,x in individual.items() if all(x['gates'])],
            joint_pass=[key(f) for f in survivors], combined_p=portfolio['perm'] if portfolio else None,
            joint_rounds=round_log, forks=forks)
    summary.update(seconds=time.monotonic()-start, ru_maxrss_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)
    return proto.rounded(summary), frozen


def report(summary, config):
    fmt = proto.fmt
    mode = summary['mode']
    chosen = summary['clocks'][mode]
    lines = ['# W41 第二轮 Discovery 原型与冻结结果', '',
             f"166 只标的、97 个信号日。最终时钟为 {mode}，共享冷却后冻结 {len(config['families'])} 个家族。收益取标的方向收益，统一扣除 12 bp。信号截至 2026-05-13，价格闭合上限为 2026-05-20。", '',
             '|时钟|各家族独立达标|共享名额后达标|组合置换 p（均值 / 胜率）|',
             '|---|---|---|---:|']
    for clock,c in summary['clocks'].items():
        p = c['combined_p']
        scores = ' / '.join(fmt(p[k], 3) for k in ('p_mean','p_hit')) if p else '—'
        lines.append('|'+clock+'|'+('、'.join(c['standalone_pass']) or '无')+'|'+
                     ('、'.join(c['joint_pass']) or '无')+'|'+scores+'|')
    lines += ['', '每个时钟先独立检验各家族的预登记持有期与止损。优先全过，其次按已过门槛数、正收益块数、净收益消融增益及平均净收益排序。时钟先比较联合达标家族数，再比较其正收益块数、增益与净收益之和。平手按独立达标家族数及登记时钟顺序。', '',
              '## 所选时钟下的独立结果', '',
              '|家族|持有日 / 止损|成交|净胜率 %|平均净 bp / 消融 bp|消融胜率 %|p 均值 / 胜率|D1 / D2 / D3 净 bp|G1–G5|档位|',
              '|---|---|---:|---:|---:|---:|---:|---:|---|---|']
    for family,x in summary['standalone'].items():
        h,st = chosen['selected'][family]
        m,b,p = x['metrics'],x['baseline'],x['perm']
        blocks = ' / '.join(fmt(m['blocks'][k][1]) for k in proto.BLOCKS)
        gates = ''.join('✓' if g else '×' for g in x['gates'])
        lines.append(f"|{family}|{h} / {st}|{m['filled']}|{fmt(m['hit'],1,100)}|"
                     f"{fmt(m['mean_bp'])} / {fmt(b['mean_bp'])}|{fmt(b['hit'],1,100)}|"
                     f"{fmt(p['p_mean'],3)} / {fmt(p['p_hit'],3)}|{blocks}|{gates}|{'合档' if x['merged'] else '两档'}|")
    lines += ['', 'G1 检查 15–90 笔及未成交率，G2 要求净胜率至少 55%、净收益至少 40 bp。G3 同时检查 30 bp 增益、胜率提升与置换显著性。G4 要求至少两个正收益块。G5 在高档样本不足五笔或没有优于低档的指标时压为单档，并重放冷却。', '',
              '同一时钟及所选持有期下的平均净 bp 如下。各分叉按自身的分档判定重放。','',
              '|家族|HOLD|固定 2.5%|1.0 ATR|1.2 ATR|','|---|---:|---:|---:|---:|']
    for f,cells in chosen['forks'].items():
        h = chosen['selected'][f][0]
        lines.append('|'+f+'|'+'|'.join(fmt(row[4]) for row in cells if row[0] == h)+'|')
    lines += ['', '## 联合重放与冻结', '']
    for family, x in summary['joint'].items():
        m = x['metrics']
        spec = config['families'][family]
        lines.append(f"- {'、'.join(spec['codes'])} 于 {spec['checkpoint']} 确认，下一连续分钟开盘成交，持有 {spec['horizon_sessions']} 日，采用 {spec['stop']}。共 {m['filled']} 笔，净胜率 {fmt(m['hit'],1,100)}%，平均 {fmt(m['mean_bp'])} bp，期权增益 {fmt(x['lift_bp'])} bp。")
    combined = summary['combined']
    if combined:
        m,b,p = combined['metrics'],combined['baseline'],combined['perm']
        lines += ['', f"组合成交 {m['filled']} 笔，净胜率 {fmt(m['hit'],1,100)}%，平均净收益 {fmt(m['mean_bp'])} bp。全部剥离期权后为 {fmt(b['mean_bp'])} bp、胜率 {fmt(b['hit'],1,100)}%。组合置换的均值 p 为 {fmt(p['p_mean'],3)}，胜率 p 为 {fmt(p['p_hit'],3)}。"]
    else:
        lines.append('没有通过全部门槛的联合成交，组合置换统计量无定义。')
    lines += ['', '## 波幅与分档', '',
              '|独立家族及原始档位|N|净胜率 %|净 bp|MFE P50 / P75 / P90 (%)|MFE P50 / P75 / P90 (ATR)|≥2 / ≥2.5 ATR %|平均 ΔIV|',
              '|---|---:|---:|---:|---:|---:|---:|---:|']
    for f,x in summary['standalone'].items():
        for label,m in [('整体',x['metrics']),('原1档',x['grades'][0]),('原2档',x['grades'][1])]:
            q = [' / '.join(fmt(v,2) for v in m['mfe_'+unit+'_p50_p75_p90']) for unit in ('pct','atr')]
            lines.append(f"|{f} {label}|{m['n']}|{fmt(m['hit'],1,100)}|{fmt(m['mean_bp'])}|{q[0]}|{q[1]}|"
                         f"{fmt(m['burst2'],1,100)} / {fmt(m['burst'],1,100)}|{fmt(m['mean_delta_iv'],2)}|")
    lines += ['', '检查点使用连续分钟典型价加权 VWAP。止损从成交分钟开始，跳空按实际开盘价。MFE 截至退出，止损分钟计入开盘价。ΔIV 为退出日收盘相对入场前日的变化，隔离带只提供价格。分块及各市况的成交数和净收益见 JSON。',
              '', '同日 166 只股票间成组置换期权条件及其缺失状态 500 次，接收标的的资金流、价格和市况固定，每次重放分档、优先级和五日冷却。联合家族的消融只移除被比较家族的期权谓词，组合对照移除所有家族的期权谓词。p 值采用加一校正，以有可计分交易的置换为分母。分叉筛选与置换共用 Discovery 样本。',
              '', f"冻结指纹 `{config['config_sha256']}`。配置按 UTF-8、排序键、紧凑 JSON 编码，对除 config_sha256 本身外的全部内容取 SHA256。"]
    return '\n'.join(lines)+'\n'


def main():
    with heavy_compute_lock('w41-discovery-r2'):
        summary, config = experiment()
        if CONFIG.exists() and json.loads(CONFIG.read_text(encoding='utf-8')) != config:
            raise ValueError('Existing Discovery freeze has a different fingerprint')
        payload = canonical(summary)+'\n'
        frozen = json.dumps(config, ensure_ascii=False, sort_keys=True, indent=2)+'\n'
        if len(payload.encode('utf-8')) >= 48000 or len(frozen.encode('utf-8')) >= 15000 or summary['ru_maxrss_mb'] >= 450:
            raise RuntimeError(f"Output budget: {len(payload.encode('utf-8'))} bytes, {summary['ru_maxrss_mb']} MiB")
        md = report(summary, config)
        SUMMARY.write_text(payload, encoding='utf-8')
        REPORT.write_text(md, encoding='utf-8')
        if not CONFIG.exists():
            CONFIG.write_text(frozen, encoding='utf-8')


if __name__ == '__main__':
    main()
