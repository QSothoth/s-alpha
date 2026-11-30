"""Replay the one preregistered KN4 long-entry gate."""
from dataclasses import replace
import gzip
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.EX7.signals import admission_filter
from studies.martin_luk.flow.rounds.MS1.measure import mask_for
from studies.trader_replication.contract import Manifest

from .diagnose import ARMS, OUT, Q, ROOT, ex1, frozen_context, key, kn1, kn3

CANDIDATE = 'G1'


def gated_orders(members, stages, rule, blocked):
    base = kn3.watch_orders('U1', members)

    class StageOrders(base):
        def __init__(self, gate, *args, **kwargs):
            super().__init__(gate, *args, **kwargs)
            self.filtered = admission_filter(super().close, gate.A, self.allows, blocked)

        def allows(self, previous, code, kind):
            d, j = previous + 1, self.gate.ci[code]
            return not (stages.market[previous] == rule['market'] and self.dk2_hits[d, j] == 15
                        and j in self.preference and stages.stock(j)[0][previous] == rule['stock'])

        def close(self, d, orders, positions, trades):
            return self.filtered(d, orders, positions, trades)

    return StageOrders


def run(fold, accounts, ledgers):
    rule_path = ROOT / 'rule.json'
    rule = ex1.read(rule_path)
    assert rule['source'] == 'both'
    diagnosis_path = OUT / 'diagnosis.json'
    assert Q.sha(diagnosis_path) == rule['diagnosis_sha256']
    path = kn1.OUT / 'watchlists.jsonl.gz'
    config_path = ex1.OUT / 'results.json'
    prices_path = OUT.parent / 'orc1/results.json'
    reference_path = kn3.OUT / f'accounts-{fold}.jsonl'
    old_seal_path = kn3.OUT / f'manifest-{fold}.json'
    seal = ex1.read(old_seal_path)
    assert Q.sha(path) == seal['inputs'][str(path)]
    assert all(Q.sha(p) == expected for p, expected in seal['sources'].items())
    history = {key(row): row for row in kn1.jsonl(reference_path) if row['arm'] in ARMS}
    expected = {(arm, lev, seed) for arm in ARMS for lev in kn1.LEVELS for seed in kn3.dn.SEEDS}
    assert history.keys() == expected
    inputs = {str(p): Q.sha(p) for p in (path, config_path, prices_path, reference_path, old_seal_path,
                                        diagnosis_path, OUT / f'entries-{fold}.csv',
                                        OUT.parent / 'dk2/results.json', OUT.parent / 'pf0/separability.json',
                                        kn1.H.CACHE / 'manifest.json')}
    local_paths = (Path(__file__), ROOT / 'diagnose.py', ROOT / 'groups.py', ROOT / 'PREREG_CN.md', rule_path,
                   Path(admission_filter.__code__.co_filename), Path(mask_for.__code__.co_filename))
    sources = dict(seal['sources'], **{str(p.relative_to(Path.cwd())): Q.sha(p) for p in local_paths})
    fingerprint = Q.digest(dict(inputs=inputs, sources=sources))
    execute = kn3.kn2.engines(seal['pinned_engine'])['T15n']
    context, stages = frozen_context()
    config = ex1.read(config_path)
    assert seal['pins'] == context['pins'] == config['pins']
    full = kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2]
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(), full=full)
    prices = ex1.read(prices_path)
    assert prices['cutoff'] == '2025-12-31'
    prices = prices['prices']
    period, years = tuple(seal['period']), tuple(seal['years'])
    members = kn1.open_lists(context, fold, path)['K10']
    shape = context['A']['close'].shape
    assert shape == (752, 3433)
    for seed in kn3.dn.SEEDS:
        mask = mask_for(shape, seed)
        digest = kn3.ex10.mask_digest(mask)
        assert digest == seal['masks'][str(seed)]
        for lev in kn1.LEVELS:
            blocked = []
            adapter = gated_orders(members, stages, rule, blocked)
            with patch.object(kn3, 'watch_orders', lambda *_: adapter):
                row, ledger = kn3.replay(book, CANDIDATE, seed, mask, lev, fingerprint, period, years, members, execute)
            manifest = Manifest.from_dict(row['manifest'])
            row['manifest'] = replace(manifest, tool='KN4').to_dict()
            row['measures'] = kn3.verify(row, ledger, book, years, mask, members, prices)
            row.update(fold=fold, summary=kn1.summarize(row))
            row['pairs'] = {}
            for base in ARMS:
                reference = history[base, lev, seed]
                row['pairs'][base] = kn3.comparison(row, reference)
            di, ci = context['di'], context['ci']
            d_and_j = [(di[entry['day']], ci[entry['code']]) for entry in blocked]
            assert all(context['days'][d - 1] == entry['cutoff'] for entry, (d, _) in zip(blocked, d_and_j, strict=True))
            blocked_days = {(entry['day'], entry['code']) for entry in blocked}
            assert all((t['entry'], t['code']) not in blocked_days for t in ledger['trades'] if t['side'] > 0)
            assert all(full[1][d, j] == 15 and context['codes'][j] in members[d]
                       and stages.market[d - 1] == rule['market'] and stages.stock(j)[0][d - 1] == rule['stock']
                       and (mask is None or not mask[d, j]) for d, j in d_and_j)
            row['blocked_intents'] = len(blocked)
            ledger.update(arm=CANDIDATE, leverage=lev, seed=seed, blocked=blocked)
            row['blocked_sha256'] = Q.digest(blocked)
            kn3.dn.write_row(accounts, row)
            kn3.dn.write_row(ledgers, ledger)
            print(f'{fold} {lev} seed {seed:2d} v4 {row["summary"]["v4"]:.4f} '
                  f'blocked {len(blocked)} RSS {kn3.ex5.resources(OUT):.1f} MiB', flush=True)
    return dict(fold=fold, years=years, period=period, masks=seal['masks'], pins=seal['pins'],
                inputs=inputs, sources=sources, fingerprint=fingerprint, pinned_engine=seal['pinned_engine'],
                count=len(kn1.LEVELS) * len(kn3.dn.SEEDS), rss_mib=kn3.ex5.resources(OUT))


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    fold, = sys.argv[1:]
    assert fold in kn3.FOLDS
    kn3.ex5.resources(OUT)
    with ((OUT / f'accounts-{fold}.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(OUT / f'ledgers-{fold}.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        metadata = run(fold, accounts, ledgers)
    with (OUT / f'manifest-{fold}.json').open('x', encoding='utf-8') as stream:
        kn3.dn.write_row(stream, metadata)


if __name__ == '__main__':
    main()
