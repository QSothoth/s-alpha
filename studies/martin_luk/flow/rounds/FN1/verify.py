"""Check FN1's published counts against its daily and signal CSVs."""

from collections import Counter, defaultdict
from contextlib import contextmanager
import csv
import gzip
import hashlib
from itertools import groupby
import json
from math import isclose
from pathlib import Path

OUT = Path('/root/replication-jobs/fn1')
HORIZONS = (5, 10, 20)


@contextmanager
def rows(name):
    with gzip.open(OUT/name, 'rt', newline='', encoding='utf-8') as stream:
        yield csv.DictReader(stream)


def day_key(row):
    return row['arm'], row['leverage'], row['seed'], row['day']


def cohort(row):
    return f'{row["arm"]} {row["leverage"]}'


def verify_signals(result):
    summary = defaultdict(Counter)
    returns = defaultdict(Counter)
    n_days = n_signals = 0
    with rows('daily.csv.gz') as daily, rows('signals.csv.gz') as signals:
        groups = iter(groupby(signals, day_key))
        waiting = next(groups, None)
        for day in daily:
            arm, level, seed, date = key = day_key(day)
            assert '2024-01-02' <= date <= '2025-12-31' and day['cutoff'] < date
            local = day.get('cutoff')
            if n_days % 502 == 0:
                assert local == '2023-12-29'
            else:
                assert local == previous
            previous = date
            valid = ('all', *[s for s in ('vacant', 'both_vacant') if day[s] == '1'])
            assert int(day['end_slots']) == int(day['start_slots']) - int(day['filled'])
            assert int(day['end_daily']) == int(day['daily_cap']) - int(day['filled'])
            assert (int(day['end_slots']) > 0) == (day['vacant'] == '1')
            assert (day['vacant'] == '1' and int(day['end_daily']) > 0) == (day['both_vacant'] == '1')
            counted = Counter()
            pf1 = Counter()
            for scope in valid:
                summary[cohort(day), scope]['days'] += 1
            if waiting is not None and waiting[0] == key:
                for row in waiting[1]:
                    reason = row['reason']
                    counted[reason] += 1
                    pf1[reason] += int(row['pf1'])
                    tail = 501 - n_days % 502
                    assert not row['early'] or row['public']
                    for scope in valid:
                        summary[cohort(day), scope][reason] += 1
                        summary[cohort(day), scope]['public', reason] += bool(row['public'])
                    for side in ('close', 'open'):
                        for horizon in HORIZONS:
                            value = row[f'{side}_r{horizon}']
                            assert horizon <= tail or not value
                            if value:
                                counter = returns[cohort(day), reason, side, horizon]
                                counter['n'] += 1
                                counter['sum'] += float(value)
                        assert tail >= 20 or not row[f'{side}_reach1r']
                waiting = next(groups, None)
            assert sum(counted.values()) == int(day['signals'])
            assert sum(pf1.values()) == int(day['pf1_signals']) and pf1['filled'] == int(day['pf1_filled'])
            for reason in result[cohort(day)]['scopes']['all']['counts']:
                assert counted[reason] == int(day[reason])
            n_days += 1
            n_signals += sum(counted.values())
        assert waiting is None
    assert n_days == 44*502 and n_signals == 44*12996
    for (key, scope), values in summary.items():
        expected = result[key]['scopes'][scope]
        assert expected['days'] == values['days']
        assert all(n == values[reason] for reason, n in expected['counts'].items())
        assert all(n == values['public', reason] for reason, n in expected['public'].items())
    for (key, reason, side, horizon), values in returns.items():
        expected = result[key]['scopes']['all']['returns'][reason][side][f'r{horizon}']
        assert values['n'] == expected['n']
        assert isclose(values['sum']/values['n'], expected['mean'], rel_tol=1e-10, abs_tol=1e-12)
    return n_days, n_signals


def verify_gate(result):
    counted = defaultdict(Counter)
    with rows('gate.csv.gz') as gate:
        for row in gate:
            key = cohort(row), int(row['seed']), row['scenario']
            for prefix in ('', 'vacant_') if row['vacant'] == '1' else ('',):
                counted[key][prefix+'n'] += 1
                counted[key][prefix+'outside'] += not row['public']
    for key, group in result.items():
        for account in group['accounts']:
            for name, details in account['potential'].items():
                found = counted[key, account['seed'], name]
                assert details['n'] == found['n'] and details['vacant'] == found['vacant_n']
                assert all(details[k] == found[k] for k in ('outside', 'vacant_outside'))
    return sum(v['n'] for v in counted.values())


def main():
    result = json.loads((OUT/'measurement.json').read_text())
    assert result['account_count'] == 44 and result['days'][-1] == '2025-12-31'
    for name, digest in result['outputs'].items():
        with (OUT/name).open('rb') as data:
            assert hashlib.file_digest(data, 'sha256').hexdigest() == digest
    days, signals = verify_signals(result['cohorts'])
    candidates = verify_gate(result['cohorts'])
    print(json.dumps(dict(accounts=44, days=days, signals=signals, single_gate_candidates=candidates,
                          last_market_day=result['days'][-1])))


if __name__ == '__main__':
    main()
