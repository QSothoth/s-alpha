"""Load one selection snapshot and replay any number of bounded account cases."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, replace
from math import fsum, isclose, isfinite
from statistics import fmean
from time import perf_counter

import numpy as np

from studies.martin_luk import rflow_evaluator as evaluator
from studies.martin_luk.flow import js_harness
from studies.martin_luk.flow.r040_search import behavior, digest
from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.martin_luk.flow.rounds.E2E1.run import coverage_counts, realized_weights
from studies.martin_luk.flow.rounds.E2E2.run import taste
from studies.martin_luk.flow.rounds.E2E5.attribution import attribution, segment_days
from studies.martin_luk.flow.rounds.EX10.run import mask_digest
from studies.martin_luk.flow.rounds.KN1.run import summarize
from studies.martin_luk.flow.rounds.LK1.likeness import annual_stats, measure
from studies.martin_luk.flow.rounds.MS1.measure import mask_for
from studies.trader_replication import funnel, standard_indicators as si, systems
from studies.trader_replication.contract import Manifest, Timing, compare
from studies.trader_replication.rflow.scoring import match_score

from . import breadth_gate, cache, engine
from .engine import EntryQueueHook, GateHook, ManagerHook, RankerHook, UniverseHook
from .guard import JOBS, L1, L2, ROOT, check_dates, install_guard, preflight_check, read_json, sha256

PERIOD = ('2024-01-02', '2025-12-31')
PROFILE = ROOT / 'studies/martin_luk/flow/profile.json'
PROFILE_SHA = '8fbb86c45e392e136551d85cd7ec059d1293ebba50af48fce5d99b0fbf48a7cf'
FREEZE_SHA = '87e7f5bce40ecd6d667e90129fc86ea1d212463bc5a11e527f6de47a3f0c6b71'
INDEX_FILES = {name: cache.pf0.INDEX_FILES[name] for name in ('QQQ', 'SPY')}
INDEX_FILES['IWM'] = INDEX_FILES['QQQ'].with_name('US.IWM.csv')
EVAL_YEAR = {'forward': '2025', 'reverse-warm': '2024'}


@dataclass(frozen=True)
class Candidate:
    name: str
    model: str = 'PF1'
    fold: str = 'pooled'
    gate: GateHook = field(default_factory=GateHook)
    universe: UniverseHook = field(default_factory=UniverseHook)
    ranker: RankerHook = field(default_factory=RankerHook)
    queue: EntryQueueHook = field(default_factory=EntryQueueHook)
    manager: ManagerHook = field(default_factory=ManagerHook)
    columns: tuple = ()
    interactions: bool = False
    liquidity_square: bool = True


def account_rules(leverage, risk=.005):
    return engine.Rules(risk=risk, max_position=.30, max_gross=float(leverage[1:]), trims=(), trail='',
                        max_open=15, max_new_long=5, max_new_all=5, borrow_rate=.03, gross_cost=True,
                        maintenance=.3, buy_cost=.0005, sell_cost=.0005)


def check_ledger(ledger, panel, context, track, audit, rules, recipe):
    trades, curve = ledger['trades'], ledger['curve']
    attempts = [a for a in track['entry_attempts'] if a['reason'] == 'filled']
    by_entry = {(e['day'], e['code']): e for e in attempts}
    assert len(by_entry) == len(trades)
    known = {(d.code, d.fill.session, d.action): d for d in audit.decisions if d.action != 'open'}
    di, ci = context['di'], context['ci']
    end_fee = 0.
    for trade in trades:
        code, day = trade['code'], trade['entry']
        d, j = di[day], ci[code]
        price, stop, side = trade['fill'], trade['stop'], trade['side']
        event = trade['executions'][0]
        attempt = by_entry[day, code]
        assert price == event['price'] == attempt['price'] and stop == attempt['stop']
        fee = rules.buy_cost if side > 0 else rules.sell_cost
        exit_fee = rules.sell_cost if side > 0 else rules.buy_cost
        risk = event['shares'] * (abs(price-stop) + price*fee + stop*exit_fee)
        assert risk <= rules.risk*attempt['equity'] + 1e-10
        assert isclose(attempt['amount'], event['shares']*price, abs_tol=1e-10)
        shares = cash = 0.
        for event in trade['executions']:
            k, action = di[event['time']], event['action']
            qty, fill = event['shares'], event['price']
            buy = action in ('entry', 'add')
            shares += qty if buy else -qty
            cash += (-side*qty*fill*(1+side*fee) if buy else side*qty*fill*(1-side*exit_fee))
            if action == 'add':
                proof = di[event['proof_day']]
                assert proof == k-1 and (d < proof or recipe.manager.allow_entry_day_proof)
                assert float(panel['close'][proof, j]) >= price+recipe.manager.proof_r(event['stage'])*(price-stop)-1e-10
                assert panel['close'][proof, j] > panel['e9'][proof, j]
                assert fill == panel['open'][k, j] and event['weight_after'] <= event['target']+1e-10
            if action in engine.SALE_REASONS:
                decision = known[code, k, 'reduce' if action.endswith('_trim') else 'exit']
                assert decision.known.phase == 'close' and decision.known.session < k
                assert decision.fill.phase == 'open' and fill == panel['open'][k, j]
                assert event['signal_day'] == context['days'][decision.known.session]
                if action in engine.HALF_EXITS.values():
                    assert isclose(qty, shares, abs_tol=1e-10)
            if action == 'end':
                end_fee += qty*fill*exit_fee
        assert abs(shares) < 1e-9 and isclose(cash, trade['pnl'], abs_tol=1e-9)
    error = abs(fsum(t['pnl'] for t in trades) + end_fee - track['margin'] - (curve['equity'][-1]-1))
    assert error < 1e-8, error
    assert max(track['new']) <= rules.max_new_all and max(track['open']) <= rules.max_open
    return error, attempts


def assert_selection(row, tape):
    dates = tape['curve']['days']
    check_dates(dates)
    assert dates == sorted(set(dates)) and (dates[0], dates[-1]) == tuple(row['manifest']['period'])
    for item in tape['gate']:
        check_dates((item['cutoff'], item['day']))
        assert item['cutoff'] < item['day']
    for trade in tape['trades']:
        check_dates(trade[k] for k in ('signal_day', 'entry', 'exit'))
        assert trade['signal_day'] <= trade['entry'] <= trade['exit']
        for event in trade['executions']:
            check_dates(event.get(k) for k in ('time', 'signal_day', 'proof_day'))
    assert row['timing']['unknown'] == 0
    assert digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']


def score_account(context, panel, ledger, years):
    curve, trades = ledger['curve'], ledger['trades']
    window = None if tuple(years) == ('2024', '2025') else (years[0]+'-01-01', years[-1]+'-12-31')
    legs = [g for g in context['snap']['legs'] if g['first_date'][:4] in years
            and (window is None or g['peak_date'] <= window[1])]
    start = curve['days'][0]
    scoring = ledger
    if any(g['first_date'] == start for g in legs):
        anchor = context['days'][context['di'][start]-1]
        scoring = dict(ledger, curve=dict(days=[anchor, *curve['days']], equity=[1., *curve['equity']]))
    coverage = funnel.effective_coverage(panel, scoring, legs)
    captures = {r['key']: r for r in coverage}
    annual, behaviors = {}, {}
    equity = dict(zip(curve['days'], curve['equity'], strict=True))
    for y in years:
        own = [t for t in trades if t['entry'].startswith(y)]
        stats = funnel.trade_stats(own, invested=True)
        before = [d for d in equity if d < y+'-01-01']
        initial = equity[max(before)] if before else 1.
        ending = equity[max(d for d in equity if d.startswith(y))]
        rows = [captures[g['key']] for g in legs if g['first_date'].startswith(y)]
        annual[y] = {'return': ending/initial-1, 'segments': len(rows),
                     'effective_coverage': fmean(r['score'] for r in rows) if rows else None,
                     'payoff_invested': stats['payoff_invested'], 'win': stats['win'],
                     'short_share': sum(t['side'] < 0 for t in own)/len(own) if own else None}
        behaviors[y] = dict(behavior(panel, ledger, y), short_share=annual[y]['short_share'],
                            holding_mean=stats['days'])
    score = match_score(dict(annual=annual), context['cfg'], years, standard='v4')
    return dict(score=score, annual=annual, behavior=behaviors, captures=captures,
                capture_count=sum(r['capture'] is not None and r['capture'] >= .5 for r in coverage))


def segment_report(ledger, context, captures):
    opens = defaultdict(list)
    for trade in ledger['trades']:
        opens[trade['code']].append(context['di'][trade['entry']])
    days = context['days']
    out = {}
    for g in context['snap']['legs']:
        if g['key'] in captures:
            entries = [d for d in opens[g['code']] if g['first'] <= d <= g['peak']]
            out[g['key']] = dict(first=days[min(entries)] if entries else None,
                                 timely=any(d <= (g['first']+g['peak'])//2 for d in entries),
                                 capture=captures[g['key']]['capture'])
    return out


def likeness_scale(row):
    stat = row['trade_stats']
    returns = tuple(r['return_'] for r in row['summary']['annual'].values())
    return dict(win=stat['win_rate'], mean_win=stat['mean_win'], mean_loss=stat['mean_loss'],
                payoff=stat['payoff'], holdings=row.get('likeness', {}).get('concurrent_mean'),
                winner_peak=row['realized']['winner_peak'], drawdown=row['summary']['drawdown'],
                year_returns=returns)


def tail_losses(ledger, panel, context, buy, sell):
    losses = defaultdict(list)
    net = (1-sell)/(1+buy)
    for trade in ledger['trades']:
        d, j = context['di'][trade['entry']], context['ci'][trade['code']]
        for name in ('close', 'low'):
            mark = float(panel[name][d, j])
            if isfinite(mark) and mark > 0:
                losses[name].append(max(0., 1-mark/trade['fill']*net))
    return {name: dict(n=len(values), **dict(zip(('p95', 'p99', 'max'), map(float, np.percentile(values, [95, 99, 100])))))
            for name, values in losses.items()}


def pairing(candidate, reference):
    left, right = ((Manifest.from_dict(row['manifest']), row['summary']) for row in (candidate, reference))
    return {name: compare(left, right, lambda r, k=name: r[k])
            for name in ('v4', 'compound', 'drawdown', 'money_share', 'half')}


class Replay:
    def __init__(self, out, existing_guard=None):
        self.out = out.resolve()
        self.disk_before = preflight_check(self.out, (self.out,))
        directory, snap = cache.selection_inputs()
        self.directory = directory.resolve()
        self.guard = existing_guard or install_guard(
            self.directory, (self.out,), (L1, L2, cache.HARNESS), INDEX_FILES.values())
        if sha256(PROFILE) != PROFILE_SHA or sha256(cache.FREEZE) != FREEZE_SHA:
            raise ValueError('The scoring profile or freeze has changed')
        self.context = ctx = cache.context_data(self.directory)
        if ctx['snap'] != snap:
            raise ValueError('The context snapshot has changed')
        self.freeze = read_json(cache.FREEZE)
        self.l2_meta = read_json(L2 / 'MANIFEST.json')
        panel_path = self.panel_path = self.directory / 'selection-panel'
        self.panel = dict(ctx['A'])
        for name in ('volume', 'turnover'):
            path = panel_path / f'{name}.npy'
            if sha256(path) != ctx['pins'][str(path.relative_to(self.directory))]:
                raise ValueError(f'Frozen input checksum differs: {path}')
            self.panel[name] = np.load(path, mmap_mode='r', allow_pickle=False)
        self.features = engine.Features(self.panel)
        days = ctx['days']
        bars = {name: cache.index_bars(path, days) for name, path in INDEX_FILES.items()}
        for name in ('QQQ', 'SPY'):
            from hashlib import sha256 as hasher
            if hasher(np.stack(tuple(bars[name].values())).tobytes()).hexdigest() != self.freeze['inputs']['feature_index_sha256'][name]:
                raise ValueError(f'Index prefix checksum differs: {name}')
        self.below = {}
        for name in ('QQQ', 'IWM'):
            price = bars[name]['close']
            line = si.ema(price, 50)
            self.below[name] = np.where(np.isfinite(price) & np.isfinite(line), price < line, np.nan)
        self.market = cache.pf0.states(np.mean([cache.pf0.stage(**bars[n])[0] for n in ('QQQ', 'SPY')], axis=0))
        self.sessions = range(ctx['di'][PERIOD[0]], ctx['di'][PERIOD[1]]+1)
        self.limits = read_json(JOBS/'e2e2/manifest.json')['limits']
        self.books, self.grids = {}, {}
        self.breadth = None
        self.list_width = None
        self.seed = self.mask = None
        self.spans = segment_days(ctx)

    def book(self, universe, *, reentry=False):
        key = universe, reentry
        if key not in self.books:
            args = (self.panel, self.features, self.context['regime_cache'], self.market, self.sessions, self.limits)
            if reentry:
                screens = {}
                self.books[key] = (*universe.build(*args, reentry_screens=screens), screens)
            else:
                self.books[key] = universe.build(*args)
        return self.books[key]

    def scores(self, recipe):
        if recipe.ranker.mode == 'code_order':
            return None
        key = recipe.fold, recipe.model
        if key not in self.grids:
            record = self.l2_meta['folds'][recipe.fold].get(recipe.model)
            if record:
                source = L2 / record['file']
            else:
                record = read_json(self.out / 'fits.json')['/'.join(key)]
                source = self.out / record['file']
                if record['columns'] != [*recipe.columns, *cache.STAGES] or sha256(source) != record['sha256']:
                    raise ValueError(f'New score grid differs from its manifest: {source}')
            grid = np.load(source, mmap_mode='r', allow_pickle=False)
            if grid.shape != self.panel['close'].shape:
                raise ValueError(f'Unexpected score dimensions: {source}')
            self.grids[key] = grid
        return self.grids[key]

    def breadth_lists(self):
        if self.list_width is None:
            counts = breadth_gate.list_counts(self.panel)
            self.list_width = counts, breadth_gate.retreat_flags(counts)
        return self.list_width

    def evaluate(self, recipe, leverage, seed, *, regime=None):
        started = perf_counter()
        if self.seed != seed:
            self.seed, self.mask = seed, mask_for(self.panel['close'].shape, seed)
        if recipe.gate.mode == 'DR1' and self.breadth is None:
            close = self.panel['close']
            above = np.zeros(len(close), dtype=int)
            valid = np.zeros(len(close), dtype=int)
            for series in close.T:
                above += series > si.ema(series, 50)
                valid += np.isfinite(series) & (series > 0)
            self.breadth = np.divide(above, valid, out=np.full(len(close), np.nan), where=valid > 0)
        years = ('2024', '2025') if recipe.fold == 'pooled' else (EVAL_YEAR[recipe.fold],)
        selected = [day for day in self.context['days'] if day[:4] in years]
        period = selected[0], selected[-1]
        rules = account_rules(leverage, risk=recipe.queue.risk)
        reentry = isinstance(recipe.queue, engine.ReentryQueue)
        pending, completed, ep, *screens = self.book(recipe.universe, reentry=reentry)
        delayed = recipe.queue.mode == 'next_open'
        audit = evaluator.execution_timing()
        retreat = self.breadth_lists()[1] if recipe.gate.breadth_mode else None
        curve, trades, gate, track = engine.simulate(
            self.panel, self.features, completed if delayed else pending, ep, self.context, self.below, self.breadth,
            self.scores(recipe), self.mask, rules, period, gate_hook=recipe.gate, universe=recipe.universe,
            ranker=recipe.ranker, queue=recipe.queue, manager=recipe.manager, audit=audit,
            retreat=retreat, regime=regime, reentry_screens=screens[0] if reentry else None)
        tape = dict(curve=curve, trades=trades, margin=track['margin'])
        if reentry:
            tape['reentry'] = track['reentry']
        error, attempts = check_ledger(tape, self.panel, self.context, track, audit, rules, recipe)
        gate.audit(tape, track, rules, self.context['di'])
        tape.update(sha256=digest([trades, curve]), gate=list(gate.trace.values()))
        tape['entries'] = [dict(day=a['day'], code=a['code'], phase=a['phase'],
                                weight=a['amount']/(a['equity']-a['amount']*rules.buy_cost)) for a in attempts]
        manifest = Manifest.from_dict(js_harness.manifest(2, leverage, years, self.context, js_harness.config({}), rules))
        if delayed:
            timing = Timing('close', 'prior_close', 'next_open')
        else:
            timing = Timing(paths=(Timing('prior_close', 'prior_close', 'open'),
                                   Timing('prior_close', 'prior_close', 'intraday'),
                                   Timing('close', 'prior_close', 'next_open')))
        manifest = replace(manifest, tool='lab', period=period, timing=timing, seeds=(seed,),
                           pool=dict(manifest.pool, kind='hindsight'), code=sha256(engine.__file__),
                           costs=systems.stock_costs(rules.buy_cost, rules.sell_cost, rules.margin_rate, rules.borrow_rate))
        if regime is not None:
            manifest = replace(manifest, code=digest([manifest.code, regime.source_sha256]))
        row = score_account(self.context, self.panel, dict(tape, attempts=track['entry_attempts']), years)
        row.update(name=recipe.name, model=recipe.model, fold=recipe.fold, leverage=leverage, seed=seed,
                   manifest=manifest.to_dict(), settings=asdict(rules), ledger_sha256=tape['sha256'],
                   mask_sha256=mask_digest(self.mask), periods=dn.period_results(curve),
                   capital=dn.capital(self.panel, tape, self.context), max_daily=max(track['new']),
                   max_holdings=max(track['open']), daily_behavior=dn.behavior(self.panel, trades, self.context['di'],
                                                                              self.context['ci']),
                   timing=dict(decisions=len(audit.decisions), unknown=len(audit.path_unknown)), cash_error=error,
                   reject=dict(Counter(t['reason'] for t in track['entry_attempts'])),
                   realized=realized_weights(tape, self.panel, self.context),
                   trade_stats=annual_stats(trades), active_days=track['active_days'])
        row['summary'] = summarize(row)
        if recipe.fold == 'pooled':
            row['likeness'] = measure(tape, row)
            row['attribution'] = attribution(tape, row, self.panel, self.context, self.spans)
        row['likeness_scale'] = likeness_scale(row)
        row['taste'] = taste(tape, self.features, self.context)
        row['segments'] = segment_report(tape, self.context, row['captures'])
        row['tail_losses'] = tail_losses(tape, self.panel, self.context, rules.buy_cost, rules.sell_cost)
        assert_selection(row, tape)
        row['seconds'] = perf_counter()-started
        return row, tape


def batch(out, experiment, track, existing_guard=None):
    started = perf_counter()
    runner = Replay(out, existing_guard)
    rows, pairs = [], []
    for seed in experiment.seeds(track):
        for level in experiment.leverages:
            current = {}
            for recipe in experiment.candidates:
                row, _ = runner.evaluate(recipe, level, seed)
                current[recipe.name] = row
                rows.append(row)
                print(f'{recipe.name} {level} seed {seed} v4={row["summary"]["v4"]:.4f}', flush=True)
            if experiment.reference is not None:
                ref = current[experiment.reference]
                pairs.extend(dict(name=name, reference=experiment.reference, seed=seed, leverage=level,
                                  metrics=pairing(row, ref)) for name, row in current.items() if name != experiment.reference)
    payload = dict(name=experiment.name, track=track, accounts=rows, pairs=pairs,
                   profile_sha256=PROFILE_SHA, freeze_sha256=FREEZE_SHA,
                   guards_denied=runner.guard.denied, seconds=perf_counter()-started)
    cache.write_json(out/'experiment.json', payload)
    return payload
