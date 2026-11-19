"""Replay G1 with only the simultaneous-position limit changed."""
from dataclasses import replace
import gzip
import os
from pathlib import Path
import resource
from statistics import median
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.EX7.accounts import segment_days
from studies.martin_luk.flow.rounds.KN4 import run as kn4
from studies.trader_replication.contract import Manifest, compare

ROOT = Path(__file__).resolve().parent
OUT = kn4.OUT.with_name('lk2')
kn3, kn1, ex1, Q = kn4.kn3, kn4.kn1, kn4.ex1, kn4.Q
kn2, dn = kn3.kn2, kn3.dn
PERIOD = ('2024-01-02', '2025-12-31')
YEARS = ('2024', '2025')
CAPS = {'G1': 15, 'M11': 11, 'M8': 8, 'M6': 6}
POOLS = ('L0', 'N1', 'full')


def identity(row):
    return row.get('pool', 'full'), row['arm'], row['leverage'], row['seed']


def pair_metrics(row, base):
    assert row['mask_sha256'] == base['mask_sha256']
    assert row['leverage'] == base['leverage'] and row['seed'] == base['seed']
    assert Q.digest(dict(row['settings'], max_open=15)) == Q.digest(base['settings'])
    assert all(Q.digest(row[k]) == Q.digest(base[k])
               for k in ('exit_rule', 'proof_policy', 'first_target', 'opening_pool_cap'))
    pair = [(Manifest.from_dict(r['manifest']), r['summary']) for r in (row, base)]
    values = {key: compare(*pair, lambda r: r[key]) for key in
              ('v4', 'compound', 'drawdown', 'money_share', 'half')}
    for year in YEARS:
        values[year] = {key: compare(*pair, lambda r: r['annual'][year]['parts'][key])
                        for key, value in row['summary']['annual'][year]['parts'].items()
                        if value is not None}
    assert all((value['delta'] is not None) == (row['pool'] == 'full')
               for value in (values['v4'], *(v for y in YEARS for v in values[y].values())))
    return values


def deployment(ledger):
    entry = {(e['day'], e['code']): e['weight'] for e in ledger['entries']}
    weights = []
    for trade in ledger['trades']:
        if trade['side'] > 0:
            adds = [e['weight_after'] for e in trade['executions'] if e['action'] == 'add']
            weights.append(max(entry[trade['entry'], trade['code']], *adds) if adds else
                           entry[trade['entry'], trade['code']])
    return dict(median_entry=median(entry.values()), median_deployed=median(weights))


def rejected_orders(track, cap):
    blocked = {}
    for order in track['entry_attempts']:
        if order['reason'] != 'max_open':
            continue
        assert order['positions'] == cap and not order['same_code']
        blocked.setdefault((order['day'], order['code'], order['side']),
                           {k: order[k] for k in ('day', 'code', 'side', 'kind', 'phase', 'positions', 'price')})
    return list(blocked.values())


def replay(book, arm, pool, lev, seed, mask, source, engine, members, stages, rule, roster):
    cap = CAPS[arm]
    rejected, stage_rejected = [], []
    gate = None

    def execute(panel, ema, rules, entries, start, end, **kwargs):
        assert (str(start), str(end)) == PERIOD and rules.max_open == 15
        assert not (rules.rotate_below or rules.rotate_rmax_r or rules.rotate_score
                    or rules.make_room_kind or rules.yield_mature_winner)
        limited = replace(rules, max_open=cap)
        if gate is None:
            result = engine(panel, ema, limited, entries, start, end, **kwargs)
        else:
            assert gate.rules is rules
            with patch.object(gate, 'rules', limited):
                result = engine(panel, ema, limited, entries, start, end, **kwargs)
        track = kwargs['track']
        assert max(track['open']) <= cap and not any(
            t['why'] in ('rotate', 'make_room', 'mature_yield') for t in result[2])
        rejected.extend(rejected_orders(track, cap))
        return result

    if pool == 'L0':
        with patch.object(kn2.ex10, 'TARGETS', kn2.TARGETS), patch.object(kn2.ex10, 'check_entries', kn2.check_entries):
            row, ledger = kn2.ex10.replay(book, 'T15n', pool, lev, seed, mask, source, execute)
        row.update(mask_sha256=None, opening_pool_cap=None)
    else:
        base = kn4.gated_orders(members, stages, rule, stage_rejected)

        class Orders(base):
            def __init__(self, current, *args, **kwargs):
                nonlocal gate
                gate = current
                if pool == 'N1':
                    kn2.ms2.PF0.rolling_gate(gate, roster)
                super().__init__(gate, *args, **kwargs)

        with patch.object(kn3, 'watch_orders', lambda *_: Orders):
            row, ledger = kn3.replay(book, 'G1', seed, mask, lev, source, PERIOD, YEARS, members, execute)
    manifest = replace(Manifest.from_dict(row['manifest']), tool='LK2')
    if pool == 'N1':
        manifest = replace(manifest, pool=dict(kind='hindsight', id=f'MS2-hindsight:{Q.digest(roster)}'),
                           hints=dict(tickets=True, dates=False))
        assert all(t['code'] in roster for t in ledger['trades'])
        assert all(e['code'] in roster for e in rejected)
    row.update(arm=arm, pool=pool, manifest=manifest.to_dict(),
               settings=dict(row['settings'], max_open=cap), summary=kn1.summarize(row), **deployment(ledger))
    assert row['max_holdings'] <= cap and row['max_daily'] <= 6
    ledger.update(arm=arm, pool=pool, leverage=lev, seed=seed, slot_rejected=rejected,
                  stage_rejected=stage_rejected)
    return row, ledger


def run(accounts, ledgers):
    baseline_path = kn4.OUT / 'accounts-pooled.jsonl'
    seal_path = kn4.OUT / 'manifest-pooled.json'
    kn2_path = kn2.OUT / 'runs.jsonl'
    l0_path = ex1.OUT / 'runs.jsonl'
    roster_path = kn2.ms2.OUT / 'results.json'
    price_path = OUT.parent / 'orc1/results.json'
    watch_path = kn1.OUT / 'watchlists.jsonl.gz'
    config_path = ex1.OUT / 'results.json'
    rule_path = kn4.ROOT / 'rule.json'
    seal = ex1.read(seal_path)
    assert seal['fold'] == 'pooled' and tuple(seal['period']) == PERIOD and tuple(seal['years']) == YEARS
    assert all(Q.sha(p) == digest for p, digest in seal['sources'].items())
    assert all(Q.sha(p) == seal['inputs'][str(p)] for p in (watch_path, price_path, config_path))
    inputs = {str(p): Q.sha(p) for p in (baseline_path, seal_path, kn2_path, l0_path,
               roster_path, price_path, watch_path, config_path, rule_path,
               kn4.OUT / 'ledgers-pooled.jsonl.gz', kn2.OUT / 'ledgers.jsonl.gz')}
    sources = dict(seal['sources'])
    sources.update({str(p.relative_to(Path.cwd())): Q.sha(p) for p in
                    (Path(__file__), ROOT / 'PREREG_CN.md')})
    fingerprint = Q.digest(dict(inputs=inputs, sources=sources))
    history = {identity(r): r for r in kn1.jsonl(baseline_path) if r['arm'] == 'G1'}
    l0 = {r['leverage']: r for r in kn1.jsonl(kn2_path) if r['arm'] == 'T15n' and r['pool'] == 'L0'}
    assert len(history) == 22 and len(l0) == 2
    engine = kn2.engines(seal['pinned_engine'])['T15n']
    context, stages = kn4.frozen_context()
    Q.OUT = OUT
    config = ex1.read(config_path)
    assert seal['pins'] == context['pins'] == config['pins']
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(),
                           l0_ref=kn2.accounts.ex3.seed_rows(ex1.OUT),
                           full=kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2])
    local = kn1.H.J.level_zero(context)
    local = dict(local, ci={str(c): j for j, c in enumerate(local['A']['codes'])})
    segment_data = ex1.read(price_path)
    assert segment_data['cutoff'] == PERIOD[1]
    prices = segment_data['prices']
    segments = segment_days(context)
    assert len(prices) == len(context['snap']['legs']) == 28
    members = kn1.open_lists(context, 'pooled', watch_path)['K10']
    roster = ex1.read(roster_path)['rosters']['N1']
    assert roster == dict.fromkeys({s['code'] for s in prices}, PERIOD[0]) and len(roster) == 26
    roster_members = {d: {c: v for c, v in names.items() if c in roster} for d, names in members.items()}
    rule = ex1.read(rule_path)
    assert rule['source'] == 'both'
    shape = context['A']['close'].shape
    assert shape == (752, 3433) and str(context['days'][-1]) == PERIOD[-1]
    cases = 0
    for seed in dn.SEEDS:
        mask = kn4.mask_for(shape, seed)
        assert kn3.ex10.mask_digest(mask) == seal['masks'][str(seed)]
        for pool in POOLS if seed == 0 else ('full',):
            for lev in kn1.LEVELS:
                baseline = history.get((pool, 'G1', lev, seed))
                for arm in CAPS if seed == 0 else tuple(CAPS)[1:]:
                    row, ledger = replay(book, arm, pool, lev, seed, mask, fingerprint, engine,
                                         roster_members if pool == 'N1' else members, stages, rule, roster)
                    if pool == 'L0':
                        checked = kn1.verify(row, ledger, local, YEARS, None, None, (), prices)
                        assert Q.digest(row['settings']) == Q.digest(dict(l0[lev]['settings'], max_open=CAPS[arm]))
                    else:
                        checked = kn3.verify(row, ledger, book, YEARS, mask,
                                             roster_members if pool == 'N1' else members, prices)
                    if arm == 'G1':
                        old = l0[lev] if pool == 'L0' else baseline
                        if old is not None:
                            for field in ('ledger_sha256', 'score', 'capital', 'captures', 'periods'):
                                assert Q.digest(row[field]) == Q.digest(old[field]), (pool, lev, field)
                        if pool != 'full':
                            baseline = row
                    else:
                        row['pair'] = pair_metrics(row, baseline)
                    row['measures'] = checked
                    rejected = ledger['slot_rejected']
                    row['slot_rejected'] = dict(total=len(rejected), long=sum(e['side'] > 0 for e in rejected),
                        inside=sum(e['side'] > 0 and (e['code'], e['day']) in segments for e in rejected),
                        sha256=Q.digest(rejected))
                    dn.write_row(accounts, row)
                    dn.write_row(ledgers, ledger)
                    cases += 1
                    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
                    assert rss <= 700
                    print(pool, lev, seed, arm, f'v4 {row["summary"]["v4"]:.4f}',
                          f'RSS {rss:.1f} MiB', flush=True)
    assert cases == 84
    return dict(period=PERIOD, pins=seal['pins'], masks=seal['masks'], inputs=inputs, sources=sources,
                fingerprint=fingerprint, count=cases, rss_mib=rss)


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    kn3.ex5.resources(OUT)
    with ((OUT / 'accounts.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(OUT / 'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        manifest = run(accounts, ledgers)
    with (OUT / 'manifest.json').open('x', encoding='utf-8') as stream:
        dn.write_row(stream, manifest)


if __name__ == '__main__':
    main()
