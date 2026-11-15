"""R039 causal retry list and diagnostic pool restriction."""
from collections import Counter, defaultdict
from dataclasses import asdict
import argparse
import gc
import math
import resource

from studies.martin_luk.flow import r039_execute as X

P, R, E, OUT = X.P, X.R, X.E, X.OUT
KIND = 'r039_retry'
STOPS = frozenset(('stop', 'gap_stop', 'close_stop', 'trail'))


class RetryList:
    """Only resolved fills populate memory; no trader labels enter market mode."""
    def __init__(self, A, rules, names=None, retention=None):
        self.A, self.rules, self.names, self.retention = A, rules, names, retention
        self.days, self.codes = list(map(str, A['days'])), list(map(str, A['codes']))
        self.di, self.ci = {s: i for i, s in enumerate(self.days)}, {s: i for i, s in enumerate(self.codes)}
        self.seen, self.watched, self.resolved, self.signals, self.sizes = 0, {}, {}, [], []

    def __call__(self, d, orders, positions, trades):
        for t in trades[self.seen:]:
            if t['side'] <= 0 or (self.names is not None and t['code'] not in self.names):
                continue
            j = self.ci[t['code']]
            self.watched.pop(j, None)
            if t['why'] in STOPS:
                self.watched[j] = dict(exit=self.di[t['exit']], entry=t['entry'], why=t['why'])
        self.seen = len(trades)
        result = list(orders)
        for j, previous in sorted(list(self.watched.items()), key=lambda kv: self.codes[kv[0]]):
            age = d - previous['exit']
            if self.retention is not None and (age > self.retention or
                    not self.A['e9'][d, j] > self.A['e21'][d, j]):
                del self.watched[j]
                continue
            if age <= 0 or j in positions or not E.D.buy_points(self.A, d, j):
                continue
            overlap = any(e[1] == j and e[2] > 0 for e in result)
            self.signals.append(dict(day=self.days[d], code=self.codes[j], previous_exit=self.days[previous['exit']],
                previous_entry=previous['entry'], age=age, overlap=overlap))
            if overlap:
                continue
            order = list(P.forced(self.A, self.days[d], self.codes[j], rank=0))
            # Primary orders retain priority; retries share all remaining daily slots and capital.
            order[0] = (0, (10**6, d, self.codes[j]))
            order[5] = KIND
            order += [.25 * abs(order[3] - order[4]) / order[3] / self.rules.risk / float(self.A['e8_scale'][d])]
            result.append(tuple(order))
        result.sort(key=lambda e: e[0])
        self.resolved[d] = result
        self.sizes.append(dict(day=self.days[d], size=len(self.watched)))
        return result


def books(A, snap, cfg, lev):
    output = {}
    for label in ('H4', 'v5'):
        base = P.D.D.configuration(snap, cfg, label, lev)
        book, meta, rules = P.D.D.native_book(A, snap, base, label)
        output[label] = (book, meta, rules, dict(A['_focus_picks']))
    h4, native = output['H4'], output['v5']
    output['v5'] = native[0], native[1], h4[2], native[3]
    union = []
    for d, row in enumerate(native[0]):
        combined = list(row)
        own = {(e[1], e[2]) for e in combined}
        combined += [e for e in h4[0][d] if (e[1], e[2]) not in own]
        # Reindex long priorities without changing any fill or stop.
        longs = sorted((e for e in row if e[2] > 0), key=lambda e: e[0])
        longs += [e for e in sorted(h4[0][d], key=lambda e: e[0]) if e[2] > 0 and (e[1], 1) not in own]
        union.append([((0, (i, d, str(A['codes'][e[1]]))), *e[1:]) for i, e in enumerate(longs)] +
                     [e for e in combined if e[2] < 0])
    picks = {day: list(dict.fromkeys(native[3].get(day, []) + h4[3].get(day, []))) for day in snap['calendar']}
    output['U'] = union, {**h4[1], **native[1]}, h4[2], picks
    return output


def retry_statistics(A, ac, rules, legs, gate):
    """Separate extra fills, natural overlaps, and their actual slot/capital cost."""
    eq = dict(zip(ac['curve']['days'], ac['curve']['equity']))
    chosen = [t for t in ac['trades'] if t['kind'] == KIND]
    signal_days = {(s['day'], s['code']) for s in gate.signals}
    reentries = [t for t in ac['trades'] if t['side'] > 0 and (t['entry'], t['code']) in signal_days]
    annual = {y: dict(entries=0, overlap_entries=0, inside=0., outside=0., slot_days=0, capital_days=0., equity_days=0.) for y in P.YEARS}
    for t in reentries:
        y = t['entry'][:4]
        if y in annual:
            annual[y]['entries' if t['kind'] == KIND else 'overlap_entries'] += 1
        if t['kind'] != KIND:
            continue
        own = [g for g in legs if g['code'] == t['code']]
        for d, day, pnl, exposure in P.D.daily_trade(A, t, rules):
            a = annual[day[:4]]
            a['inside' if any(g['first'] <= d <= g['peak'] for g in own) else 'outside'] += pnl
            a['slot_days'] += exposure > 1e-10
            a['capital_days'] += exposure
            a['equity_days'] += exposure / eq[day]
    attempts = [a for a in ac['attempts'] if a['kind'] == KIND]
    return dict(extra_entries=len(chosen), all_list_reentries=len(reentries), annual=annual,
        rejection_counts=dict(Counter(a['reason'] for a in attempts)), opportunities=len(gate.signals),
        native_overlap_signals=sum(s['overlap'] for s in gate.signals), max_list=max(s['size'] for s in gate.sizes))


def replay(name, lev, level, A, snap, cfg, source, names=None, retention=None, retry=True):
    book, meta, rules, picks = source
    A['_focus_picks'] = picks
    base = X.policy(rules, 'PE')
    if level == '1':
        book = [[e for e in row if str(A['codes'][e[1]]) in names] for row in book]
    gate = RetryList(A, base, names if level == '1' else None, retention) if retry else None
    offered = P.execution_book(A, book, base, 'D25')
    ac, track = R.E.simulate(A, offered, base, meta, snap['end'], close_book_filter=gate)
    resolved = [gate.resolved.get(d, []) for d in range(len(offered))] if gate else offered
    row = P.summarize(A, snap, cfg, ac, base, resolved)
    if gate:
        row['retry'] = retry_statistics(A, ac, asdict(base), snap['legs'], gate)
        P.write(f'work/{name}-{lev}-level{level}-list.json', dict(signals=gate.signals, sizes=gate.sizes))
    if level == '2':
        references = R.P.read(P.FLOW / 'rounds/R034/evidence.json')
        reference = references['v5'] if lev == 'L2.8' else references['v5']['profiles'][lev]
        row['decision'] = R.scoring.accept_by_score(row['measured'], reference['measured'], cfg)
        row['increment_without_top1'] = R.rflow_credibility.without_top(ac, P.D.D.D.load('v5', lev)['account'])
    P.write(f'work/{name}-{lev}-level{level}.json', dict(account=ac, rules=asdict(base)))
    print(name, lev, level, row['score']['score'], row['layers']['annual']['all']['counts']['capture'], flush=True)
    del ac, track
    gc.collect()
    return row


def diagnosis():
    A, snap, cfg, pins = X.setup()
    rows, digest = P.ledger()
    names = {'US.' + r['ticker'] for r in rows} | {g['code'] for g in snap['legs']}
    evidence = {}
    sources = {n: R.B.sha(R.P.ROOT / n) for n in ('studies/martin_luk/flow/r039_ladder.py',
        'studies/martin_luk/flow/r039_execute.py', 'studies/martin_luk/wf05_engine.py')}
    for lev in X.LEVELS:
        for name, source in books(A, snap, cfg, lev).items():
            evidence.setdefault(name, {})[lev] = {
                '1': replay('diag-' + name, lev, '1', A, snap, cfg, source, names=names),
                '2': replay('diag-' + name, lev, '2', A, snap, cfg, source, retry=False)}
    assert all(R.B.sha(R.P.ROOT / n) == h for n, h in sources.items())
    P.write('diagnosis.json', evidence)
    P.write('diagnosis_checks.json', dict(frozen_inputs=pins, selection_ledger_sha256=digest,
        source_sha256=sources, pool_names=sorted(names), execution='PE',
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('diagnosis',))
    globals()[parser.parse_args().action]()
