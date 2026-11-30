"""Pair the frozen models by seed and run the AUD7 protection reference."""
from collections import defaultdict
import gzip
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.CP1.run import check_period
from studies.martin_luk.flow.rounds.KF1 import run as kf
from studies.martin_luk.flow.rounds.SL2 import replay as sl2

from .fit import BASE, FA, MODELS, SA, SCORES
from .runtime import OUT, PREREG, ROOT, WORK, require_limits

pfh, qo, vr, ea = sl2.pfh, sl2.qo, sl2.vr, sl2.ea
LEVELS, FAST, SEEDS = sl2.LEVELS, sl2.FAST, sl2.sl1.SEEDS
ARMS = (*MODELS, FA)
METRICS = {**sl2.LEVEL_METRICS, 'holding': vr.METRICS['holding']}
EXPECTED = set(product(ARMS, LEVELS, SEEDS))
AUD7 = 'AUD7'
OUTPUTS = ('accounts.jsonl', 'ledgers.jsonl.gz', 'pairs.jsonl')


def key(row):
    return row['model'], row['leverage'], row['seed']


def execution(model):
    return 'C-uw' if model == FA else 'C-50'


def validate(row, tape):
    check_period(tape)
    assert tuple(row['manifest']['period']) == ea.PERIOD and row['timing']['unknown'] == 0
    assert ea.Q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']
    assert all(d['cutoff'] < d['day'] for d in tape['gate'])


def paired(row, ref):
    assert (row['leverage'], row['seed'], row['path']) == (ref['leverage'], ref['seed'], ref['path'])
    assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
    assert row['mask_sha256'] == ref['mask_sha256']
    sl2.sl1.checked_settings(dict(row), ref, row['model'], 'pooled', row['seed'])
    metrics = vr.e21.compare_rows(row, ref, METRICS)
    assert all(m['kind'] == 'diagnostic' and m['delta'] is None
               and len(m['reasons']) == 2 and all('hindsight' in reason for reason in m['reasons'])
               for m in metrics.values())
    return dict(model=row['model'], reference=ref['model'], leverage=row['leverage'],
                seed=row['seed'], path=row['path'], metrics=metrics)


def main():
    require_limits()
    refs, seal = sl2.sl1.read_frozen()
    fit = ea.reading(OUT / 'fit.json')
    with patch.multiple(sl2.sl1_fit, OUT=OUT, WORK=WORK, PREREG=PREREG, require_limits=require_limits):
        context, stages, panel, features, flags, original, below = sl2.sl1_fit.prepared()
    assert fit['pins'] == context['pins'] == seal['pins'] == original['pins']
    assert fit['ledger_sha'] == context['ledger_sha'] and tuple(fit['period']) == ea.PERIOD
    _, _, (book, counts) = vr.base.supply(context, stages, panel, features, original)
    legs = context['snap']['legs']
    assert len(legs) == 28
    scores = {a: np.load(SCORES / f'{a}.npy', mmap_mode='r', allow_pickle=False) for a in MODELS}
    assert all(grid.shape == panel['close'].shape for grid in scores.values())
    scores[FA] = scores[SA]
    cuts = {a: fit['arms'][a]['cut'] for a in MODELS}
    cuts[FA] = cuts[SA]
    archived = ea.Preferences(context)
    for d in book:
        np.testing.assert_array_equal(scores[BASE][d], archived.values[0, d])
    del archived
    preflight = {a: pfh.upstream(scores[a], cuts[a], book, legs, context, panel, book) for a in MODELS}
    assert all(sum(bool(c['top4']) for c in val['cases'].values()) == 18 for val in preflight.values())
    print('Static preflight: 18/28 timely top-four segments for both score grids.', flush=True)

    archives = {
        'sl1': ('accounts-pooled.jsonl', 'ledgers-pooled.jsonl.gz', set(product(MODELS, LEVELS, FAST))),
        'sl2': ('accounts-pooled.jsonl', 'ledgers-pooled.jsonl.gz', set(product((FA,), LEVELS, FAST))),
        'qo1': ('accounts.jsonl', 'ledgers.jsonl.gz', {(BASE, 'L2.8', s) for s in SEEDS if s not in FAST}),
    }
    sources = [PREREG, ROOT/'run.sh', ROOT/'fit.py', ROOT/'runtime.py', Path(__file__), OUT/'fit.json',
               qo.OUT/'manifest.json', kf.OUT/'manifest.json',
               OUT.with_name('sl1')/'fit-pooled.json', OUT.with_name('sl2')/'fit-pooled.json']
    sources += [Path(m.__file__) for m in (pfh, qo, vr, ea, qo.e19, qo.prior, vr.e20, vr.e21, kf, sl2, sl2.kf, sl2.sl1_fit)]
    sources += [OUT.with_name(job)/name for job, (account, ledger, _) in archives.items() for name in (account, ledger)]
    hashes = {str(p): ea.Q.sha(p) for p in sources}
    assert hashes[str(qo.OUT/vr.LEDGERS)] == seal['outputs'][vr.LEDGERS]
    fingerprint = ea.Q.digest([hashes, fit['pins'], fit['index_hashes']])
    ea.SALE_REASONS |= vr.e21.SALE_REASONS | {vr.e20.WEAK}
    normal = qo.replay_engine()
    proof, providers = sl2.fa_engine()
    proof_prices = qo.adapt(qo.e19.audit_prices, [
        ("assert event['time'] == ea.PERIOD[1]", "assert event['time'] == ledger['curve']['days'][-1]"),
        ('assert d < di[event[\'proof_day\']] < k', 'assert d <= di[event[\'proof_day\']] == k - 1'),
    ])
    stress = {a: sl2.kf.replay_engine(a, {}, True) for a in (kf.BASE, 'F-a')}
    spans = qo.e19.segment_days(context)
    session_days = [context['days'][d] for d in book]
    kf_seal = ea.reading(kf.OUT/'manifest.json')
    assert ea.Q.sha(kf.OUT/vr.ACCOUNTS) == kf_seal['outputs'][vr.ACCOUNTS]
    kf_reference = next(r for r in ea.read_rows(kf.OUT/vr.ACCOUNTS)
                        if (r['variant'], r['sort'], r['path'], r['leverage']) ==
                        (kf.BASE, BASE, vr.STRESS, 'L2.8'))

    rows = {vr.MAIN: {}, AUD7: {}}
    tails = defaultdict(lambda: defaultdict(list))
    with TemporaryDirectory(dir=OUT) as temp:
        folder = Path(temp)
        accounts, ledgers, pairs = (folder / name for name in OUTPUTS)
        with (accounts.open('w', encoding='utf-8') as ac,
              gzip.open(ledgers, 'wt', encoding='utf-8', compresslevel=3) as ld,
              pairs.open('w', encoding='utf-8') as pr):
            def record(row, tape, model, path, origin):
                row.update(model=model, path=path, origin=origin, execution=execution(model))
                tape.update(model=model, path=path)
                validate(row, tape)
                seed, level = row['seed'], row['leverage']
                ref = refs[level, seed]
                sl2.sl1.checked_settings(dict(row), ref, model, 'pooled', seed)
                assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
                assert row['mask_sha256'] == ref['mask_sha256'] == original['masks'][str(seed)]
                assert tape['curve']['days'] == session_days
                assert all(context['di'][g['cutoff']] + 1 == context['di'][g['day']] for g in tape['gate'])
                assert key(row) not in rows[path]
                if path == vr.MAIN:
                    if model == BASE and level == 'L2.8':
                        assert row['ledger_sha256'] == ref['ledger_sha256']
                    assert not (proof_prices if model == FA else pfh.audit_prices)(tape, panel, context)['outside_bar']
                    groups = kf.tail_losses(tape, panel, context, row['settings']['buy_cost'],
                                            row['settings']['sell_cost'])
                    for name, values in groups.items():
                        tails[f'{model}/{level}'][name].extend(values)
                assert tape['leverage'] == level and tape['seed'] == seed
                row.update(taste=qo.e19.taste(tape, features, context),
                           segments=sl2.cases(tape, legs, context['days'], context['di']))
                rows[path][key(row)] = row
                ea.dn.write_row(ac, row)
                ea.dn.write_row(ld, tape)

            def archive_key(data):
                return data.get('model', BASE), data['leverage'], data['seed']

            for job, (account, ledger, expected) in archives.items():
                directory = OUT.with_name(job)
                previous = {archive_key(r): r for r in ea.read_rows(directory/account)
                            if archive_key(r) in expected}
                assert previous.keys() == expected
                for tape in ea.read_rows(directory/ledger):
                    ident = archive_key(tape)
                    if ident in expected:
                        row = previous.pop(ident)
                        assert job == 'qo1' or row['execution'] == execution(ident[0])
                        record(row, tape, ident[0], vr.MAIN, job)
                assert not previous
            assert len(rows[vr.MAIN]) == 26
            fa_keys = ('weak_added', 'weak_avoided', 'entry_proof_add')
            for level in LEVELS:
                effects = rows[vr.MAIN][FA, level, 0]['fa']
                assert all(effects[k] > 0 for k in fa_keys), effects
                print('F-a activation', level, effects, flush=True)

            policy_type = vr.e20.Policy
            policies = []

            def track_policy(*args):
                policy = policy_type(*args)
                policies.append(policy)
                return policy

            for seed in SEEDS:
                mask = ea.mask_for(panel['close'].shape, seed)
                assert ea.mask_digest(mask) == original['masks'][str(seed)]
                for level, model in product(LEVELS, ARMS):
                    ref = refs[level, seed]
                    logits = scores[model]
                    if seed == 0:
                        variant = 'F-a' if model == FA else kf.BASE
                        args = context, panel, features, flags, {variant: book}, {variant: counts}, {BASE: logits}, below, spans
                        with patch.object(kf, 'weak_variant', return_value=execution(model)):
                            row, tape = kf.replay(ref, variant, BASE, vr.STRESS, stress[variant], args, mask, fingerprint)
                        assert row['kf1_audit']['entry_stops'] > 0
                        if model == BASE and level == 'L2.8':
                            assert row['ledger_sha256'] == kf_reference['ledger_sha256']
                        record(row, tape, model, AUD7, 'SL3')
                    if (model, level, seed) in rows[vr.MAIN]:
                        continue
                    fa = model == FA
                    with (patch.multiple(pfh, SEED=seed, EXECUTION=execution(model),
                                         audit_prices=proof_prices if fa else pfh.audit_prices),
                          patch.object(vr.e20, 'Policy', track_policy)):
                        row, tape = pfh.replay(proof if fa else normal, ref, 'pooled', level,
                                               context, panel, features, flags, book, counts, logits, mask, below,
                                               fingerprint)
                    active_days = policies.pop().active_days
                    if fa:
                        row['fa'] = sl2.fa_counts(row, tape, providers.pop(), active_days, panel, features, context)
                    record(row, tape, model, vr.MAIN, 'SL3')
                print(f'Seed {seed}: {len(rows[vr.MAIN])} main accounts, RSS {pfh.rss():.1f} MiB.', flush=True)

            assert rows[vr.MAIN].keys() == EXPECTED
            assert rows[AUD7].keys() == set(product(ARMS, LEVELS, (0,)))
            for path, group in rows.items():
                for (model, level, seed), row in group.items():
                    if model != BASE:
                        ea.dn.write_row(pr, paired(row, group[BASE, level, seed]))

        for name in OUTPUTS:
            (folder/name).replace(OUT/name)

    payload = dict(accounts=len(rows[vr.MAIN]), aud7=len(rows[AUD7]), hashes=hashes, fingerprint=fingerprint,
                   period=ea.PERIOD, preflight=preflight, rss_mib=pfh.rss(),
                   outputs={name: ea.Q.sha(OUT/name) for name in OUTPUTS},
                   tails={arm: {name: kf.percentile(values) for name, values in group.items()}
                          for arm, group in tails.items()})
    with (OUT/'replay.json').open('x', encoding='utf-8') as stream:
        ea.dn.write_row(stream, payload)


if __name__ == '__main__':
    main()
