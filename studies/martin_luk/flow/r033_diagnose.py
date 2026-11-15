"""Read-only R033 coverage, admission and capital attribution on frozen accounts."""
from collections import Counter, defaultdict, deque
from dataclasses import asdict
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

from studies.martin_luk.flow import r032_loss as Q

R, L, FLOW = Q.R, Q.D.L, Q.D.FLOW
OUT = FLOW / 'rounds/R033_DIAG'
FEATURES = FLOW / 'rounds/R028/work/likelihood-features.npy'
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
CATEGORIES = ('entry', 'profitable_add', 'unprofitable_add', 'short')


def write(name, value):
    if shutil.disk_usage(OUT).free < 2 * 1024**3:
        raise RuntimeError('Disk free space below 2 GiB')
    R.write(OUT / name, value)


def tsv(name, rows):
    if not rows:
        return
    with (OUT / name).open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter='\t')
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                             for k, v in row.items()})


def guard(directory):
    def check(event, args):
        if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'):
            raise PermissionError('Offline single-process diagnostic')
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        writing = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing and not path.is_relative_to(OUT):
            raise PermissionError('Only new diagnostic outputs are writable')
        if not writing and ('holdout' in str(path).lower() or path.is_relative_to(R.P.ROOT / 'data')):
            raise PermissionError('Only selection-period copies are readable')
        if not writing and path.suffix in ('.npy', '.npz') and not (
                path.is_relative_to(directory) or path == FEATURES.resolve()):
            raise PermissionError('Only pinned selection arrays are readable')
    sys.addaudithook(check)


def load(name, lev):
    if name in ('v5', 'H4'):
        return Q.S.load(name, lev)
    folder = FLOW / 'rounds/R032'
    path = folder / (f'work/selection-account-{name}.json' if lev == 'L2.8'
                     else f'work/report-account-{name}-{lev}.json')
    saved = R.P.read(path)
    return dict(account=saved['candidate' if lev == 'L2.8' else 'account'])


def stop_width(A, d, j):
    fill, low, adr = float(A['close'][d, j]), float(A['low'][d, j]), float(A['adr'][d-1, j])
    return min(max(.01, (fill-low)/fill), min(.05, adr/200))


def watch_shape(A, d, j):
    """Completed-close pullback reclaim, with no account or future-dependent state."""
    c, o, low = (float(A[k][d, j]) for k in ('close', 'open', 'low'))
    e9, e21 = (float(A[k][d, j]) for k in ('e9', 'e21'))
    return e9 > e21 and low <= e9 < c and c > o


def dimension_logs(cube, d, j, model):
    result = {}
    for c in model['dimensions']:
        value = float(cube[d+c['offset'], j, L.FI[c['name']]])
        idx = int(np.searchsorted(c['edges'], value, side='left'))
        result[c['name'] + ('@close' if c['offset'] == 0 else '@prior')] = dict(
            value=value if math.isfinite(value) else None, bin=idx if math.isfinite(value) else None,
            log_ratio=math.log(c['ratio'][idx]) if math.isfinite(value) else 0.)
    return result


def rankings(A, snap, cube, models, layers):
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    di, ci = {d: i for i, d in enumerate(days)}, {c: j for j, c in enumerate(codes)}
    targets = sorted({g['code'] for g in snap['legs']})
    history, top_lists, daily = {}, {}, []
    for d in range(1, len(days)):
        year = days[d][:4]
        if year not in ('2024', '2025'):
            continue
        ids = np.flatnonzero(cube[d, :, L.FI['basic']] == 1)
        row = {}
        modelset = dict(crossfit=models['crossfit'][year]['10'], full=models['full'][year]['10'],
                        own=models['crossfit']['2025' if year == '2024' else '2024']['10'])
        for fit, model in modelset.items():
            scores = L.score_rows(cube[d], cube[d-1], model)
            order = sorted(ids, key=lambda j: (-scores[j], codes[j]))
            ranks = {j: rank+1 for rank, j in enumerate(order)}
            if fit == 'crossfit':
                top_lists[str(d)] = [codes[j] for j in order[:5]]
            for code in targets:
                j = ci[code]
                logs = dimension_logs(cube, d, j, model)
                cutoff = dimension_logs(cube, d, order[4], model)
                penalties = {k: v['log_ratio']-cutoff[k]['log_ratio'] for k, v in logs.items()}
                row.setdefault(code, {})[fit] = dict(rank=ranks.get(j), score=float(scores[j]),
                    logs=logs, cutoff_code=codes[order[4]], cutoff_score=float(scores[order[4]]),
                    penalties=penalties, suppressor=min(penalties, key=penalties.get))
        history[d] = row
        cube._mmap.madvise(mmap.MADV_DONTNEED)
    expected = R.P.read(FLOW / 'rounds/R029/work/selection-picks-H4.json')['picks']
    assert top_lists == expected
    segment_rows = []
    bykey = {name: {r['key']: r for r in table['segments']} for name, table in layers.items()}
    for g in snap['legs']:
        code, first, peak = g['code'], g['first'], g['peak']
        j = ci[code]
        gain = math.log(float(A['close'][peak, j])/float(A['close'][first-1, j]))
        allrows, timely = [], []
        for d in range(first, peak+1):
            remaining = max(0., math.log(float(A['close'][peak, j])/float(A['close'][d, j]))/gain)
            h = history[d][code]
            entry = dict(key=g['key'], day=days[d], remaining=remaining,
                eligible=bool(cube[d, j, L.FI['basic']] == 1),
                crossfit=h['crossfit']['rank'], full=h['full']['rank'], own=h['own']['rank'],
                crossfit_score=h['crossfit']['score'], suppressor=h['crossfit']['suppressor'],
                crossfit_logs=h['crossfit']['logs'], cutoff_code=h['crossfit']['cutoff_code'],
                cutoff_penalties=h['crossfit']['penalties'])
            daily.append(entry)
            allrows.append((d, entry))
            if remaining >= .5:
                timely.append((d, entry))
        best = {}
        for fit in ('crossfit', 'full', 'own'):
            valid = [(d, r) for d, r in timely if r[fit] is not None]
            winner = min(valid, key=lambda x: x[1][fit]) if valid else None
            first_top = next((r for _, r in allrows if r[fit] is not None and r[fit] <= 5), None)
            best[fit] = dict(rank=winner[1][fit] if winner else None, day=days[winner[0]] if winner else None,
                timely_top5=any(r[fit] is not None and r[fit] <= 5 for _, r in timely),
                first_top5_day=first_top['day'] if first_top else None,
                first_top5_remaining=first_top['remaining'] if first_top else None)
        watch = {}
        for n in (5, 10):
            for trigger in ('pullback', 'native'):
                hits = []
                for d, row in timely:
                    recent = [t for t in range(max(1, d-n), d)
                              if code in top_lists.get(str(t), [])]
                    shape = watch_shape(A, d, j) if trigger == 'pullback' else (
                        float(A['close'][d, j]) > float(A['high'][d-1, j]))
                    if recent and shape and row['eligible'] and stop_width(A, d, j) >= .01:
                        hits.append(dict(day=days[d], last_top=days[recent[-1]], rank=row['crossfit']))
                watch[f'{n}/{trigger}'] = hits
        ranks = [r['crossfit'] for _, r in timely if r['crossfit'] is not None]
        late = [r for _, r in allrows if r['remaining'] < .5 and r['crossfit'] is not None and r['crossfit'] <= 5]
        category = ('日K不可达' if not timely else '不在候选全集' if not ranks else
                    '首上榜晚、回落再及时' if min(ranks) <= 5 and best['crossfit']['first_top5_remaining'] < .5 else
                    '及时前5' if min(ranks) <= 5 else
                    '名次6–20' if min(ranks) <= 20 else '上榜太晚' if late else '从未上榜')
        d = di[best['crossfit']['day']] if best['crossfit']['day'] else first
        info = history[d][code]['crossfit']
        segment_rows.append(dict(key=g['key'], category=category, best=best,
            deadline=max((days[t] for t, _ in timely), default=None),
            suppressor=info['suppressor'], best_crossfit=info, watch=watch,
            first_valid=next((days[t] for t in range(len(days)) if np.isfinite(A['close'][t, j])), None),
            valid_bars_at_start=int(np.isfinite(A['close'][:first+1, j]).sum()),
            signals={name: bykey[name][g['key']]['passed']['signal'] for name in bykey},
            daily_reachable=bykey['H4'][g['key']]['passed']['daily']))
    tsv('ranks-daily.tsv', daily)
    return segment_rows, history, top_lists


def lot_attribution(A, trade, rules):
    """FIFO cash flow attribution with add eligibility known before each purchase."""
    days = list(map(str, A['days']))
    di = {d: i for i, d in enumerate(days)}
    j = list(map(str, A['codes'])).index(trade['code'])
    first = trade['executions'][0]
    unit = first['shares'] * abs(trade['fill']-trade['stop'])
    lots, records = deque(), []
    cash = held = 0.
    events = defaultdict(list)
    for e in trade['executions']:
        events[e['time']].append(e)
    daily, totals = {}, dict.fromkeys(CATEGORIES, 0.)
    for d in range(di[trade['entry']], di[trade['exit']]+1):
        day = days[d]
        end_exposure = None
        for e in events[day]:
            qty, price = e['shares'], e['price']
            if e['action'] == 'end':
                end_exposure = {cat: sum(size*price for size, _, r in lots if r['category'] == cat)
                                for cat in CATEGORIES}
            buying = e['action'] in ('entry', 'add')
            fee = rules['buy_cost'] if (trade['side'] > 0) == buying else rules['sell_cost']
            if buying:
                marked_pnl = cash + trade['side'] * held * price - held * price * rules['sell_cost']
                category = ('short' if trade['side'] < 0 else 'entry' if e['action'] == 'entry' else
                            'profitable_add' if marked_pnl > 0 else 'unprofitable_add')
                record = dict(code=trade['code'], entry=trade['entry'], day=day, category=category,
                    phase=e.get('phase', 'confirm' if e['action'] == 'add' else 'entry'),
                    before_mark_pnl=marked_pnl, purchased=qty*price, pnl=-qty*price*fee, net_r=0.)
                lots.append([qty, price, record])
                records.append(record)
                cash += (-trade['side']-fee)*qty*price
                held += qty
            else:
                left = qty
                while left > 1e-10 * first['shares']:
                    size, cost, record = lots[0]
                    sold = min(left, size)
                    record['pnl'] += sold*(trade['side']*(price-cost)-fee*price)
                    lots[0][0] -= sold
                    left -= sold
                    if lots[0][0] <= 1e-10 * first['shares']:
                        lots.popleft()
                cash += (trade['side']-fee)*qty*price
                held -= qty
        price = float(A['close'][d, j])
        if not math.isfinite(price):
            price = float(A['close'][d-1, j])
        daily[day] = end_exposure if end_exposure is not None else {
            cat: sum(size*price for size, _, record in lots if record['category'] == cat)
            for cat in CATEGORIES}
    residual = trade['pnl'] - sum(r['pnl'] for r in records)
    assert abs(residual) < 1e-8 or trade['side'] < 0, (trade['code'], residual)
    records[0]['pnl'] += residual
    for record in records:
        record['net_r'] = record['pnl']/unit
        totals[record['category']] += record['pnl']
    assert math.isclose(sum(totals.values()), trade['pnl'], abs_tol=1e-8)
    assert not lots
    return daily, records


def main():
    OUT.mkdir(exist_ok=True)
    directory, snap = Q.D.inputs()
    cfg = R.profile.load(FLOW, selection_only=True)
    pins = R.P.read(FLOW / 'rounds/R028/verification.json')['frozen_inputs']
    pin = R.P.read(FEATURES.with_suffix('.json'))
    assert R.B.sha(FEATURES) == pin['sha256'] and R.B.sha(L.__file__) == pin['code']
    guard(directory)
    for name, digest in pins.items():
        assert R.B.sha(directory/name) == digest
    A = R.E.market(snap)
    e = R.P.read(FLOW / 'rounds/R032/evidence.json')
    accounts, tables, scores = {}, {}, {}
    source_paths = [FEATURES, FLOW / 'rounds/R028/parameters.json', FLOW / 'rounds/R032/evidence.json',
                    directory / 'selection-inputs.json']
    for name in ('v5', 'H4'):
        for lev in ('L1', 'L2.8'):
            source_paths.append(Q.S.OUT / f'work/H4-{lev}.json' if name == 'H4' else
                                Q.S.OLD / f'work/diagnostic-v5-{lev}.json')
    for name in ('B', 'IB'):
        source_paths.extend([FLOW / f'rounds/R032/work/selection-account-{name}.json',
                             FLOW / f'rounds/R032/work/report-account-{name}-L1.json'])
    sources = {str(p): R.B.sha(p) for p in source_paths}
    for name in ('v5', 'H4', 'B', 'IB'):
        accounts[name] = {}
        for lev in ('L1', 'L2.8'):
            saved = load(name, lev)
            accounts[name][lev] = saved['account']
            row = e[name] if lev == 'L2.8' else e[name]['profiles'][lev]
            measured = R.scoring.match_score(row['measured'], cfg)
            assert not list(Q.differences(measured, row['score']))
            scores[f'{name}/{lev}'] = measured
        tables[name] = R.layers.measure(A, accounts[name]['L2.8'], snap['legs'])
        assert not list(Q.differences(tables[name], e[name]['layers']))
    cube = np.load(FEATURES, mmap_mode='r')
    models = R.P.read(FLOW / 'rounds/R028/parameters.json')['models']
    segments, history, lists = rankings(A, snap, cube, models, tables)
    cube._mmap.madvise(mmap.MADV_DONTNEED)
    del cube
    # Native triggers retain their real nomination, observation and E6c cap information.
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    picks = {snap['calendar'][int(k)]: v for k, v in snap['picks'].items()}
    book, _, _, meta = R.wf02_joint.build(A, picks, base)
    native = []
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    for s in segments:
        if not s['signals']['v5'] or s['signals']['H4']:
            continue
        g = next(g for g in snap['legs'] if g['key'] == s['key'])
        d = snap['calendar'].index(next(r['signal_day'] for r in tables['v5']['segments'] if r['key'] == s['key']))
        entry = next(x for x in book[d] if str(A['codes'][x[1]]) == g['code'])
        j = ci[g['code']]
        native.append(dict(key=s['key'], day=snap['calendar'][d], priority=entry[0],
            metadata=meta.get((g['code'], snap['calendar'][d])),
            nomination_candidates=[dict(day=snap['calendar'][t], rank=picks[snap['calendar'][t]].index(g['code'])+1)
                for t in range(d-5, d) if g['code'] in picks.get(snap['calendar'][t], [])],
            close=float(A['close'][d, j]), prior_high=float(A['high'][d-1, j]),
            stop_width=1-entry[4]/entry[3], likelihood=history[d][g['code']]['crossfit']))
    admissions = []
    for name in ('B', 'IB'):
        ac = accounts[name]['L2.8']
        for s in tables[name]['segments']:
            if not s['passed']['signal'] or s['passed']['fill']:
                continue
            g = next(g for g in snap['legs'] if g['key'] == s['key'])
            start, end = snap['calendar'][g['first']], snap['calendar'][g['peak']]
            j = ci[g['code']]
            gain = math.log(float(A['close'][g['peak'], j])/float(A['close'][g['first']-1, j]))
            attempts = []
            for attempt in ac['attempts']:
                if attempt['code'] != g['code'] or not start <= attempt['day'] <= end:
                    continue
                d = snap['calendar'].index(attempt['day'])
                if math.log(float(A['close'][g['peak'], j])/float(A['close'][d, j]))/gain < .5:
                    continue
                held = []
                for h in attempt['held']:
                    trade = next(t for t in ac['trades'] if t['code'] == h['code'] and t['entry'] == h['entry'])
                    held.append(dict(h, final_r=trade['r'], pnl=trade['pnl']))
                attempts.append(dict(attempt, held=held, e8=float(A['e8_scale'][d])))
            carry = [dict(code=t['code'], entry=t['entry'], exit=t['exit'], r=t['r']) for t in ac['trades']
                     if t['side'] > 0 and t['code'] == g['code'] and t['entry'] < start <= t['exit']]
            admissions.append(dict(system=name, key=g['key'], attempts=attempts, already_held=carry))
    capital, lotrows, dayrows = {}, [], []
    for name in ('v5', 'H4', 'B'):
        capital[name] = {}
        for lev in ('L1', 'L2.8'):
            ac = accounts[name][lev]
            policy = R.capital.candidate_rules(base, cfg['capital'], lev)
            rules = asdict(policy)
            exposures = defaultdict(lambda: dict.fromkeys(CATEGORIES, 0.))
            records = []
            for trade in ac['trades']:
                daily, lots = lot_attribution(A, trade, rules)
                for day, cats in daily.items():
                    for cat, value in cats.items():
                        exposures[day][cat] += value
                records.extend(lots)
            rows = [dict(day=day, equity=eq, **exposures[day]) for day, eq in
                    zip(ac['curve']['days'], ac['curve']['equity'])]
            reference_daily = Q.D.daily_rows(A, ac, rules)
            np.testing.assert_allclose([sum(row[k] for k in CATEGORIES)/row['equity'] for row in rows],
                [row['gross'] for row in reference_daily], rtol=1e-7, atol=1e-8)
            for row in rows:
                dayrows.append(dict(system=name, lev=lev, **row))
            capital[name][lev] = {cat: dict(purchased=sum(r['purchased'] for r in records if r['category'] == cat),
                pnl=sum(r['pnl'] for r in records if r['category'] == cat),
                net_r=sum(r['net_r'] for r in records if r['category'] == cat),
                exposure_days=sum(r[cat] for r in rows),
                mean_gross=float(np.mean([r[cat]/r['equity'] for r in rows]))) for cat in CATEGORIES}
            assert math.isclose(sum(v['pnl'] for v in capital[name][lev].values()),
                                sum(t['pnl'] for t in ac['trades']), abs_tol=1e-8)
            lotrows.extend(dict(system=name, lev=lev, **r) for r in records)
        print('capital attributed', name, flush=True)
    paired = []
    left, right = (accounts[n]['L1'] for n in ('H4', 'B'))
    old, new = ({Q.S.identity(t): t for t in ac['trades']} for ac in (left, right))
    for k in sorted(old.keys() | new.keys()):
        a, b = old.get(k), new.get(k)
        paired.append(dict(identity=k, old_r=a['r'] if a else None, new_r=b['r'] if b else None,
            old_pnl=a['pnl'] if a else 0., new_pnl=b['pnl'] if b else 0.,
            delta=(b['pnl'] if b else 0.)-(a['pnl'] if a else 0.),
            old_exit=a['exit'] if a else None, new_exit=b['exit'] if b else None,
            new_why=b['why'] if b else None, old_why=a['why'] if a else None,
            early_added_stop=bool(a and b and b['exit'] < a['exit'] and b['why'] in ('stop', 'gap_stop', 'close_stop')
                and any(x['action'] == 'add' for x in b['executions']))))
    tsv('capital-daily.tsv', dayrows)
    tsv('capital-lots.tsv', lotrows)
    tsv('B-H4-L1-pairs.tsv', paired)
    for name, digest in pins.items():
        assert R.B.sha(directory/name) == digest
    assert R.B.sha(FEATURES) == pin['sha256']
    for path, digest in sources.items():
        assert R.B.sha(path) == digest
    write('diagnosis.json', dict(scores=scores, layers=tables, segments=segments, native=native,
        admissions=admissions, capital=capital, pairs=paired,
        checks=dict(frozen_inputs=pins, source_files=sources, feature_sha256=pin['sha256'], H4_lists_match=True,
            scores_and_layers_match=True, lot_pnl_reconciles=True, end=snap['end'],
            holdout_used=False, candidate_accounts_run=0, source_sha256=R.B.sha(__file__),
            peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)))
    print('diagnosis complete', OUT, flush=True)


if __name__ == '__main__':
    main()
