"""Read the sealed E2E19 K-pre positions and measure their exit outcomes."""

from collections import Counter, defaultdict
from math import isfinite
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.E2E19 import preflight as base
from studies.martin_luk.flow.rounds.E2E11.measure import key

ROOT = Path(__file__).resolve().parent
OUT = base.OUT.with_name('e2e20')
TASK = OUT.parent/'task-e2e20-kpre-winners.md'
PREREG = ROOT/'PREREG_CN.md'
MEASUREMENT = OUT/'measurement.json'
LEVELS = ('L1', 'L2.8')
HORIZON = 20
WEAK = base.prior.WEAK_EXIT
ea = base.ea


def references():
    path = base.archive(base.OUT, base.ACCOUNTS)
    return {key(row): row for row in ea.read_rows(path)
            if row['arm'] in (base.PRIOR, base.BASE) and row['pool'] == 'full'
            and row['leverage'] in LEVELS and row['sort'] == 'PF1' and not row['delayed']}


def archived_ledgers(rows):
    required = set(rows)
    for ledger in ea.read_rows(base.archive(base.OUT, base.LEDGERS)):
        identity = key(ledger)
        if identity in required:
            row = rows[identity]
            assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
            required.remove(identity)
            yield row, ledger
            if not required:
                break
    assert not required


def segment_index(context):
    by_code = defaultdict(list)
    for segment in context['snap']['legs']:
        by_code[segment['code']].append(segment)
    return by_code


def forward(trade, panel, j, end):
    stop = end+HORIZON+1
    if stop > len(panel['close']):
        return None, None
    mark = float(panel['close'][stop-1, j])
    highs = panel['high'][end+1:stop, j]
    target = trade['fill']+2*(trade['fill']-trade['stop'])
    ret = mark/trade['executions'][-1]['price']-1 if isfinite(mark) and mark > 0 else None
    reach = bool(highs.max() >= target) if np.all(np.isfinite(highs) & (highs > 0)) else None
    return ret, reach


def count_outcome(totals, trade, ret, reach):
    totals.update(n=1, actual=trade['ret_invested'])
    if ret is not None:
        totals.update(n20=1, ret20=ret)
    if reach is not None:
        totals.update(n2r=1, reach2r=int(reach))


def measure(ledger, panel, context, segments):
    outcomes, weak_groups = defaultdict(Counter), defaultdict(Counter)
    public = Counter()
    public_n = 0
    for trade in ledger['trades']:
        code, reason = trade['code'], trade['why']
        d, end = (context['di'][trade[k]] for k in ('entry', 'exit'))
        j = context['ci'][code]
        ret, reach = forward(trade, panel, j, end)
        count_outcome(outcomes[reason], trade, ret, reach)
        if reason == WEAK:
            close = float(panel['close'][d, j])
            group = 'above' if close > trade['fill'] else 'below' if close < trade['fill'] else 'flat'
            count_outcome(weak_groups[group], trade, ret, reach)
            matching = [leg['key'] for leg in segments.get(code, ()) if leg['first'] <= end <= leg['peak']]
            public.update(matching)
            public_n += bool(matching)
    assert sum(g['n'] for g in outcomes.values()) == len(ledger['trades'])
    return dict(outcomes=outcomes, weak_groups=weak_groups, public=public, public_n=public_n)


def aggregate(accounts, field):
    totals = defaultdict(Counter)
    for account in accounts:
        for group, values in account[field].items():
            totals[group].update(values)
    return totals


def main():
    started = perf_counter()
    base.require_systemd_limits()
    assert not MEASUREMENT.exists()
    assert PREREG.read_bytes() == (OUT/PREREG.name).read_bytes()
    seal = ea.reading(base.OUT/'manifest.json')
    context, _, panel, _, _, _ = base.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] and context['days'][-1] == ea.PERIOD[-1]
    segments = segment_index(context)
    refs = {k: row for k, row in references().items() if row['arm'] == base.PRIOR}
    assert len(refs) == 22
    accounts = [dict(leverage=r['leverage'], seed=r['seed'], **measure(ledger, panel, context, segments))
                for r, ledger in archived_ledgers(refs)]
    totals = aggregate(accounts, 'outcomes')
    other = Counter()
    for reason, result in totals.items():
        if reason not in (WEAK, 'end'):
            other.update(result)
    weak = totals[WEAK]
    supports_expansion = weak['ret20']/weak['n20'] > other['ret20']/other['n20']
    files = (TASK, PREREG, Path(__file__), base.OUT/'manifest.json')
    inputs = {str(p): ea.Q.sha(p) for p in files}
    pools = base.pools
    pools.DUMP(MEASUREMENT, dict(accounts=accounts, weak=weak, other=other, expand=supports_expansion,
                                 pins=context['pins'], inputs=inputs, seconds=perf_counter()-started,
                                 peak_rss_mib=pools.peak_rss()))
    print(f'CLoc: {weak["ret20"]/weak["n20"]:+.4%}; other: {other["ret20"]/other["n20"]:+.4%}; '
          f'expand={supports_expansion}; {len(accounts)} accounts; {pools.peak_rss():.1f} MiB', flush=True)


if __name__ == '__main__':
    main()
