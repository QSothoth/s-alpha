"""Evaluate the single preregistered prior-close condition on frozen C1."""
from collections import Counter, defaultdict
import gzip
from pathlib import Path
from statistics import fmean, stdev

import numpy as np

from .accounts import Accounts, Q, compare, dn, ex5
from .diagnose import annual_entries, is_retry, passed
from .preference import json_file, open_panel
from .signals import OUT, Measurements, pf0

ROOT = Path(__file__).resolve().parent
LEVELS = ('L2.8', 'L1')


class Permission:
    def __init__(self, context, benchmarks, rule, scope):
        self.a = context['A']
        self.ci = context['ci']
        self.measurements = Measurements(context['days'], benchmarks)
        self.field = rule['feature']
        self.direction = rule['direction']
        self.cut = rule['cut']
        self.scope = scope
        self.stocks = {}
        self.sectors = {}

    def __call__(self, prior, code, kind):
        if self.scope == 'retry' and not is_retry(kind):
            return True
        feature = self.field
        if feature in self.measurements.market:
            value = self.measurements.market[feature][prior]
        elif feature == 'etf_stage':
            key = (prior, code)
            if key not in self.sectors:
                j = self.ci[code]
                value, _ = self.measurements.sector(self.a['close'][:, j:j+1], prior)
                self.sectors[key] = value[0]
            value = self.sectors[key]
        else:
            if code not in self.stocks:
                j = self.ci[code]
                self.stocks[code] = self.measurements.stock(
                    *(self.a[k][:, j] for k in ('close', 'high', 'low')))[feature]
            value = self.stocks[code][prior]
        return passed(float(value) if np.isfinite(value) else None, self.direction, self.cut)


def collect(summary, runs, ledgers):
    diagnosis_sha = Q.sha(OUT/'diagnosis.json')
    rule = json_file(ROOT/'rule.json')
    assert rule['diagnosis_sha256'] == diagnosis_sha
    assert diagnosis_sha in (ROOT/'PREREG_CN.md').read_text()
    names = ('accounts.py', 'diagnose.py', 'preference.py', 'signals.py', 'run.py',
             'test_timing.py', 'rule.json', 'PREREG_CN.md')
    sources = {str((ROOT/name).relative_to(Path.cwd())): Q.sha(ROOT/name) for name in names}
    prior = json_file(OUT.parent/'ex6/baseline.json')
    assert all(Q.sha(path) == digest for path, digest in prior['sources'].items())
    sources.update(prior['sources'])
    source = Q.digest(sources)
    _, snap = pf0.r029_diagnose.inputs()
    _, benchmarks, _ = open_panel(snap)
    accounts = Accounts()
    assert accounts.context['pins'] == prior['pins']
    scopes = {'C1': None, **rule['arms']}
    rows = {}

    def write(arm, pool, lev, seed=0, mask=None):
        context = accounts.local if pool == 'L0' else accounts.context
        scope = scopes[arm]
        allows = Permission(context, benchmarks, rule, scope) if scope else None
        row, ledger = accounts.play(arm, pool, lev, source, allows=allows, seed=seed, mask=mask)
        rows[arm, pool, lev, seed] = row
        row['comparison'] = compare(row, rows['C1', pool, lev, seed])
        if seed == 0:
            row['outside'], entries = annual_entries(context, row, ledger)
            row['long_entries'] = {year: dict(Counter('inside' if e['in_leg'] else 'outside'
                for e in entries if e['day'].startswith(year))) for year in ('2024', '2025')}
            by_code = defaultdict(list)
            for t in ledger['trades']:
                if t['side'] > 0:
                    by_code[t['code']].append(t)
                    if allows is not None:
                        assert allows(context['di'][t['entry']] - 1, t['code'], t['kind'])
            timely = Counter()
            for leg in context['snap']['legs']:
                code = leg['code']
                col = context['A']['close'][:, context['ci'][code]]
                limit = np.sqrt(float(col[leg['first']-1]) * float(col[leg['peak']]))
                timely[leg['first_date'][:4]] += any(
                    leg['first_date'] <= t['entry'] <= leg['peak_date'] and t['fill'] <= limit
                    for t in by_code[code])
            row['timely_fills'] = dict(timely)
            assert all(context['di'][e['day']] - context['di'][e['cutoff']] == 1
                       for e in ledger['stage_blocks'])
        assert row['max_daily'] <= 6 and row['max_holdings'] <= 15
        dn.write_row(runs, row)
        dn.write_row(ledgers, ledger)
        return row

    for pool in ('L0', 'full'):
        for lev in LEVELS:
            for arm in scopes:
                write(arm, pool, lev)
    pairs, choices = {}, {}
    for lev in LEVELS:
        choice = max(rule['arms'], key=lambda arm: rows[arm, 'L0', lev, 0]['comparison']['candidate'])
        nominal = rows[choice, 'L0', lev, 0]['comparison']
        expanded = {}
        for arm in rule['arms']:
            comparison = rows[arm, 'L0', lev, 0]['comparison']
            if comparison['candidate'] >= comparison['reference'] + 3.:
                expanded[arm] = {0: comparison}
        choices[lev] = dict(arm=choice, comparison=nominal, expanded=list(expanded))
        if not expanded:
            continue
        columns, original = zip(*[(j, accounts.context['ci'][str(code)])
            for j, code in enumerate(accounts.local['A']['codes'])
            if str(code) in accounts.context['ci']], strict=True)
        for seed in dn.SEEDS[1:]:
            raw = np.random.default_rng(1000+seed).random(accounts.context['A']['close'].shape) < .02
            mask = np.zeros(accounts.local['A']['close'].shape, bool)
            mask[:, columns] = raw[:, original]
            del raw
            write('C1', 'L0', lev, seed, mask)
            for arm, comparisons in expanded.items():
                comparisons[seed] = write(arm, 'L0', lev, seed, mask)['comparison']
        pairs[lev] = {}
        for arm, comparisons in expanded.items():
            gaps = [c['candidate'] - c['reference'] for c in comparisons.values()]
            pairs[lev][arm] = dict(pairs=comparisons, mean=fmean(gaps), se=stdev(gaps)/len(gaps)**.5)
    dn.write_row(summary, dict(choices=choices, pairs=pairs, rule=rule, count=len(rows),
        sources=sources, pins=accounts.context['pins'], fingerprint=source,
        diagnosis_sha256=diagnosis_sha, rss_mib=ex5.resources(OUT)))


if __name__ == '__main__':
    ex5.resources(OUT)
    with ((OUT/'results.json').open('x') as summary, (OUT/'runs.jsonl').open('x') as runs,
          gzip.open(OUT/'ledgers.jsonl.gz', 'xt', compresslevel=3) as ledgers):
        collect(summary, runs, ledgers)
