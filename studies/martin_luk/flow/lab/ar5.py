"""Measure and replay the two preregistered watch-volume changes."""
from argparse import ArgumentParser
from dataclasses import dataclass, replace
from math import inf, isfinite
import os
from shutil import disk_usage
from statistics import fmean

import numpy as np

from . import ar1, ar2, ar2_ceiling, cache, fz2, replay
from .engine import UniverseHook, notional_room
from .gt1 import pair, paired_stats
from .guard import JOBS, read_json, sha256
from .open_audit import LOG_DIR

OUT = JOBS / 'ar5'
PREREG_SHA = 'db09ba54b25e8f744f0a2345935988845c847b5958a535158bf162fd80afa41d'
ARMS = ('WV-a', 'WV-b')


class WatchEligible:
    """Reuse the frozen signal flags and replace the prior-close watch decision."""

    def __init__(self, features, arm, panel, first):
        self.features = features
        self.atr = features.atr
        self.arm = arm
        if arm == 'WV-b':
            self.ema50 = np.full(panel['close'].shape[1], np.nan)
            self.updated = -1
            self.warm(panel['close'], first - 2)

    def warm(self, close, end):
        for d in range(self.updated + 1, end + 1):
            valid = np.isfinite(close[d])
            previous = self.ema50[valid]
            prices = close[d, valid].astype(float)
            self.ema50[valid] = np.where(np.isfinite(previous), previous + (2/51)*(prices-previous), prices)
        self.updated = end

    def eligible(self, panel, region, market, d, limits):
        flags = self.features.eligible(panel, region, market, d, limits)
        p = d - 1
        adr, tv, v20 = self.features.adr[p], self.features.tv20[p], self.features.v20[p]
        stage = (region.stock_score[p] >= -.5) | (region.theme_score[p] >= -.5)
        if self.arm == 'WV-a':
            active = stage & (v20 > 0)
        else:
            self.warm(panel['close'], p)
            e9, e21 = panel['e9'][p], panel['e21'][p]
            active = stage & (e9 > e21) & (e21 > self.ema50) & (self.features.v5[p] <= v20)
        watch = ((tv >= 30_000_000) & (adr >= limits['adr_low']) & (adr <= limits['adr_high'])
                 & (active | flags['strong']))
        flags.update(active=active, watch=watch)
        return flags


@dataclass(frozen=True)
class WatchUniverse(UniverseHook):
    watch_volume: str = 'WV-a'

    def __post_init__(self):
        if self.watch_volume not in ARMS:
            raise ValueError(f'Unknown watch-volume candidate: {self.watch_volume}')

    def build(self, panel, features, region, market, sessions, limits):
        alternative = WatchEligible(features, self.watch_volume, panel, sessions.start)
        return super().build(panel, alternative, region, market, sessions, limits)


def variant(base, arm):
    return replace(base, name=arm, universe=WatchUniverse(**vars(base.universe), watch_volume=arm))


def disk():
    free = disk_usage(OUT).free / 1024**3
    if free < 3:
        raise RuntimeError(f'AR5 disk below 3 GiB: {free:.3f}')
    return free


def watch_counts(runner, base):
    panel, features = runner.panel, runner.features
    region, market, limits = runner.context['regime_cache'], runner.market, runner.limits
    alternatives = {arm: WatchEligible(features, arm, panel, runner.sessions.start) for arm in ARMS}
    counts = {arm: [] for arm in ARMS}
    for d in runner.sessions:
        old = features.eligible(panel, region, market, d, limits)['watch']
        liquid = (cache.prior_liquidity(panel['turnover'], d, base.universe.liquidity_floor)
                  if base.universe.liquidity_floor else True)
        for arm, alternative in alternatives.items():
            new = alternative.eligible(panel, region, market, d, limits)['watch']
            added, removed = new & ~old, old & ~new
            counts[arm].append(dict(day=runner.context['days'][d], original=int(old.sum()),
                                    added=int(added.sum()), removed=int(removed.sum()),
                                    liquid_added=int((added & liquid).sum()),
                                    liquid_removed=int((removed & liquid).sum())))
    return counts


def opportunities(runner, level, base, tape):
    panel, context, queue = runner.panel, runner.context, base.queue
    close, codes = panel['close'], context['codes']
    halves = ar2_ceiling.half_windows(context['snap']['legs'])
    old_book, _, old_ep = runner.book(base.universe)
    books = {arm: runner.book(variant(base, arm).universe) for arm in ARMS}
    rules = replay.account_rules(level, risk=queue.risk)
    timely, old_reachable = set(), set()
    added = {arm: set() for arm in ARMS}
    raw = dict.fromkeys(ARMS, 0)
    removed = dict.fromkeys(ARMS, 0)
    outside_raw = dict.fromkeys(ARMS, 0)
    possible = dict.fromkeys(ARMS, 0)
    outside = {arm: [] for arm in ARMS}

    def no_ranking(names, _d, _competing):
        return names

    def marked(j, d):
        while d and not isfinite(close[d, j]):
            d -= 1
        return float(close[d, j])

    for d, gate, pos, equity, fills in ar2_ceiling.positions_and_events(tape, context):
        blocked = {context['ci'][c] for c in gate.get('cooldown_active', ())}
        live = replace(rules, max_gross=gate['max_gross'], max_new_all=gate['max_new'], max_new_long=gate['max_new'],
                       risk=min(rules.risk, gate.get('feedback_risk', inf), gate.get('breadth_risk', inf)))
        gross = sum(qty * marked(j, d-1) for j, qty in pos.items())
        slots = min(live.max_new_all, live.max_open - len(pos)) - len(fills)
        spent = sum(t['fill'] * t['executions'][0]['shares'] for t in fills.values())
        room = notional_room(live.max_gross, equity, gross, live.buy_cost) - spent
        for j in fills:
            timely.update(halves.get((d, str(codes[j])), ()))

        def triggers(book, ep):
            return {o.j: o for o in queue.orders(d, panel, runner.features, book, ep, no_ranking, pos, live,
                                                 runner.mask, dict.fromkeys(book[d], inf), blocked)}

        def fundable(order, book, ep):
            j = order.j
            if slots <= 0 or j in fills or room <= queue.min_order_equity_frac * equity:
                return False
            one = {d: {j: book[d][j]}}
            reserved = queue.reserve(d, panel, one, ep, no_ranking, pos, equity, gross, live, runner.mask, blocked)
            width = (order.fill - order.stop + order.fill*live.buy_cost + order.stop*live.sell_cost) / order.fill
            cap = notional_room(min(queue.trial_weight, live.max_position), equity, 0., live.buy_cost)
            available = min(room, cap, live.risk * equity / width, reserved.get(j, 0.))
            return available > queue.min_order_equity_frac * equity

        original = triggers(old_book, old_ep)
        for j, order in original.items():
            keys = halves.get((d, str(codes[j])))
            if keys and fundable(order, old_book, old_ep):
                old_reachable.update(keys)
        for arm, (book, _, ep) in books.items():
            current = triggers(book, ep)
            removed[arm] += len(original.keys() - current.keys())
            for j in current.keys() - original.keys():
                order = current[j]
                code = str(codes[j])
                off = d not in runner.spans.get(code, ())
                raw[arm] += 1
                outside_raw[arm] += off
                if not fundable(order, book, ep):
                    continue
                possible[arm] += 1
                added[arm].update(halves.get((d, code), ()))
                if off:
                    end = float(close[d+5, j]) if d+5 < len(close) else None
                    net = (end/order.fill*(1-live.sell_cost)/(1+live.buy_cost)-1
                           if end is not None and isfinite(end) and end > 0 else None)
                    outside[arm].append(net)
    old_reachable |= timely
    return {
        arm: dict(new_triggers=raw[arm], removed_triggers=removed[arm], fundable=possible[arm],
                  original_timely=sorted(timely), original_reachable=sorted(old_reachable),
                  touches=sorted(added[arm]), new_reachable=sorted(added[arm] - old_reachable),
                  outside_raw=outside_raw[arm], outside=ar2_ceiling.forward(outside[arm]))
        for arm in ARMS
    }


def ceiling(runner, frozen):
    controls, _ = ar2.inputs(runner, frozen, 'pooled')
    levels = {}
    for level, (base, archive) in controls.items():
        _, tape = ar2.evaluate(runner, base, level, 0, archive['0'])
        cases = opportunities(runner, level, base, tape)
        for arm, days in watch_counts(runner, base).items():
            cases[arm]['watch'] = days
            print(f'{level} {arm}: {len(cases[arm]["new_reachable"])}/28 new, '
                  f'{len(cases[arm]["touches"])}/28 with new fundable signals', flush=True)
        levels[level] = cases
    cache.write_json(OUT/'ceiling.json', dict(levels=levels, guard_denied=runner.guard.denied, free_gib=disk()))


def losses(rows):
    return sum(any(a['return_'] < 0 for a in r['summary']['annual'].values()) for r in rows)


def stage_run(runner, frozen, stage, arms, prior=None):
    bases, _ = ar2.inputs(runner, frozen, stage)
    levels = {}
    for level, group in arms.items():
        base, archived = bases[level]
        previous = prior['levels'][level] if prior else dict(controls={}, cases={})
        controls = previous['controls']
        cases = {}
        for arm, seeds in group.items():
            rows = previous['cases'].get(arm, {}).get('rows', {})
            for seed in seeds:
                key = str(seed)
                if key not in controls:
                    controls[key], _ = ar2.evaluate(runner, base, level, seed, archived[key])
                if key not in rows:
                    row, _ = ar2.evaluate(runner, variant(base, arm), level, seed)
                    row['manifest']['code'] = replay.digest([row['manifest']['code'], sha256(__file__)])
                    rows[key] = row
            matches = {k: pair(row, controls[k]) for k, row in rows.items()}
            assert all(m['v4']['kind'] == 'diagnostic' for m in matches.values())
            stats = paired_stats(matches.values())
            stats['coverage'] = fmean(r['ar2']['coverage'] - controls[k]['ar2']['coverage'] for k, r in rows.items())
            stats['losses'] = [losses(rows.values()), losses(controls[k] for k in rows)]
            cases[arm] = dict(rows=rows, pairs=matches, stats=stats)
            print(f'{stage} {level} {arm}: n={len(rows)} dv4={stats["v4"]["delta"]:+.3f}', flush=True)
        levels[level] = dict(controls=controls, cases=cases)
    return dict(levels=levels, free_gib=disk(), guard_denied=runner.guard.denied)


def decide(stages, arms):
    decisions = {}
    for level, group in arms.items():
        decisions[level] = {}
        for arm in group:
            cases = {stage: data['levels'][level]['cases'][arm] for stage, data in stages.items()}
            stats = {stage: case['stats'] for stage, case in cases.items()}
            pooled = stats['pooled']
            n = len(cases['pooled']['rows'])
            checks = dict(reach=n >= 3, improvement=pooled['coverage'] >= 3 or pooled['v4']['delta'] >= 1,
                          pooled_v4=pooled['v4']['delta'] >= -1, drawdown=pooled['drawdown']['delta'] >= -.02,
                          hard_lines=all(r['ar2']['hard_lines'] for r in cases['pooled']['rows'].values()))
            checks.update({s: stats[s]['losses'][0] == 0
                           and all(stats[s][k]['delta'] >= 0 for k in ('v4', 'compound')) for s in ar1.MAIN[1:]})
            checks.update({s: stats[s]['v4']['delta'] >= -1 for s in ar1.STRESS})
            decisions[level][arm] = dict(seeds=n, checks=checks, passed=all(checks.values()), stages=stats)
    return decisions


def run(runner, frozen, phase):
    upper = read_json(OUT / 'ceiling.json')
    assert not upper['guard_denied']
    fast = read_json(OUT / 'fast-decision.json') if phase == 'full' else None
    arms = {level: tuple(arm for arm in ARMS if fast is None or fast[level][arm]['passed'])
            for level in ar2.BASES}
    if not any(arms.values()):
        return
    stages = {}
    for stage in fz2.STAGES:
        previous = read_json(OUT / f'fast-{stage}.json') if fast else None
        seeds = {
            level: {arm: (0,) if stage in ar1.STRESS else range(3, 11) if fast else
                    range(3) if len(upper['levels'][level][arm]['new_reachable']) > 1 else (0,)
                    for arm in group}
            for level, group in arms.items()
        }
        stages[stage] = stage_run(runner, frozen, stage, seeds, previous)
        cache.write_json(OUT / f'{phase}-{stage}.json', stages[stage])
    cache.write_json(OUT / f'{phase}-decision.json', decide(stages, arms))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('ceiling', 'fast', 'full'))
    phase = parser.parse_args().phase
    if os.environ.get('RFLOW_SELECTION_ONLY') != '1' or LOG_DIR not in os.environ:
        parser.error('AR5 requires selection-only mode and file-open auditing')
    if sha256(OUT/'PREREG_CN.md') != PREREG_SHA:
        raise ValueError('AR5 preregistration changed')
    frozen = ar1.load_inputs()
    runner = ar1.start_runner(OUT, frozen)
    disk()
    if phase == 'ceiling':
        ceiling(runner, frozen)
    else:
        run(runner, frozen, phase)
    if runner.guard.denied:
        raise RuntimeError('Selection guard denied an input')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
