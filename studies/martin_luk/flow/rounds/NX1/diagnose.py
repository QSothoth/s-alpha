"""Trace the frozen N1 entry path without changing its decisions."""
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from studies.martin_luk.flow.rounds.KN2 import run as kn2, verify
from studies.martin_luk.flow.rounds.KN4.diagnose import frozen_context, kn1
from studies.martin_luk.workflow.adapter import clean
from studies.trader_replication.contract import Manifest, compare

Q, ms2, ex1, dn = kn2.Q, kn2.ms2, kn2.ex1, kn2.dn
OUT = kn2.OUT.with_name('nx1')
ROOT = Path(__file__).resolve().parent
YEARS = dn.YEARS
T15 = 'T15n'


def read_inputs():
    ms2_data = ex1.read(ms2.OUT / 'results.json')
    roster = ms2_data['rosters']['N1']
    old_cases = ms2_data['accounts']['N1']['L2.8']['cases']
    targets = {key: case['timely_signal_days'] for key, case in old_cases.items()
               if case['status'] == 'timely_signal_no_timely_fill'}
    oracle = ex1.read(OUT.parent / 'orc1/results.json')
    assert oracle['cutoff'] == ms2.END and len(targets) == 6
    assert len(roster) == 26 and set(roster.values()) == {ms2.START}
    assert len(oracle['prices']) == 28
    return roster, targets, oracle['prices']


def probe_orders(windows, trace, signals):
    """Observe each path independently, including pending resolution and queue admission."""
    class Probe(kn2.ex1.DK2Orders):
        def __init__(self, gate, *args, **kwargs):
            super().__init__(gate, *args, **kwargs)
            self.phase = ''
            shape, retry_allowed, gate_close = gate.shape, gate.retry_allowed, gate.close

            def shape_observed(d, ids):
                result = shape(d, ids)
                for j in windows.get(d, ()):
                    trace[d, j].update(eligible=j in ids, shape=j in result, band_flags=int(self.hits[d, j]))
                return result

            def retry_observed(d, j, night=False):
                allowed = retry_allowed(d, j, night)
                if j in windows.get(d, ()) and j in gate.watched:
                    age = d - gate.watched[j]
                    t = gate.t
                    k = d - int(night)
                    trace[d, j][self.phase + '_retry'] = dict(
                        age=age, chain=gate.chains[j], allowed=allowed, cooldown=age < t['cooldown'],
                        chain_full=bool(t['retry_max'] and gate.chains[j] >= t['retry_max']),
                        trend=bool(gate.A['e9'][k, j] > gate.A['e21'][k, j]))
                return allowed

            def close_observed(d, orders, positions, trades):
                result = gate_close(d, orders, positions, trades)
                for e in result:
                    if e[1] in windows.get(d, ()):
                        trace[d, e[1]]['close_order'] = e[5]
                return result

            gate.shape, gate.retry_allowed, gate.close = shape_observed, retry_observed, close_observed

        def top(self, ids, d, limit=None):
            ranked = super().top(ids, d, limit)
            if self.phase == 'close' and limit is None:
                signals[d].update(ranked)
            for j in windows.get(d, ()):
                info = trace[d, j]
                info[self.phase + '_rank'] = ranked.index(j) + 1 if j in ranked else None
                if self.phase == 'close':
                    info['breadth'] = self.gate.t['breadth']
            return ranked

        def morning(self, d, orders, positions, trades):
            self.phase = 'morning'
            pending_module = ex1.dk2_run.orders.js1_system.U.O
            resolve = pending_module.resolve

            def observed(A, index, plan, *args):
                entry, reason = resolve(A, index, plan, *args)
                if plan.j in windows.get(index, ()):
                    trace[index, plan.j]['pending'] = dict(
                        reason=reason, trigger=plan.level,
                        open=float(A['open'][index, plan.j]), high=float(A['high'][index, plan.j]))
                return entry, reason

            with patch.object(pending_module, 'resolve', observed):
                result = super().morning(d, orders, positions, trades)
            signals[d].update(e[1] for e in self.gate.resolved.get(d, ()) if e[2] > 0)
            return result

        def close(self, d, orders, positions, trades):
            self.phase = 'close'
            for j in windows.get(d, ()):
                position = positions.get(j)
                trace[d, j].update(positions_at_close=len(positions),
                    held=dict(side=position.side, entry=str(self.gate.days[position.d0])) if position else None)
            result = super().close(d, orders, positions, trades)
            for e in result:
                if e[1] in windows.get(d, ()):
                    trace[d, e[1]].setdefault('translated', []).append(e[5])
            return result

    return Probe


def probe_engine(execute, windows, trace, context):
    def observed(*args, **kwargs):
        result = execute(*args, **kwargs)
        for attempt in kwargs['track']['entry_attempts']:
            d = context['di'][attempt['day']]
            j = context['ci'][attempt['code']]
            if attempt.get('side') == 1 and j in windows.get(d, ()):
                fields = ('kind', 'positions', 'new_longs', 'new_all', 'same_code',
                          'priority', 'reason', 'phase', 'price', 'stop', 'equity', 'gross')
                trace[d, j].setdefault('attempts', []).append({k: attempt[k] for k in fields})
        return result
    return observed


def main():
    assert os.environ.get('RFLOW_SELECTION_ONLY') == '1'
    kn2.r05.ex5.resources(OUT)
    roster, targets, prices = read_inputs()
    seal = ex1.read(kn2.OUT / 'run_manifest.json')
    frozen = {path: digest for path, digest in seal['sources'].items() if path != ms2.SYSTEM_PATH}
    # KN2 renamed a field alias after sealing, with parity verified by its auditor.
    kn2_path = str(Path(kn2.__file__).relative_to(Path.cwd()))
    frozen.pop(kn2_path)
    assert all(Q.sha(path) == digest for path, digest in frozen.items())
    execute = kn2.engines(seal['sources'][ms2.SYSTEM_PATH])[T15]
    with (kn2.OUT / 'runs.jsonl').open() as stream:
        history = {(row['leverage'], row['seed']): row for row in map(json.loads, stream)
                   if row['arm'] == T15 and row['pool'] == 'N1'}
    context, _ = frozen_context()
    Q.OUT = OUT
    config = ex1.read(ex1.OUT / 'results.json')
    assert context['pins'] == seal['pins'] == config['pins']
    full = kn1.dk2.upstream.prepare(context, None, saved_bands=config['bands'])[:2]
    book = SimpleNamespace(context=context, theta=kn1.H.config(config['config']), frozen=ex1.frozen_rows(), full=full)
    di, ci, days = (context[k] for k in ('di', 'ci', 'days'))
    windows = defaultdict(set)
    windows_by_segment = {}
    for s in prices:
        if s['key'] not in targets:
            continue
        j = ci[s['code']]
        limit = math.sqrt(s['prev_close'] * s['peak_close'])
        dates = [d for d in range(di[s['start']], di[s['peak']] + 1)
                 if 0 < context['A']['close'][d, j] <= limit]
        windows_by_segment[s['key']] = dates, j, limit
        for d in dates:
            windows[d].add(j)

    outputs = {}
    for leverage in kn2.r05.LEVELS:
        trace, signals = defaultdict(dict), defaultdict(set)
        engine = probe_engine(execute, windows, trace, context)
        with patch.object(ex1, 'DK2Orders', probe_orders(windows, trace, signals)):
            row, ledger = kn2.replay(book, T15, ('N1', leverage, 0), None, seal['fingerprint'], engine, roster)
        reference = history[leverage, 0]
        kn2.r05.check_c1(row, reference)
        pairing = compare((Manifest.from_dict(row['manifest']), row),
                          (Manifest.from_dict(reference['manifest']), reference), lambda r: r['score']['score'])
        assert pairing['kind'] == 'diagnostic' and pairing['candidate'] == pairing['reference']
        cases = ms2.diagnose(row, ledger, signals, prices, context, roster)
        metrics = verify.verify_account(row, ledger, context, prices)
        traces = {}
        for key, (dates, j, limit) in windows_by_segment.items():
            rows = []
            for d in dates:
                A = context['A']
                close, low, prev_low, adr = (float(A[k][i, j]) for k, i in
                                            (('close', d), ('low', d), ('low', d-1), ('adr', d-1)))
                width = (close - min(low, prev_low)) / close
                rows.append(dict(trace[d, j], day=str(days[d]), close=close, limit=limit,
                                 structure_width=width, prior_adr=adr / 100,
                                 signal=j in signals[d], r05_signal=str(days[d]) in targets[key]))
            assert [r['day'] for r in rows if r['signal']] == cases[key]['timely_signal_days']
            traces[key] = rows
        outputs[leverage] = dict(comparison=pairing, metrics=metrics, cases=cases, traces=traces,
                                 row=row, status_counts=dict(Counter(c['status'] for c in cases.values())))
        print(leverage, pairing['candidate'], outputs[leverage]['status_counts'], flush=True)
    paths = (ms2.OUT / 'results.json', kn2.OUT / 'runs.jsonl', kn2.OUT / 'run_manifest.json',
             OUT.parent / 'orc1/results.json', Path(__file__))
    content = clean(dict(accounts=outputs, targets=targets, input_sha256={str(p): Q.sha(p) for p in paths},
                         rss_mib=kn2.r05.ex5.resources(OUT)))
    payload = json.dumps(content, ensure_ascii=False, allow_nan=False)
    with (OUT / 'diagnosis.json').open('x') as stream:
        print(payload, file=stream)


if __name__ == '__main__':
    main()
