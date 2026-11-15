"""R039 independent event-vector arithmetic and actual truncated execution."""
import argparse
import math
import resource
import sys

import numpy as np

from studies.martin_luk.flow import r039_execute as X, r035_values as V, r036_check as C

P, R, OUT = X.P, X.R, X.OUT


def numbers():
    A, snap, cfg, pins = X.setup()
    B = P.with_etf(A)
    cases = []
    for name, profiles in R.P.read(OUT / 'stage_a.json').items():
        cases += [(f'{name}-{lev}-level0', row, B) for lev, row in profiles.items()]
    for filename, prefix in (('diagnosis.json', 'diag-'), ('execution.json', '')):
        if (OUT / filename).exists():
            for name, profiles in R.P.read(OUT / filename).items():
                cases += [(f'{prefix}{name}-{lev}-level{level}', row, A)
                    for lev, levels in profiles.items() for level, row in levels.items() if level != '0']
    if (OUT / 'components.json').exists():
        cases += [(f'component-S-{lev}-level2', row, A) for lev, row in R.P.read(OUT / 'components.json').items()]
    result = {}
    for key, row, market in cases:
        saved = R.P.read(OUT / f'work/{key}.json')
        ac, rules = saved['account'], saved['rules']
        value = V.measure(market, ac, rules, snap['legs'], cfg)
        value['score'], value['score_annual'] = C.score(ac, value, snap['legs'], cfg)
        C.close(value['score'], row['score']['score'])
        C.close(value['peak_gross'], row['peak_gross'])
        for y in P.YEARS:
            C.close(value['score_annual'][y]['score'], row['score']['annual'][y]['score'])
            for part, score in value['score_annual'][y]['parts'].items():
                C.close(score, row['score']['annual'][y]['parts'][part]['score'])
            for k in ('inside', 'outside', 'inside_return', 'outside_return', 'return'):
                C.close(value['annual'][y][k], row['attribution'][y][k])
        for leg in row['layers']['segments']:
            for field in ('capture', 'max_weight'):
                C.close(value['captures'][leg['key']][field], leg[field])
        result[key] = dict(score=value['score'], annual=value['score_annual'], captures=value['captures'])
        print('independent', key, flush=True)
    P.write('independent_values.json', dict(cases=result, frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


class IndependentList:
    """Rebuild eligibility from resolved trades each call, without mutable watch state."""
    def __init__(self, A, rules, retention=20, names=None):
        self.A, self.rules, self.retention, self.names = A, rules, retention, names
        self.days, self.codes = list(map(str, A['days'])), list(map(str, A['codes']))
        self.di = {s: i for i, s in enumerate(self.days)}

    def __call__(self, d, orders, positions, trades):
        last = {}
        for t in trades:
            if t['side'] > 0:
                last[t['code']] = t
        out = list(orders)
        for code in sorted(last):
            t = last[code]
            if t['why'] not in ('stop', 'gap_stop', 'close_stop', 'trail') or (self.names is not None and code not in self.names):
                continue
            stop = self.di[t['exit']]
            j = self.codes.index(code)
            if d <= stop or j in positions:
                continue
            if self.retention is not None and (d - stop > self.retention or
                    not np.all(self.A['e9'][stop:d+1, j] > self.A['e21'][stop:d+1, j])):
                continue
            c, low = float(self.A['close'][d, j]), float(self.A['low'][d, j])
            if not math.isfinite(c + low) or min(c, low) <= 0:
                continue
            if not (c > self.A['high'][d-1, j] or any(low <= self.A[k][d, j] < c for k in ('e9', 'e21'))):
                continue
            if any(e[1] == j and e[2] > 0 for e in out):
                continue
            adr = float(self.A['adr'][d-1, j])
            cap = min(.05, adr / 200) if math.isfinite(adr) else .05
            width = max(.01, min(cap, abs(c - low) / c))
            mult = .25 * abs(c - c * (1-width)) / c / self.rules.risk / float(self.A['e8_scale'][d])
            out.append(((0, (10**6, d, code)), j, 1, c, c * (1-width), 'r039_retry', None, None, .30, mult))
        return sorted(out, key=lambda e: e[0])


def replay_checks():
    from studies.martin_luk.flow import r039_candidates as B
    from studies.martin_luk.flow.r029_verify import events
    A, snap, cfg, pins = X.setup()
    checked, rotations = [], {}
    for lev in X.LEVELS:
        sources = B.L.books(A, snap, cfg, lev)
        sources['S'] = B.s_book(A, sources)
        for name, source in B.CANDIDATES.items():
            book, meta, rules, picks = sources[source]
            base = X.policy(rules, 'PE')
            A['_focus_picks'] = picks
            offered = P.execution_book(A, book, base, 'D25')
            gate = IndependentList(A, base)
            victims = []
            def observe(frame, event, arg):
                if event == 'call' and frame.f_code.co_filename == R.wf05_engine.__file__ and frame.f_code.co_name == 'close_part':
                    v, parent = frame.f_locals, frame.f_back
                    if v.get('why') == 'rotate' and parent.f_code.co_name == 'take' and parent.f_locals.get('kind') == 'r039_retry':
                        q = v['q']
                        victims.append(dict(day=str(A['days'][v['d']]), code=str(A['codes'][q.j]),
                            entry=str(A['days'][q.d0]), shares=float(v['size']), price=float(v['price']),
                            pnl=float(q.cash + q.size * v['price'] * (1-base.sell_cost)),
                            incoming=str(A['codes'][parent.f_locals['j']])))
            sys.setprofile(observe)
            try:
                ac, _ = R.E.simulate(A, offered, base, meta, snap['end'], close_book_filter=gate)
            finally:
                sys.setprofile(None)
            full = R.P.read(OUT / f'work/{name}-{lev}-level2.json')['account']
            assert not list(P.D.D.D.Q.differences(ac, full)), (name, lev, 'independent complete replay')
            checked.append(dict(name=name, lev=lev, kind='full_account'))
            rotations[name + '-' + lev] = victims
            print('independent complete replay', name, lev, len(victims), 'retry rotations', flush=True)
            if lev != 'L2.8':
                continue
            for cut in ('2024-09-30', '2025-09-30'):
                stop = list(map(str, A['days'])).index(cut) + 1
                short = {k: (v[:stop] if isinstance(v, np.ndarray) and k != 'codes' else v)
                    for k, v in A.items() if k not in ('_acceleration_cache', '_entry_rank')}
                short['_stage_panel'] = {k: v[:stop] for k, v in A['_stage_panel'].items()}
                short['_focus_picks'] = {d: v for d, v in picks.items() if d <= cut}
                short['_qqq_ohlcv'] = {k: v[:stop] if isinstance(v, list) else v for k, v in A['_qqq_ohlcv'].items()}
                got, _ = R.E.simulate(short, offered[:stop], base, meta, cut, close_book_filter=IndependentList(short, base))
                assert not list(P.D.D.D.Q.differences(events(got, cut), events(full, cut))), (name, cut)
                np.testing.assert_allclose(got['curve']['equity'], [v for d, v in zip(full['curve']['days'], full['curve']['equity']) if d <= cut], rtol=1e-9, atol=1e-9)
                checked.append(dict(name=name, lev=lev, kind='physical_prefix', cut=cut))
                print('physical prefix', name, cut, flush=True)
    P.write('replay_checks.json', dict(cases=checked, retry_rotations=rotations, frozen_inputs=pins,
        boundary='frozen nominations/crossfit constants; market arrays physically truncated; no new fit',
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


def baselines():
    A, snap, cfg, pins = X.setup()
    result = {}
    for lev in X.LEVELS:
        for name in ('H4', 'v5'):
            rules = P.D.D.configuration(snap, cfg, name, lev)
            book, meta, rules = P.D.D.native_book(A, snap, rules, name)
            assert not rules.probe_ema_priority
            ac, _ = R.E.simulate(A, book, rules, meta, snap['end'])
            expected = P.D.D.D.load(name, lev)['account']
            assert not list(P.D.D.D.Q.differences(ac, expected)), (name, lev, 'default baseline')
            result[name + '-' + lev] = P.summarize(A, snap, cfg, ac, rules, book)
            print('default exact', name, lev, result[name + '-' + lev]['score']['score'], flush=True)
    P.write('baseline_checks.json', dict(cases=result, frozen_inputs=pins,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('numbers', 'replay_checks', 'baselines'))
    globals()[parser.parse_args().action]()
