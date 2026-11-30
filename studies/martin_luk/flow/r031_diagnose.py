"""Offline entry-time contrasts for every frozen H4 long and PREF_BANDS view."""
from collections import Counter, defaultdict
import csv
import json
import math
import mmap
import os
from pathlib import Path
import resource
import shutil
import sys

import numpy as np

from studies.martin_luk import rflow_likelihood as L, ie47_e1 as IE
from studies.martin_luk.flow import pref_bands as P, r029_diagnose as D
from studies.martin_luk.t1_research import peer_groups
from studies.trader_replication import standard_indicators as SI

OUT = P.FLOW / 'rounds/R031_LOOKALIKES'
VIEWS = [(n, offset) for offset in (0, -1) for n in P.FIELDS]
GROUPS = ('his', 'a', 'b', 'c', 'd')


def write(name, value):
    if shutil.disk_usage(OUT).free < 2 * 1024**3:
        raise RuntimeError('Disk space below 2 GiB')
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def guard(directory):
    arrays = (directory, P.WORK, P.FLOW / 'rounds/R028/work')
    def check(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen',
                     'os.system', 'os.fork', 'os.posix_spawn'):
            raise PermissionError('Offline single-process diagnostic')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(OUT):
            raise PermissionError('Only R031 diagnostic outputs are writable')
        if not writing and ('holdout' in str(path).lower() or
                            path.is_relative_to(P.ROOT / 'data') and path != P.ETF):
            raise PermissionError('Only selection-period copies are readable')
        if not writing and path.suffix in ('.npy', '.npz') and not any(path.is_relative_to(p) for p in arrays):
            raise PermissionError('Only pinned selection arrays are readable')
    sys.addaudithook(check)


def cohort(trade, legs, index):
    inside = any(g['code'] == trade['code'] and g['first'] <= index <= g['peak'] for g in legs)
    return 'a' if inside else 'b' if trade['r'] >= 5 else 'c' if trade['r'] < 0 else 'd'


def curve_summary(values, model):
    x = np.asarray(values, float)
    x = x[np.isfinite(x)]
    counts = np.bincount(np.searchsorted(model['edges'], x, side='left'), minlength=len(model['ratio']))
    frequency = np.asarray(model['market'], float) / model['market_n']
    return dict(counts=counts.tolist(), n=len(x),
                ratio=(((counts + 1) / (len(x) + len(counts))) / frequency).tolist(),
                mean_log_likelihood=float(np.mean(np.log(np.asarray(model['ratio'])[np.searchsorted(model['edges'], x, side='left')]))) if len(x) else None)


def contrast(market, his, samples, rows, models):
    output = []
    for i, (name, offset) in enumerate(VIEWS):
        record = dict(name=name, offset=offset, index=i, fits={})
        for test in ('2024', '2025', 'all'):
            train = '2025' if test == '2024' else '2024' if test == '2025' else 'all'
            train_his = [k for k, r in enumerate(rows['his']) if train == 'all' or r['day'].startswith(train)]
            model = L.curve(market[train][:, i], his[train_his, i], 10)
            if model is None:
                record['fits'][test] = None
                continue
            groups = {}
            for group in GROUPS:
                ids = [k for k, r in enumerate(rows[group]) if test == 'all' or r['day'].startswith(test)]
                values = samples[group][ids, i]
                groups[group] = dict(distribution=P.distribution(values), **curve_summary(values, model))
            hn, cn = groups['his']['n'], groups['c']['n']
            tv = float(np.abs(np.asarray(groups['his']['counts']) / hn - np.asarray(groups['c']['counts']) / cn).sum() / 2) if hn and cn else None
            gap = groups['his']['mean_log_likelihood'] - groups['c']['mean_log_likelihood'] if hn and cn else None
            record['fits'][test] = dict(train=train, curve=model, groups=groups, tv=tv, log_gap=gap,
                in_H4=any(c['name'] == name and c['offset'] == offset for c in models['crossfit'].get(test, {}).get('10', {}).get('dimensions', [])))
        folds = [record['fits'][y] for y in ('2024', '2025')]
        record['stable'] = all(f and f['log_gap'] is not None and f['log_gap'] > 0 for f in folds)
        record['min_tv'] = min(f['tv'] for f in folds) if all(f and f['tv'] is not None for f in folds) else None
        record['raw_candidate'] = name in L.NAMES
        output.append(record)
    return sorted(output, key=lambda r: (-(r['min_tv'] if r['min_tv'] is not None else -1), r['index']))


def main():
    sys.dont_write_bytecode = True
    directory, snapshot = D.inputs()
    guard(directory)
    frozen = P.read(P.FLOW / 'rounds/R028/verification.json')['frozen_inputs']
    sources = {directory / n: s for n, s in frozen.items()}
    saved_path = P.FLOW / 'rounds/R030_SCALE/work/H4-L2.8.json'
    pref_result = P.OUT / 'result.json'
    parameters = P.FLOW / 'rounds/R028/parameters.json'
    cube_path = P.WORK / 'features.npy'
    feature_pin = P.FLOW / 'rounds/R028/work/likelihood-features.json'
    extra = [saved_path, pref_result, parameters, cube_path, feature_pin, P.LEDGER, P.ETF,
             OUT / 'DIAGNOSTIC_PLAN_CN.md', Path(__file__), Path(L.__file__), Path(P.__file__),
             P.FLOW.parent / 't1_research.py', P.FLOW / 'r029_diagnose.py']
    sources.update({p: P.sha(p) for p in extra})
    for path, digest in sources.items():
        assert P.sha(path) == digest, str(path)
    assert sources[pref_result] == P.read(P.OUT / 'VERIFICATION.json')['result_sha256']
    saved = P.read(saved_path)
    account, rules = saved['account'], saved['rules']
    assert saved['matches_R029']
    assert account == P.read(P.FLOW / 'rounds/R029/work/selection-account-H4.json')['candidate']
    cube = np.load(cube_path, mmap_mode='r')
    panel = {n: np.load(directory / 'selection-panel' / (n + '.npy'), mmap_mode='r')
             for n in ('days', 'codes', 'close')}
    days, codes = list(map(str, panel['days'])), list(map(str, panel['codes']))
    assert days == snapshot['calendar'] and days[-1] == '2025-12-31'
    assert cube.shape == (len(days), len(codes), len(P.FIELDS))
    di, ci = {d: i for i, d in enumerate(days)}, {c: j for j, c in enumerate(codes)}
    models = P.read(parameters)['models']
    targets = P.read(pref_result)['target_buys']
    assert len(targets) == 33
    attempts = {(a['day'], a['code'], a['kind']): a for a in account['attempts'] if a['reason'] == 'filled'}
    rows = {k: [] for k in GROUPS}
    rows['his'] = [dict(r, group='his') for r in targets]
    trades = [t for t in account['trades'] if t['side'] > 0]
    for k, trade in enumerate(trades):
        group = cohort(trade, snapshot['legs'], di[trade['entry']])
        attempt = attempts[trade['entry'], trade['code'], trade['kind']]
        rows[group].append(dict(id=f'H4:{k}', code=trade['code'], day=trade['entry'], group=group,
            net_r=trade['r'], pnl=trade['pnl'], closed=trade['why'] != 'end', rank=attempt['priority'][1][0] + 1))
    assert sum(len(rows[g]) for g in GROUPS[1:]) == len(trades) == 1179
    etf_rows = {}
    with P.ETF.open(newline='') as stream:
        for r in csv.DictReader(stream):
            if r['time_key'][:10] > days[-1]:
                break
            etf_rows[r['time_key'][:10]] = r
    etf_arrays = {k: np.array([float(etf_rows[d][f]) if d in etf_rows else np.nan for d in days])
        for k, f in (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'), ('v', 'volume'), ('t', 'turnover'))}
    etf_arrays.update(raw_c=np.full(len(days), np.nan), days=days)
    etf = P.stock_features(etf_arrays, np.asarray(snapshot['qqq']))
    samples = {g: np.full((len(rs), len(VIEWS)), np.nan, dtype='float32') for g, rs in rows.items()}
    per_day = defaultdict(list)
    for g, rs in rows.items():
        for k, row in enumerate(rs):
            per_day[di[row['day']]].append((g, k, row))
    market_chunks = defaultdict(list)
    his_days = {r['day'] for r in targets}
    picks = P.read(P.FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
    threshold = {}
    for test in ('2024', '2025'):
        model = models['crossfit'][test]['10']
        scores = []
        for row in targets:
            if row['day'][:4] == test:
                continue
            d = di[row['day']]
            score = 0.
            for c in model['dimensions']:
                value = float(cube[d + c['offset'], ci[row['code']], P.FI[c['name']]]) if row['code'] in ci else float(etf.get(c['name'], np.full(len(days), np.nan))[d + c['offset']])
                if math.isfinite(value):
                    score += math.log(c['ratio'][np.searchsorted(c['edges'], value, side='left')])
            scores.append(score)
            P.release(cube)
        threshold[test] = float(np.quantile(scores, .25))
    qqq = np.asarray(snapshot['qqq'], float)
    e21 = SI.ema(qqq, 21)
    e8 = IE.regime_scale(qqq, snapshot['counts'], IE.E8['E8c'])
    daily = []
    for d, day in enumerate(days):
        if day[:4] not in ('2024', '2025'):
            continue
        today, prior = np.array(cube[d]), np.array(cube[d - 1])
        selected = picks.get(str(d), [])
        basic = today[:, P.FI['basic']] == 1
        if day in his_days:
            market_chunks[day[:4]].append(np.concatenate((today[basic], prior[basic]), axis=1))
        scores = np.zeros(len(codes))
        for c in models['crossfit'][day[:4]]['10']['dimensions']:
            values = (today if c['offset'] == 0 else prior)[:, P.FI[c['name']]]
            scores += np.where(np.isfinite(values), np.log(np.asarray(c['ratio'])[np.searchsorted(c['edges'], values, side='left')]), 0.)
        width = int(np.count_nonzero(basic & (scores > threshold[day[:4]])))
        context = dict(market_stage=1 if qqq[d - 1] >= e21[d - 1] else -1,
            qqq21_pct=(qqq[d - 1] / qqq[d - 22] - 1) * 100,
            qqq_high252_pct=(qqq[d - 1] / max(qqq[max(0, d - 252):d]) - 1) * 100,
            e8=float(e8[d]), lookalike_count=width)
        centers = sorted({ci[r['code']] for _, _, r in per_day[d] if r['code'] in ci})
        members = {ci[c] for c in selected}
        pool = np.array(sorted(set(centers) | members), dtype=int)
        peers, usable, _ = peer_groups(panel['close'], pool, d - 1, centers)
        usable = set(map(int, usable))
        for group, k, row in per_day[d]:
            row.update(context)
            if row['code'] in ci:
                j = ci[row['code']]
                samples[group][k] = np.concatenate((today[j], prior[j]))
                row['selected_peer_count'] = len(members.intersection(map(int, peers[j]))) if j in usable else None
                row['gain_percentile'] = float(P.percentiles(today[basic, P.FI['day_gain_adr']], [today[j, P.FI['day_gain_adr']]])[0])
                if group == 'his':
                    row['rank'] = selected.index(row['code']) + 1 if row['code'] in selected else None
            else:
                for i, (name, offset) in enumerate(VIEWS):
                    if name in etf:
                        samples[group][k, i] = etf[name][d + offset]
                row.update(selected_peer_count=None, gain_percentile=None, rank=None)
        daily.append(dict(day=day, threshold=threshold[day[:4]], selected=selected, **context))
        P.release(cube, *panel.values())
    market = {y: np.concatenate(market_chunks[y]) for y in ('2024', '2025')}
    market['all'] = np.concatenate(list(market.values()))
    del market_chunks
    dimensions = contrast(market, samples['his'], samples, rows, models)
    summaries, contexts = {}, {}
    for year in ('2024', '2025', 'all'):
        summaries[year], contexts[year] = {}, {}
        for group, rs in rows.items():
            subset = [r for r in rs if year == 'all' or r['day'].startswith(year)]
            summaries[year][group] = dict(n=len(subset), closed=sum(r.get('closed', False) for r in subset),
                net_r=sum(r.get('net_r', 0) for r in subset), pnl=sum(r.get('pnl', 0) for r in subset))
            contexts[year][group] = {name: P.distribution([np.nan if r.get(name) is None else r[name] for r in subset]) for name in
                ('market_stage', 'qqq21_pct', 'qqq_high252_pct', 'e8', 'lookalike_count', 'selected_peer_count', 'gain_percentile', 'rank')}
            contexts[year][group]['counts'] = {name: dict(Counter(str(r.get(name)) for r in subset)) for name in ('market_stage', 'e8', 'selected_peer_count', 'rank')}
    # Independently preserve the original daily inside/outside P&L definition.
    A = dict(panel)
    daily_pnl = dict(inside=0., outside=0., inside_r=0., outside_r=0.)
    for trade in trades:
        parts = D.trade_parts(A, trade, rules, snapshot['legs'])
        unit = next(e['shares'] * trade['fill'] * trade['risk_pct'] for e in trade['executions'] if e['action'] == 'entry')
        daily_pnl['outside'] += parts['outside']
        daily_pnl['inside'] += sum(v for k, v in parts.items() if k != 'outside')
        daily_pnl['outside_r'] += parts['outside'] / unit
        daily_pnl['inside_r'] += sum(v for k, v in parts.items() if k != 'outside') / unit
    assert math.isclose(daily_pnl['inside'] + daily_pnl['outside'], sum(t['pnl'] for t in trades), abs_tol=1e-8)
    assert math.isclose(daily_pnl['inside_r'] + daily_pnl['outside_r'], sum(t['r'] for t in trades), abs_tol=1e-6)
    for path, digest in sources.items():
        assert P.sha(path) == digest, str(path)
    write('diagnosis.json', dict(groups=summaries, dimensions=dimensions, contexts=contexts,
        score_thresholds=threshold, daily_pnl=daily_pnl, rows=rows, daily=daily,
        sources={str(p.relative_to(P.ROOT)): s for p, s in sources.items()},
        checks=dict(selection_end=days[-1], all_longs=len(trades), views=len(dimensions),
            account_matches_R029=True, source_hashes_unchanged=True, holdout_used=False,
            new_data=False, peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)))
    print('groups', summaries, flush=True)
    print('stable raw dimensions', [(r['name'], r['offset'], r['min_tv']) for r in dimensions if r['stable'] and r['raw_candidate']][:20], flush=True)


if __name__ == '__main__':
    main()
