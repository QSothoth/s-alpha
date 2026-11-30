"""R038 preregistered retry admission on D25, without changing its management."""
from dataclasses import asdict
import gc
import resource

from studies.martin_luk.flow import r038_ladder as D

P, R, OUT = D.P, D.R, D.OUT
CANDIDATES = ('P', 'E', 'PE', 'PE3')
KIND = 'r038_pool_retry'


def retry_book(A, source, legs, name):
    """Diagnostic pool membership only; successful prior fills are checked live."""
    book = [list(row) for row in source]
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    for g in legs:
        j = ci[g['code']]
        for d in range(g['first'] + 1, g['peak'] + 1):
            points = D.buy_points(A, d, j)
            eligible = ('pdh' in points if name == 'P' else
                        bool({'e9', 'e21'} & set(points)) if name == 'E' else bool(points))
            if not eligible or any(e[1] == j and e[2] > 0 for e in book[d]):
                continue
            fields = list(P.forced(A, str(A['days'][d]), g['code'], rank=0))
            fields[5] = KIND
            book[d].append(tuple(fields))
    for row in book:
        row.sort(key=lambda e: e[0])
    return book


class RetryFilter:
    """An extra order needs a real, completed attempt in this diagnostic segment."""
    def __init__(self, A, legs, name):
        self.days = list(map(str, A['days']))
        self.codes = list(map(str, A['codes']))
        self.legs = legs
        self.max_extra = 3 if name == 'PE3' else 0
        self.resolved = {}

    def __call__(self, d, orders, positions, trades):
        result = []
        for order in orders:
            if order[5] != KIND:
                result.append(order)
                continue
            j = order[1]
            if j in positions:
                continue
            g = next(g for g in self.legs if g['code'] == self.codes[j] and g['first'] < d <= g['peak'])
            own = [t for t in trades if t['side'] > 0 and t['code'] == g['code']
                   and g['first_date'] <= t['entry'] <= self.days[d]]
            if not own:
                continue
            last = max(own, key=lambda t: (t['exit'], t['entry']))
            if last['exit'] >= self.days[d] or last['why'] not in ('stop', 'gap_stop', 'close_stop', 'trail'):
                continue
            if self.max_extra and sum(t['kind'] == KIND for t in own) >= self.max_extra:
                continue
            result.append(order)
        self.resolved[d] = list(result)
        return result


def run():
    A, snap, cfg, pins = D.setup()
    B = P.with_etf(A)
    rows, digest = P.ledger()
    files = ['studies/martin_luk/' + n for n in
             ('wf05_engine.py', 'rflow_evaluator.py', 'flow/r038_ladder.py', 'flow/r038_execute.py')]
    sources = {name: R.B.sha(R.P.ROOT / name) for name in files}
    baseline = R.P.read(D.BASE / 'execution.json')
    refs = R.P.read(P.FLOW / 'rounds/R034/evidence.json')
    evidence = {}
    for lev in ('L1', 'L2', 'L2.8'):
        rules = P.D.D.configuration(snap, cfg, 'H4', lev)
        native, meta, rules = P.D.D.native_book(A, snap, rules, 'H4')
        B['_focus_picks'] = A['_focus_picks']
        zero, zero_meta = P.full_book(B, snap, native, meta, rows)
        for name in ('D25', *CANDIDATES):
            evidence.setdefault(name, {})[lev] = {}
            for level, market, source, metadata, base in (
                    ('0', B, zero, zero_meta, P.close_short_rules(rules)), ('2', A, native, meta, rules)):
                policy = P.execution(base, 'D25')
                filter_ = None
                if level == '0' and name != 'D25':
                    source = retry_book(market, source, snap['legs'], name)
                    filter_ = RetryFilter(market, snap['legs'], name)
                offered = P.execution_book(market, source, policy, 'D25')
                ac, track = R.E.simulate(market, offered, policy, metadata, snap['end'], close_book_filter=filter_)
                if name == 'D25' or level == '2':
                    expected = R.P.read(D.BASE / f'work/D25-{lev}-level{level}.json')['account']
                    assert not list(P.D.D.D.Q.differences(ac, expected)), (name, lev, level)
                resolved = ([filter_.resolved.get(d, []) for d in range(len(offered))] if filter_ else offered)
                row = P.summarize(market, snap, cfg, ac, policy, resolved)
                row['retry_entries'] = sum(t['kind'] == KIND for t in ac['trades'])
                row['trigger_counts'] = {y: sum(len({e[1] for e in r if e[2] > 0})
                    for d, r in enumerate(resolved) if str(market['days'][d]).startswith(y)) for y in P.YEARS}
                if level == '2':
                    reference = refs['v5'] if lev == 'L2.8' else refs['v5']['profiles'][lev]
                    row['decision'] = R.scoring.accept_by_score(row['measured'], reference['measured'], cfg)
                    row['increment_without_top1'] = R.rflow_credibility.without_top(ac, P.D.D.D.load('v5', lev)['account'])
                evidence[name][lev][level] = row
                P.write(f'work/{name}-{lev}-level{level}.json', dict(account=ac, rules=asdict(policy)))
                print(name, lev, level, row['score']['score'], row['layers']['annual']['all']['counts']['capture'], row['retry_entries'], flush=True)
                del ac, track
                gc.collect()
    assert all(R.B.sha(R.P.ROOT / name) == sha for name, sha in sources.items())
    P.write('execution.json', evidence)
    P.write('execution_checks.json', dict(frozen_inputs=pins, selection_ledger_sha256=digest, source_sha256=sources,
        level0_qualified=[n for n in CANDIDATES if evidence[n]['L2.8']['0']['score']['score'] >= 80],
        credibility_checks=['positive_all_profiles', 'positive_without_top1'], g1={}, holdout=None,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    run()
