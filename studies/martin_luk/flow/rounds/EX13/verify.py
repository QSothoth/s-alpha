"""Audit the saved ledgers and compute the matched EX13 comparisons."""
from collections import Counter, defaultdict
from dataclasses import asdict
import gzip
import json
from statistics import fmean, stdev
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.EX10 import verify as size_audit
from studies.martin_luk.flow.rounds.EX10b import verify as pool_audit
from studies.martin_luk.flow.rounds.EX12 import verify as proof_audit
from studies.martin_luk.flow.rounds.EX12.self_review import daily_table, detail, trade_key

from .run import (CAPS, HISTORY, LEVELS, NEW_KEYS, OUT, PAIRS, Q, SEEDS, accounts, dn,
                  ex1, ex10, ex12, history, identity, mask_for, resources)

COMPARISONS = (('Q1', 'C1'), ('Q2', 'C1'), ('Q1', 'P2'), ('Q1', 'R05'), ('P2', 'C1'), ('R05', 'C1'))
AUDIT_KEY = ('Q1', 'full', 'L2.8', 0)
audit = accounts.accounting


def proof_price(panel, key, day, column):
    # The engine compares native float32 closes with the 1R and 2R thresholds.
    # Converting the close to float first changes the result at equal ticks.
    return panel[key][day, column] if key == 'close' else audit.price(panel, key, day, column)


PROOF_AUDIT = SimpleNamespace(near=audit.near, prior_atr=audit.prior_atr, price=proof_price)


def closing_entries(ledger, row, x, attempts):
    """Recover a close fill's equity, bounding it when admission order was discarded."""
    buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    assert not row['settings']['position_trim'] and not row['settings']['gross_close']
    trades = {trade_key(t): t for t in ledger['trades'] if t['side'] > 0}
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    daily_cost = Counter()
    if not attempts:
        for t in trades.values():
            daily_cost[t['entry']] += t['executions'][0]['shares'] * t['fill'] * buy
        order = [dict(code=t['code'], day=t['entry'], kind=t['kind'], reason='filled') for t in trades.values()]
    else:
        order = reversed(attempts)
    entries = []
    for a in order:
        key = a['code'], a['day']
        if a['reason'] != 'filled' or key not in trades:
            continue
        t = trades.pop(key)
        assert a['kind'] == t['kind'] and t['kind'] in ('js1_pending', 'js1_close',
                                                       'js1_pending_retry', 'js1_close_retry')
        first, *later = t['executions']
        assert all(e['time'] > a['day'] or e['action'] == 'end' for e in later)
        day, j = x['di'][t['entry']], x['ci'][t['code']]
        fill, stop, shares = t['fill'], t['stop'], first['shares']
        audit.near(fill, audit.price(x['A'], 'close', day, j))
        amount = shares * fill
        after_fee = equity[t['entry']]
        max_equity = after_fee
        if attempts:
            equity[t['entry']] += amount * buy
        else:
            max_equity += max(0., daily_cost[t['entry']] - amount * buy)
        risk_notional = shares * (fill * (1+buy) - stop * (1-sell))
        entries.append(dict(code=t['code'], day=t['entry'], kind=t['kind'], phase='close',
                            fill=fill, stop=stop, shares=shares, equity=after_fee,
                            weight=amount / after_fee, weight_lower=amount / max_equity,
                            width=(fill-stop) / fill, price_risk=shares * (fill-stop) / after_fee,
                            risk=risk_notional / after_fee, risk_lower=risk_notional / max_equity,
                            net_return=t['pnl'] / after_fee, exit=t['exit'], exit_reason=t['why']))
    assert not trades
    return entries


def entries_for(ledger, row, x):
    arm, pool, _, _ = identity(row)
    checked_row = dict(row, first_target=None, opening_pool_cap=CAPS[arm])
    if 'sizing_attempts' not in ledger:
        assert arm == 'P2'
        attempts = ledger['attempts']
        if pool == 'full':
            return closing_entries(ledger, row, x, attempts)
        ledger = dict(ledger, sizing_attempts=[a for a in attempts if a.get('side') == 1 and 'rooms' in a])
    measured, counts = ex10.check_entries(ledger, checked_row)
    if 'entries' in ledger:
        assert measured == ledger['entries'] and counts == row['entry_limits']
    pool_audit.clips(checked_row, ledger)
    return measured


def assess(ledger, row, x, segments, mask):
    key = identity(row)
    assert key == identity(ledger)
    arm, _, _, seed = key
    assert row['manifest']['seeds'] == [seed] and row['manifest']['period'] == ['2024-01-02', '2025-12-31']
    assert ledger['curve']['days'][0] == '2024-01-02' and ledger['curve']['days'][-1] == '2025-12-31'
    assert Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
    assert row['max_holdings'] <= row['settings']['max_open'] == 15
    assert row['max_daily'] <= row['settings']['max_new_all'] == 6
    if mask is not None:
        assert all(not mask[x['di'][t['entry']], x['ci'][t['code']]] for t in ledger['trades'])

    proof = 'C1' if arm in ('C1', 'R05') else 'P2'
    assert Q.digest(row['proof_policy']) == Q.digest(asdict(ex12.POLICIES[proof]))
    if proof == 'P2':
        with patch.object(proof_audit, 'audit', PROOF_AUDIT):
            proof_audit.verify_first(ledger, dict(row, arm=proof), x)
    else:
        accounts.verify_proofs(ledger, row, x, row['proof_policy'])
    audit.score_audit(ledger, row, x)
    open_error = size_audit.opening_audit(ledger, row, x)
    close_error, pnl = audit.cash_audit(ledger, row, x)
    metrics = proof_audit.metrics(row, ledger, x, segments, pnl)
    attempts = ledger.get('attempts', ledger.get('sizing_attempts', ()))
    observed = max((a['positions'] + (a['reason'] == 'filled') for a in attempts),
                   default=row['max_holdings'])
    assert observed <= 15
    assert max(Counter(t['entry'] for t in ledger['trades']).values()) == row['max_daily']
    closed = [t for t in ledger['trades'] if t['why'] != 'end']
    win = sum(t['ret'] > 0 for t in closed) / len(closed)
    metrics.update(holdings=row['max_holdings'], observed_holdings=max(row['max_holdings'], observed),
                   daily_entries=row['max_daily'], win=win,
                   pool_rejects=row.get('entry_limits', {}).get('trial_pool/risk_or_gross'),
                   pool_partials=row.get('entry_limits', {}).get('trial_pool/filled'))
    entries = entries_for(ledger, row, x)
    size_audit.check_prices(entries, x, row['settings']['buy_cost'], row['settings']['sell_cost'])
    if key == ('C1', 'full', 'L2.8', 0):
        # EX12 P2's full-pool ledgers did not save sizing equities. Validate the
        # reverse closing-batch calculation against a saved native sizing trace.
        attempts = [a for a in ledger['sizing_attempts'] if a['reason'] == 'filled']
        inferred = closing_entries(ledger, row, x, attempts)
        assert len(inferred) == len(entries)
        direct = {(e['code'], e['day']): e for e in entries}
        for e in inferred:
            audit.near(e['equity'], direct[e['code'], e['day']]['equity'])
    add_risk = [e['risk_at_stop'] / e['equity_after'] for t in ledger['trades']
                for e in t['executions'] if e['action'] == 'add']
    assert len(add_risk) == metrics['adds']
    assert all(value <= .0100000001 for value in add_risk)
    return metrics, entries, add_risk, open_error, close_error


def sample_review(row, ledger, x, segments, entries):
    def in_segment(trade):
        return any(s['code'] == trade['code'] and s['start'] <= trade['entry'] <= s['peak']
                   for s in segments)

    def added(trade):
        return any(e['action'] == 'add' for e in trade['executions'])

    lines = [
        '# EX13 · 全池八笔逐日账', '',
        '样本固定为 Q1、L2.8、种子 0。按首仓日期是否位于同票公开上涨段，再按是否实际加仓分组，'
        '每个子组按入场日和代码排序取 25% 和 75% 位置，向下取整。逐日损益为截至当日收盘按清算估算的'
        '累计含费贡献，以账户期初权益为分母。＊表示收盘确认离场。每笔从首日列到真实退出或期末。', '',
    ]
    sizing = {(e['code'], e['day']): e for e in entries}
    longs = sorted((t for t in ledger['trades'] if t['side'] > 0), key=lambda t: (t['entry'], t['code']))
    selected = set()
    for inside in (True, False):
        for has_add in (True, False):
            choices = [t for t in longs if in_segment(t) == inside and added(t) == has_add]
            for n in (1, 3):
                t = choices[n * len(choices) // 4]
                code, start = trade_key(t)
                assert (code, start) not in selected
                selected.add((code, start))
                e = sizing[code, start]
                bucket = '段内' if inside else '段外'
                status = '有加仓' if has_add else '无加仓'
                lines.extend([f'## {bucket} · {status} · {code} · {start}', '',
                              f"首仓 {e['weight']:.2%}，初始结构保护 {e['stop']:.4f}，"
                              f"含费首仓风险 {e['risk']:.3%}。{t['exit']} {t['why']}，"
                              f"净贡献 {t['pnl']:+.2%}。", ''])
                daily_table(lines, x, code, {'Q1': detail(row, ledger, x, t)},
                            x['di'][start], x['di'][t['exit']])
    assert len(selected) == 8
    return '\n'.join(lines)


def pair_stats(deltas):
    return dict(mean=fmean(deltas), se=stdev(deltas) / len(deltas)**.5,
                positive=sum(d > 0 for d in deltas), n=len(deltas))


def summarize(rows, totals, entries, risks):
    pairs = {}
    interaction = {}
    for pool in ('L0', 'full'):
        seeds = (0,) if pool == 'L0' else SEEDS
        for lev in LEVELS:
            diff = {}
            for candidate, baseline in COMPARISONS:
                items = [ex1.compare_row(rows[candidate, pool, lev, seed], rows[baseline, pool, lev, seed])
                         for seed in seeds]
                assert all((c['delta'] is None) == (pool == 'L0') for c in items)
                name = f'{pool}/{lev}/{candidate}-{baseline}'
                deltas = [c['delta'] for c in items]
                diff[candidate, baseline] = deltas
                pairs[name] = dict(comparisons=items, stats=pair_stats(deltas) if pool == 'full' else None)
            if pool == 'full':
                values = [a - b for a, b in zip(diff['Q1', 'P2'], diff['R05', 'C1'], strict=True)]
                mirrored = [a - b for a, b in zip(diff['Q1', 'R05'], diff['P2', 'C1'], strict=True)]
                for a, b in zip(values, mirrored, strict=True):
                    audit.near(a, b)
                interaction[lev] = dict(deltas=values, **pair_stats(values))

    groups = {}
    for (pool, lev, arm), fills in entries.items():
        seeds = (0,) if pool == 'L0' else SEEDS
        records = [totals[arm, pool, lev, seed] for seed in seeds]
        summary = proof_audit.average(records)
        for year, data in summary['annual'].items():
            annual = [record['annual'][year] for record in records]
            data.update(win_peak=max(a['win'] for a in annual), win_over=sum(a['win'] > .35 for a in annual),
                        trades_min=min(a['trades'] for a in annual), trades_under=sum(a['trades'] < 52 for a in annual))
        for name in ('holdings', 'observed_holdings', 'daily_entries', 'win'):
            summary[f'{name}_peak'] = max(r[name] for r in records)
        worst = min(seeds, key=lambda seed: totals[arm, pool, lev, seed]['worst_month'])
        summary.update(seed0=records[0], worst_seed=worst, win_over=sum(r['win'] > .35 for r in records),
                       worst_individual=totals[arm, pool, lev, worst]['worst_month'],
                       worst_individual_month=totals[arm, pool, lev, worst]['worst_month_date'],
                       entry_weight=size_audit.dist([e['weight'] for e in fills]),
                       entry_risk=size_audit.dist([e['risk'] for e in fills]),
                       add_risk=size_audit.dist(risks[pool, lev, arm]),
                       in_trial_range=sum(.01 <= e['weight'] <= .02 for e in fills))
        if pool == 'full' and lev == 'L2.8' and arm == 'P2':
            for item in ('weight', 'risk'):
                summary[f'entry_{item}_lower'] = size_audit.dist([e[f'{item}_lower'] for e in fills])
            summary['in_trial_range_bounds'] = [
                sum(e['weight_lower'] >= .01 and e['weight'] <= .02 for e in fills),
                sum(e['weight'] >= .01 and e['weight_lower'] <= .02 for e in fills),
            ]
        groups[f'{pool}/{lev}/{arm}'] = summary
    l0 = rows['Q1', 'L0', 'L2.8', 0]['score']['score']
    primary = pairs['full/L2.8/Q1-C1']['stats']
    return dict(metrics=groups, pairs=pairs, interaction=interaction,
                hypothesis=dict(l0_minimum=54.70, l0_gate=l0 >= 54.70,
                                full_gate=primary['mean'] > 2 * primary['se']))


def verify():
    seal = ex1.read(OUT/'run_manifest.json')
    assert all(Q.sha(p) == digest for p, digest in (seal['sources'] | seal['inputs']).items())
    assert Q.digest(seal['sources']) == seal['fingerprint']
    oracle = ex1.read(ex12.SEGMENTS)
    assert oracle['cutoff'] == '2025-12-31' and len(oracle['prices']) == 28
    segments = oracle['prices']
    book = accounts.Accounts()
    Q.OUT = OUT
    assert book.context['pins'] == seal['pins']
    refs = history()
    rows, totals = {}, {}
    entries, risks = defaultdict(list), defaultdict(list)
    masks = seal['mask_sha256']
    shape = book.context['A']['close'].shape
    current_seed, mask = None, None
    peak_open = peak_close = 0.
    proof_attempts = fills = 0
    review = None
    with (patch.object(ex10, 'TARGETS', dict.fromkeys(CAPS)),
          patch.object(pool_audit, 'TARGETS', dict.fromkeys(CAPS)),
          patch.object(pool_audit, 'POOLS', CAPS)):
        for directory in (*HISTORY, OUT):
            expected = NEW_KEYS if directory == OUT else {key for key in refs if key[0] in HISTORY[directory]}
            with ((directory/'runs.jsonl').open() as saved,
                  gzip.open(directory/'ledgers.jsonl.gz', 'rt') as ledgers):
                for a, b in zip(saved, ledgers, strict=True):
                    row = json.loads(a)
                    arm, pool, lev, seed = key = identity(row)
                    if key not in expected:
                        continue
                    assert key not in rows and row['mask_sha256'] == masks[str(seed)]
                    if directory == OUT:
                        assert row['manifest']['code'] == seal['fingerprint']
                        assert row['opening_pool_cap'] == CAPS[arm]
                        assert row['comparison'] == ex1.compare_row(row, refs['C1', pool, lev, seed])
                    if seed != current_seed:
                        mask = mask_for(shape, seed, masks[str(seed)])
                        current_seed = seed
                    ledger = json.loads(b)
                    x = book.local if pool == 'L0' else book.context
                    try:
                        metrics, sized, added, open_error, close_error = assess(ledger, row, x, segments, mask)
                    except AssertionError as error:
                        error.add_note(str(key))
                        raise
                    rows[key] = {k: row[k] for k in ('manifest', 'score')}
                    totals[key] = metrics
                    entries[pool, lev, arm].extend(sized)
                    risks[pool, lev, arm].extend(added)
                    peak_open, peak_close = max(peak_open, open_error), max(peak_close, close_error)
                    proof_attempts += len(ledger['proof_attempts'])
                    fills += metrics['adds']
                    if key == AUDIT_KEY:
                        review = sample_review(row, ledger, x, segments, sized)
                    resources()
            print(directory.name, len(rows), f'{resources():.1f} MiB', flush=True)
    assert rows.keys() == NEW_KEYS | refs.keys()
    assert len(NEW_KEYS) == seal['count'] and len(refs) == seal['reused']
    assert len(rows) == len(CAPS) * len(PAIRS) == 120 and review
    report = summarize(rows, totals, entries, risks)
    report.update(accounts=len(rows), replayed=len(NEW_KEYS), reused=len(refs),
                  proof_attempts=proof_attempts, add_fills=fills,
                  max_open_error=peak_open, max_close_error=peak_close, rss_mib=resources())
    return report, review


if __name__ == '__main__':
    result, review = verify()
    with (OUT/'results.json').open('x') as out:
        dn.write_row(out, result)
    with (OUT/'SELF_REVIEW_CN.md').open('x') as out:
        out.write(review)
    print({k: v for k, v in result.items() if k not in ('metrics', 'pairs', 'interaction')})
