"""Independently reconcile account executions and DK2's four named funnel losses."""
import json
from collections import defaultdict
import resource
import statistics

from studies.martin_luk.flow.rounds.DK1.structure import FACTORS
from studies.martin_luk.flow.rounds.DK2 import upstream as dk2
from studies.martin_luk.flow.rounds.DK2.orders import Orders
from studies.martin_luk.flow.rounds.DN1 import review as audit, run as dn
from studies.trader_replication import funnel
from studies.trader_replication.rflow.scoring import match_score

from .accounts import OUT, H

NEEDED = {'US.PL', 'US.IONQ', 'US.QBTS', 'US.RGTI'}


def account_check(ledger, row, context):
    error, income = audit.cash_audit(ledger, row, context)
    trades, curve = ledger['trades'], ledger['curve']
    captures = funnel.effective_coverage(context['A'], ledger, context['snap']['legs'])
    assert {c['key']: c for c in captures} == row['captures']
    assert sum((c['capture'] or 0) >= .5 for c in captures) == row['capture_count']
    annual, initial = {}, 1.
    for year in dn.YEARS:
        ending = [e for day, e in zip(curve['days'], curve['equity'], strict=True) if day.startswith(year)][-1]
        own = [t for t in trades if t['entry'].startswith(year)]
        stats = funnel.trade_stats(own, invested=True)
        seg = [c['score'] for c in captures if c['key'].split(':')[1].startswith(year)]
        annual[year] = dict(segments=len(seg), effective_coverage=statistics.fmean(seg), win=stats['win'],
            payoff_invested=stats['payoff_invested'], short_share=sum(t['side'] < 0 for t in own)/len(own) if own else None)
        annual[year]['return'] = ending/initial-1
        initial = ending
    assert row['annual'] == annual
    assert match_score({'annual': annual}, context['cfg'], dn.YEARS, standard='v4') == row['score']
    assert H.J.Q.digest([trades, curve]) == row['ledger_sha256']
    for t in trades:
        if t['side'] == 1:
            d, j = context['di'][t['entry']], context['ci'][t['code']]
            px = lambda key, offset=0: audit.price(context['A'], key, d+offset, j)
            audit.near(t['fill'], px('close'))
            audit.near(t['stop'], min(px('low'), px('low', -1)))
            assert 0 < 1-t['stop']/t['fill'] <= px('adr', -1)/100 + 1e-12
            assert t['why'] != 'stop_day0'
    return dict(equity_error=error, annual=annual, income=income, trades=len(trades))


def trace(x, features, flags, upstream):
    by_day = defaultdict(list)
    for key, g in upstream['DK2-a']['cases'].items():
        if g['code'] in NEEDED:
            for d in range(x['di'][g['start']], x['di'][g['midpoint']]+1):
                by_day[d].append((key, x['ci'][g['code']]))
    rows = {}
    for arm, expected in upstream.items():
        if arm not in ('DK2-0', 'DK2-a'):
            continue
        result = defaultdict(list)
        adapter = Orders(dk2.gate_for(x), features, flags, *dk2.ARMS[arm], diagnostic=True)
        for d, targets in sorted(by_day.items()):
            adapter.morning(d, [], {}, [])
            book = sorted(adapter.close(d, [], {}, []), key=lambda e: e[0])
            ids = list(dict.fromkeys(t[1] for t in book))
            ranks = {j: rank for rank,j in enumerate(ids, start=1)}
            for key, j in targets:
                rank = ranks.get(j)
                bars = features['factors'][:,d,j]
                result[key].append(dict(day=x['days'][d], rank=rank, raw=j in adapter.raw, supply=len(ids),
                    factors={k: float(v) if v == v else None for k,v in zip(FACTORS, bars, strict=True)},
                    rejected_factors=[k for i,k in enumerate(FACTORS) if not int(flags[d,j]) & (1 << i)]))
        for key, details in result.items():
            assert dict(raw=sum(r['raw'] for r in details), fill=sum(r['rank'] is not None for r in details),
                        top=sum(r['rank'] is not None and r['rank'] <= 4 for r in details)) == expected['cases'][key]['hits']
        rows[arm] = dict(result)
    return rows


def main():
    dn.resources(OUT)
    a = json.loads((OUT/'accounts.json').read_text())
    upstream = json.loads((dk2.OUT/'upstream.json').read_text())
    bands = upstream['filter']['levels'][upstream['filter']['chosen']]['bands']
    with (OUT/'review.json').open('w') as out, (OUT/'diagnostic-ledgers.jsonl').open() as ledgers:
        x = dk2.open_selection()
        assert x['pins'] == a['pins'] == upstream['pins']
        l0 = H.J.level_zero(x)
        reference = dict(x, A=l0['A'], ci={str(c):j for j,c in enumerate(l0['A']['codes'])})
        checks = {}
        for line in ledgers:
            book = json.loads(line)
            arm, lev = book['arm'], book['leverage']
            summary = a['arms'][arm][lev]
            checks[f'{arm}/{lev}'] = account_check(book, summary, reference if arm == 'L0' else x)
        features, flags, _ = dk2.prepare(x, None, saved_bands=bands)
        evidence = trace(x, features, flags, upstream['choices'])
        dn.write_row(out, dict(accounts=checks, trace=evidence, bands=bands,
                              max_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


if __name__ == '__main__':
    main()
