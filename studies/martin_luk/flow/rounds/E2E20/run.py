"""Replay the registered exit variants with the E2E19 causal entry engine."""

from dataclasses import replace
import gzip
from itertools import product
from pathlib import Path
from time import perf_counter

from studies.martin_luk.flow.rounds.E2E19 import run as e19
from studies.martin_luk.flow.rounds.E2E19.report import check_weak_exits
from studies.martin_luk.flow.rounds.E2E11.measure import key
from studies.martin_luk.flow.rounds.E2E5.signals import SALE_REASONS

from .measure import LEVELS, MEASUREMENT, OUT, WEAK, base, ea, references
from .preflight import PREFLIGHT, weak_exit

ACCOUNTS, LEDGERS = base.ACCOUNTS, base.LEDGERS
COMPARISONS = 'comparisons.jsonl'
MANIFEST = OUT/'manifest.json'


def case_key(arm, level, seed):
    return arm, 'full', level, seed, 'PF1', False


class Policy(base.prior.PriorPolicy):
    def __init__(self, context, flags, level, arm):
        super().__init__(context, flags, level)
        self.variant = arm

    def binding(self, simulate, panel, features):
        normal = base.prior.prior_manager(panel, features, None, self)

        def manage(position, d):
            if d != position.d0:
                return normal(position, d)
            j = position.j
            if weak_exit(self.variant, features.cloc[d, j], panel['close'][d, j], position.fill):
                return WEAK, 1.
            return None

        def run(market, *args, **kwargs):
            return simulate(dict(market, e2e1_manage=manage, e2e5_policy=self), *args, **kwargs)

        return run


def audit(ledger, panel, features, context, orders):
    fills = base.prior.audit_fills(ledger, panel, features, context, orders)
    check_weak_exits(ledger, panel, context)
    arm = ledger['arm']
    for trade in ledger['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        cloc, close = features.cloc[d, j], panel['close'][d, j]
        expected = weak_exit(arm, cloc, close, trade['fill'])
        assert (trade['why'] == WEAK) == expected or (expected and trade['why'] in ('end', 'margin_call'))
    prices = e19.audit_prices(ledger, panel, context)
    assert not prices['outside_bar'], prices['outside_bar']
    return dict(fills=fills, prices=prices)


def main():
    started = perf_counter()
    base.require_systemd_limits()
    assert not any((OUT/name).exists() for name in (ACCOUNTS, LEDGERS, COMPARISONS, MANIFEST.name))
    measurement, preflight = map(ea.reading, (MEASUREMENT, PREFLIGHT))
    assert ea.Q.sha(MEASUREMENT) == preflight['measurement']
    assert all(ea.Q.sha(p) == sha for p, sha in measurement['inputs'].items())
    seal = ea.reading(base.OUT/'manifest.json')
    files = (Path(__file__), Path(base.prior.__file__), Path(e19.__file__), MEASUREMENT, PREFLIGHT,
             *e19.INDEX_FILES.values())
    hashes = {**measurement['inputs'], **{str(p): ea.Q.sha(p) for p in files}}
    fingerprint = ea.Q.digest(hashes)
    context, stages, panel, features, flags, original = base.prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] == measurement['pins']
    assert {str(p): ea.Q.sha(p) for p in e19.INDEX_FILES.values()} == original['benchmarks']
    _, below = e19.market_inputs(context['days'])
    _, _, (orders, counts) = base.supply(context, stages, panel, features, original)
    logits = ea.Preferences(context).values[0]
    spans = e19.segment_days(context)
    simulate, run_case = base.prior.replay_functions()
    ea.SALE_REASONS |= SALE_REASONS | {WEAK}
    refs = references()
    variants = [arm for arm, gate in preflight['arms'].items() if gate['replay'] or not measurement['expand']]
    half_gate, rows = {}, {}

    with ((OUT/ACCOUNTS).open('x', encoding='utf-8') as account_stream,
          gzip.open(OUT/LEDGERS, 'xt', encoding='utf-8', compresslevel=3) as ledger_stream):
        def replay(arm, level, seed, mask):
            ref = refs[case_key(base.PRIOR, level, seed)]
            budget = e19.Gate('R-idx', context['days'], below)
            policy = Policy(context, flags, level, arm)
            case = dict(arm='E-a', fold='pooled', delayed=False, pool='full', leverage=level, seed=seed)
            row, ledger = run_case(context, panel, features, orders, counts, logits,
                                   policy.binding(simulate, panel, features), case, mask, fingerprint, gate=budget)
            assert ea.Q.digest(row['settings']) == ea.Q.digest(ref['settings'])
            assert row['mask_sha256'] == ref['mask_sha256'] == seal['masks'][str(seed)]
            ledger.update(arm=arm, sort='PF1', gate=list(budget.trace.values()))
            manifest = e19.Manifest.from_dict(row['manifest'])
            original_manifest = e19.Manifest.from_dict(ref['manifest'])
            row.update(arm=arm, sort='PF1', hard=e19.hard_lines(row),
                       manifest=replace(manifest, tool='E2E20', pool=original_manifest.pool,
                                        timing=original_manifest.timing).to_dict(),
                       policy=policy.audit(ledger, panel, context),
                       attribution=e19.attribution(ledger, row, panel, context, spans),
                       taste=e19.taste(ledger, features, context),
                       expectation=e19.closed_returns(ledger, spans, context),
                       exit_audit=audit(ledger, panel, features, context, orders))
            assert row['policy']['active_days'] == e19.states(ledger['curve'], level)
            rows[key(row)] = row
            for name in ('stops', 'competition', 'attempts', 'proof_attempts'):
                ledger.pop(name, None)
            ea.dn.write_row(account_stream, row)
            ea.dn.write_row(ledger_stream, ledger)
            print(f'{arm} {level} seed {seed}: {row["summary"]["v4"]:.2f}, '
                  f'half {row["summary"]["half"]} vs {ref["summary"]["half"]}, '
                  f'{base.pools.peak_rss():.1f} MiB', flush=True)

        mask = ea.mask_for(panel['close'].shape, 0)
        for arm in variants:
            checks = {}
            for level in LEVELS:
                replay(arm, level, 0, mask)
                candidate = rows[case_key(arm, level, 0)]['summary']['half']
                reference = refs[case_key(base.PRIOR, level, 0)]['summary']['half']
                checks[level] = dict(candidate=candidate, reference=reference)
            extended = measurement['expand'] and all(g['candidate'] >= g['reference'] for g in checks.values())
            half_gate[arm] = dict(checks=checks, expanded=extended)
            print(f'{arm} expansion: {extended}', flush=True)
        full = [arm for arm, decision in half_gate.items() if decision['expanded']]
        for seed in ea.SEEDS[1:] if full else ():
            mask = ea.mask_for(panel['close'].shape, seed)
            for arm, level in product(full, LEVELS):
                replay(arm, level, seed, mask)

    with (OUT/COMPARISONS).open('x', encoding='utf-8') as stream:
        for k, row in rows.items():
            for arm in (base.PRIOR, base.BASE):
                ref = case_key(arm, row['leverage'], row['seed'])
                ea.dn.write_row(stream, dict(candidate=k, reference=ref, metrics=e19.pair(row, refs[ref])))
    base.pools.DUMP(MANIFEST, dict(inputs=hashes, pins=context['pins'], half_gate=half_gate, count=len(rows),
                                  seconds=perf_counter()-started, peak_rss_mib=base.pools.peak_rss(),
                                  outputs={p: ea.Q.sha(OUT/p) for p in (ACCOUNTS, LEDGERS, COMPARISONS)}))


if __name__ == '__main__':
    main()
