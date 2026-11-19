"""Check exit exposure on the frozen control ledgers before starting replays."""

from collections import Counter, defaultdict
import csv
from pathlib import Path
from time import perf_counter

from studies.martin_luk.flow.rounds.E2E5 import inputs
from studies.martin_luk.flow.rounds.E2E5.signals import Drawdown
from studies.martin_luk.flow.rounds.E2E7 import run as pools

from .policy import ScaledDrawdown

ROOT = Path(__file__).resolve().parent
OUT = inputs.JOBS/'e2e8'
CLEAN = 'C1'
BASE = 'R-idx'
ARMS = ('E8-a', 'E8-b', 'E8-c')
ANCHOR = dict(zip(ARMS, (CLEAN, CLEAN, BASE), strict=True))
WINDOWS = ('before', 'peak', 'after')
SIGNALS = ('D', 'E')
ea = inputs.ea
PATHS = {CLEAN: inputs.JOBS/'e2e7', BASE: inputs.JOBS/'e2e6'}


def archived(arm, filename):
    path = PATHS[arm]/filename
    seal = ea.reading(path.parent/'manifest.json')
    assert ea.Q.sha(path) == seal['outputs'][filename], path
    return path


def states(curve, level, scaled=True):
    days, equity = curve['days'], curve['equity']
    tracker = ScaledDrawdown(days, level) if scaled else Drawdown(days)
    return [d for i, d in enumerate(days, 1) if tracker.close(equity[:i])[0]]


def exposure(ledger, context, panel, extensions, active):
    positions = defaultdict(list)
    for trade in ledger['trades']:
        positions[trade['code']].append(trade)
    date_index = context['di']
    for leg in context['snap']['legs']:
        first, peak, code = (leg[k] for k in ('first', 'peak', 'code'))
        j = context['ci'][code]
        counts = Counter()
        for trade in positions[code]:
            entry = date_index[trade['entry']]
            end = min(peak+10, date_index[trade['exit']] - (trade['why'] != 'end'))
            barrier = 2 * (trade['fill'] - trade['stop'])
            confirmed = False
            for d in range(entry+1, end+1):
                close = float(panel['close'][d, j])
                proved_today = close - trade['fill'] >= barrier
                confirmed |= proved_today
                if d < first:
                    continue
                window = 'before' if d < peak else 'after' if d > peak else 'peak'
                counts['D', window] += confirmed and d in active
                counts['E', window] += proved_today and bool(extensions[d, j])
        for signal in SIGNALS:
            yield dict(segment=leg['key'], signal=signal, **{w: counts[signal, w] for w in WINDOWS})


def main():
    started = perf_counter()
    locked = ROOT/'PREREG_CN.md'
    assert locked.read_bytes() == (OUT/locked.name).read_bytes()
    assert not (OUT/'preflight.json').exists()
    context, _, panel, _, flags, original = prepare()
    totals, days, paths = {}, {}, []
    with (OUT/'signals-by-segment.csv').open('x', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, ('arm', 'leverage', 'seed', 'segment', 'signal', *WINDOWS))
        writer.writeheader()
        for arm in (CLEAN, BASE):
            accounts = archived(arm, 'accounts.jsonl')
            ledgers = archived(arm, 'ledgers.jsonl.gz')
            paths.extend((accounts, ledgers))
            controls = {pools.key(r): r['ledger_sha256'] for r in inputs.read_rows(accounts)
                        if r['arm'] == arm and r['pool'] == 'full' and r['sort'] == 'PF1'}
            totals[arm] = {level: {signal: dict.fromkeys(WINDOWS, 0) for signal in SIGNALS}
                           for level in ea.LEVELS}
            days[arm] = {level: {} for level in ea.LEVELS}
            for ledger in inputs.read_rows(ledgers):
                key = pools.key(ledger)
                if key not in controls:
                    continue
                assert ea.Q.digest([ledger['trades'], ledger['curve']]) == controls.pop(key)
                level, seed = ledger['leverage'], ledger['seed']
                active = states(ledger['curve'], level)
                days[arm][level][seed] = dict(scaled=len(active), fixed=len(states(ledger['curve'], level, False)))
                indexes = {context['di'][day] for day in active}
                for row in exposure(ledger, context, panel, flags[1], indexes):
                    for window in WINDOWS:
                        totals[arm][level][row['signal']][window] += row[window]
                    writer.writerow(dict(arm=arm, leverage=level, seed=seed, **row))
            assert not controls and all(len(d) == len(ea.SEEDS) for d in days[arm].values())
    chosen = qualified(totals)
    paths.extend((locked, Path(__file__), ROOT/'policy.py', OUT/'signals-by-segment.csv'))
    seal = dict(chosen=chosen, exposures=totals, frozen_days=days, pins=original['pins'],
                inputs={str(p): ea.Q.sha(p) for p in paths}, seconds=perf_counter()-started,
                peak_rss_mib=pools.peak_rss())
    pools.DUMP(OUT/'preflight.json', seal)
    print(f'Preflight {seal["seconds"]:.2f}s, {seal["peak_rss_mib"]:.1f} MiB. {chosen}', flush=True)
    print(totals, flush=True)


def qualified(totals):
    def after(arm, signal):
        return any(by_signal[signal]['after'] for by_signal in totals[arm].values())

    return [arm for arm in ARMS if after(ANCHOR[arm], 'D') and (arm != 'E8-b' or after(CLEAN, 'E'))]


def prepare():
    from unittest.mock import patch

    guard = ea.Q.guard
    logits = OUT.with_name('ad1')/'logits.npy'

    def guarded(directory, extra_arrays=()):
        guard(directory, (*extra_arrays, logits.resolve()))

    with patch.object(ea.Q, 'guard', guarded):
        context, stages, panel = ea.load()
    ea.Q.OUT = OUT
    original = ea.reading(inputs.BASE_DIR/'manifest.json')
    assert context['pins'] == original['pins']
    features = ea.Features(panel)
    flags = inputs.price_signals(panel, features.atr, context['di'][ea.PERIOD[0]])
    return context, stages, panel, features, flags, original


if __name__ == '__main__':
    main()
