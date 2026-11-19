"""Replay the four TS1 accounts sequentially on the sealed KN4 inputs."""

import argparse
from dataclasses import replace
import gzip
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.LK2 import run as lk2
from studies.trader_replication.contract import Manifest, compare

from .audit import order_audit, proof_audit
from .engine import ARMS, NARROW, engine

ROOT = Path(__file__).resolve().parent
OUT = lk2.OUT.with_name('ts1')
Q, ex1, kn1, kn2, kn3, kn4 = lk2.Q, lk2.ex1, lk2.kn1, lk2.kn2, lk2.kn3, lk2.kn4
PERIOD, YEARS, POOLS = lk2.PERIOD, lk2.YEARS, lk2.POOLS
LEVELS, SEEDS = kn1.LEVELS, tuple(lk2.dn.SEEDS)


def replay(book, arm, pool, lev, seed, mask, source, simulate, members, stages, rule, roster):
    captured = []
    evaluator = ex1.dn.evaluator
    original_px = evaluator.P3.px

    def execute(panel, ema, rules, entries, start, end, **kwargs):
        result = simulate(dict(panel, ts1_arm=arm), ema, rules, entries, start, end, **kwargs)
        days, codes = panel['dates'], panel['codes']
        for (j, d), trial in kwargs['track']['ts1_trials'].items():
            signals = {field: str(days[index]) if index is not None else None
                       for field in ('proof', 'progress', 'narrow', 'timeout')
                       for index in (getattr(trial, field),)}
            captured.append(dict(code=str(codes[j]), entry=str(days[d]), adr=trial.adr, low=trial.low, **signals))
        return result

    with patch.object(evaluator.P3, 'px', lambda A: dict(original_px(A), ts1_adr=A['adr'])):
        row, ledger = lk2.replay(book, 'G1', pool, lev, seed, mask, source,
                                  execute, members, stages, rule, roster)
    row.update(arm=arm, manifest=replace(Manifest.from_dict(row['manifest']), tool='TS1').to_dict())
    ledger.update(arm=arm, trials=captured)
    del ledger['slot_rejected'], ledger['stage_rejected']
    return row, ledger


def compare_rows(row, base):
    result = lk2.pair_metrics(row, base)
    pair = [(Manifest.from_dict(r['manifest']), r) for r in (row, base)]
    for name, score in (('loss', lambda r: r['ts1']['stats']['mean_loss']),
                        ('concurrent', lambda r: r['ts1']['concurrent'])):
        result[name] = compare(*pair, score)
    return result


def run(out, accounts, ledgers, preflight):
    seal_path = kn4.OUT / 'manifest-pooled.json'
    seal = ex1.read(seal_path)
    baseline_path = kn4.OUT / 'accounts-pooled.jsonl'
    lk2_path = lk2.OUT / 'accounts.jsonl'
    t5_path = OUT.parent / 'rt1-aborted/accounts.jsonl'
    roster_path = kn2.ms2.OUT / 'results.json'
    prices_path = OUT.parent / 'orc1/results.json'
    watch_path = kn1.OUT / 'watchlists.jsonl.gz'
    config_path = ex1.OUT / 'results.json'
    rule_path = kn4.ROOT / 'rule.json'
    assert (seal['fold'], tuple(seal['period']), tuple(seal['years'])) == ('pooled', PERIOD, YEARS)
    assert all(Q.sha(p) == digest for p, digest in seal['sources'].items())
    assert all(Q.sha(p) == seal['inputs'][str(p)] for p in (watch_path, prices_path, config_path))
    inputs = {str(p): Q.sha(p) for p in (baseline_path, lk2_path, t5_path, seal_path, prices_path, watch_path,
               config_path, rule_path, roster_path, kn2.OUT / 'runs.jsonl', ex1.OUT / 'runs.jsonl',
               OUT.parent / 'task-ts1-two-stage.md')}
    sources = dict(seal['sources'])
    sources.update({str(p.relative_to(Path.cwd())): Q.sha(p) for p in
                    (ROOT / 'run.py', ROOT / 'audit.py', ROOT / 'engine.py', ROOT / 'PREREG_CN.md',
                     Path(lk2.__file__))})
    fingerprint = Q.digest(dict(inputs=inputs, sources=sources))
    archived = {lk2.identity(row): row for row in kn1.jsonl(baseline_path) if row['arm'] == 'G1'}
    archived.update({lk2.identity(row): row for row in kn1.jsonl(lk2_path)
                     if row['arm'] == 'G1' and row['pool'] != 'full'})
    assert len(archived) == 26
    t5 = {(r['pool'], r['leverage'], r['seed']): r for r in kn1.jsonl(t5_path)
          if r['arm'] == 'T5' and r['pool'] in ('full', 'L0')}
    assert len(t5) == 8
    t5_parity = 0
    execute = engine(seal['pinned_engine'])
    context, stages = kn4.frozen_context()
    Q.OUT = out
    config = ex1.read(config_path)
    assert seal['pins'] == context['pins'] == config['pins']
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(),
                           l0_ref=kn2.accounts.ex3.seed_rows(ex1.OUT),
                           full=kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2])
    local = kn1.H.J.level_zero(context)
    local = dict(local, ci={str(c): j for j, c in enumerate(local['A']['codes'])})
    segment_data = ex1.read(prices_path)
    assert segment_data['cutoff'] == PERIOD[1]
    prices = segment_data['prices']
    assert len(prices) == len(context['snap']['legs']) == 28
    members = kn1.open_lists(context, 'pooled', watch_path)['K10']
    roster = ex1.read(roster_path)['rosters']['N1']
    assert roster == dict.fromkeys({s['code'] for s in prices}, PERIOD[0]) and len(roster) == 26
    roster_members = {d: {c: v for c, v in names.items() if c in roster} for d, names in members.items()}
    rule = ex1.read(rule_path)
    assert rule['source'] == 'both'
    shape = context['A']['close'].shape
    assert shape == (752, 3433) and str(context['days'][-1]) == PERIOD[-1]
    proof_owner = kn1.ex10b.accounts
    original_verify = proof_owner.verify_proofs
    modified_verify = proof_audit(original_verify)

    cases = baselines = 0
    for seed in (0,) if preflight else SEEDS:
        mask = kn4.mask_for(shape, seed)
        assert kn3.ex10.mask_digest(mask) == seal['masks'][str(seed)]
        for pool in POOLS if seed == 0 else ('full',):
            scoped = roster_members if pool == 'N1' else members
            data = local if pool == 'L0' else context
            for lev in LEVELS:
                baseline = None
                for arm in ARMS:
                    row, ledger = replay(book, arm, pool, lev, seed, mask, fingerprint, execute,
                                         scoped, stages, rule, roster)
                    with patch.object(proof_owner, 'verify_proofs',
                                      modified_verify if arm in NARROW else original_verify):
                        checked = (kn1.verify(row, ledger, local, YEARS, None, None, (), prices) if pool == 'L0'
                                   else kn3.verify(row, ledger, book, YEARS, mask, scoped, prices))
                    order_audit(ledger, row, data)
                    row['measures'] = checked
                    if arm == 'G1':
                        baseline = row
                        old = archived[lk2.identity(row)]
                        for field in ('ledger_sha256', 'score', 'capital', 'captures', 'periods'):
                            assert Q.digest(row[field]) == Q.digest(old[field]), (pool, lev, seed, field)
                        baselines += 1
                    else:
                        row['pair'] = compare_rows(row, baseline)
                        if arm == 'TS-c' and (old_t5 := t5.get((pool, lev, seed))):
                            assert row['ledger_sha256'] == old_t5['ledger_sha256']
                            t5_parity += 1
                        if pool == 'full':
                            row['ts1']['lost_g1_half'] = [
                                item['segment'] for item in row['ts1']['lost']
                                if (baseline['captures'][item['segment']]['capture'] or 0.) >= .5
                                and (row['captures'][item['segment']]['capture'] or 0.) < .5]
                    lk2.dn.write_row(ledgers, ledger)
                    lk2.dn.write_row(accounts, row)
                    accounts.flush()
                    cases += 1
                    rss = kn3.ex5.resources(out)
                    print(pool, lev, seed, arm, f'{rss:.1f} MiB', flush=True)
                    del row, ledger
    assert (cases, baselines) == ((24, 6) if preflight else (104, 26))
    assert t5_parity == (4 if preflight else 8)
    return dict(period=PERIOD, pins=seal['pins'], masks=seal['masks'], inputs=inputs, sources=sources,
                fingerprint=fingerprint, count=cases, baseline_parity=baselines, t5_parity=t5_parity, rss_mib=rss)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUT)
    parser.add_argument('--preflight', action='store_true')
    args = parser.parse_args()
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    out = args.output
    out.mkdir(exist_ok=True)
    kn3.ex5.resources(out)
    with ((out / 'accounts.jsonl').open('x', encoding='utf-8') as accounts,
          gzip.open(out / 'ledgers.jsonl.gz', 'xt', encoding='utf-8', compresslevel=3) as ledgers):
        manifest = run(out, accounts, ledgers, args.preflight)
    with (out / 'manifest.json').open('x', encoding='utf-8') as stream:
        lk2.dn.write_row(stream, manifest)


if __name__ == '__main__':
    main()
