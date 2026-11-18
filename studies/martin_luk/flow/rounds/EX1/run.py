"""Replay the preregistered daily execution translations with the frozen DK2-a gate."""
from collections import Counter
from dataclasses import replace
from functools import partial
import gzip
import json
from pathlib import Path
import resource
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DK2 import run as dk2_run, upstream as dk2
from studies.martin_luk.flow.rounds.DK2.orders import Orders as DK2Orders
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.martin_luk.flow.rounds.PF0 import accounts as pf0
from studies.trader_replication import systems
from studies.trader_replication.contract import Manifest, Timing, compare, timing

from .diagnose import OUT, H, positive, read

ROOT = Path(__file__).resolve().parent
BASE = 'DK2-a'
CANDIDATES = ('EX1-A', 'EX1-B', 'EX1-C')
OPEN_ARMS = CANDIDATES[1:]


class OpeningOrders:
    """Hold completed-close long orders for the next exchange session only."""
    def __init__(self, A):
        self.A = A
        self.queued = []
        self.trace = []

    def close(self, d, orders):
        assert not self.queued
        seen = set()
        kept = []
        for order in sorted(orders, key=lambda order: order[0]):
            j = order[1]
            if order[2] < 0:
                kept.append(order)
            elif j not in seen:
                self.queued.append((d, order))
                seen.add(j)
        return kept

    def morning(self, d):
        planned, self.queued = self.queued, []
        filled = []
        for signal, order in planned:
            assert d == signal + 1
            priority, j, side, close, stop, kind = order[:6]
            price = float(self.A['open'][d, j])
            reason = ('missing_open' if not positive(price) else
                      'open_at_or_below_stop' if price <= stop else 'submitted')
            self.trace.append(dict(signal=str(self.A['days'][signal]), day=str(self.A['days'][d]),
                code=str(self.A['codes'][j]), close=close, stop=stop, price=price if positive(price) else None,
                reason=reason))
            if reason == 'submitted':
                entry_kind = 'daily_signal_open_retry' if kind.endswith('_retry') else 'daily_signal_open'
                filled.append((priority, j, side, price, stop, entry_kind, *order[6:]))
        return filled


def defer_orders(morning, close, opened):
    def morning_filter(d, orders, positions, trades):
        return opened.morning(d) + morning(d, orders, positions, trades)

    def close_filter(d, orders, positions, trades):
        return opened.close(d, close(d, orders, positions, trades))

    return morning_filter, close_filter


def frozen_rows():
    with (dk2.OUT/'runs.jsonl').open() as file:
        return {(r['seed'], r['leverage']): r for r in map(json.loads, file)
                if r['arm'] == BASE and r['mode'] == 'original'}


def compare_row(row, base):
    return compare((Manifest.from_dict(row['manifest']), row), (Manifest.from_dict(base['manifest']), base),
                   lambda r: r['score']['score'])


def play(context, theta, arm, level, seed, mask, leverage, fingerprint, features, flags, base):
    audit = dn.evaluator.execution_timing()
    simulate, long_order, order_filters = dn.evaluator.simulate, dn.long_order, dn.order_filters
    state = {}

    def engine(A, *args, **kwargs):
        account, track = simulate(A, *args, **dict(kwargs, timing_audit=audit,
            daily_proof=arm == 'EX1-C', daily_trial=arm == 'EX1-C'))
        state.update(A=A, account=account, track=track)
        return account, track

    def l0_filters(A, *args):
        morning, close, rejected = order_filters(A, *args)
        if arm in OPEN_ARMS:
            opened = state['open'] = OpeningOrders(A)
            morning, close = defer_orders(morning, close, opened)
        return morning, close, rejected

    class Orders(DK2Orders):
        def __init__(self, gate, *args, **kwargs):
            super().__init__(gate, *args, **kwargs)
            self.opened = state['open'] = OpeningOrders(gate.A)
            self.signal_entries, self.signal_notes = {}, {}

        def close(self, d, *args):
            with patch.object(self, 'entries', self.signal_entries), patch.object(self, 'notes', self.signal_notes):
                return self.opened.close(d, super().close(d, *args))

        def morning(self, d, *args):
            entries = self.opened.morning(d)
            for e in entries:
                code = self.gate.codes[e[1]]
                prior, current = (self.gate.days[i] for i in (d-1, d))
                self.entries[current, code] = self.signal_entries[prior, code]
                if self.trace:
                    self.notes[current, code] = self.signal_notes[prior, code]
            return entries + super().morning(d, *args)

    translate = long_order if arm == BASE else partial(long_order, structure_adr_mult=None)
    with (patch.object(dn, 'long_order', translate), patch.object(dn.evaluator, 'simulate', engine)):
        if level == 0:
            with patch.object(dn, 'order_filters', l0_filters):
                row, ledger = pf0.replay(context, theta, 'L0', leverage, base['settings'], {})
        else:
            adapter = Orders if arm in OPEN_ARMS else DK2Orders
            with patch.object(dk2_run.orders, 'Orders', adapter):
                row, ledger = dk2_run.replay(context, theta, features, flags, BASE, seed, mask, {},
                                            fingerprint, leverage)
    A, tracks, account = (state[k] for k in ('A', 'track', 'account'))
    trades = account['trades']
    ci = {str(code): j for j, code in enumerate(A['codes'])}
    assert not timing.check(audit.decisions)
    if arm in OPEN_ARMS:
        spec = Timing(paths=(Timing('close', 'prior_close', 'next_open'), Timing(**systems.OPEN),
                             Timing(**systems.RESTING)))
        opened = {(entry["day"], entry["code"]): entry for entry in state['open'].trace if entry['reason'] == 'submitted'}
        long_decisions = [d for d in audit.decisions if d.action == 'open' and
                          (str(A['days'][d.fill.session]), d.code) in opened]
        known = {(str(A['days'][d.fill.session]), d.code) for d in long_decisions
                 if d.fill.phase == 'open' and d.known.phase == 'close' and d.known.session == d.fill.session-1}
        assert opened.keys() <= known
        assert all((t['entry'], t['code']) in opened for t in trades if t['side'] > 0)
    else:
        spec = Manifest.from_dict(row['manifest']).timing
    manifest = replace(Manifest.from_dict(row['manifest']), timing=spec, tool='EX1',
                       seeds=(seed,), code=fingerprint)
    proof = tracks.get('daily_proofs', [])
    trace = state['open'].trace if 'open' in state else []
    row.update(arm=arm, pool='L0' if level == 0 else 'full', leverage=leverage, seed=seed,
               manifest=manifest.to_dict(), rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,
               timing=dict(decisions=len(audit.decisions), path_unknown=len(audit.path_unknown),
                           preclose=sum(d.proxy == 'preclose' for d in audit.decisions)),
               actual_openings=dict(Counter(e['reason'] for e in trace)),
               proof=dict(Counter(e['status'] for e in proof)),
               adds=sum(e['action'] == 'add' for t in trades for e in t['executions']))
    if level == 0:
        row['daily_behavior'] = dn.behavior(A, trades, context['di'], ci)
    if arm == BASE:
        assert row['ledger_sha256'] == base['ledger_sha256']
        assert row['score'] == base['score'] and row['captures'] == base['captures']
    assert H.J.Q.digest(row['settings']) == H.J.Q.digest(base['settings'])
    ledger.update(arm=arm, pool=row['pool'], seed=seed, leverage=leverage, sha256=row['ledger_sha256'],
        attempts=account['attempts'] if seed == 0 else [], proof_attempts=proof,
        opening_orders=trace, code_trace=tracks['daily_long_stops'] if seed == 0 and leverage == 'L2.8' else [],
        last_queued=len(state['open'].queued) if 'open' in state else 0)
    return row, ledger


def advances(row, base, daily_cost):
    def captured(r):
        return sum((value['capture'] or 0) >= .5 for key, value in r['captures'].items() if key not in daily_cost)
    score = row['score']['score']
    return score >= 80 or (score > base['score']['score']+3 and captured(row) > captured(base))


def main():
    dn.resources(OUT)
    q = H.J.Q
    pf0_baseline = read(pf0.OUT/'accounts.json')
    frozen = frozen_rows()
    prior = read(dk2.OUT/'results.json')
    diagnosis = read(OUT/'diagnosis.json')
    daily_cost = {r['leg']['key'] for r in diagnosis['cases'] if r['leg'] and r['leg']['daily_cost']}
    theta = H.config(pf0_baseline['theta'])
    assert q.digest(theta) == q.digest(prior['config'])
    fingerprints = {str(p.relative_to(Path.cwd())): q.sha(p) for p in map(Path, (
        __file__, ROOT/'PREREG_CN.md', ROOT/'test_timing.py', ROOT/'diagnose.py', dn.__file__, H.__file__,
        H.J.__file__, dn.system.__file__, dn.evaluator.__file__, dk2_run.__file__, dk2_run.orders.__file__))}
    source = q.digest(fingerprints)
    rows = {}
    with ((OUT/'runs.jsonl').open('w') as results, gzip.open(OUT/'ledgers.jsonl.gz', 'wt', compresslevel=3) as ledgers,
          (OUT/'results.json').open('w') as result):
        x = dk2.open_selection()
        assert x['pins'] == prior['pins'] == pf0_baseline['pins'] and len(x['codes']) == 3433
        f, flags, _ = dk2.prepare(x, None, saved_bands=prior['bands'])

        def one(arm, pool, seed, mask, leverage):
            dn.resources(OUT)
            base = pf0_baseline['arms']['L0'][leverage] if pool == 'L0' else frozen[seed, leverage]
            row, ledger = play(x, theta, arm, 0 if pool == 'L0' else 2, seed, mask, leverage, source, f, flags, base)
            row['comparison'] = compare_row(row, base)
            dn.write_row(results, row)
            dn.write_row(ledgers, ledger)
            rows[arm, pool, seed, leverage] = row
            print(arm, pool, seed, leverage, round(row['score']['score'], 4), row['capture_count'],
                  round(row['rss_mib']), flush=True)

        for arm in (BASE, *CANDIDATES):
            for pool in ('L0', 'full'):
                for leverage in ('L2.8', 'L1'):
                    one(arm, pool, 0, None, leverage)
        level0 = rows[BASE, 'L0', 0, 'L2.8']
        expanded = [arm for arm in CANDIDATES if advances(rows[arm, 'L0', 0, 'L2.8'], level0, daily_cost)]
        for seed in dn.SEEDS[1:] if expanded else ():
            mask = np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
            for arm in expanded:
                one(arm, 'full', seed, mask, 'L2.8')
        dn.write_row(result, dict(expanded=expanded, count=len(rows), daily_cost=sorted(daily_cost),
                                 config=theta, pins=x['pins'], bands=prior['bands'],
                                 sources=fingerprints, fingerprint=source,
                                 historical_full_scores={s: frozen[s, 'L2.8']['score']['score'] for s in dn.SEEDS}))


if __name__ == '__main__':
    main()
