"""Replay one same-symbol confirmation rule on the frozen N1 and U1 accounts."""
from collections import defaultdict
from dataclasses import replace
from functools import partial
import gzip
import inspect
import json
import linecache
import math
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.KN3 import run as kn3
from studies.martin_luk.flow.rounds.MS1.measure import mask_for
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, compare

from .diagnose import OUT, Q, ROOT, T15, YEARS, dn, ex1, frozen_context, kn1, kn2, ms2, probe_orders, read_inputs, verify

ARM = 'S05'
MULTIPLE = .5
DIAGNOSIS_SHA = '4ea3ce90e7ca86e58815877fff81c41dc5bf634937e279d4c4071e07ea6fef05'


def substitute(source, old, new):
    assert source.count(old) == 1, old
    return source.replace(old, new)


def candidate_engine(pinned_sha):
    """Use the KN2 pinned body and its risk sizing, with one opt-in admission path."""
    size = kn2.r05.entry_engine

    def size_candidate(arm):
        if arm != T15:
            return size(arm)
        lines, first = inspect.getsourcelines(system.simulate)
        source = '\n' * (first - 1) + ''.join(lines)
        source = substitute(source, '    def try_adds(q, d):', '    def try_adds(q, d, signal_multiple=None):')
        source = substitute(source, '            threshold = q.fill + multiple*(q.fill-q.stop0)',
            '            threshold = q.fill + (multiple if signal_multiple is None else signal_multiple)*(q.fill-q.stop0)')
        anchor = "            if preopen and early:\n                if not opened:"
        admission = '''
            if had and not opened and side > 0 and not early and daily_proof and margin_pending is None:
                q = pos[j]
                R = q.fill - q.stop0
                if (q.side > 0 and q.d0 < d and q.sig_adds == 0 and not q.trail_pending
                        and q.add_pending is None and np.isfinite(o[d, j])
                        and (daily_close is None or daily_close[d])
                        and q.fill + {multiple!r} * R <= c[d, j] < q.fill + R
                        and not any(prior is q for prior, *_ in daily_proofs)):
                    previous = len(daily_proofs)
                    try_adds(q, d, signal_multiple={multiple!r})
                    if len(daily_proofs) > previous and track is not None:
                        track.setdefault('signal_proofs', []).append(dict(
                            code=str(px['codes'][j]), entry=str(dates[q.d0]), day=str(dates[d]),
                            kind=kind, rejection=attempt['reason']))
'''.format(multiple=MULTIPLE).lstrip('\n')
        source = substitute(source, anchor, admission + anchor)
        filename = f'{system.simulate.__code__.co_filename}:NX1'
        linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)
        namespace = {}
        exec(compile(source, filename, 'exec'), vars(system), namespace)
        with patch.object(system, 'simulate', namespace['simulate']):
            return size(arm)

    with patch.object(kn2.r05, 'entry_engine', size_candidate):
        return kn2.engines(pinned_sha)[T15]


def measured_engine(execute, planned):
    def run(*args, **kwargs):
        result = execute(*args, **kwargs)
        planned.extend(kwargs['track'].get('signal_proofs', ()))
        return result
    return run


def audit_proofs(planned):
    """Use EX5's independent audit with the preregistered threshold on tagged orders."""
    keys = {(row['code'], row['entry'], row['day']) for row in planned}
    assert len(keys) == len(planned) and all(row['rejection'] == 'same_code' for row in planned)
    original = kn2.accounts.verify_proofs
    source = substitute(inspect.getsource(original),
        '                assert close >= fill + multiple * width and close > selected',
        '                if (t["code"], t["entry"], day) in nx1_orders:\n'
        '                    assert stage == 0 and multiple == 1\n'
        '                    assert fill + nx1_multiple * width <= close < fill + width\n'
        '                else:\n'
        '                    assert close >= fill + multiple * width\n'
        '                assert close > selected')
    scope = dict(original.__globals__, nx1_orders=keys, nx1_multiple=MULTIPLE)
    exec(compile(source, __file__, 'exec'), scope)
    return scope['verify_proofs'], keys


def buy_dates(ledger, prices):
    """Count timely entry and add fills separately using the same half-log price."""
    legs = defaultdict(list)
    for s in prices:
        legs[s['code']].append((s['key'], s['start'], s['peak'],
                                math.sqrt(s['prev_close'] * s['peak_close'])))
    dates = {s['key']: dict(entry=[], add=[]) for s in prices}
    for trade in ledger['trades']:
        if trade['side'] < 0 or trade['code'] not in legs:
            continue
        for fill in trade['executions']:
            if fill['action'] not in ('entry', 'add'):
                continue
            for key, start, peak, limit in legs[trade['code']]:
                if start <= fill['time'] <= peak and fill['price'] <= limit:
                    dates[key][fill['action']].append(fill['time'])
    return dates


def measure(row, ledger, context, prices, planned):
    proof, keys = audit_proofs(planned)
    audit = kn3.proof_audit
    market_bar = audit.exits.bars

    def bars(x, j, d):
        values = market_bar(x, j, d)
        if values['close'] is not None:
            values['close'] = x['A']['close'][d, j]
        return values

    with patch.object(kn2.accounts, 'verify_proofs', proof), patch.object(audit.exits, 'bars', bars):
        metrics = verify.verify_account(dict(row, arm=T15), ledger, context, prices)
    actual = {(p['code'], p['entry'], p['proof_day']): p for p in ledger['proof_attempts']}
    assert all(key in actual for key in keys if key[2] < ms2.END)
    matches = [dict(p, next_open=actual[key]['day'], status=actual[key]['status'],
                    price=actual[key]['price']) for p in planned
               if (key := (p['code'], p['entry'], p['day'])) in actual]
    dates = buy_dates(ledger, prices)
    assert sum(bool(v['entry']) for v in dates.values()) == metrics['timely']
    metrics.update(max_holdings=row['max_holdings'], max_daily=row['max_daily'], dates=dates,
                   timely_add=sum(bool(v['add']) for v in dates.values()),
                   timely_buy=sum(bool(v['entry'] or v['add']) for v in dates.values()),
                   signal_proofs=matches, pending_at_end=len(planned) - len(matches))
    return metrics


def checked_pair(row, base, diagnostic):
    for k in ('pool', 'leverage', 'seed', 'mask_sha256', 'settings', 'proof_policy', 'exit_rule'):
        assert Q.digest(row[k]) == Q.digest(base[k]), k
    left = Manifest.from_dict(row['manifest']), row
    right = Manifest.from_dict(base['manifest']), base
    assert (Manifest.from_dict(row['manifest']).hindsight) == diagnostic
    results = {'total': compare(left, right, lambda r: r['score']['score'])}
    results.update({y: compare(left, right, lambda r: r['score']['annual'][y]['score']) for y in YEARS})
    assert all((c['delta'] is None) == diagnostic for c in results.values())
    return results


def stored_n1_dates(history, prices):
    found = {}
    with gzip.open(kn2.OUT / 'ledgers.jsonl.gz', 'rt') as stream:
        for ledger in map(json.loads, stream):
            levy = ledger['leverage']
            if ledger['arm'] != T15 or ledger['pool'] != 'N1':
                continue
            assert ledger['sha256'] == history[levy]['row']['ledger_sha256']
            assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256']
            found[levy] = buy_dates(ledger, prices)
    assert set(found) == set(history)
    return found


def source_info():
    p = OUT / 'diagnosis.json'
    assert Q.sha(p) == DIAGNOSIS_SHA
    diagnosis = ex1.read(p)
    for path, digest in diagnosis['input_sha256'].items():
        assert Q.sha(path) == digest, path
    seal = ex1.read(kn3.OUT / 'manifest-pooled.json')
    for path, digest in seal['sources'].items():
        assert Q.sha(path) == digest, path
    assert tuple(seal['period']) == (ms2.START, ms2.END) and tuple(seal['years']) == YEARS
    assert seal['masks'] == ex1.read(kn2.OUT / 'run_manifest.json')['mask_sha256']
    return diagnosis, seal


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    kn3.ex5.resources(OUT)
    diagnosis, seal = source_info()
    roster, _, prices = read_inputs()
    baseline = diagnosis['accounts']
    baseline_dates = stored_n1_dates(baseline, prices)
    path = kn1.OUT / 'watchlists.jsonl.gz'
    assert Q.sha(path) == seal['inputs'][str(path)]
    references = {row['seed']: row for row in kn1.jsonl(kn3.OUT / 'accounts-pooled.jsonl')
                  if row['arm'] == 'U1' and row['leverage'] == 'L2.8'}
    assert set(references) == set(dn.SEEDS)
    inputs = {str(p): Q.sha(p) for p in (ROOT / 'PREREG_CN.md', Path(__file__),
              OUT / 'diagnosis.json', kn3.OUT / 'manifest-pooled.json', kn3.OUT / 'accounts-pooled.jsonl',
              kn2.OUT / 'ledgers.jsonl.gz', path)}
    source = Q.digest(inputs)
    execute = candidate_engine(seal['pinned_engine'])
    unmodified = kn2.engines(seal['pinned_engine'])[T15]
    context, _ = frozen_context()
    Q.OUT = OUT
    config = ex1.read(ex1.OUT / 'results.json')
    assert context['pins'] == seal['pins'] == config['pins']
    full = kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2]
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(), full=full)
    members = kn1.open_lists(context, 'pooled', path)['K10']
    period = ms2.START, ms2.END

    def record(row, ledger, base, planned, stream, account):
        row['manifest'] = replace(Manifest.from_dict(row['manifest']), tool='NX1', code=source).to_dict()
        diagnostic = account == 'N1'
        metrics = measure(row, ledger, context, prices, planned)
        pairing = checked_pair(row, base, diagnostic)
        observed_rss = kn3.ex5.resources(OUT)
        assert observed_rss <= 700
        dn.write_row(stream, dict(ledger, arm=ARM, account=account, leverage=row['leverage'], seed=row['seed']))
        print(account, row['leverage'], row['seed'], f'{pairing["total"]["candidate"]:.6f}',
              len(metrics['signal_proofs']), f'{observed_rss:.1f} MiB', flush=True)
        return dict(row=dict(row, arm=ARM), metrics=metrics, comparisons=pairing)

    n1, u1 = {}, {}
    with gzip.open(OUT / 'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers:
        for lev, archived in baseline.items():
            planned, signals = [], defaultdict(set)
            engine = measured_engine(execute, planned)
            with patch.object(ex1, 'DK2Orders', probe_orders({}, {}, signals)):
                row, ledger = kn2.replay(book, T15, ('N1', lev, 0), None, source, engine, roster)
            result = record(row, ledger, archived['row'], planned, ledgers, 'N1')
            result['cases'] = ms2.diagnose(row, ledger, signals, prices, context, roster)
            result['baseline_dates'] = baseline_dates[lev]
            n1[lev] = result
            del row, ledger, signals

        u1_replay = partial(kn3.replay, book, 'U1', levy='L2.8', fingerprint=source,
                            period=period, years=YEARS, members=members)
        for seed in dn.SEEDS:
            mask = mask_for(context['A']['close'].shape, seed)
            assert kn2.ex10.mask_digest(mask) == seal['masks'][str(seed)]
            base = references[seed]
            if seed == 0:
                row, ledger = u1_replay(seed=seed, mask=mask, execute=unmodified)
                kn2.r05.check_c1(row, base)
                assert ledger['sha256'] == row['ledger_sha256']
                parity = checked_pair(row, base, False)
                assert parity['total']['delta'] == 0.
                del row, ledger
            planned = []
            row, ledger = u1_replay(seed=seed, mask=mask, execute=measured_engine(execute, planned))
            u1[seed] = record(row, ledger, base, planned, ledgers, 'U1')
            u1[seed]['baseline'] = {k: base[k] for k in ('summary', 'measures', 'mask_sha256', 'max_holdings',
                                                        'max_daily', 'ledger_sha256', 'manifest')}
            del row, ledger, mask

    with (OUT / 'results.json').open('x') as stream:
        dn.write_row(stream, dict(n1=n1, u1=u1, inputs=inputs, pins=context['pins'], parity=parity,
                                  engine=seal['pinned_engine'], fingerprint=source))


if __name__ == '__main__':
    main()
