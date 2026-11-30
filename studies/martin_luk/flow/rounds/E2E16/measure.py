"""Measure frozen E8-c position days and screen changes without allocating an account."""

import argparse
import csv
import gzip
import json
import resource
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import isclose
from pathlib import Path
from statistics import fmean, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter

JOBS = Path('/root/replication-jobs')
LEVELS = ('L2.8', 'L1')
BASE = 'E8-c'
SLOTS = 15
REUP = 'daily_signal_open_retry'
EXIT_REASONS = {'signal_low', 'top_drawdown_ema9'}
AGES = ('1–3', '4–7', '8–15', '>15')


def records(path, reader):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8', newline='') as stream:
        yield from reader(stream)


def json_lines(stream):
    return map(json.loads, stream)


def accounts(root, round_name, filename, arms):
    for row in records(root / round_name / filename, json_lines):
        if (row['arm'] in arms and row['pool'] == 'full' and row['fold'] == 'pooled'
                and row['sort'] == 'PF1' and not row['delayed']):
            yield row


def account_key(row):
    return row['leverage'], int(row['seed'])


@dataclass(frozen=True)
class Segment:
    code: str
    first: int
    midpoint: int
    peak: int


@dataclass(frozen=True)
class Trade:
    code: str
    first: int
    exit: int
    reason: str
    pnl: float
    ret: float
    r: float
    kind: str

    @property
    def closed(self):
        return self.reason != 'end'

    @property
    def stop(self):
        return self.exit + int(not self.closed)

    @property
    def key(self):
        return self.code, self.first


def trade_from(row, dates):
    return Trade(row['code'], dates[row['entry']], dates[row['exit']], row['why'],
                 row['pnl'], row['ret_invested'], row['r'], row['kind'])


@dataclass
class Book:
    trades: dict
    holdings: list
    openings: list
    tight_gross: frozenset

    @classmethod
    def from_trades(cls, trades, sessions, gate=()):
        holdings, openings = [set() for _ in range(sessions)], [set() for _ in range(sessions)]
        by_key = {}
        for trade in trades:
            assert trade.key not in by_key
            by_key[trade.key] = trade
            openings[trade.first].add(trade.code)
            for day in range(trade.first, trade.stop):
                assert trade.code not in holdings[day]
                holdings[day].add(trade.code)
        assert max(map(len, holdings)) <= SLOTS
        tight_gross = frozenset(day for day, row in enumerate(gate)
                               if row['gross_close'] >= row['max_gross'] - .001)
        return cls(by_key, holdings, openings, tight_gross)


def segment_days(segments, count):
    public = [set() for _ in range(count)]
    for segment in segments.values():
        for day in range(segment.first, segment.peak + 1):
            public[day].add(segment.code)
    return public


@dataclass(frozen=True)
class PositionChange:
    code: str
    first: int
    stop: int
    kind: str = 'new'
    original: Trade | None = None


def measure_gate(book, segments, changes):
    """Summarize proposed closing-day intervals on a fixed book.

    Callers provide the rule's proposed intervals and any known original
    trade. Horizons are half-open indices into the book's trading calendar.
    Overlapping proposed stock-days count once within each change category.
    Results describe demand on the frozen book, with no order allocation.
    """
    public = segment_days(segments, len(book.holdings))
    by_code = defaultdict(list)
    for name, segment in segments.items():
        by_code[segment.code].append((name, segment))
    counts = defaultdict(Counter)
    segment_counts = {name: Counter() for name in segments}
    seen = defaultdict(set)
    outside_full = set()
    originals = defaultdict(dict)
    for change in changes:
        if not 0 <= change.first <= change.stop <= len(book.holdings):
            raise ValueError(f'Invalid proposed interval: {change}')
        touched = set()
        for day in range(change.first, change.stop):
            inside = change.code in public[day]
            scope = 'inside' if inside else 'outside'
            touched.add(scope)
            key = (change.code, day)
            if key in seen[change.kind]:
                continue
            seen[change.kind].add(key)
            total = counts[change.kind, scope]
            total['requested_days'] += 1
            if change.code not in book.holdings[day]:
                total['additional_days'] += 1
                total['additional_days_at_gross_cap'] += day in book.tight_gross
                if len(book.holdings[day]) == SLOTS:
                    total['additional_days_at_15'] += 1
                    if not inside:
                        outside_full.add(day)
            if inside:
                for name, segment in by_code[change.code]:
                    if segment.first <= day <= segment.peak:
                        segment_counts[name][change.kind] += 1
                        if day <= segment.midpoint:
                            segment_counts[name][change.kind + '_early'] += 1
        for scope in touched:
            key = change.kind, scope
            counts[key]['trades_or_windows'] += 1
            if change.original is not None:
                originals[key][change.original.key] = change.original.pnl
            else:
                counts[key]['without_original'] += 1
    return {
        'scopes': {
            '/'.join(key): dict(total, original_trades=len(originals[key]),
                                original_pnl=sum(originals[key].values()) if originals[key] else None)
            for key, total in counts.items()
        },
        'segments': segment_counts,
        'public_openings_on_outside_pressure_days': sum(
            len(book.openings[day] & public[day]) for day in outside_full
        ),
    }


def bounds(weights, select, total):
    known_inside = known_outside = room_inside = room_outside = 0.
    for (known, cap), included in zip(weights, select, strict=True):
        if included:
            known_inside += known
            room_inside += cap
        else:
            known_outside += known
            room_outside += cap
    low = max(known_inside, total - room_outside)
    high = min(room_inside, total - known_outside)
    assert low <= high + 1e-8, (low, high, total)
    return low, max(low, high)


def age_bucket(age):
    return AGES[(age > 3) + (age > 7) + (age > 15)]


def occupancy_add(out, cells, weights, total):
    if not cells:
        assert abs(total) < 1e-8
        return
    for key in set().union(*cells):
        select = [key in day for day in cells]
        low, high = bounds(weights, select, total)
        row = out.setdefault(key, [0, 0., 0.])
        row[0] += sum(select)
        row[1] += low
        row[2] += high


def account_structure(ledger, book, dates, public, details, occupancy, cohorts):
    days = ledger['curve']['days']
    equity = ledger['curve']['equity']
    full = [len(held) == SLOTS for held in book.holdings]
    gross = [row['gross_close'] for row in ledger['gate']]
    assert isclose(sum(float(row['weight_days']) for row in details.values()), sum(gross), abs_tol=1e-7)
    proof_counts = Counter()
    submitted_occupancy = defaultdict(lambda: [0, 0])
    assert len(details) == len(book.trades)
    for row, trade in zip(ledger['trades'], book.trades.values(), strict=True):
        detail = details[trade.key]
        assert detail['exit'] == row['exit'] and isclose(float(detail['pnl']), trade.pnl, abs_tol=1e-12)
        adds = [event for event in row['executions'] if event['action'] == 'add']
        assert len(adds) <= 1
        added = dates[adds[0]['time']] if adds else trade.stop
        if adds:
            assert added - trade.first == int(detail['add_lag'])
            proof_counts['added'] += 1
        sent = bool(detail['first_proof_status'])
        proof_counts['submitted'] += sent
        proof_counts['submitted_without_add'] += sent and not adds
        proof_counts['closed'] += trade.closed
        proof_known = dates[adds[0]['proof_day']] if adds else trade.stop - 1
        # The export dates the filled order. A failed first submission has
        # only a status, so its date lies between the first eligible close and
        # the last possible close (or the later dated successful order).
        first_possible = trade.first + 1 if sent else trade.stop
        last_possible = proof_known if sent else trade.stop
        assert first_possible <= last_possible
        if detail['first_proof_status'] == 'filled':
            assert adds
            first_possible = last_possible

        # Entry is a closing fill in E8-c. End is a synthetic closing mark.
        event = row['executions'][0]
        assert event['action'] == 'entry'
        known = {trade.first: event['shares'] * event['price'] / equity[trade.first]}
        if not trade.closed:
            event = row['executions'][-1]
            assert event['action'] == 'end'
            known[trade.exit] = event['shares'] * event['price'] / equity[trade.exit]

        cells = {True: [], False: []}
        weights = {True: [], False: []}
        for day in range(trade.first, trade.stop):
            age = day - trade.first + 1
            in_segment = trade.code in public[day]
            confirmed = day >= added
            state = 'added' if confirmed else 'trial'
            scope = 'inside' if in_segment else 'outside'
            bucket = age_bucket(age)
            parts = {('all', name) for name in ('total', state, scope, bucket, f'{state}/{scope}',
                                                f'{state}/{scope}/{bucket}')}
            if full[day]:
                parts |= {('full', name) for _, name in parts}
            for key in ('all', 'full') if full[day] else ('all',):
                lower, upper = submitted_occupancy[key]
                submitted_occupancy[key] = [lower + (day >= last_possible),
                                            upper + (day >= first_possible)]
            cells[in_segment].append(parts)
            peak = float(detail['inside_peak' if in_segment else 'peak'])
            amount = known.get(day)
            assert amount is None or amount <= peak + 1e-8
            weights[in_segment].append((0., peak) if amount is None else (amount, amount))
            if not confirmed:
                cohorts[age].append((trade.ret, trade.r, trade.closed, bool(adds), sent, in_segment))

        inside = float(detail['inside_weight_days'])
        occupancy_add(occupancy, cells[True], weights[True], inside)
        occupancy_add(occupancy, cells[False], weights[False], float(detail['weight_days']) - inside)
    return proof_counts, sum(full), sum(g for g, saturated in zip(gross, full, strict=True) if saturated), submitted_occupancy


def outcome(rows):
    returns = [ret for ret, _, closed, *_ in rows if closed]
    winners = sum(r >= 5 and closed for _, r, closed, *_ in rows)
    confirmations = sum(added for _, _, _, added, *_ in rows)
    submitted = sum(sent for _, _, _, _, sent, _ in rows)
    unresolved = sum(not closed and not added for _, _, closed, added, *_ in rows)
    distribution = quantiles(returns, n=10, method='inclusive') if len(returns) > 1 else returns * 9
    return dict(n=len(rows), closed=len(returns), end=len(rows)-len(returns),
                mean=fmean(returns) if returns else None,
                quantiles=[distribution[k] for k in (0, 4, 8)] if distribution else None,
                wins=sum(value > 0 for value in returns), big=winners, added=confirmations,
                unresolved=unresolved, ever_submitted=submitted)


def signals_and_rejections(path, books, dates):
    daily = defaultdict(Counter)
    ranked = []
    signal_keys = set()
    cause_counts = defaultdict(Counter)
    for row in records(path, csv.DictReader):
        key = account_key(row)
        day = dates[row['day']]
        count = daily[key, day]
        count['all'] += 1
        count['eligible'] += row['raw'] not in ('masked', 'same_code', 'invalid_stop_or_price')
        if key == ('L1', 0):
            signal_keys.add((row['code'], day))
        if row['public'] == '1' and row['cause'] == 'rank':
            ranked.append((key, day, row))
        if row['missed'] == '1':
            cause_counts[key[0]][row['cause']] += 1
    results = defaultdict(Counter)
    for key, day, row in ranked:
        book = books[key]
        earlier = int(row['earlier_fills'])
        at_order = SLOTS - int(row['positions'])
        at_start = SLOTS - len(book.holdings[day]) + len(book.openings[day])
        assert at_start == at_order + earlier
        for scope in ('all_public', 'missed') if row['missed'] == '1' else ('all_public',):
            count = results[key[0], scope]
            count['rank'] += 1
            count['fewer_than_all'] += at_start < daily[key, day]['all']
            count['fewer_than_eligible'] += at_start < daily[key, day]['eligible']
            count['fewer_than_unfilled_at_order'] += at_order < daily[key, day]['eligible'] - earlier
            count['zero_at_order'] += at_order == 0
            count['gross_at_order'] += row['raw'] == 'risk_or_gross'
            count['raw_slot_at_order'] += row['raw'] == 'max_open'
    return daily, signal_keys, {'/'.join(key): value for key, value in results.items()}, cause_counts


def w1_inputs(preflight, dates, public, daily, signal_keys):
    baseline, candidate = [
        {dates[row['day']]: row['a'] + row['b'] for row in preflight['daily'][name]}
        for name in (BASE, 'W1')
    ]
    named = set()
    early_seen = set()
    for segment in preflight['records']:
        code = segment['segment'].split(':')[0]
        for row in segment['days']:
            key = code, dates[row['day']]
            early_seen.add(key)
            if row['signals']['W1'] and not row['signals'][BASE]:
                named.add(key)
    assert all(key not in signal_keys for key in named)
    named_by_day = Counter(day for _, day in named)
    lower, upper = {}, {}
    for day, old in baseline.items():
        assert all(daily[key, day]['all'] == old for key in
                   ((level, seed) for level in LEVELS for seed in range(11)))
        delta = candidate[day] - old
        upper[day] = delta - named_by_day[day]
        assert upper[day] >= 0
        unknown_public = sum((code, day) not in early_seen and (code, day) not in signal_keys
                             for code in public[day])
        lower[day] = max(0, upper[day] - unknown_public)
    return baseline, candidate, named, lower, upper


def reup_windows(book, evidence):
    """Screen original exits known to have a 1R order or a completed add."""
    openings = defaultdict(list)
    for day, codes in enumerate(book.openings):
        for code in codes:
            openings[code].append(day)
    for key, trade in book.trades.items():
        if trade.reason not in EXIT_REASONS or not evidence[key]:
            continue
        first = trade.exit + 1
        stop = min(trade.exit + 11, len(book.holdings))
        next_open = next((day for day in openings[trade.code] if day >= trade.exit), stop)
        stop = min(stop, next_open)
        if first < stop:
            yield PositionChange(trade.code, first, stop, 'eligible_reup', trade)


def contested_openings(book, public, demand):
    counts = Counter()
    for trade in book.trades.values():
        day = trade.first
        if demand[day] > 0:
            scope = 'inside' if trade.code in public[day] else 'outside'
            counts[f'{scope}_trades'] += 1
            counts[f'{scope}_pnl'] += trade.pnl
            counts[f'{scope}_at_15'] += len(book.holdings[day]) == SLOTS
            counts[f'{scope}_at_gross_cap'] += day in book.tight_gross
    return counts


def observed_diff(book, candidate, segments, signals, reentries, dates):
    changes = []
    public = segment_days(segments, len(book.holdings))
    reup = {(row['code'], dates[row['entry']]): row for row in reentries}
    metrics = defaultdict(Counter)
    for key, trade in candidate.trades.items():
        original = book.trades.get(key)
        if key in reup:
            row = reup[key]
            assert trade.kind == REUP
            previous = book.trades.get((trade.code, dates[row['old_entry']]))
            if previous is not None and previous.exit != dates[row['sold']]:
                previous = None
            changes.append(PositionChange(trade.code, trade.first, trade.stop, 'actual_reup', previous))
        if original is None:
            category = 'new_w1_signal' if key not in signals else 'new_existing_signal'
            if trade.kind == REUP:
                category = 'new_reup'
            changes.append(PositionChange(trade.code, trade.first, trade.stop, category))
        elif trade.stop > original.stop:
            changes.append(PositionChange(trade.code, original.stop, trade.stop, 'extended', original))
        scope = 'touches_segment' if any(trade.code in public[day] for day in range(trade.first, trade.stop)) else 'outside'
        if trade.kind == REUP or original is None:
            role = 'reup' if trade.kind == REUP else 'new'
            metrics[role, scope].update(trades=1, pnl=trade.pnl, days=trade.stop-trade.first)
            if role == 'new' and key not in signals:
                metrics['new_signal', scope].update(trades=1, pnl=trade.pnl, days=trade.stop-trade.first)
    for key, trade in book.trades.items():
        other = candidate.trades.get(key)
        if other is None or other.stop < trade.stop:
            role, start = ('removed', trade.first) if other is None else ('shortened', other.stop)
            scope = 'touches_segment' if any(trade.code in public[day] for day in range(trade.first, trade.stop)) else 'outside'
            metrics[role, scope].update(trades=1, pnl=trade.pnl, days=trade.stop-start)
    result = measure_gate(book, segments, changes)
    result['net_days'] = sum(map(len, candidate.holdings)) - sum(map(len, book.holdings))
    result['net_outside_days'] = sum(
        len(new - scope) - len(old - scope)
        for new, old, scope in zip(candidate.holdings, book.holdings, public, strict=True)
    )
    result['observed'] = {'/'.join(key): value for key, value in metrics.items()}
    return result


def run(root, output):
    started = perf_counter()
    preflight = json.loads((root / 'e2e13/preflight.json').read_text(encoding='utf-8'))
    original = {account_key(r): {k: r[k] for k in ('capital', 'summary', 'ledger_sha256', 'mask_sha256',
                                                   'behavior', 'hard', 'captures')}
                for r in accounts(root, 'e2e8', 'accounts.jsonl', [BASE])}
    expected = {(level, seed) for level in LEVELS for seed in range(11)}
    assert original.keys() == expected
    aligned = {account_key(r): r['ledger_sha256']
               for r in accounts(root, 'e2e9', 'accounts.jsonl', [BASE]) if r['leverage'] in LEVELS}
    assert aligned == {key: value['ledger_sha256'] for key, value in original.items()}

    positions = defaultdict(dict)
    for row in records(root / 'e2e9/positions.csv.gz', csv.DictReader):
        key = row['code'], row['entry']
        assert key not in positions[account_key(row)]
        positions[account_key(row)][key] = row
    books, evidence = {}, {}
    occupancy = defaultdict(dict)
    cohorts = defaultdict(lambda: defaultdict(list))
    totals = defaultdict(Counter)
    proof_timing = defaultdict(Counter)
    for ledger in accounts(root, 'e2e8', 'ledgers.jsonl.gz', [BASE]):
        key = account_key(ledger)
        days = ledger['curve']['days']
        assert len(days) == 502 and days[0] == '2024-01-02' and days[-1] == '2025-12-31'
        dates = {day: index for index, day in enumerate(days)}
        segments = {row['segment']: Segment(row['segment'].split(':')[0], dates[row['anchor']],
                                             dates[row['midpoint']], dates[row['segment'].split(':')[-1]])
                    for row in preflight['records']}
        assert len(segments) == 28
        public = segment_days(segments, len(days))
        assert ledger['sha256'] == original[key]['ledger_sha256']
        book = Book.from_trades((trade_from(row, dates) for row in ledger['trades']), len(days), ledger['gate'])
        books[key] = book
        details = {(code, dates[day]): row for (code, day), row in positions.pop(key).items()}
        evidence[key] = {trade_key: row['first_proof_status'] for trade_key, row in details.items()}
        level = key[0]
        proof, full_count, full_gross, submitted = account_structure(
            ledger, book, dates, public, details, occupancy[level], cohorts[level])
        for scope, (low, high) in submitted.items():
            proof_timing[level].update({scope + '_low': low, scope + '_high': high})
        gross = sum(row['gross_close'] for row in ledger['gate'])
        assert isclose(gross, original[key]['capital']['weight_days'], abs_tol=1e-8)
        assert isclose(sum(float(row['inside_weight_days']) for row in details.values()),
                       original[key]['capital']['segment_weight_days'], abs_tol=1e-8)
        assert all(len(codes) == row['entries'] for codes, row in zip(book.openings, ledger['gate'], strict=True))
        for year in ('2024', '2025'):
            indexes = [i for i, day in enumerate(days) if day.startswith(year)]
            assert isclose(fmean(len(book.holdings[i]) for i in indexes),
                           original[key]['behavior'][year]['concurrent_mean'], abs_tol=1e-12)
        totals[level].update(proof)
        totals[level].update(sessions=len(days), closures_at_15=full_count, gross_at_15=full_gross,
                             slot_days=sum(map(len, book.holdings)), weight_days=gross,
                             trades=len(book.trades), gross_tight_days=len(book.tight_gross))
    assert books.keys() == expected and not positions

    daily, signals, ranking, missed = signals_and_rejections(root / 'e2e9/rejections.csv.gz', books, dates)
    base, w1, named, off_low, off_high = w1_inputs(preflight, dates, public, daily, signals)
    screen = {}
    windows = {}
    w1_changes = [PositionChange(code, day, day + 1, 'new_signal') for code, day in sorted(named)]
    for key, book in books.items():
        name = f'{key[0]}/{key[1]}'
        w1_gate = measure_gate(book, segments, w1_changes)
        full = [day for day, held in enumerate(book.holdings) if len(held) == SLOTS]
        w1_gate['outside_signal_days_at_15'] = [sum(v[day] for day in full) for v in (off_low, off_high)]
        w1_gate['outside_signal_days_at_gross_cap'] = [
            sum(v[day] for day in book.tight_gross) for v in (off_low, off_high)
        ]
        w1_gate['contested_openings'] = contested_openings(book, public, off_low)
        windows[key] = {change.original.key: change for change in reup_windows(book, evidence[key])}
        screen[name] = {'W1': w1_gate,
                        'U-reup': measure_gate(book, segments, windows[key].values())}

    validation = {}
    for name, arm in (('e2e13', 'W1'), ('e2e15', 'U-reup')):
        saved = {account_key(row): row for row in accounts(root, name, 'accounts.jsonl', [arm])}
        assert saved.keys() == expected
        for ledger in accounts(root, name, 'ledgers.jsonl.gz', [arm]):
            key = account_key(ledger)
            assert ledger['curve']['days'] == days
            assert saved[key]['mask_sha256'] == original[key]['mask_sha256']
            assert saved[key]['ledger_sha256'] == ledger['sha256']
            candidate = Book.from_trades((trade_from(row, dates) for row in ledger['trades']), len(days))
            result = observed_diff(books[key], candidate, segments, signals, ledger.get('reentries', []), dates)
            result['before_summary'] = original[key]['summary']
            result['after_summary'] = saved[key]['summary']
            captures_before = {name for name, detail in original[key]['captures'].items() if detail['capture'] >= .5}
            captures_after = {name for name, detail in saved[key]['captures'].items() if detail['capture'] >= .5}
            assert len(captures_before) == result['before_summary']['half']
            assert len(captures_after) == result['after_summary']['half']
            result['half_segments'] = {'gained': sorted(captures_after - captures_before),
                                       'lost': sorted(captures_before - captures_after)}
            if arm == 'U-reup':
                covered = 0
                for row in ledger['reentries']:
                    window = windows[key].get((row['code'], dates[row['old_entry']]))
                    covered += int(window is not None and window.original.exit == dates[row['sold']]
                                   and window.first <= dates[row['entry']] < window.stop)
                result['reup_in_frozen_windows'] = covered
            validation[f'{arm}/{key[0]}/{key[1]}'] = result
    assert len(validation) == 44
    reference = {}
    for row in accounts(root, 'e2e13', 'accounts.jsonl', ['K-pre']):
        key = account_key(row)
        assert key[1] == 0 and row['mask_sha256'] == original[key]['mask_sha256']
        reference[key[0]] = [original[key]['summary'], row['summary']]
    metrics = dict(totals=totals, occupancy={level: {'/'.join(key): row for key, row in group.items()}
                                           for level, group in occupancy.items()},
                   outcomes={level: {age: outcome(rows) for age, rows in sorted(group.items())}
                             for level, group in cohorts.items()},
                   outside_outcomes={level: {age: outcome([row for row in rows if not row[-1]])
                                             for age, rows in sorted(group.items())}
                                     for level, group in cohorts.items()},
                   ranking=ranking, missed=missed, reference=reference, proof_timing=proof_timing,
                   screen=screen, validation=validation,
                   w1_supply=dict(baseline=sum(base.values()), candidate=sum(w1.values()), days=len(days),
                                  public_named=len(named), original_segments=preflight['counts'][BASE],
                                  candidate_segments=preflight['counts']['W1'],
                                  outside=[sum(off_low.values()), sum(off_high.values())],
                                  added_early_segments=[row['segment'] for row in preflight['records']
                                                        if row['first']['W1'] and not row['first'][BASE]]),
                   runtime=dict(seconds=perf_counter()-started,
                                peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))
    with TemporaryDirectory(dir=output.parent) as directory:
        pending = Path(directory) / output.name
        pending.write_text(json.dumps(metrics, indent=2, ensure_ascii=False, allow_nan=False) + '\n',
                           encoding='utf-8')
        pending.replace(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jobs', type=Path, default=JOBS)
    parser.add_argument('--output', type=Path, default=JOBS / 'e2e16/measurement.json')
    args = parser.parse_args()
    run(args.jobs, args.output)
