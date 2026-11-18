"""Replay the three EX11 arms in C1's frozen selection-period account."""
from collections import Counter, defaultdict
from dataclasses import asdict, replace
import gzip
import math
from pathlib import Path
import resource
from statistics import fmean, stdev
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DN1 import review as accounting
from studies.martin_luk.flow.rounds.EX1.diagnose import market_states
from studies.martin_luk.flow.rounds.EX3.review import annual_concentration
from studies.martin_luk.flow.rounds.EX6 import replay as c1
from studies.trader_replication import system
from studies.trader_replication.contract import Manifest, Timing

from . import signals

H, dn, ex1, ex2, ex3, ex5 = c1.H, c1.dn, c1.ex1, c1.ex2, c1.ex3, c1.ex5
Q = H.J.Q
ROOT = Path(__file__).resolve().parent
OUT = Path('/root/replication-jobs/ex11')
KIND = system.DAILY_TIMED_SHORT
ARMS = ('C1', *signals.ARMS)
YEARS = ('2024', '2025')
STATES = ('bearish', 'neutral', 'bullish', 'unknown')


def inputs(out):
    _, snap = Q.INPUT.inputs()
    extra_bars = signals.read_etfs(snap['calendar'])
    states = market_states(snap['calendar'])
    context = c1.dk2.open_selection()
    Q.OUT = out.resolve()
    local = H.J.level_zero(context)
    prior_columns = len(local['A']['codes'])
    local['A'] = panel = signals.add_etfs(local['A'], extra_bars)
    high = panel['high'][:, prior_columns:]
    volume = panel['_stage_panel']['volume'][:, prior_columns:]
    for window, values in local['highs'].items():
        extra = np.full_like(high, np.nan)
        extra[window:] = signals.rolling(high, window, 'max')[window-1:-1]
        local['highs'][window] = np.column_stack((values, extra))
    extra = np.full_like(volume, np.nan)
    extra[1:] = signals.rolling(volume, 20, 'mean')[:-1]
    local['v20'] = np.column_stack((local['v20'], extra))
    local['ci'] = {str(code): j for j, code in enumerate(local['A']['codes'])}
    extra_digest = Q.digest({name: [[float(v) if math.isfinite(v) else None for v in row] for row in data]
                             for name, data in extra_bars.items()})
    return context, local, states, extra_digest


def resources(out):
    rss = ex5.resources(out)
    assert rss <= 700., rss
    return rss


def counts(trades):
    closed = [t for t in trades if t['why'] != 'end']
    wins = sum(t['pnl'] > 0 for t in closed)
    return dict(entries=len(trades), closed=len(closed), wins=wins, win=wins / len(closed) if closed else None,
                pnl=math.fsum(t['pnl'] for t in trades))


def trade_stats(ledger, states):
    row = {}
    for year in YEARS:
        own = [t for t in ledger['trades'] if t['entry'].startswith(year)]
        short = [t for t in own if t['side'] < 0]
        generated = [t for t in short if t['kind'] == KIND]
        row[year] = dict(share=len(short) / len(own), all=counts(own), short=counts(short),
                         generated=counts(generated), dated=counts([t for t in short if t['kind'] != KIND]),
                         states={state: dict(all=counts([t for t in own if states.get(t['entry'], 'unknown') == state]),
                                             short=counts([t for t in short if states.get(t['entry'], 'unknown') == state]),
                                             generated=counts([t for t in generated if states.get(t['entry'], 'unknown') == state]))
                                 for state in STATES})
    return row


def replay(context, arm, leverage, seed, mask, history, source, rallies):
    trace = []
    engine = dn.evaluator.simulate
    by_open = defaultdict(list)
    if arm != 'C1':
        for rally in rallies:
            if rally.eligible(signals.ARMS[arm][0]):
                by_open[rally.day + 1].append(rally)

    def simulate(panel, *args, **kwargs):
        baseline_morning = kwargs['day_book_filter']

        def morning(d, orders, positions, trades):
            old = baseline_morning(d, orders, positions, trades)
            new = []
            for rally in by_open[d]:
                order, reason = signals.opening(panel, rally, arm, mask)
                trace.append(dict(signal=str(panel['days'][rally.day]), day=str(panel['days'][d]),
                                  code=str(panel['codes'][rally.column]), resolution=reason))
                if order is not None:
                    new.append(order)
            return old + new

        if arm != 'C1':
            kwargs['day_book_filter'] = morning
        account, tracks = engine(panel, *args, **kwargs)
        submitted = {(e['day'], e['code']) for e in trace if e['resolution'] == 'submitted'}
        checked = {(str(panel['days'][d.fill.session]), d.code) for d in tracks['timing'].decisions
                   if d.action == 'open' and d.fill.phase == 'open' and d.known.phase == 'close'
                   and d.known.session + 1 == d.fill.session}
        generated = {(t['entry'], t['code']) for t in account['trades'] if t['kind'] == KIND}
        assert generated <= submitted <= checked
        return account, tracks

    with patch.object(dn.evaluator, 'simulate', simulate):
        row, ledger = c1.replay(context, history[0], history[1], source, leverage, seed, mask)
    row['arm'] = ledger['arm'] = arm
    ledger['short_orders'] = trace
    return row, ledger


def main(out=OUT):
    resources(out)
    frozen = ex1.read(ex5.OUT / 'results.json')
    upstream = ex1.read(ex1.OUT / 'results.json')
    references = ex3.seed_rows(ex5.OUT)
    old = ex3.seed_rows(ex1.OUT)
    sources = set(frozen['sources']) | {str(path.relative_to(Path.cwd())) for path in
        (ROOT / 'PREREG_CN.md', ROOT / 'signals.py', ROOT / 'run.py', ROOT / 'test_timing.py',
         Path(c1.__file__), Path(system.__file__))}
    sources = {path: Q.sha(path) for path in sorted(sources)}
    fingerprint = Q.digest(sources)
    context, local, states, extra_digest = inputs(out)
    assert context['pins'] == frozen['pins'] == upstream['pins'] and len(context['codes']) == 3433
    panel = local['A']
    days, codes = local['days'], list(map(str, panel['codes']))
    theta = H.config(upstream['config'])
    rallies = list(signals.first_rallies(panel))
    with (out / 'signals.jsonl').open('x') as stream:
        for rally in rallies:
            dn.write_row(stream, dict(**asdict(rally), code=codes[rally.column], signal=days[rally.day],
                                      breakdown=days[rally.break_day]))
    written = {}
    paired = {}

    with ((out / 'runs.jsonl').open('x') as runs,
          gzip.open(out / 'ledgers.jsonl.gz', 'xt', compresslevel=3) as saved):

        def one(arm, lev, seed=0, mask=None):
            history = (theta, old[ex2.OLD, 'L0', lev])
            row, ledger = replay(context, arm, lev, seed, mask, history, fingerprint, rallies)
            reference = references['C1', 'L0', lev]
            if arm == 'C1' and seed == 0:
                for key in ('ledger_sha256', 'annual', 'score', 'captures', 'settings', 'capital', 'proof'):
                    assert Q.digest(row[key]) == Q.digest(reference[key]), (lev, key)
            assert Q.digest(row['settings']) == Q.digest(reference['settings'])
            assert row['max_daily'] <= 6 and row['max_holdings'] <= 15
            manifest = Manifest.from_dict(row['manifest'])
            assert manifest.seeds == (seed,) and manifest.hindsight and manifest.period[-1] == signals.LAST
            manifest = replace(manifest, tool='EX11', pool={**manifest.pool, 'id': 'C1-L0-plus-SMH-IBIT'},
                               data={**manifest.data, 'digest': Q.digest([manifest.data['digest'], extra_digest])})
            if arm != 'C1':
                manifest = replace(manifest, timing=Timing(paths=(*manifest.timing.paths,
                                                                      Timing('close', 'close', 'next_open'))))
            row['manifest'] = manifest.to_dict()
            row['cash_error'], row['cash_attribution'] = accounting.cash_audit(ledger, row, local)
            accounting.score_audit(ledger, row, local)
            row['by_year'] = trade_stats(ledger, states)
            row['concentration_by_year'] = annual_concentration(ledger)
            row['short_exits'] = dict(Counter(t['why'] for t in ledger['trades'] if t['kind'] == KIND))
            row['short_orders'] = dict(Counter(e['resolution'] for e in ledger['short_orders']))
            row['short_admission'] = dict(Counter(e['reason'] for e in ledger['attempts'] if e['kind'] == KIND))
            base = row if arm == 'C1' else written['C1', lev, seed]
            row['comparison'] = ex5.compare_diagnostic(row, base)
            row['rss_mib'] = resources(out)
            written[arm, lev, seed] = {key: row[key] for key in ('score', 'manifest', 'comparison', 'by_year')}
            dn.write_row(runs, row)
            dn.write_row(saved, ledger)
            print(arm, lev, seed, f'{row["score"]["score"]:.6f}',
                  row['by_year']['2025']['short']['entries'], f'{row["rss_mib"]:.1f} MiB', flush=True)
            return row['comparison']

        for lev in ex2.LEVERAGES:
            for arm in ARMS:
                one(arm, lev)
        for lev in ex2.LEVERAGES:
            pairs = {}
            for arm in signals.ARMS:
                base = written[arm, lev, 0]['comparison']
                if base['candidate'] >= base['reference'] + 3.:
                    pairs[arm] = {0: base}
            if pairs:
                for seed in dn.SEEDS[1:]:
                    rng = np.random.default_rng(1000 + seed)
                    raw = rng.random(context['A']['close'].shape) < .02
                    mask = np.zeros(panel['close'].shape, bool)
                    for j, code in enumerate(codes):
                        if code in context['ci']:
                            mask[:, j] = raw[:, context['ci'][code]]
                        elif code in signals.ETFS:
                            mask[:, j] = rng.random(len(days)) < .02
                    del raw
                    one('C1', lev, seed, mask)
                    for arm, values in pairs.items():
                        values[seed] = one(arm, lev, seed, mask)
            paired[lev] = {}
            for arm, by_seed in pairs.items():
                gaps = [r['candidate'] - r['reference'] for r in by_seed.values()]
                paired[lev][arm] = dict(values=by_seed, mean=fmean(gaps), se=stdev(gaps) / len(gaps)**.5,
                                         positive=sum(gap > 0 for gap in gaps))

    with (out / 'results.json').open('x') as stream:
        dn.write_row(stream, dict(account_count=len(written), cutoff=signals.LAST, selection_only=True,
                                 fingerprint=fingerprint, sources=sources, panel_pins=context['pins'],
                                 etf_sha256=extra_digest, codes=codes, pairs=paired, rss_mib=resources(out),
                                 full_c1={lev: references['C1', 'full', lev]['score'] for lev in ex2.LEVERAGES}))


if __name__ == '__main__':
    main()
