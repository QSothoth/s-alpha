"""Reconcile EX9's saved opening book, comparison gates and segment changes."""
from collections import Counter, defaultdict
import gzip
import json

from studies.martin_luk.flow.rounds.DK5.review import opening_audit

from .funnel import near
from .run import JOBS, LEVELS, OUT, Q, RISK, SEEDS, accounts, compare, read, verify_limits


def segment_changes(base, runs, ledger, segments):
    trades, orders = defaultdict(list), defaultdict(list)
    for trade in ledger['trades']:
        if trade['side'] > 0:
            trades[trade['code']].append(trade)
    for order in ledger['attempts']:
        if order.get('rooms'):
            orders[order['code']].append(order)
    changes = []
    for s in segments:
        code, start, peak, key = (s[k] for k in ('code', 'start', 'peak', 'key'))
        old, new = base['captures'][key], runs['captures'][key]
        old_half, new_half = ((value['capture'] or 0.) >= .5 for value in (old, new))
        in_window = [t for t in trades[code] if start <= t['entry'] <= peak]
        limit = (s['prev_close'] * s['peak_close'])**.5
        timely = [t['entry'] for t in in_window if t['fill'] <= limit]
        rejected = [e for e in orders[code] if e['day'] == start
                    and e['reason'] == 'risk_or_gross' and min(e['rooms'], key=e['rooms'].get) == 'trial_pool']
        if old_half != new_half or rejected:
            changes.append(dict(key=key, c1=old['capture'], variant=new['capture'], timely=timely,
                                trial_pool_rejections=rejected))
    return changes


def proof_rows():
    with (OUT/'events.jsonl').open() as stream:
        for row in map(json.loads, stream):
            yield row


def check_funnel(expected):
    grouped = defaultdict(Counter)
    events = list(proof_rows())
    for e in events:
        group = grouped[e['leverage']]
        group[e['status']] += 1
        near(e['request'], e['amount'] + sum(e['losses'].values()))
        near(e['filled_shares'], e['remaining_shares'] + sum(d['shares'] for d in e['disposals']))
        if e['status'] == 'filled':
            near(e['filled_shares']*e['price'], e['amount'])
    assert sum(g.total() for g in grouped.values()) == len(events) == 241
    for lev, stats in expected['by_leverage'].items():
        assert grouped[lev] == stats['status']
        for reason, values in stats['losses'].items():
            sources = [e['projected_losses'][reason] for e in events
                       if e['leverage'] == lev and reason in e['losses']]
            assert len(sources) == values['events']
            for key in ('amount', 'weight_days', 'segment_weight_days'):
                near(sum(p[key] for p in sources), values[key])
    assert sum(line.startswith('## ') for line in (OUT/'SELF_REVIEW_CN.md').read_text().splitlines()) == 10
    return len(events)


def main():
    result = read(OUT/'results.json')
    funnel_path = OUT/'funnel.json'
    assert Q.sha(funnel_path) == result['funnel_sha256']
    funnel = read(funnel_path)
    assert all(Q.sha(p) == sha for p, sha in (funnel['sources'] | result['sources']).items())
    assert Q.sha(JOBS/'orc1/results.json') == result['segment_source_sha256']
    segments = read(JOBS/'orc1/results.json')['prices']
    funnel_events = check_funnel(funnel)
    x = accounts.dk2.open_selection()
    assert x['pins'] == result['pins'] == funnel['pins']
    local = accounts.H.J.level_zero(x)
    local = dict(local, ci={str(code): j for j, code in enumerate(local['A']['codes'])})
    Q.OUT = OUT
    history = accounts.ex3.seed_rows(accounts.ex5.OUT)
    counts = Counter()
    rows, changes = {}, {}
    max_open, max_close = 0., 0.
    with (OUT/'runs.jsonl').open() as runs, gzip.open(OUT/'ledgers.jsonl.gz', 'rt') as ledgers:
        for a, b in zip(runs, ledgers, strict=True):
            row, ledger = json.loads(a), json.loads(b)
            arm, pool, seed, lev = key = accounts.ex5.key(row)
            assert key == accounts.ex5.key(ledger) and key not in rows
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
            assert row['proof_policy']['risk_fraction'] == RISK[arm]
            context = local if pool == 'L0' else x
            rows[key] = {k: row[k] for k in ('manifest', 'comparison', 'score', 'captures')}
            base = rows['C1', pool, seed, lev]
            assert row['comparison'] == compare(row, base)
            if arm == 'C1' and seed == 0:
                old = history[arm, pool, lev]
                assert all(row[k] == old[k] for k in ('ledger_sha256', 'capital', 'captures', 'score'))
            if pool == 'L0' and seed == 0 and arm != 'C1':
                changes[f'{lev}/{arm}'] = segment_changes(base, row, ledger, segments)
            accounts.accounting.score_audit(ledger, row, context)
            error, _ = accounts.accounting.cash_audit(ledger, row, context)
            near(error, row['cash_error'])
            max_close = max(max_close, error)
            max_open = max(max_open, opening_audit(ledger, row, context))
            assert row['add_limits'] == verify_limits(ledger, row)
            counts.update(accounts.verify_proofs(ledger, row, context, row['proof_policy']))
            counts['accounts'] += 1
    expected = {(arm, pool, 0, lev) for arm in RISK for pool in ('L0', 'full') for lev in LEVELS}
    for lev, paired in result['pairs'].items():
        candidates = [arm for arm in RISK if arm != 'C1' and
                      rows[arm, 'L0', 0, lev]['comparison']['candidate'] >=
                      rows[arm, 'L0', 0, lev]['comparison']['reference'] + 3.]
        assert set(paired) == set(candidates)
        for arm in candidates:
            by_seed = paired[arm]['compared']
            assert by_seed == {str(seed): rows[arm, 'L0', seed, lev]['comparison'] for seed in SEEDS}
            expected.update((name, 'L0', seed, lev) for seed in SEEDS for name in (arm, 'C1'))
    assert rows.keys() == expected
    assert len(rows) == result['account_count'] == counts['accounts']
    result = dict(counts=counts, funnel_events=funnel_events, max_open_error=max_open,
                  max_close_error=max_close, segment_changes=changes,
                  rss_mib=accounts.ex5.resources(OUT))
    with (OUT/'verification.json').open('x') as stream:
        accounts.dn.write_row(stream, result)
    print(dict(counts), f'opening error {max_open:.3g}, closing error {max_close:.3g}', flush=True)


if __name__ == '__main__':
    main()
