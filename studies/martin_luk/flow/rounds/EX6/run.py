"""Evaluate the three preregistered first-proof targets against C1."""
from dataclasses import replace
import gzip
from pathlib import Path
import statistics
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX3 import review as stage_review
from studies.martin_luk.flow.rounds.EX5.review import verify_proofs
from studies.trader_replication.contract import Manifest, Timing

from .diagnose import account_days
from .replay import H, OUT, dk2, dn, ex1, ex2, ex3, ex5, replay

TARGETS = {'C1': .15, 'P20': .20, 'P25': .25, 'P30': .30}


def l0_summary(x, row, ledger, excluded):
    days, pnl, base = account_days(x, row, ledger, x['snap']['legs'])
    legs = [g for g in x['snap']['legs'] if g['first_date'].startswith('2025')]
    weights = {g['key']: sum(max(0., d['weights'].get(g['code'], 0.)) for day, d in days.items()
                            if g['first_date'] <= day <= g['peak_date']) for g in legs}
    concentration = stage_review.annual_concentration(ledger)
    concentration['2025']['without_largest'] /= base
    concentration['2025']['largest']['pnl'] /= base
    return dict(weight_days=sum(weights.values()), weights=weights, pnl=pnl, concentration=concentration,
                stages=stage_review.segment_review(ledger, row, x, excluded,
                                                   stage_review.nominal_days(ledger, x, 'L0')))


def collect(out, rows_out, ledgers_out):
    q = H.J.Q
    baseline = ex1.read(OUT/'baseline.json')
    upstream = ex1.read(ex1.OUT/'results.json')
    old_l0 = ex3.seed_rows(ex1.OUT)
    old_ex5 = ex3.seed_rows(ex5.OUT)
    frozen = ex1.frozen_rows()
    excluded = set(ex1.read(ex2.OUT/'review.json')['daily_cost'])
    root = Path(__file__).resolve().parent
    sources = dict(baseline['sources'])
    assert all(q.sha(path) == sha for path, sha in sources.items())
    for name in ('PREREG_CN.md', 'diagnose.py', 'run.py', 'test_targets.py'):
        path = root/name
        sources[str(path.relative_to(Path.cwd()))] = q.sha(path)
    source = q.digest(sources)
    diagnostic_hash = q.sha(OUT/'diagnosis.json')
    assert diagnostic_hash in (root/'PREREG_CN.md').read_text()
    x = dk2.open_selection()
    assert x['pins'] == baseline['pins'] == upstream['pins'] and x['snap']['end'] == '2025-12-31'
    theta = H.config(upstream['config'])
    local = H.J.level_zero(x)
    local = dict(local, ci={str(code): j for j, code in enumerate(local['A']['codes'])})
    archived = {}

    def write(arm, pool, leverage, seed=0, mask=None):
        policy = replace(ex5.A1, targets=(TARGETS[arm], .30))
        with patch.dict(ex5.PROOFS, C1=policy):
            if pool == 'L0':
                row, ledger = replay(x, theta, old_l0[ex2.OLD, 'L0', leverage],
                                     source, leverage, seed, mask)
            else:
                row, ledger = ex5.replay_with_rules(
                    lambda: ex1.play(x, theta, ex2.OLD, 2, seed, None, leverage, source,
                                     features, flags, frozen[seed, leverage]), 'C1')
                manifest = Manifest.from_dict(row['manifest'])
                paths = manifest.timing.paths or (manifest.timing,)
                if ex3.PROOF_PATH not in paths:
                    paths += (ex3.PROOF_PATH,)
                row['manifest'] = replace(manifest, code=source, tool='EX6', timing=Timing(paths=paths)).to_dict()
        row['arm'] = ledger['arm'] = arm
        row['scope'] = 'diagnostic'
        assert q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        context = local if pool == 'L0' else x
        row['verification'] = verify_proofs(ledger, row, context, row['proof_policy'])
        row['cash_error'], row['cash_attribution'] = accounting.cash_audit(ledger, row, context)
        accounting.score_audit(ledger, row, context)
        assert row['max_daily'] <= 6 and row['max_holdings'] <= 15
        if arm == 'C1' and seed == 0:
            reference = old_ex5['C1', pool, leverage]
            for name in ('ledger_sha256', 'score', 'captures', 'settings', 'capital'):
                assert q.digest(row[name]) == q.digest(reference[name]), (pool, leverage, name)
        if pool == 'L0':
            row['diagnosis_2025'] = l0_summary(context, row, ledger, excluded)
        if arm != 'C1':
            reference = archived['C1', pool, leverage, seed]
            if pool == 'L0':
                row['comparison'] = ex5.compare_diagnostic(row, reference)
            else:
                comparison = ex1.compare_row(row, reference)
                row['comparison'] = dict(comparison, kind='diagnostic', delta=None,
                    reasons=[*comparison['reasons'], 'EX6 full-pool side-effect check only'])
        archived[arm, pool, leverage, seed] = row
        dn.write_row(rows_out, row)
        dn.write_row(ledgers_out, ledger)
        print(arm, pool, leverage, seed, f'{row["score"]["score"]:.6f}',
              row.get('diagnosis_2025', {}).get('weight_days', ''), f'{ex5.resources(OUT):.1f} MiB', flush=True)

    for leverage in ex2.LEVERAGES:
        for arm in TARGETS:
            write(arm, 'L0', leverage)
    best = max(tuple(TARGETS)[1:], key=lambda arm: archived[arm, 'L0', 'L2.8', 0]['comparison']['candidate'])
    selected = archived[best, 'L0', 'L2.8', 0]
    baseline_row = archived['C1', 'L0', 'L2.8', 0]
    nominal = selected['comparison']
    expanded = nominal['candidate'] >= nominal['reference'] + 3
    more_weight = selected['diagnosis_2025']['weight_days'] > baseline_row['diagnosis_2025']['weight_days']
    pairs = {0: nominal} if expanded else {}
    if expanded:
        columns, original = zip(*[(i, x['ci'][str(code)]) for i, code in enumerate(local['A']['codes'])
                                   if str(code) in x['ci']], strict=True)
        for seed in dn.SEEDS[1:]:
            raw = np.random.default_rng(1000 + seed).random(x['A']['close'].shape) < .02
            mask = np.zeros(local['A']['close'].shape, dtype=bool)
            mask[:, columns] = raw[:, original]
            del raw
            for arm in ('C1', best):
                write(arm, 'L0', 'L2.8', seed, mask)
            pairs[seed] = archived[best, 'L0', 'L2.8', seed]['comparison']
    features, flags, _ = dk2.prepare(x, None, saved_bands=upstream['bands'])
    for leverage in ex2.LEVERAGES:
        for arm in TARGETS:
            write(arm, 'full', leverage)
    differences = [p['candidate'] - p['reference'] for p in pairs.values()]
    dn.write_row(out, dict(best=best, comparison=nominal, expanded=expanded, more_weight=more_weight,
                          pairs=pairs, paired_mean=statistics.fmean(differences) if differences else None,
                          paired_se=statistics.stdev(differences)/len(differences)**.5 if differences else None,
                          count=len(archived), pins=x['pins'], sources=sources, fingerprint=source,
                          baseline_sha=q.sha(OUT/'baseline.json'), diagnosis_sha=diagnostic_hash,
                          rss_mib=ex5.resources(OUT)))


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'results.json').open('x') as summary, (OUT/'runs.jsonl').open('x') as rows,
          gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        collect(summary, rows, ledgers)
