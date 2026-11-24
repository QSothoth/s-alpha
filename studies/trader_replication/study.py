"""The generic replication loop of skills/trader-replication, shared by every trader study.

A new trader implements arrays, universe, ordered nightly signal and trade; shared build composes entries,
regime and allocation. Existing build overrides remain legacy. Both return (entries, rules, mask, pool).
Rounds are data (notes/rounds/R*.json); new files validate their layer and upstream gate evidence before loading
market data. Random-entry results remain diagnostics; frozen legacy rounds retain their historical selectors:

    round      run notes/rounds/<name>.json: candidates on top of a base configuration, each against same-pool
               random entry, ledger fidelity (signal-day hits and trades actually bought) and his behaviour; the
               choice follows the round's gates and objective and never carries a worse configuration
    diagnose   for each of his dated longs, the furthest step the system reached (signal, stop rule, market
               filter, daily cap, room, bought) and the top trades
    robust     neighbours of the chosen configuration, start-date shifts and doubled costs (reported only)
    final      the configuration in all three markets: years, placebo, equal-weight holding, trade counts
    three      the three-layer replay: his tickers and days with his own results, with our execution, and ours
    score      his behaviour scoreboard: bought / hits, trades per year and day, holding days (winners and losers
               apart), win rate, average win / loss, concentration, start-date spread, returns by year vs his

The A dict holds (days x codes) float arrays 'open', 'high', 'low', 'close', 'to20', 'adr', 'has' and 1-D 'days',
'codes', plus 'market'.  Entries follow system.simulate.  Martin Luk's own studies/martin_luk/replicate.py is the
first case; `studies.trader_replication.martin` adapts it and checks this module against its R74 reports.
"""
from __future__ import annotations

from dataclasses import fields, replace
from datetime import date, timedelta
import json
from pathlib import Path

import numpy as np

from studies.trader_screens import screens as S

from . import fidelity as F, ledger as L, negations as N, system as Y
from . import allocation, features as FT, fidelity as F, ledger as L, negations as N, panels, regime as RG, system as Y
from .config import Config, plain, validate_switch

STEPS = ('no_signal', 'no_entry', 'market_filter', 'daily_cap', 'no_room', 'traded')
COSTS = {'us': (.0005, .0005), 'hk': (.0016, .0016), 'cn': (.00076, .00126)}
PREFIX = {'us': 'US.', 'hk': 'HK.', 'cn': ''}


def lag(x, n=1):
    """Value n rows earlier (False / NaN on the first rows)."""
    out = np.zeros_like(x) if x.dtype == bool else np.full_like(x, np.nan, dtype=float)
    if n < len(x):
        out[n:] = x[:-n]
    return out


def merged(base, change):
    """A configuration with `change` applied; nested option dicts (rule_opts, ...) are merged one level deep."""
    out = dict(base)
    for k, v in change.items():
        out[k] = dict(base.get(k) or {}, **v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def bounded_stop(fill, stop, width, stop_min):
    """A causal order's stop: at most width and at least stop_min under the fill (no level: the width)."""
    if not np.isfinite(stop):
        stop = fill * (1 - width)
    return min(max(stop, fill * (1 - width)), fill * (1 - stop_min))


def with_next_session(A):
    """A with one more session that has no bars yet.  Whatever a build reads on that row is known at the last
    close, so the orders resting for the next session come out of the code that decides every earlier one."""
    F = A['F']
    last = date.fromisoformat(str(A['days'][-1])[:10])
    following = last + timedelta(days=3 if last.weekday() == 4 else 2 if last.weekday() == 5 else 1)
    days = np.append(np.asarray(A['days']).astype(str), following.isoformat())
    blank = np.full((1, F.c.shape[1]), np.nan)
    panel = {key: np.vstack([value, blank]) for key, value in (
        ('open', F.o), ('high', F.h), ('low', F.l), ('close', F.c), ('volume', F.v), ('turnover', F.turnover),
        ('raw_close', F.raw))}
    ahead = S.Feat(dict(panel, days=days, codes=A['codes']), A['market'], copy=False)
    ahead.p, ahead.listing, ahead.floor = {}, F.listing, F.floor
    benchmarks = {symbol: {field: np.append(values, np.nan) for field, values in bars.items()}
                  for symbol, bars in (A.get('benchmarks') or {}).items()}
    return dict(days=days, codes=A['codes'], market=A['market'], F=ahead, open=ahead.o, high=ahead.h, low=ahead.l,
                close=ahead.c, turnover=ahead.turnover, raw=ahead.raw, volume=ahead.v, to20=ahead.to20,
                adr=ahead.adr, has=np.isfinite(ahead.c), **({'benchmarks': benchmarks} if benchmarks else {}))


def ew_hold(A, pool, seg, lagged=False):
    """Equal-weight daily-rebalanced holding of the pool names between ISO dates.  lagged=False keeps the
    historical figure, which holds day t's return on names in day t's pool (a pool that reads day t's close is
    look-ahead: it overstates the benchmark); lagged=True uses the pool as of t-1."""
    c = A['close']
    if lagged:
        pool = lag(pool)
    with np.errstate(invalid='ignore', divide='ignore'):
        r = np.where(pool & np.isfinite(lag(c)), c / lag(c) - 1, np.nan)
    m = (A['days'] >= seg[0]) & (A['days'] <= seg[1])
    return float(np.prod(1 + np.nan_to_num(np.nanmean(r[m], axis=1))) - 1)


def year_trades(tr, y):
    t = [x for x in tr if x['entry'][:4] == y]
    win = [x['ret'] for x in t if x['ret'] > 0]
    loss = [x['ret'] for x in t if x['ret'] <= 0]
    return dict(n=len(t), wins=len(win), losses=len(loss), win=len(win) / len(t) if t else None,
                avg_win=float(np.mean(win)) if win else None, avg_loss=float(np.mean(loss)) if loss else None,
                exp_r=float(np.mean([x['r'] for x in t])) if t else None)


def bought(A, tr, located):
    """How many located trades the system actually opened on a day of their window (same stock, long)."""
    ours = {(t['code'], t['entry']) for t in tr if t['side'] > 0}
    return sum(any((str(A['codes'][j]), str(A['days'][d])) in ours for d in range(a, b + 1))
               for _, j, a, b in located)


def behaviour(curve, dates, tr, sessions=None):
    """What his account looks like from the outside: counts, holding days split by winners and losers, win rate,
    average win / loss, and concentration (entry weight of each new position, open positions per day)."""
    n = len(dates)
    years = max(n / 252, 1e-9)
    ret = np.array([t['ret'] for t in tr]) if tr else np.zeros(0)
    win = ret > 0
    out = dict(trades=len(tr), per_year=len(tr) / years, per_day=len(tr) / max(n, 1),
               win=float(win.mean()) if len(ret) else None,
               avg_win=float(ret[win].mean()) if win.any() else None,
               avg_loss=float(ret[~win].mean()) if (~win).any() else None,
               days_win=float(np.mean([t['days'] for t in tr if t['ret'] > 0])) if win.any() else None,
               days_loss=float(np.mean([t['days'] for t in tr if t['ret'] <= 0])) if (~win).any() else None,
               median_days_win=float(np.median([t['days'] for t in tr if t['ret'] > 0])) if win.any() else None,
               median_days_loss=float(np.median([t['days'] for t in tr if t['ret'] <= 0])) if (~win).any() else None)
    if len(ret):
        pos = np.sort(ret[win])[::-1]
        out['top10_share'] = float(pos[:max(1, len(tr) // 10)].sum() / pos.sum()) if win.any() and pos.sum() > 0 \
            else None                         # share of the winners' sum made by the best tenth of all trades
    di = {str(d): i for i, d in enumerate(dates)}
    weights, open_ = [], np.zeros(n)
    for t in tr:
        i0, i1 = di.get(t['entry']), di.get(t['exit'])
        if i0 is None:
            continue
        open_[i0:(i1 if i1 is not None else n)] += 1
        ex = t.get('executions')
        if ex:
            eq = curve[i0 - 1] if i0 > 0 else 1.0
            weights.append(ex[0]['shares'] * ex[0]['price'] / eq)
    if weights:
        out.update(entry_weight_mean=float(np.mean(weights)), entry_weight_max=float(np.max(weights)))
    out['open_mean'] = float(open_.mean()) if n else None
    out['open_max'] = int(open_.max()) if n else None
    return out


def gap(ours, his):
    """Mean absolute log ratio between our behaviour and his, over the measures he published (lower = more like
    him); a win rate counts as the log of the odds ratio."""
    parts = {}
    for k in ('per_year', 'avg_win', 'avg_loss', 'days_win', 'days_loss'):
        a, b = ours.get(k), his.get(k)
        if a is not None and b is not None and a * b > 0:
            parts[k] = abs(float(np.log(abs(a) / abs(b))))
    a, b = ours.get('win'), his.get('win')
    if a is not None and b is not None and 0 < a < 1 and 0 < b < 1:
        parts['win'] = abs(float(np.log(a / (1 - a)) - np.log(b / (1 - b))))
    return (float(np.mean(list(parts.values()))) if parts else None), parts


def success_facts(st, tr, val, drop, gate, *, card):
    """What success.judge reads, from the window run (stats with behaviour, trades), the 2026 run, the window run
    without the best two and the gate's check verdicts.  Rule 3's all-trade mean and longest hold are over closed
    trades ('end' rows only value open positions)."""
    closed = [t for t in tr if t['why'] != 'end']
    ret = np.array([t['ret'] for t in closed], float)
    days = [t['days'] for t in closed]
    b = dict(st['behaviour'], days_mean=float(np.mean(days)) if days else None,
             max_days=float(max(days)) if days else None)
    return dict(gate=dict(gate), win=float((ret > 0).mean()) if len(ret) else None, closed=len(closed),
                per_year=b['per_year'], behaviour={k: b.get(k) for k in card['behaviour']},
                years=st.get('by_year', {}),
                counts={y: sum(t['entry'].startswith(y) for t in tr) for y in st.get('by_year', {})},
                total=st['total'], placebo_median=st['placebo']['median'], validate_total=val['total'],
                validate_placebo_median=val['placebo']['median'], total_drop2=drop['total'])


class Study:
    """One trader's market-only facade. Existing build overrides remain legacy."""
    id = ''
    name = ''
    ledger: Path = None              # notes/trades.csv
    cutoff = ''                      # ledger split, written into the first round's pre-registration
    full = ('2024-01-02', '2026-10-16')
    root: Path = None                # studies/<id>
    home = ('us',)                   # markets he trades (rounds tune only here)
    his = {}                         # year -> his published numbers (ret, win, avg_win, avg_loss, days_win, ...)
    his_behaviour = {}               # behaviour targets for gap() when not per year
    draws = 100                      # placebo draws for a carried configuration and final
    screen_draws = 50                # placebo draws while screening a round's candidates
    base = {}                        # the configuration a round with base ["", "base"] starts from

    # ----- trader-specific -----
    def arrays(self, market, upto=None, mode=None):
        """The market's A dict from studies.trader_data (panels); `upto` cuts it after that ISO day; `mode` frozen /
        live (default: TRADER_DATA_MODE)."""
        raise NotImplementedError

    allocation_defaults = dict(cooldown=10, daily_cap='fills')
    entry_timing = 'next_open'
    config_layers = {}

    @property
    def legacy(self):
        return type(self).build is not Study.build

    def universe(self, A, cfg):
        """Day x stock eligibility, known before the session; traders normally override."""
        return lag(np.isfinite(A['close']) & (A['close'] > 0))

    def signal(self, A, pool, cfg):
        """Ordered codes for EVERY calendar night (including empty nights and warmup)."""
        raise NotImplementedError

    def entries(self, A, picks, cfg):
        """Default long execution: next open with the prior night's low, or same-night close.

        Intraday stop touches are conservative same-day exits. No next-day low
        determines an opening stop. Overrides consume these exact nominations.
        """
        options = cfg['trade']
        timing = options.get('entry', self.entry_timing)
        if timing not in ('next_open', 'close'):
            raise ValueError('entry must be next_open or close')
        col = {str(code): j for j, code in enumerate(A['codes'])}
        out = [[] for _ in A['days']]
        for night, codes in picks.items():
            day = night+1 if timing == 'next_open' else night
            if day >= len(out):
                continue
            for rank, code in enumerate(codes):
                j = col[code]
                fill = float(A['open' if timing == 'next_open' else 'close'][day, j])
                stop = float(A['low'][night, j])
                if options.get('stop_pct') is not None:
                    stop = fill*(1-options['stop_pct'])
                if not (np.isfinite(fill) and fill > 0 and np.isfinite(stop) and 0 < stop < fill):
                    continue
                out[day].append((rank, j, 1, fill, stop, 'signal',
                    stop if timing == 'next_open' and A['low'][day, j] <= stop else None))
        return out

    def trade(self, cfg):
        options = plain(cfg['trade'])
        known = {f.name for f in fields(Y.Rules)}
        values = {k: v for k, v in options.items() if k in known}
        values.update(options.get('rule_opts', {}))
        buy_cost, sell_cost = COSTS[options.get('_market', 'us')]
        values.setdefault('buy_cost', buy_cost)
        values.setdefault('sell_cost', sell_cost)
        if options.get('entry', self.entry_timing) == 'next_open':
            values.setdefault('intraday_kinds', ('signal',))
        return Y.rules_with(Y.Rules(), **values)

    def regime(self, A, cfg):
        switch = cfg['switch']
        if A.get('market') not in self.home or not ('spec' in switch or switch.get('controls')):
            return None
        A['_regime_spec'] = plain(switch.get('spec', {}))
        return RG.states(A, A['_regime_spec'])

    def signal_mask(self, A, picks):
        mask = np.zeros(A['close'].shape, bool)
        col = {str(code): j for j, code in enumerate(A['codes'])}
        for night, codes in picks.items():
            for code in codes:
                mask[night, col[code]] = True
        return mask

    def allocate(self, A, picks, cfg, *, entries, rules):
        options = dict(self.allocation_defaults, **plain(cfg['allocate']))
        selected = allocation.nominations(picks, cooldown=options['cooldown'])
        timing = cfg['trade'].get('entry', self.entry_timing)
        col = {str(code): j for j, code in enumerate(A['codes'])}
        admitted = {t: {col[c] for c in cs} for t, cs in selected.items()}
        entries = [[e for e in row if e[1] in admitted.get(d-(timing == 'next_open'), set())]
                   for d, row in enumerate(entries)]
        switch = cfg['switch']
        controls = switch.get('controls', ()) if 'regime' in A else ()
        if controls:
            validate_switch(switch, (self.root/'notes/RULES_CN.md').read_text())
            entries = allocation.switch_entries(A, entries, controls)
        if options['daily_cap'] == 'offers':
            entries = allocation.offers(entries, options.get('max_new', 0))
        return entries, allocation.policy(rules, options)

    def build(self, A, cfg, trace=None):
        """Compose the facade; signal is the only source of ordered nominations."""
        cfg = Config(cfg, self.config_layers)
        runtime = plain(cfg)
        runtime['trade']['_market'] = A.get('market', 'us')
        cfg = Config(runtime, self.config_layers)
        for key in ('_regime_spec', 'regime', 'allocation_max_open', 'allocation_rotate', '_facade_trace'):
            A.pop(key, None)
        pool = self.universe(A, cfg)
        if pool.shape != A['close'].shape or pool.dtype != bool:
            raise ValueError('universe must be a day x stock boolean array')
        picks = self.signal(A, pool, cfg)
        if set(picks) != set(range(len(A['days']))):
            raise ValueError('signal must contain every calendar night, including empty nights')
        known = set(map(str, A['codes']))
        for row in picks.values():
            if not isinstance(row, (list, tuple)) or len(set(row)) != len(row) or set(row)-known:
                raise ValueError('signal must return ordered, unique, known codes')
        states = self.regime(A, cfg)
        if states is not None:
            A['regime'] = states['label']
            A['regime'] = self.named(A, pool, 'regime')
        entries, rules, mask = self.entries(A, picks, cfg), self.trade(cfg), self.signal_mask(A, picks)
        if trace is not None:
            trace.update(raw=entries, filtered=entries, picks={t: list(row) for t, row in picks.items()})
            trace.update(A.get('_facade_trace', {}))
        entries, rules = self.allocate(A, picks, cfg, entries=entries, rules=rules)
        if trace is not None:
            trace['capped'] = entries
        return entries, rules, mask, pool

    def market_gate(self, A, cfg):
        """Per day: whether the market filter lets new longs in that day (None: no filter)."""
        return None

    daily_cap = 'engine'             # 'engine': the engine counts successful new longs (Rules.max_new_long);
                                     # 'build': build() keeps the day's first max_new entries (Martin R74)
    trail_always_active = False      # the named exit signal enforces the displayed trail before engine arming

    def ep_mask(self, A, cfg):
        """Days x codes: his EP signal, for studies whose entries do not carry the kind 'ep' (None: by kind)."""
        return None

    def own_floor(self, cfg, turnover, price):
        """cfg with the pool floors it sets itself lowered to (turnover, price) where they are higher (the floors
        built into the board's setups follow Feat.floor, set by common.py)."""
        out = dict(cfg)
        for k in ('pool', 'ep_pool'):
            if k in cfg or k == 'pool':
                p = dict(cfg.get(k) or {})
                p['turnover'] = min(p.get('turnover', 20e6), turnover)
                p['price'] = min(p.get('price', 5.0), price)
                out[k] = p
        return out

    def own_stop_off(self, cfg, mode):
        """cfg with his own handling of wide stops (skip wider than k ADR, cap at a percentage) taken out, for the
        common stop rule (common.py) that replaces it; `mode` is that rule's 'cap' or 'skip'."""
        return dict(cfg, stop_adr={}, stop_cap=0.0) if cfg.get('stop_adr') or cfg.get('stop_cap') else cfg

    lists_orders = False             # True: next_orders lists what rests for the session after the last close

    def next_orders(self, A, cfg):
        """(orders, conditional) on with_next_session(A)'s last row: the orders already resting for that session
        and the setups that can only be decided during it (each {'setup', 'at'})."""
        raise NotImplementedError

    def named(self, A, pool, name):
        """Day arrays the engine reads by name (exit / trim signals, risk scales) that A does not hold."""
        if name == 'regime':
            if name in A:
                return A[name]
            return RG.states(A, A['_regime_spec'])['label']
        raise KeyError(name)

    def pool_dependent(self, name):
        return False

    def robust_variants(self, cfg):
        """Neighbours of cfg for robust(): name -> change.  The default nudges the account rules."""
        ro = cfg.get('rule_opts', {})
        v = {'base': {}, 'costs x2': {'rule_opts': {'buy_cost': .001, 'sell_cost': .001}}}
        for k, f in (('risk', .8), ('risk', 1.25)):
            if k in ro:
                v[f'{k} x{f}'] = {'rule_opts': {k: ro[k] * f}}
        if cfg.get('max_new'):
            v['max_new -1'] = {'max_new': max(1, cfg['max_new'] - 1)}
            v['max_new +1'] = {'max_new': cfg['max_new'] + 1}
        if 'max_open' in ro and ro['max_open']:
            v['max_open -2'] = {'rule_opts': {'max_open': max(1, ro['max_open'] - 2)}}
            v['max_open +2'] = {'rule_opts': {'max_open': ro['max_open'] + 2}}
        return v

    starts = ('2024-01-02', '2024-02-01', '2024-03-01', '2024-04-01', '2024-07-01', '2025-01-02')

    # ----- paths -----
    @property
    def reports(self):
        return self.root / 'reports'

    @property
    def out(self):
        """Where this module writes (the Martin self-check reads his reports and writes elsewhere)."""
        return self.reports

    @property
    def rounds(self):
        return self.root / 'notes' / 'rounds'

    @property
    def negations(self):
        return self.root / 'notes' / 'NEGATIONS.json'

    # ----- shared pieces -----
    def trades(self):
        from . import preference as P
        path = Path(self.ledger)
        anchor = getattr(self, 'root', None)
        if anchor is not None:
            anchor = Path(anchor)
            if anchor.parent.name == 'studies':
                anchor = anchor.parent.parent
            P.ensure_no_symlink_under(anchor, path)
        else:
            P.resolve_pref_path(path.parent, path.name)
        return L.load(path)

    def located(self, A, trades, dated=True):
        """His longs on the panel (dated ones only by default)."""
        loc = F.locate([t for t in trades if t.side == 'long'], A['days'], A['codes'],
                       prefix=PREFIX.get(A['market'], ''), has=A['has'])[0]
        return [x for x in loc if x[0].dated] if dated else loc

    def ledger_sets(self, A):
        sel, val = L.split(self.trades(), self.cutoff)
        return self.located(A, sel), self.located(A, val)

    def config(self, report, key='chosen'):
        if not report:
            return dict(self.base)
        res = json.loads((self.reports / report).read_text(encoding='utf-8'))
        return res['chosen_config'] if key == 'chosen' else res['configs'][key]

    def px(self, A):
        return dict(open=A['open'], high=A['high'], low=A['low'], close=A['close'], dates=A['days'], codes=A['codes'],
                    kind_pools=A.get('kind_pools'),
                    **{k: A[k] for k in ('allocation_max_open', 'allocation_rotate', 'resting_orders',
                                         'resting_rank_mode') if k in A})

    def ema_inputs(self, A, pool, rules):
        """Every array the rules read by name, built on demand through named()."""
        names = {rules.trail, rules.trail_after_trim, rules.trail_alt, rules.exit_signal, rules.short_exit_signal,
                 rules.trim_signal, rules.trim_signal2,
                 rules.risk_scale, rules.trail_alt_days, rules.unit_adr}
        names |= {o.get('trail', '') for o in rules.management_by_kind.values()}
        names |= set(rules.short_targets)
        names |= {getattr(rules, k, '') for k in ('add_signal', 'trim_day_signal', 'proof_add_signal',
                                                'proof_confirm_signal', 'rotate_score')}
        names |= set(getattr(rules, 'named_inputs', ()))
        release = allocation.release_options(rules.release)
        rotate = allocation.rotate_options(rules.rotate)
        if release:
            names.add(release['line'])
        if rotate:
            names.update((rotate['below_line'], rotate['score']))
        names |= {k for k in ('regime', 'allocation_max_open', 'allocation_rotate') if k in A}
        for k in names:
            if k and (k not in A or self.pool_dependent(k)):
                A[k] = self.named(A, pool, k)
        return {k: A[k] for k in names if k and k in A}

    def run(self, A, entries, seg, pool, rules, placebo=None, audit=False, track=None):
        """(stats, trades): the real run with bootstrap R interval, and (placebo > 0) its rank among same-pool
        random entries with the same stop widths; track: system.simulate's per-session record."""
        placebo = self.draws if placebo is None else placebo
        px, ema = self.px(A), self.ema_inputs(A, pool, rules)
        curve, dates, tr = Y.simulate(px, ema, rules, entries, *seg, audit=audit, track=track)
        st = Y.stats(curve, dates, tr)
        r = np.array([t['r'] for t in tr]) if tr else np.zeros(1)
        boots = np.random.default_rng(0).choice(r, (2000, len(r))).mean(axis=1)
        st['ci_r'] = [float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))]
        if placebo:
            st['placebo'] = Y.placebo_rank(px, ema, rules, entries, *seg, pool, draws=placebo)
        if audit:
            st['behaviour'] = behaviour(curve, dates, tr)
            st['_curve'] = curve
        return st, tr

    def his_targets(self):
        """Behaviour targets: his_behaviour, else the mean of his published years."""
        if self.his_behaviour:
            return dict(self.his_behaviour)
        keys = ('per_year', 'win', 'avg_win', 'avg_loss', 'days_win', 'days_loss')
        out = {}
        for k in keys:
            v = [y[k] for y in self.his.values() if y.get(k) is not None]
            if v:
                out[k] = float(np.mean(v))
        return out

    def year_gap(self, by_year):
        """Mean absolute log ratio of (1 + ours) / (1 + his) over his published years we cover."""
        v = [abs(float(np.log((1 + by_year[y]) / (1 + h['ret'])))) for y, h in self.his.items()
             if y in by_year and h.get('ret') is not None and 1 + by_year[y] > 0]
        return float(np.mean(v)) if v else None

    def evaluate(self, A, cfg, ls, lv, placebo=None):
        entries, rules, mask, pool = self.build(A, cfg)
        st, tr = self.run(A, entries, self.full, pool, rules, placebo, audit=True)
        rs, rv = F.recall(mask, ls, A['has']), F.recall(mask, lv, A['has'])
        st['fidelity'] = dict(select=[rs['hits'], rs['n']], validate=[rv['hits'], rv['n']])
        st['bought'] = dict(select=[bought(A, tr, ls), len(ls)], validate=[bought(A, tr, lv), len(lv)])
        st['signals_per_day'] = F.width(mask, A['days'], *self.full)
        y = st['by_year']
        st['min_year'] = float(min(y.values()))
        st['min_2024_2025'] = float(min(y['2024'], y['2025'])) if y.get('2026', 0) > 0 and '2025' in y else -9.0
        st['behaviour_gap'], st['behaviour_parts'] = gap(st['behaviour'], self.his_targets())
        st['year_gap'] = self.year_gap(y)
        st.pop('_curve', None)
        return st, tr

    # ----- the choice -----
    @staticmethod
    def score(st, objective):
        """Higher is better."""
        if objective in st and isinstance(st[objective], (int, float)):
            return st[objective]
        hits = lambda k, i=None: sum(x[0] for x in st[k].values()) if i is None else st[k][i][0]
        if objective == 'bought':
            return (hits('bought'), st['total'])
        if objective == 'bought_select':
            return (hits('bought', 'select'), st['total'])
        if objective == 'hits':
            return (hits('fidelity'), st['total'])
        if objective == 'hits_select':
            return (hits('fidelity', 'select'), st['total'])
        if objective == 'behaviour':
            return -(st['behaviour_gap'] if st['behaviour_gap'] is not None else 9.0)
        if objective == 'his_years':
            return -(st['year_gap'] if st['year_gap'] is not None else 9.0)
        raise ValueError(objective)

    @staticmethod
    def passes(st, ref, gates):
        """Gate names: 'placebo' (full-period total above the placebo median), 'hits' / 'bought' (ledger hits /
        trades bought, selection + validation, at least the reference's), 'behaviour' (behaviour gap no larger
        than the reference's; 'behaviour+X': at most X larger), 'positive' (every year positive), 'width<=N' (median signals a day at most N), 'win<=X' (win rate of the closed trades at most X)."""
        fails = []
        for g in gates:
            if g == 'placebo' and not st['total'] > st['placebo']['median']:
                fails.append('placebo')
            elif g in ('hits', 'bought'):
                key = 'fidelity' if g == 'hits' else 'bought'
                if sum(x[0] for x in st[key].values()) < sum(x[0] for x in ref[key].values()):
                    fails.append(g)
            elif g == 'behaviour' and (st['behaviour_gap'] or 9) > (ref['behaviour_gap'] or 9) + 1e-12:
                fails.append('behaviour')
            elif g.startswith('behaviour+') and (st['behaviour_gap'] or 9) > (ref['behaviour_gap'] or 9) + float(g[10:]) + 1e-12:
                fails.append(g)                        # behaviour gap at most this much above the reference's
            elif g == 'positive' and min(st['by_year'].values()) <= 0:
                fails.append('positive')
            elif g.startswith('width<=') and st['signals_per_day']['median'] > float(g[7:]):
                fails.append(g)                        # median signals a day above his workload
            elif g.startswith('win<=') and not (st.get('win') is not None and st['win'] <= float(g[5:])):
                fails.append(g)                        # the engineering gate's win-rate ceiling, as a round gate
        return fails

    def round(self, name):
        """Run notes/rounds/<name>.json: {"stage", "base": [report, key | "chosen"], "ref", "objective",
        "gates", "candidates": {key: changes}, "market"}; results in reports/<name lower-case>.json.  Candidates
        that fail a gate or score below the reference go into the negation register."""
        from . import pipeline
        path = self.rounds / f'{name}.json'
        spec = json.loads(path.read_text(encoding='utf-8'))
        report, key = spec['base']
        original = self.config(report, key)
        legacy_paths = json.loads(Path(__file__).with_name('legacy_rounds.json').read_text())
        relative = str(path.resolve().relative_to(Path(__file__).resolve().parents[2])) \
            if path.resolve().is_relative_to(Path(__file__).resolve().parents[2]) else ''
        legacy = legacy_paths.get(relative) == pipeline.sha(path) and 'layer' not in spec
        gate_results = None
        if not legacy:
            pipeline.validate_round(spec, original)
            if not spec.get('pipeline'):
                raise ValueError('new round requires a pipeline evidence JSON path')
            gate_results = json.loads((self.root/spec['pipeline']).read_text())
            original = plain(Config(original, self.config_layers))
        validation = pipeline.validate_round(spec, original, legacy=legacy, gates=gate_results)
        merge = merged if legacy else pipeline._merge
        base = merge(original, spec.get('base_change', {}))   # a declared correction of the base
        cfgs = {k: merge(base, v) for k, v in spec['candidates'].items()}
        ref = spec['ref']
        cfgs[ref] = base
        objective = spec.get('objective', 'min_2024_2025')
        gates = spec.get('gates', ['placebo', 'hits'] if legacy else ['hits'])
        if not legacy and 'placebo' in gates:
            raise ValueError('random baselines are diagnostics, not new-round vetoes')
        market = spec.get('market', self.home[0])
        A = self.arrays(market)
        ls, lv = self.ledger_sets(A)
        out = dict(name=name, stage=spec.get('stage', ''), base=spec['base'], configs=cfgs, full={},
                   objective=objective, gates=gates, market=market)
        if not legacy:
            out['pipeline'] = validation
        draws = spec.get('draws', self.screen_draws)
        for k, cfg in cfgs.items():
            st, _ = self.evaluate(A, cfg, ls, lv, placebo=draws)
            out['full'][k] = st
            self.print_row(name, k, st)
        res = out['full']
        fails = {k: self.passes(res[k], res[ref], gates) for k in cfgs if k != ref}
        ok = [k for k in fails if not fails[k]]
        best = max(ok + [ref], key=lambda k: self.score(res[k], objective))     # never carry a worse system
        while draws < self.draws:                  # the carried configuration gets the full placebo
            st, _ = self.evaluate(A, cfgs[best], ls, lv, placebo=self.draws)
            st['placebo_screen'] = res[best]['placebo']
            res[best] = st
            self.print_row(name, best + f' ({self.draws} draws)', st)
            if best == ref or not self.passes(st, res[ref], gates):
                break
            fails[best] = self.passes(st, res[ref], gates)
            ok.remove(best)
            best = max(ok + [ref], key=lambda k: self.score(res[k], objective))
        out.update(chosen=best, chosen_config=cfgs[best], failed_gates=fails)
        print(name, 'chosen', best, objective, self.score(res[best], objective), flush=True)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f'{name.lower()}.json').write_text(json.dumps(out, indent=1, default=float), encoding='utf-8')
        for k, why in fails.items():
            if k == best:
                continue
            reason = 'gates: ' + ', '.join(why) if why else 'objective below ' + best
            N.add(self.negations, dict(round=name, stage=spec.get('stage', ''), candidate=k,
                                       change=spec['candidates'][k], base=spec['base'], chosen=best,
                                       reason=reason, objective=objective,
                                       evidence=self.evidence(res[k], res[best]), base_config=base))
        if self.negations.exists():
            N.render(self.negations, self.name)
        self.update_scoreboard(name, best, res[best], res[ref], ref)
        return out

    @staticmethod
    def evidence(st, best):
        keep = ('total', 'by_year', 'win', 'per_year', 'behaviour_gap', 'year_gap')
        return dict(**{k: st.get(k) for k in keep}, placebo_median=st['placebo']['median'],
                    bought=st['bought'], fidelity=st['fidelity'], best_total=best['total'])

    def print_row(self, tag, k, st):
        b = st['behaviour']
        print(tag, k, f"full {st['total']:+.3f} dd {st['maxdd']:.2f} placebo med {st['placebo']['median']:+.3f} "
              f"rank {st['placebo']['rank']:.2f} n/yr {st['per_year']:.0f} win {st['win']:.3f} "
              f"avg {st['avg_win']:+.3f}/{st['avg_loss']:+.3f} hold {b['days_win']}/{b['days_loss']}",
              'years', {a: round(v, 3) for a, v in st['by_year'].items()}, 'hits', st['fidelity'],
              'bought', st['bought'], 'gap', st['behaviour_gap'] and round(st['behaviour_gap'], 3), flush=True)

    # ----- scoreboard -----
    @property
    def scoreboard(self):
        return self.root / 'notes' / 'SCOREBOARD.json'

    def update_scoreboard(self, name, key, st, ref_st, ref):
        rows = json.loads(self.scoreboard.read_text(encoding='utf-8')) if self.scoreboard.exists() else []
        rows = [r for r in rows if r['round'] != name]
        rows.append(dict(round=name, chosen=key, ref=ref, **self.board_row(st)))
        rows.sort(key=lambda r: int(''.join(ch for ch in r['round'] if ch.isdigit()) or 0))
        self.scoreboard.write_text(json.dumps(rows, indent=1, default=float), encoding='utf-8')
        self.render_scoreboard(rows)

    @staticmethod
    def board_row(st):
        b = st['behaviour']
        return dict(total=st['total'], by_year=st['by_year'], maxdd=st['maxdd'], placebo_median=st['placebo']['median'],
                    placebo_rank=st['placebo']['rank'], bought=st['bought'], hits=st['fidelity'],
                    per_year=b['per_year'], per_day=b['per_day'], win=b['win'], avg_win=b['avg_win'],
                    avg_loss=b['avg_loss'], days_win=b['days_win'], days_loss=b['days_loss'],
                    entry_weight_mean=b.get('entry_weight_mean'), open_mean=b.get('open_mean'),
                    top10_share=b.get('top10_share'), behaviour_gap=st['behaviour_gap'], year_gap=st['year_gap'])

    def render_scoreboard(self, rows):
        pct = lambda x: '—' if x is None else f'{x:+.0%}'
        num = lambda x, f='{:.1f}': '—' if x is None else f.format(x)
        his = self.his_targets()
        yrs = sorted({y for r in rows for y in r['by_year']} | set(self.his))
        head = ['轮次', '带入', '买到他的票（选择 / 验证）', '信号日命中', '笔数 / 年', '笔数 / 天', '持有天数 赢 / 亏（均值）',
                '胜率', '平均赚 / 亏', '单笔仓位均值', '同时持仓', '行为差距'] + [f'{y} 收益' for y in yrs] + ['安慰剂中位 / 排位']
        lines = [f'# {self.name} 记分板', '',
                 '每轮自动写入（`studies.trader_replication.study`）；行为各项是门槛，不能比参照差。全部是样本内。', '',
                 '| ' + ' | '.join(head) + ' |', '|' + '---|' * len(head)]
        hisrow = ['他本人', '', '', '', num(his.get('per_year'), '{:.0f}'), '', f"{num(his.get('days_win'))} / "
                  f"{num(his.get('days_loss'))}", num(his.get('win'), '{:.0%}'),
                  f"{pct(his.get('avg_win'))} / {pct(his.get('avg_loss'))}", '', '', ''] + \
                 [pct(self.his.get(y, {}).get('ret')) for y in yrs] + ['']
        lines.append('| ' + ' | '.join(hisrow) + ' |')
        for r in rows:
            b, h = r['bought'], r['hits']
            cells = [r['round'], r['chosen'], f"{b['select'][0]}/{b['select'][1]}，{b['validate'][0]}/{b['validate'][1]}",
                     f"{h['select'][0]}/{h['select'][1]}，{h['validate'][0]}/{h['validate'][1]}",
                     num(r['per_year'], '{:.0f}'), num(r['per_day'], '{:.2f}'),
                     f"{num(r['days_win'])} / {num(r['days_loss'])}", num(r['win'], '{:.0%}'),
                     f"{pct(r['avg_win'])} / {pct(r['avg_loss'])}", num(r['entry_weight_mean'], '{:.0%}'),
                     num(r['open_mean']), num(r['behaviour_gap'], '{:.2f}')] + \
                    [pct(r['by_year'].get(y)) for y in yrs] + [f"{pct(r['placebo_median'])} / {r['placebo_rank']:.2f}"]
            lines.append('| ' + ' | '.join(cells) + ' |')
        (self.root / 'notes' / 'SCOREBOARD_CN.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    # ----- reports on a chosen configuration -----
    def diagnose(self, report, key='chosen', market=None):
        """For each of his dated longs (inside the full period): the furthest step reached on a day of its window,
        his place among the day's filtered entries, and our result when we traded it; top names and trades."""
        cfg = self.config(report, key)
        A = self.arrays(market or self.home[0])
        trace = {}
        entries, rules, mask, pool = self.build(A, cfg, trace)
        st, tr = self.run(A, entries, self.full, pool, rules, placebo=0)
        ours = {(t['code'], t['entry']): t for t in tr}
        sets = {k: [{e[1] for e in lst} for lst in trace[k]] for k in ('raw', 'filtered', 'capped')}
        rows = []
        for t, j, a, b in self.located(A, self.trades(), dated=False):
            if not t.dated or t.entry_date < self.full[0]:
                continue
            code, best, ours_t, n_day, place = str(A['codes'][j]), 0, None, None, None
            for d in range(a, b + 1):
                k = 0
                if mask[d, j]:
                    k = 1
                    if j in sets['raw'][d]:
                        k = 2
                        if j in sets['filtered'][d]:
                            k = 3
                            if j in sets['capped'][d]:
                                k = 4
                                if (code, str(A['days'][d])) in ours:
                                    k = 5
                                    ours_t = ours[(code, str(A['days'][d]))]
                if k >= 3 and (place is None or k > best):
                    order = [e[1] for e in sorted(trace['filtered'][d], key=lambda e: e[0])]
                    n_day, place = len(order), order.index(j) + 1
                best = max(best, k)
            rows.append(dict(id=t.id, ticker=t.ticker, date=t.entry_date, his_r=t.r_multiple, his_outcome=t.outcome,
                             step=STEPS[best], our_r=ours_t and round(ours_t['r'], 2),
                             our_ret=ours_t and round(ours_t['ret'], 3), our_days=ours_t and ours_t['days'],
                             our_why=ours_t and ours_t['why'], entries_that_day=n_day, his_place=place))
            rows[-1]['input_days'] = [dict(day=str(A['days'][d]),
                **{nm: bool(trace[nm][d, j]) for nm in self.trace_masks(trace)},
                prior_adr=float(A['adr'][d - 1, j]), prior_turnover=float(A['to20'][d - 1, j]),
                gap=float(A['open'][d, j] / A['close'][d - 1, j] - 1),
                relative_turnover=float(A['turnover'][d, j] / A['to20'][d - 1, j])) for d in range(a, b + 1) if d > 0]
        by_year = {}
        for r in rows:
            y = by_year.setdefault(r['date'][:4], {k: 0 for k in STEPS})
            y[r['step']] += 1
        pnl = {}
        for t in tr:
            y = pnl.setdefault(t['entry'][:4], {})
            y[t['code']] = y.get(t['code'], 0.0) + t['pnl']
        top = {y: sorted(v.items(), key=lambda x: -x[1])[:10] for y, v in pnl.items()}
        out = dict(report=report, by_year=by_year, rows=rows, top_names=top, stats={k: v for k, v in st.items()})
        for r in rows:
            print('DIAG', {k: v for k, v in r.items() if k != 'input_days'})
        print('DIAG by year', by_year)
        print('DIAG top names', {y: [(c, round(v, 3)) for c, v in x] for y, x in top.items()})
        for t in sorted(tr, key=lambda t: -t['pnl'])[:15]:
            print('DIAG top trade', {k: (round(v, 3) if isinstance(v, float) else v) for k, v in t.items()})
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f'diagnose_{self.tag(report, key)}.json').write_text(
            json.dumps(out, indent=1, default=float), encoding='utf-8')
        return out

    @staticmethod
    def tag(report, key):
        """Report file suffix: the round report's stem, plus the key when it is not the chosen one."""
        stem = Path(report).stem or 'base'
        return stem if key == 'chosen' else f'{stem}_{key}'

    @staticmethod
    def trace_masks(trace):
        return [k for k, v in trace.items() if isinstance(v, np.ndarray) and v.dtype == bool and v.ndim == 2]

    def robust(self, report, key='chosen'):
        """Real runs only (no placebo): neighbours of the knobs, start-date shifts, doubled costs.  Reported,
        never used to choose."""
        cfg = self.config(report, key)
        A = self.arrays(self.home[0])
        out = {'report': report, 'config': cfg, 'variants': {}, 'starts': {}}
        for name, change in self.robust_variants(cfg).items():
            entries, rules, mask, pool = self.build(A, merged(cfg, change))
            st = self.run(A, entries, self.full, pool, rules, placebo=0)[0]
            out['variants'][name] = {k: st[k] for k in ('total', 'maxdd', 'per_year', 'win', 'by_year')}
            print('ROBUST', name, f"full {st['total']:+.3f} dd {st['maxdd']:.2f}",
                  {a: round(b, 3) for a, b in st['by_year'].items()}, flush=True)
        entries, rules, mask, pool = self.build(A, cfg)
        for start in self.starts:
            st = self.run(A, entries, (start, self.full[1]), pool, rules, placebo=0)[0]
            out['starts'][start] = {k: st[k] for k in ('total', 'maxdd', 'by_year')}
            print('ROBUST start', start, f"full {st['total']:+.3f} dd {st['maxdd']:.2f}",
                  {a: round(b, 3) for a, b in st['by_year'].items()}, flush=True)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f'robust_{self.tag(report, key)}.json').write_text(json.dumps(out, indent=1, default=float),
                                                                    encoding='utf-8')
        return out

    # ----- research CLI of a study without a dated ledger (moved from studies/dan_zanger, P5 batch B) -----
    research_segments = ()           # ((name, (start, end)), ...): validate() runs these; success() reads 'window'
                                     # and 'validate'
    research_final = ()              # when set, final() runs these segments in every market instead
    success_card = None              # gate.judge card of success()
    success_used_validate = ''       # the rounds that had already looked at the validate segment

    def segments(self, report, key, segs, markets=('us',)):
        cfg = self.config(report, key)
        out = {'report': report, 'config': cfg}
        for market in markets:
            A = self.arrays(market)
            entries, rules, mask, pool = self.build(A, cfg)
            for nm, seg in segs:
                st, tr = self.run(A, entries, seg, pool, rules, audit=True)
                st.pop('_curve', None)
                st['ew_hold_lagged'] = ew_hold(A, pool, seg, lagged=True)
                st['trades_by_year'] = {y: year_trades(tr, y) for y in sorted(st['by_year'])}
                st['why'] = {w: sum(t['why'] == w for t in tr) for w in sorted({t['why'] for t in tr})}
                st['top'] = sorted(({k: t[k] for k in ('code', 'entry', 'exit', 'ret', 'r', 'why')} for t in tr),
                                   key=lambda t: -t['ret'])[:10]
                out[f'{market}_{nm}'] = st
                b = st['behaviour']
                print(market, nm, f"total {st['total']:+.3f} dd {st['maxdd']:.2f} placebo median "
                      f"{st['placebo']['median']:+.3f} rank {st['placebo']['rank']:.2f} ew {st['ew_hold_lagged']:+.3f}",
                      {a: round(v, 3) for a, v in st['by_year'].items()}, 'n', st['trades'],
                      'win', st['win'] and round(st['win'], 3), 'avg', st.get('avg_win'), st.get('avg_loss'),
                      'hold', b['days_win'], b['days_loss'], flush=True)
            del A
        return out

    def validate(self, report, key='chosen'):
        out = self.segments(report, key, self.research_segments)
        self.write(f'validate_{self.tag(report, key)}.json', out)

    def success(self, report, key='chosen'):
        """Current P1 success checks. Same-pool random and drop-two replays are diagnostics;
        historical reports retain their original verdicts. reports/success_<tag>.json.
        """
        from . import gate as G
        segs = dict(self.research_segments)
        WINDOW, VALIDATE, CARD = segs['window'], segs['validate'], self.success_card
        cfg = self.config(report, key)
        A = self.arrays('us')
        entries, rules, mask, pool = self.build(A, cfg)
        st, tr = self.run(A, entries, WINDOW, pool, rules, audit=True)
        curve = st.pop('_curve')
        days = A['days'][(A['days'] >= WINDOW[0]) & (A['days'] <= WINDOW[1])]
        span = [str(days[0]), str(days[-1])] if len(curve) == len(days) else ['?', '?']
        pin = panels.pinned()
        checks = dict(data=G.check_data(panels.TAG, A.get('digest'), span, pin['tag'], pin['markets'].get('us'),
                                        WINDOW, A['days']),
                      fills=G.check_fills(A, tr), lookahead=G.check_lookahead(self, cfg, 'us', full=A))
        val, _ = self.run(A, entries, VALIDATE, pool, rules)
        drop, _ = self.run(A, G.drop_top(A, entries, tr), WINDOW, pool, rules, placebo=0)
        ours = success_facts(st, tr, val, drop, {k: v['ok'] for k, v in checks.items()}, card=CARD)
        rows = G.judge(CARD, ours)
        out = dict(report=report, key=key, config=cfg, card=CARD, used_validate=self.success_used_validate, ours=ours,
                   rules=[dict(rule=r, ok=ok, why=why) for r, ok, why in rows], passed=G.passed(rows),
                   gate=checks, by_year=st['by_year'], maxdd=st['maxdd'], behaviour=st['behaviour'],
                   trades_by_year={y: year_trades(tr, y) for y in sorted(st['by_year'])},
                   why={w: sum(t['why'] == w for t in tr) for w in sorted({t['why'] for t in tr})},
                   top=sorted(({k: t[k] for k in ('code', 'entry', 'exit', 'ret', 'days', 'why')} for t in tr),
                              key=lambda t: -t['ret'])[:10],
                   drop2=dict(total=drop['total'], by_year=drop['by_year']))
        for r, ok, why in rows:
            print('SUCCESS', r, 'pass' if ok else 'FAIL', why, flush=True)
        self.write(f'success_{self.tag(report, key)}.json', out)
        return out

    def write(self, name, out):
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / name).write_text(json.dumps(out, indent=1, default=float), encoding='utf-8')

    def final(self, report, key='chosen', markets=('us', 'hk', 'cn')):
        """The configuration in all three markets: full period and calendar years against same-pool random
        entries and equal-weight holding of the pool, trade counts by year, and (home market) ledger hits."""
        if self.research_final:
            out = self.segments(report, key, self.research_final, markets)
            self.write(f'final_{self.tag(report, key)}.json', out)
            return out
        res = json.loads((self.reports / report).read_text(encoding='utf-8')) if report else {}
        cfg = self.config(report, key)
        out = {'report': report, 'chosen': res.get('chosen', key), 'config': cfg, 'his': self.his}
        for market in markets:
            A = self.arrays(market)
            entries, rules, mask, pool = self.build(A, cfg)
            st, tr = self.run(A, entries, self.full, pool, rules)
            span = A['days'][(A['days'] >= self.full[0]) & (A['days'] <= self.full[1])]
            st['data_span'] = [str(span[0]), str(span[-1])]
            years = sorted(st['by_year'])
            st['ew_hold_pool'] = ew_hold(A, pool, self.full)
            st['ew_hold_by_year'] = {y: ew_hold(A, pool, (f'{y}-01-01', f'{y}-12-31')) for y in years}
            st['ew_hold_lagged'] = ew_hold(A, pool, self.full, lagged=True)
            st['ew_hold_lagged_by_year'] = {y: ew_hold(A, pool, (f'{y}-01-01', f'{y}-12-31'), lagged=True)
                                            for y in years}
            st['trades_by_year'] = {y: year_trades(tr, y) for y in years}
            st['why'] = {w: sum(t['why'] == w for t in tr) for w in sorted({t['why'] for t in tr})}
            if market == self.home[0]:
                ls, lv = self.ledger_sets(A)
                rs, rv = F.recall(mask, ls, A['has']), F.recall(mask, lv, A['has'])
                st['fidelity'] = {k: {a: b for a, b in r.items() if a != 'per_trade'}
                                  for k, r in (('select', rs), ('validate', rv))}
                st['signals_per_day'] = F.width(mask, A['days'], *self.full)
                st['bought'] = dict(select=[bought(A, tr, ls), len(ls)], validate=[bought(A, tr, lv), len(lv)])
            out[market] = st
            print('FINAL', market, f"full {st['total']:+.3f} dd {st['maxdd']:.2f} placebo median "
                  f"{st['placebo']['median']:+.3f} rank {st['placebo']['rank']:.2f} ew {st['ew_hold_pool']:+.3f}",
                  'years', {a: round(b, 3) for a, b in st['by_year'].items()},
                  'ew years', {a: round(b, 3) for a, b in st['ew_hold_by_year'].items()},
                  'trades', {y: (v['n'], v['win'] and round(v['win'], 3)) for y, v in st['trades_by_year'].items()},
                  flush=True)
            del A
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f'final_{self.tag(report, key)}.json').write_text(
            json.dumps(out, indent=1, default=float), encoding='utf-8')
        return out

    def his_entry(self, A, d, j, cfg):
        """Layer two of the three-layer replay: his ticker on his day, entered with our execution.  The default
        buys the close with the stop at the day's low, at least 1% and at most 5% below (an engine entry tuple)."""
        c, l = A['close'][d, j], A['low'][d, j]
        if not (np.isfinite(c) and np.isfinite(l) and c > 0):
            return None
        stop = min(max(l, c * .95), c * .99)
        return (0.0, j, 1, c, stop, 'his')

    def three(self, report, key='chosen'):
        """Three-layer replay on his dated longs: (1) his own result from the ledger, (2) his ticker and day with
        our execution (his_entry + our exits and sizing, no daily cap, every trade sized on its own), (3) our
        system.  (1) vs (2) is execution, (2) vs (3) selection."""
        cfg = self.config(report, key)
        A = self.arrays(self.home[0])
        entries, rules, mask, pool = self.build(A, cfg)
        st3, tr3 = self.run(A, entries, self.full, pool, rules, placebo=0, audit=True)
        located = [x for x in self.located(A, self.trades()) if x[0].entry_date >= self.full[0]]
        mine = [[] for _ in range(len(A['days']))]
        di = {str(d): i for i, d in enumerate(A['days'])}
        for t, j, a, b in located:
            d = di.get(t.entry_date)
            if d is None:
                continue
            e = self.his_entry(A, d, j, cfg)
            if e is not None:
                mine[d].append(e)
        alone = replace(rules, max_open=0, max_new_long=0, max_gross=1e9, max_position=1e9,
                        feedback=0, risk_scale='', margin_rate=0.0)
        st2, tr2 = self.run(A, mine, self.full, pool, alone, placebo=0, audit=True)
        rows2 = {(t['code'], t['entry']): t for t in tr2}
        per = []
        for t, j, a, b in located:
            x = rows2.get((str(A['codes'][j]), t.entry_date))
            per.append(dict(id=t.id, ticker=t.ticker, date=t.entry_date, setup=t.setup, his_outcome=t.outcome,
                            his_r=t.r_multiple, our_r=x and round(x['r'], 2), our_ret=x and round(x['ret'], 3),
                            our_days=x and x['days'], our_why=x and x['why']))
        his = [t for t, *_ in located]
        lay1 = dict(n=len(his), wins=sum(t.outcome == 'win' for t in his), losses=sum(t.outcome == 'loss' for t in his),
                    r_known=[t.r_multiple for t in his if t.r_multiple is not None], published=self.his)
        r2 = [p['our_r'] for p in per if p['our_r'] is not None]
        ret2 = [p['our_ret'] for p in per if p['our_ret'] is not None]
        lay2 = dict(n=len(r2), mean_r=float(np.mean(r2)) if r2 else None, median_r=float(np.median(r2)) if r2 else None,
                    win=float(np.mean([x > 0 for x in ret2])) if ret2 else None,
                    mean_ret=float(np.mean(ret2)) if ret2 else None, behaviour=st2['behaviour'],
                    sum_r=float(np.sum(r2)) if r2 else None)
        r3 = [t['r'] for t in tr3]
        lay3 = dict(n=len(tr3), mean_r=float(np.mean(r3)) if r3 else None, total=st3['total'], by_year=st3['by_year'],
                    behaviour=st3['behaviour'], bought=bought(A, tr3, located))
        out = dict(report=report, config=cfg, layer1=lay1, layer2=lay2, layer3=lay3, per_trade=per)
        print('THREE layer1', {k: v for k, v in lay1.items() if k != 'published'})
        print('THREE layer2', {k: v for k, v in lay2.items() if k != 'behaviour'})
        print('THREE layer3', {k: v for k, v in lay3.items() if k != 'behaviour'})
        for p in per:
            print('THREE', p)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f'three_{self.tag(report, key)}.json').write_text(
            json.dumps(out, indent=1, default=float), encoding='utf-8')
        return out

    def stale_negations(self, report, key='chosen'):
        """Negations made under a base configuration that has since changed (to retest)."""
        return N.stale(self.negations, self.config(report, key))


# ----- setup studies shared by the breakout traders

EP = dict(gap=.10, rvol=0.0, near=None, far_low=None)   # gap >= 10% (his "ideally 10% or more"); the rest optional
BRKV = dict(rvol=2.0, up_adr=1.0, listing=False)   # "obvious to an 8-year-old": a wide-range up day on huge volume
PP = dict(gain=1.0, flag=10, depth=.25)     # up 100% within 40 days, then a flag of at most 25% (Minervini's power play)

# ----- v5 (skills/trader-replication v5.1): opt-in causal kinds, preference ranking and resting-order reservation.
# A configuration without these keys never reaches the code below, so every legacy round replays bit for bit.
# Causal kinds: the pattern is read on the prior close (row d uses only rows <= d-1), the order rests at a pivot
# known the night before (a buy-stop, filled at max(open, pivot) when the day trades through it), the stop is a
# level known at the fill, and a day whose low reaches that stop counts as stopped the same day (day_exit = stop):
# no close, low, volume or turnover of the entry day decides membership, fill, stop or ranking.  The EP kind is
# decided at the open (the gap is the day's first price) and filled there, with a stop known at the open; with
# ep_orh_adr (v5.2) it is bought through a resting buy-stop that many ADRs (t-1) above the open, filled when the day
# trades through it.  Order within the day (v5.2 gate 1): what fills at the 9:30 open (OPEN_FIRST priority prefix)
# is settled before any order that only touches its level later in the day.
CAUSAL_KINDS = ('vcp_c', 'pp_c', 'brk_c', 'pb_c', 'ep_c')
VCP_C = dict(tight=10.0)                              # the legacy 'vcp' contraction, last 5-day range <= tight %
PP_C = dict(gain=1.0, flag=10, depth=.25)             # the legacy 'pp' power play
BRK_C = dict(near=.10, tight=15.0, pivot_near=None)   # within `near` of the 52-week high, 10-day range <= tight %,
                                                      # (pivot_near) the close within that of the 10-day high pivot
EP_C = dict(gap=.10, near=None, far_low=None, quiet=None, escape=None,   # open gap >= gap; prior-close structure
            escape_on='high')                         # only (escape n: opens over the prior n-day high, or with
                                                      # escape_on 'close' over the highest of the prior n closes)
# moved unchanged from the trader studies (P5 batch C): their causal kinds' defaults
POP_C = dict(tight=2.5, reach=1.0)  # contracted (10-day range <= tight ADRs, the board's value) and closed at or
                                    # under the higher of the 10 / 20 EMA, within `reach` ADRs of it
FINE_C = dict(tight=2.0)     # v5: the fine list's contraction, 5-day range <= tight ADRs (the list's other
                             # conditions are the pool's screens: cfg['pool'] above200 / near / atr50_max)
FLAG_C = dict(tight=3.0)     # v5: the right side within `tight` ADRs over 10 days (the board's value)
VOL_RANK = (40, 252, 20)     # v5 vol40_rank252: his scan's "40-day average volume in the top of the last year"
                             # (window, look-back, the fewest earlier values ranked against: the panel starts 2023-01)
STOP_REFS = ('l1', 'lo5', 'lo10')                     # prior low, 5- / 10-day low as of the prior close
FEATURES_V5 = ('to20', 'adr', 'rs', 'dist_hi252', 'off_lo252', 'above_sma200', 'above_sma50', 'range10_pct',
               'range10_adr', 'vol10_50', 'ret21', 'ret63', 'ret126', 'dist_ema20_adr')
CLOSE_READS = ('rvol', 'heavy')                       # options of legacy kinds that read the day's own volume
EP_CLOSE_READS = (*CLOSE_READS, 'green', 'cloc_min', 'vol_mult')
CLOSE_MODES = ('close', 'close_causal')
OPEN_FIRST = 1e8       # priority prefix of a causal order filled at the 9:30 open: it dominates the intraday orders'
                       # (priorities are scores of a few units, a kind_order step of 1e7, 1e6 for a missing score), so
                       # the engine's take() settles the open batch before any order that only touches later (v5.2)
TIE_RS = .05           # weight of the prior-close RS percentile (0..1) added to the preference score: it breaks the
                       # coarse five-bin ties and near-ties by relative strength, not by ticker column (v5.2)


def json_digest(value):
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


class SetupStudy(Study):
    """Setups as masks on the daily panel, causal resting orders, preference ranking and the common short
    levels.  A trader subclasses it with his own identity, ledger, configuration and stages."""
    causal_kinds = CAUSAL_KINDS     # a subclass adds its own kinds here (the library is causal_pattern)
    short_library = ''              # a SHORT_LIBRARY name: the short side; '' = the common r200 / gap200 levels

    @staticmethod
    def stop_buffers(cfg):
        default = cfg.get('stop_buffer_adr', 0.)
        overrides = cfg.get('stop_buffer_adr_by_kind', {})
        if not isinstance(overrides, dict):
            raise ValueError('stop_buffer_adr_by_kind must map setup names to ADR buffers')
        for key, value in [('stop_buffer_adr', default), *(
            (f'stop_buffer_adr_by_kind.{kind}', value) for kind, value in overrides.items()
        )]:
            if not isinstance(value, (int, float, np.integer, np.floating)) or not np.isfinite(value) or value < 0:
                raise ValueError(f'{key} must be finite and nonnegative')
        return default, overrides

    def causal_options(self, cfg, names):
        modes = cfg.get('entry_by_kind', {})
        for kind in cfg.get('rule_opts', {}).get('intraday_kinds', ()):
            mode = modes.get(kind, cfg.get('entry'))
            if kind in names and mode in CLOSE_MODES:
                raise ValueError(f'setup {kind!r} uses {mode!r} entry but rule_opts.intraday_kinds marks it intraday')
        closes = {kind for kind in names if modes.get(kind, cfg.get('entry')) == 'close_causal'}
        if 'ep_c' in names and 'ep_c' not in closes:
            for key in EP_CLOSE_READS:
                if cfg.get('ep_c', {}).get(key):
                    raise ValueError(f"causal EP cannot read the day's {key}")
        if closes.difference(self.causal_kinds):
            raise ValueError('close_causal requires a causal setup')
        if closes and cfg.get('priority') == 'rvol':
            raise ValueError('close_causal requires prior-close priority')

    def arrays(self, market, upto=None, mode=None):
        return panels.arrays(market, upto, mode)

    # ----- named day arrays the engine reads -----
    def pool_dependent(self, name):
        return name == 'sig_all'

    def named(self, A, pool, name):
        F = A['F']
        if name == 'sig_all':
            return A['sig_all']
        if name == 'adr':                                # ADR percent (rules.unit_adr: trims in ADRs)
            return F.adr
        if name.startswith('sma'):
            return F.sma(int(name[3:]))
        if name.startswith('ema'):
            return F.ema(int(name[3:]))
        if name.startswith('idxhalf'):                   # risk x0.5 while the pool index closed below its EMA n
            return np.where(lag(FT.index_above(F, int(name[7:]))), 1.0, .5)
        if name.startswith('atr50x'):                    # his yellow dot: close k ATRs above the 50-day
            k = float(name[6:])
            with np.errstate(invalid='ignore'):
                return (F.c - F.sma(50)) >= k * F.atr14
        if name.startswith('ext200_'):                   # O'Neal: 120% above the 200-day
            k = float(name[7:]) / 100
            with np.errstate(invalid='ignore'):
                return F.c >= (1 + k) * F.sma(200)
        raise KeyError(name)

    # ----- stages -----
    def pool(self, A, cfg):
        """The draft pool: 20-day turnover >= 20M USD and price >= 5 (US), ADR >= 3%, close above the 50-day."""
        F = A['F']
        p = cfg.get('pool', {})
        with np.errstate(invalid='ignore'):
            m = F.liquid(p.get('turnover', 20e6)) & (F.adr >= p.get('adr', 3.0))
            if A['market'] == 'us' and p.get('price', 5.0) != 5.0:
                m = (F.to20 >= p.get('turnover', 20e6)) & (F.raw >= p['price']) & (F.adr >= p.get('adr', 3.0))
            if p.get('above50', True):
                m &= F.c > F.sma(50)
            if p.get('trend200'):                       # v5: above a 200-day line that rose over 20 sessions
                s200 = F.sma(200)
                m &= (F.c > s200) & (s200 > lag(s200, 20))
            for ok in self.pool_screens(A, cfg).values():
                m &= ok
            if cfg.get('pref_min') is not None:         # v5: preference score of this close >= pref_min
                m &= self.pref_raw(A, cfg) >= cfg['pref_min']
        return m

    def pool_screens(self, A, cfg):
        """The opt-in screens of cfg['pool'] (all on that row's close, so a decision on d reads row d-1): above200,
        near (within this of the 52-week or since-listing high), atr50_max (closed less than this many ATRs above
        the 50-day), ext10_max (closed no more than this above the 10 EMA).  Part of the pool, so part of every kind's
        placebo pool."""
        F, p = A['F'], cfg.get('pool', {})
        out = {}
        with np.errstate(invalid='ignore'):
            if p.get('above200'):
                out['above200'] = F.c > F.sma(200)
            if p.get('near') is not None:
                out['near'] = F.c >= (1 - p['near']) * self.high52(F)
            if p.get('atr50_max') is not None:
                out['atr50_max'] = (F.c - F.sma(50)) < p['atr50_max'] * F.atr14
            if p.get('ext10_max') is not None:
                out['ext10_max'] = F.c <= (1 + p['ext10_max']) * F.ema(10)
        return out

    def pool_misses(self, A, cfg):
        """name -> where that condition of pool() fails (as of the row); together they are exactly ~pool(): the
        out-of-pool reasons of twin_kit.audit."""
        F, p = A['F'], cfg.get('pool', {})
        with np.errstate(invalid='ignore'):
            out = dict(turnover=~(F.to20 >= p.get('turnover', 20e6)), adr=~(F.adr >= p.get('adr', 3.0)))
            if A['market'] == 'us':
                out['price'] = ~(F.raw >= p.get('price', 5.0))
            if p.get('above50', True):
                out['above50'] = ~(F.c > F.sma(50))
            if p.get('trend200'):
                s200 = F.sma(200)
                out['trend200'] = ~((F.c > s200) & (s200 > lag(s200, 20)))
            out.update({k: ~ok for k, ok in self.pool_screens(A, cfg).items()})
            if cfg.get('pref_min') is not None:
                out['pref'] = ~(self.pref_raw(A, cfg) >= cfg['pref_min'])
        return out

    # ----- v5 preference (studies/trader_replication/preference.py) -----
    def feature(self, A, name):
        """One v5 preference feature on row d from bars <= d (callers lag it: a decision on d reads row d-1)."""
        F = A['F']

        def f():
            if name == 'adr20':
                return F.adr
            if name in ('dist_ema10_pct', 'dist_ema20_pct'):        # distance from the 10 / 20 EMA, percent
                return (F.c / F.ema(int(name[8:10])) - 1) * 100
            if name == 'ret2_vs_mkt':                               # two-day return against the pool's index
                idx = FT.pool_index(F)[:, None]
                return F.ret(2) - (idx / S.lag(idx, 2) - 1)
            if name == 'atr50_dist':
                return (F.c - F.sma(50)) / F.atr14
            if name == 'range5_adr':
                return F.range(5) / F.adr
            if name == 'rs_phase':                                  # RS line over its own 21-day EMA
                line = F.c / FT.pool_index(F)[:, None]
                return line / S.ema(line, 21) - 1
            if name == 'vol40_rank252':                             # share of the prior 40-day average volumes
                window, back, least = VOL_RANK                      # at or below this one
                x = F.vol(window)
                out = np.full(x.shape, np.nan)
                for t in range(window - 1 + least, len(x)):
                    prev = x[max(window - 1, t - back):t]
                    n = np.isfinite(prev).sum(0)
                    ok = np.isfinite(x[t]) & (n >= least)
                    out[t, ok] = (prev <= x[t]).sum(0)[ok] / n[ok]
                return out
            if name == 'to20':
                return F.to20
            if name == 'adr':
                return F.adr
            if name == 'rs':
                return self.rs(A)
            if name == 'dist_hi252':
                return F.c / F.hi(252)
            if name == 'off_lo252':
                return F.c / self.low52(F)
            if name == 'above_sma200':
                return F.c / F.sma(200)
            if name == 'above_sma50':
                return F.c / F.sma(50)
            if name == 'range10_pct':
                return F.range(10)
            if name == 'range10_adr':
                return F.range(10) / F.adr
            if name == 'vol10_50':
                return F.vol(10) / F.vol(50)
            if name.startswith('ret'):
                return F.ret(int(name[3:]))
            if name == 'dist_ema20_adr':
                return (F.c / F.ema(20) - 1) * 100 / F.adr
            raise KeyError(name)
        return F.get(('v5_feature', name), f)

    def pref_model(self, cfg):
        import json
        from . import preference as P
        spec = cfg['pref_model']
        if isinstance(spec, dict):
            return spec
        return json.loads(P.resolve_pref_path(self.reports, spec).read_text(encoding='utf-8'))

    def pref_raw(self, A, cfg):
        """The preference score of each (row, name) from bars <= that row (preference.score on the model's columns,
        scored a block of rows at a time); NaN below the model's liquidity floor."""
        from . import preference as P
        F = A['F']
        model = self.pref_model(cfg)
        label = '<inline>' if isinstance(cfg['pref_model'], dict) else cfg['pref_model']

        def f():
            cols = [self.feature(A, n) for n in model['columns']]
            T, N = cols[0].shape
            out = np.full((T, N), np.nan)
            for a in range(0, T, 64):
                X = np.stack([c[a:a + 64].reshape(-1) for c in cols], axis=1)
                out[a:a + 64] = P.score(X, model).reshape(-1, N)
            return out
        return F.get(('v5_pref', label, json_digest(model)), f)

    def strength_ok(self, A, cfg):
        F, s = A['F'], cfg.get('strength', '')
        if not s:
            return np.ones(F.c.shape, bool)
        if s.startswith('rs'):
            return lag(self.rs(A)) >= int(s[2:]) / 100
        if s.startswith('st'):                          # the board's strength (best of 1 / 3 / 6-month percentiles)
            return lag(S.strength(F)) >= int(s[2:]) / 100
        if s == 'up100':
            with np.errstate(invalid='ignore'):
                return lag(F.c >= 2 * F.lo(252))
        raise ValueError(s)

    def kind_strength(self, A, cfg, kind, ok):
        """ok and, for a kind named in cfg['strength_by_kind'] ({kind: [strength, ...]}), every one of its own
        strength rules too (as of t-1, like strength_ok): a narrower 'what is strong' for that setup only."""
        for s in cfg.get('strength_by_kind', {}).get(kind, ()):
            ok = ok & self.strength_ok(A, dict(cfg, strength=s))
        return ok

    def rs(self, A):
        F = A['F']
        return F.rank('rs', .4 * F.ret(63) + .2 * F.ret(126) + .2 * F.ret(189) + .2 * F.ret(252))

    def setups(self, A, cfg):
        """name -> (mask, level or fill, stop) of day-t triggers."""
        F = A['F']
        out = {}
        names = cfg.get('setups', ['hi52'])
        if 'hi52' in names:
            sc = cfg.get('screen', {})                          # F3: the board's researcher floors, by name
            st = [x for x in S.ChristianFlanders().run(F, sc.get('adr', 3), sc.get('above50', True))['setups']
                  if x.kind == 'triggered'][0]
            out['hi52'] = (st.mask, st.price, F.l)
        pool = lag(self.pool(A, cfg))                         # known before the day's trades
        if 'ep' in names:
            o = dict(EP, **cfg.get('ep', {}))
            with np.errstate(invalid='ignore', divide='ignore'):
                m = F.o / lag(F.c) - 1 >= o['gap']
                if o['rvol']:
                    m &= F.turnover >= o['rvol'] * lag(F.to20)      # the whole day's turnover: known at the close
                if o['near'] is not None:
                    m &= F.o >= (1 - o['near']) * lag(F.hi(252))   # gaps into (or near) the 52-week high
                if o['far_low'] is not None:                         # not an EP near the lows
                    m &= F.o >= (1 + o['far_low']) * lag(self.low52(F))
                m &= lag(self.ep_pool(A, cfg))
            out['ep'] = (m, F.o, F.l)
        with np.errstate(invalid='ignore', divide='ignore'):
            if 'brk52' in names:                                    # any break of the prior 52-week high
                prior = lag(F.hi(252))
                m = pool & (F.h > prior)
                out['brk52'] = (m, np.fmax(F.o, prior), F.l)
            if 'brkv' in names:                                     # his breakout: a close over the prior 52-week
                o = dict(BRKV, **cfg.get('brkv', {}))               # high (listing: the high since listing for a
                prior = lag(self.high52(F) if o['listing'] else F.hi(252))   # name listed under a year, his
                base = pool                                         # "all-time high") on an up day of at least
                if o['listing']:                                    # up_adr ADRs and rvol x the 20-day turnover;
                    base = lag(F.liquid(cfg.get('pool', {}).get('turnover', 20e6))       # no base required.  A
                               & (F.adr >= cfg.get('pool', {}).get('adr', 3.0))          # new listing has no
                               & ~(F.c <= F.sma(50)))                                    # 50-day yet: not a fail
                m = (base & (F.c > prior) & (F.c / lag(F.c) - 1 >= o['up_adr'] * lag(F.adr) / 100)
                     & (F.turnover >= o['rvol'] * lag(F.to20)))
                out['brkv'] = (m, np.fmax(F.o, prior), F.l)
            if 'pp' in names:                                       # power play / high tight flag
                o = dict(PP, **cfg.get('pp', {}))
                flag_hi = lag(F.hi(o['flag']))
                m = (pool & lag(F.hi(40) / F.lo(40) >= 1 + o['gain'])
                     & lag(F.range(o['flag']) <= o['depth'] * 100) & lag(F.c >= (1 - o['depth']) * F.hi(40))
                     & (F.h > flag_hi))
                out['pp'] = (m, np.fmax(F.o, flag_hi), F.l)
            if 'pb' in names:                                       # pullback into the 10 / 20 EMA, then its high
                e10, e20 = F.ema(10), F.ema(20)
                ready = (F.l <= e10 * 1.01) & (F.c >= e20) & (e10 > e20)
                if not cfg.get('no50'):
                    ready &= F.c > F.sma(50)
                up = cfg.get('pb', {}).get('up')
                if up is not None:                                  # only names up (1 + up)x from the 52-week low
                    ready &= F.c >= (1 + up) * self.low52(F)
                level = lag(F.h)
                m = pool & lag(ready) & (F.h > level)
                out['pb'] = (m, np.fmax(F.o, level), F.l)
            if 'vcp' in names:                                      # contractions with supply drying up
                pivot = lag(F.hi(10))
                ready = ((F.range(5) < F.range(5, 5)) & (F.range(5, 5) < F.range(10, 10)) & (F.range(5) <= 10)
                         & (F.vol(10) < F.vol(50)) & (F.c >= .95 * F.hi(10)))
                m = pool & lag(ready) & (F.h > pivot)
                out['vcp'] = (m, np.fmax(F.o, pivot), F.l)
        if any(k in names for k in self.causal_kinds):
            out.update(self.causal_setups(A, cfg, [k for k in names if k in self.causal_kinds]))
        return out

    def stop_ref(self, A, cfg, kind):
        """The stop level of a causal kind, known at the prior close: 'l1' the prior day's low, 'lo5' / 'lo10' the
        lowest low of the 5 / 10 sessions to the prior close (the contraction's low)."""
        F = A['F']
        ref = cfg.get('stop_ref_by_kind', {}).get(kind, cfg.get('stop_ref', 'l1'))
        if ref not in STOP_REFS:
            raise ValueError(f'stop_ref {ref!r}: one of {STOP_REFS}')
        return lag({'l1': F.l, 'lo5': F.lo(5), 'lo10': F.lo(10)}[ref])

    def causal_setups(self, A, cfg, names):
        """kind -> (mask, fill level, stop level) of the causal kinds; A['v5'][kind] keeps what the reservation and
        the placebo need: 'armed' (the resting order exists: pattern and pool as of the prior close), 'pivot' (the
        buy-stop) and 'pool' (the names the kind can come from, as of the prior close). The open and resting
        paths read the day's gap and touches. A declared close_causal path may confirm with the completed bar."""
        F = A['F']
        self.causal_options(cfg, names)
        base = lag(self.pool(A, cfg))
        out, info = {}, A.setdefault('v5', {})
        stops = {}                                      # one array per stop level, shared by the kinds that use it
        levels = []                                     # and one (pivot, fill level) per distinct pivot
        with np.errstate(invalid='ignore', divide='ignore'):
            for kind in names:
                close = cfg.get('entry_by_kind', {}).get(kind, cfg.get('entry')) == 'close_causal'
                if kind == 'ep_c':
                    o = dict(EP_C, **cfg.get('ep_c', {}))
                    pool = lag(self.ep_pool(A, cfg))
                    m = pool & (F.o / lag(F.c) - 1 >= o['gap'])
                    if o['near'] is not None:           # gaps into (or near) the prior 52-week high
                        m &= F.o >= (1 - o['near']) * lag(self.high52(F))
                    if o['far_low'] is not None:        # not an EP near the lows
                        m &= F.o >= (1 + o['far_low']) * lag(self.low52(F))
                    if o['quiet'] is not None:          # not up much over the prior 3 months (S01 / S04)
                        m &= lag(F.ret(63)) < o['quiet']
                    if o['escape']:                     # opens out of the range of the n sessions to the prior close
                        if o['escape_on'] not in ('high', 'close'):
                            raise ValueError(f"escape_on {o['escape_on']!r}: 'high' or 'close'")
                        n = o['escape']
                        top = F.hi(n) if o['escape_on'] == 'high' else F.get(
                            ('max_close', n), lambda: S.rolling(F.c, n, 'max'))
                        m &= F.o > lag(top)
                    info[kind] = dict(armed=m, pivot=None, pool=pool)
                    orh = cfg.get('ep_orh_adr')
                    if close:
                        confirmed = m & np.isfinite(F.c)
                        if o.get('green'):
                            confirmed &= F.c > F.o
                        if o.get('cloc_min') is not None:
                            confirmed &= (F.h > F.l) & ((F.c - F.l) / (F.h - F.l) >= o['cloc_min'])
                        if o.get('rvol'):
                            confirmed &= F.turnover >= o['rvol'] * lag(F.to20)
                        vol_mult = o.get('vol_mult', o.get('heavy'))
                        if vol_mult:
                            confirmed &= F.v >= vol_mult * lag(F.vol(20))
                        out[kind] = (confirmed, F.c, F.l)
                    elif orh:                           # v5.2 opening-range buffer: the gap is read at the open and a
                        adr = lag(F.adr)                # buy-stop rests `orh` ADRs (t-1) above it; the day trades up
                        trigger = F.o * (1 + orh * adr / 100)   # to it.  No positive buffer (a halted or flat name's
                        buffered = (adr > 0) & (trigger > F.o)  # zero ADR): no entry, never a fill at the open
                        out[kind] = (m & buffered & (F.h >= trigger), trigger, np.full(F.c.shape, np.nan))
                    else:
                        out[kind] = (m, F.o, np.full(F.c.shape, np.nan))
                    continue
                if kind == 'vcp_c':
                    o = dict(VCP_C, **cfg.get('vcp_c', {}))
                    ready = ((F.range(5) < F.range(5, 5)) & (F.range(5, 5) < F.range(10, 10))
                             & (F.range(5) <= o['tight']) & (F.vol(10) < F.vol(50)) & (F.c >= .95 * F.hi(10)))
                    pivot = lag(F.hi(10))
                elif kind == 'pp_c':
                    o = dict(PP_C, **cfg.get('pp_c', {}))
                    ready = ((F.hi(40) / F.lo(40) >= 1 + o['gain']) & (F.range(o['flag']) <= o['depth'] * 100)
                             & (F.c >= (1 - o['depth']) * F.hi(40)))
                    pivot = lag(F.hi(o['flag']))
                elif kind == 'brk_c':
                    o = dict(BRK_C, **cfg.get('brk_c', {}))
                    ready = (F.c >= (1 - o['near']) * self.high52(F)) & (F.range(10) <= o['tight'])
                    if o['pivot_near'] is not None:
                        ready &= F.c >= (1 - o['pivot_near']) * F.hi(10)
                    pivot = lag(F.hi(10))
                elif kind == 'pb_c':
                    e10, e20 = F.ema(10), F.ema(20)
                    ready = (F.l <= e10 * 1.01) & (F.c >= e20) & (e10 > e20) & (F.c > F.sma(50))
                    pivot = lag(F.h)
                else:
                    ready, pivot = self.causal_pattern(A, cfg, kind)
                same = next((x for x in levels if np.array_equal(x[0], pivot, equal_nan=True)), None)
                if same is None:
                    same = pivot, np.fmax(F.o, pivot)
                    levels.append(same)
                pivot, level = same
                pool_k = base                                   # the names this kind's resting orders can come from:
                if kind in cfg.get('strength_by_kind', {}):     # the pool's floors and preference as of t-1 and the
                    pool_k = self.kind_strength(A, cfg, kind, base)   # kind's own strength rule (t-1) (v5.2: the
                armed = pool_k & lag(ready) & np.isfinite(pivot)      # placebo draws from this, not the wider pool)
                info[kind] = dict(armed=armed, pivot=pivot, pool=pool_k)
                # a buy-stop trades at its pivot: an open at or through it fills whatever the high turns out to be
                trig = armed & ((F.c > pivot) if close else (np.fmax(F.o, F.h) >= pivot))
                if cfg.get('gap_atr') is not None:      # an open more than gap_atr ATRs (t-1) over the pivot is not
                    runaway = trig & (F.o - pivot > cfg['gap_atr'] * lag(F.atr14))       # chased: known at the open,
                    info[kind]['skipped'] = runaway     # so neither a buy point nor an add signal
                    trig &= ~runaway
                if cfg.get('lod_atr') is not None:      # "not bought more than k ATRs above the day's low": the low so
                    far = trig & (pivot - F.o > cfg['lod_atr'] * lag(F.atr14))      # far is at most the open, so an
                    info[kind]['skipped'] = info[kind].get('skipped', False) | far  # open that far under the pivot
                    trig &= ~far                        # already rules the touch out: known at the open, like gap_atr
                ref = cfg.get('stop_ref_by_kind', {}).get(kind, cfg.get('stop_ref', 'l1'))
                if ref not in stops:
                    stops[ref] = self.stop_ref(A, cfg, kind)
                out[kind] = (trig, level, stops[ref])
        return out

    @staticmethod
    def rs_phase(F):
        """The relative-strength line (close / the pool's equal-weight index) above its own 21-day EMA, and that
        EMA rising (zw96@01:31:01)."""
        def f():
            prev = S.lag(F.c)
            with np.errstate(invalid='ignore', divide='ignore'):
                r = np.where(F.rank_pool & np.isfinite(prev), F.c / prev - 1, np.nan)
                idx = np.cumprod(1 + np.nan_to_num(np.nanmean(r, axis=1)))[:, None]
                line = F.c / idx
                e = S.ema(line, 21)
                return (line > e) & (e > S.lag(e))
        return F.get('rs_phase', f)

    def causal_pattern(self, A, cfg, kind):
        """(ready, pivot) of a causal kind beyond CAUSAL_KINDS: ready on a row from that row's close (it is lagged
        before it arms), pivot already lagged (the buy-stop known the night before).  A study lists the ones it uses
        in causal_kinds.  The library (moved unchanged from the trader studies, P5 batch C):

        pop_c    Wedge Pop: after a contraction the close is still under the higher of the 10 / 20 EMA, within
        reach; the buy-stop rests at that line (the reclaim, bought when it happens)
        cross_c  EMA Crossback: the board's first pullback to the 10 EMA after a pop that holds the 20 (that day's
        close), the buy-stop over the pullback day's high
        ib2_c    two inside days in a row that close over the 20 EMA, the buy-stop over the mother bar's high
        fine_c: his fine list's low cheat / VCP: a tight 5 days as of the prior close (the list's trend, ADR,
        near-high and extension screens are the pool's), the buy-stop over the prior day's high.
        flag_c: a leader's right side as of the prior close -- 10 days within `tight` ADRs and closed within 1 ADR
        of their high, either tightening with higher lows (the board's breakout base) or an inside day; the
        buy-stop at the 10-day high. With inside_high, an inside day uses its own high instead.
        The leader rule itself is strength_by_kind, so it is in the kind's pool."""
        F = A['F']
        with np.errstate(invalid='ignore', divide='ignore'):
            if kind == 'pop_c':
                o = dict(POP_C, **cfg.get('pop_c', {}))
                adr, top = F.adr, np.fmax(F.ema(10), F.ema(20))
                ready = ((F.c <= top) & (F.c >= top * (1 - o['reach'] * adr / 100))
                         & (F.range(10) <= o['tight'] * adr))
                return ready, S.lag(top)
            if kind == 'cross_c':
                st = S.OliverKell().run(F, cfg.get('pool', {}).get('adr', 3))['setups']
                ready = [s for s in st if s.name == 'EMA Crossback' and s.kind == 'ready'][0].mask
                return ready, S.lag(F.h)
            if kind == 'ib2_c':
                inside = (F.h <= S.lag(F.h)) & (F.l >= S.lag(F.l))
                return inside & S.lag(inside) & (F.c > F.ema(20)), S.lag(F.h, 3)
        if kind == 'fine_c':
            o = dict(FINE_C, **cfg.get('fine_c', {}))
            with np.errstate(invalid='ignore'):
                return F.range(5) <= o['tight'] * F.adr, S.lag(F.h)
        if kind == 'flag_c':
            o = dict(FLAG_C, **cfg.get('flag_c', {}))
            adr = F.adr
            with np.errstate(invalid='ignore'):
                base = (F.range(5) < F.range(5, 5)) & (F.lo(5) > S.lag(F.lo(5), 5))
                inside = (F.h <= S.lag(F.h)) & (F.l >= S.lag(F.l))
                ready = (F.range(10) <= o['tight'] * adr) & (F.c >= F.hi(10) * (1 - adr / 100)) & (base | inside)
            pivot = o.get('pivot')
            if pivot not in (None, 'inside_high'):
                raise ValueError(f'unknown flag_c pivot {pivot!r}')
            return ready, S.lag(np.where(inside, F.h, F.hi(10)) if pivot else F.hi(10))
        raise ValueError(kind)

    def kind_pools(self, A, cfg, kinds):
        """kind -> the names that setup can come from, as of the day before (its own floors, not the day's pattern):
        the placebo draws each entry's random name from its kind's pool.  hi52 runs the board's screen, whose floors
        are fixed there (20M, ADR >= 3%, above the 50-day); an EP comes from ep_pool; the rest use the pool."""
        F = A['F']
        base = lag(self.pool(A, cfg))
        out = {}
        with np.errstate(invalid='ignore'):
            for k in kinds:
                if k == 'hi52':
                    sc = cfg.get('screen', {})
                    m = F.liquid(20e6) & (F.adr >= sc.get('adr', 3))
                    out[k] = lag(m & (F.c > F.sma(50)) if sc.get('above50', True) else m)
                elif k == 'ep':
                    out[k] = lag(self.ep_pool(A, cfg))
                elif k in self.causal_kinds:            # the exact pool the kind's orders were armed from
                    out[k] = A['v5'][k]['pool']
                else:
                    out[k] = base
        return out

    def intraday_kinds(self, cfg, kinds):
        """Kinds whose fill is at a level or the open (entry modes other than 'close')."""
        return tuple(k for k in kinds if cfg.get('entry_by_kind', {}).get(k, cfg.get('entry', 'level')) not in CLOSE_MODES)

    @staticmethod
    def low52(F):
        """The 52-week low; a name listed less than a year: its lowest so far."""
        def f():
            low = np.fmin.accumulate(np.where(np.isnan(F.l), np.inf, F.l), axis=0)
            return np.where(np.isfinite(F.lo(252)), F.lo(252), low)
        return F.get('low52_or_listing', f)

    @staticmethod
    def high52(F):
        """The 52-week high; a name listed less than a year: its highest so far (his all-time high)."""
        def f():
            high = np.fmax.accumulate(np.where(np.isnan(F.h), -np.inf, F.h), axis=0)
            return np.where(np.isfinite(F.hi(252)), F.hi(252), np.where(np.isfinite(high), high, np.nan))
        return F.get('high52_or_listing', f)

    def ep_pool(self, A, cfg):
        """Names an EP can come from: the pool's turnover and price floors only (an EP may gap from below its
        50-day; his liquidity worry is the spread, not the trend)."""
        p = cfg.get('ep_pool', cfg.get('pool', {}))
        F = A['F']
        with np.errstate(invalid='ignore'):
            return (F.to20 >= p.get('turnover', 20e6)) & (F.raw >= p.get('price', 5.0)) if A['market'] == 'us' \
                else F.liquid(0)

    def entries(self, A, cfg, masks):
        F = A['F']
        self.stop_buffers(cfg)
        self.causal_options(cfg, masks)
        c, l, o = F.c, F.l, F.o
        mode, smin, cap = cfg.get('entry', 'level'), cfg.get('stop_min', .01), cfg.get('stop_cap', 0.0)
        prio = self.priority(A, cfg)
        out = [[] for _ in range(len(c))]
        reserved = self.reserve(A, cfg, masks, prio)
        for kind, (m, level, stop) in masks.items():
            mode = cfg.get('entry_by_kind', {}).get(kind, cfg.get('entry', 'level'))
            if mode in ('causal_stop', 'open_causal', 'close_causal'):
                self.causal_entries(A, cfg, kind, mode, m, level, stop, prio, reserved, out)
                continue
            for d, j in zip(*np.nonzero(m)):
                if d == 0 or not np.isfinite(c[d, j]):
                    continue
                pct = cfg.get('open_pct', .06)
                if mode in ('level', 'level_pess'):
                    fill, s = level[d, j], stop[d, j]
                elif mode == 'close':
                    fill, s = c[d, j], l[d, j]
                    if kind != 'ep' and kind not in cfg.get('close_any', ()) and not c[d, j] > level[d, j]:
                        continue                                   # close-confirmed breakout (close_any: any
                                                                   # close on a day the level traded)
                elif mode == 'open_pct':
                    fill = max(o[d, j], level[d, j]) if kind != 'ep' else o[d, j]
                    s = fill * (1 - pct)
                else:
                    raise ValueError(mode)
                if not (np.isfinite(fill) and np.isfinite(s) and fill > 0):
                    continue
                s = min(s, fill * (1 - smin))
                if cap:
                    s = max(s, fill * (1 - cap))
                exit0 = None
                if mode == 'level_pess' and c[d, j] < fill:
                    exit0 = s                                      # assume the low came after the fill
                elif mode == 'open_pct' and l[d, j] <= s:
                    exit0 = s                                      # a fixed stop below the open: exact
                pr = prio[d, j]
                pr = pr if np.isfinite(pr) else 0.0
                order = cfg.get('kind_order')
                if order:                                       # the day's setups in this order, then priority
                    pr = pr + 10.0 * (order.index(kind) if kind in order else len(order))
                if cfg.get('ep_first'):
                    pr = pr - 10.0 * (kind == 'ep')             # the day's EPs before its breakouts
                out[d].append((pr, int(j), 1, float(fill), float(s), kind, exit0))
        return out

    def score_allowed(self, A, cfg):
        floor = allocation.score_floor(cfg.get('score_floor'))
        if floor is None:
            return None
        if not cfg.get('pref_model'):
            raise ValueError('score_floor needs a preference model')
        return lag(self.pref_raw(A, cfg)) >= floor

    def resting_mode(self, cfg):
        opts = cfg.get('rule_opts', {})
        rotate = allocation.rotate_options(opts.get('rotate'))
        multiplier = opts.get('overbook', 1.)
        if opts.get('resting'):
            return opts['resting']
        if multiplier != 1:
            return 'overbook'
        if opts.get('top_k', 0) or (rotate and rotate['mode'] == 'next_open'):
            return 'funded_prefix'
        return ''

    def reserve(self, A, cfg, masks, prio):
        """cfg['orders'] = N: each night the N best-ranked (prior-close priority) armed resting orders of the
        causal buy-stop kinds, one per name; only those can fill the next day (the capital reserved the night
        before, not a ranking of the names that happened to trigger).  None: every armed order rests."""
        n = cfg.get('orders')
        if not n:
            return None
        kinds = [k for k in masks if k in A.get('v5', {}) and A['v5'][k]['pivot'] is not None
                 and cfg.get('entry_by_kind', {}).get(k, cfg.get('entry')) == 'causal_stop']
        if not kinds:
            return None
        armed = np.zeros(prio.shape, bool)
        for k in kinds:
            armed |= A['v5'][k]['armed']
        allowed = self.score_allowed(A, cfg)
        if allowed is not None:
            armed &= allowed
        out = []
        for d in range(len(prio)):
            js = np.flatnonzero(armed[d])
            if len(js) > n:
                p = np.where(np.isfinite(prio[d, js]), prio[d, js], np.inf)
                js = js[np.lexsort((js, p))[:n]]
            out.append(set(int(j) for j in js))
        return out

    def causal_entries(self, A, cfg, kind, mode, m, level, stop, prio, reserved, out):
        """'causal_stop': the resting buy-stop at the pivot (A['v5'][kind]['pivot'], known the night before) fills
        at max(open, pivot) when the open or the high is at or above it; a day that opens more than gap_cap above the pivot is not chased; the stop is the
        kind's prior-close stop level, kept between max_stop (or max_stop_adr[kind] ADRs as of the prior close, the
        tighter) and stop_min below the fill.  'open_causal': bought at the open, the stop min(ep_stop_cap,
        ep_adr_mult ADRs as of the prior close) below it.  Either way the day's low reaching the stop stops it that
        day (day_exit = stop: the stop is known at the fill, so this is exact up to the same-bar order).
        'close_causal' enters on the close with its stop based on the completed low. cfg
        'pilot': the new position is at most this share of equity (the entry's own cap; adds may take it to the
        rules' max_position)."""
        F = A['F']
        o, l = F.o, F.l
        smin, cap = cfg.get('stop_min', .01), cfg.get('max_stop', .08)
        gap_cap = cfg.get('gap_cap')
        adr = lag(F.adr)
        k_adr = cfg.get('max_stop_adr', {}).get(kind)
        buffer, by_kind = self.stop_buffers(cfg)
        buffer = by_kind.get(kind, buffer)
        info = A['v5'][kind]
        order = cfg.get('kind_order')
        for d, j in zip(*np.nonzero(m)):
            if d == 0 or not np.isfinite(o[d, j]):
                continue
            if mode == 'causal_stop':
                if info['pivot'] is None:
                    raise ValueError(f'{kind}: a causal stop entry needs a pivot')
                if reserved is not None and int(j) not in reserved[d]:
                    continue
                piv = info['pivot'][d, j]
                if gap_cap is not None and o[d, j] > piv * (1 + gap_cap):
                    continue
                fill, s = level[d, j], stop[d, j]
                if buffer:
                    s -= buffer * (adr[d, j] / 100) * F.c[d - 1, j]
                w = cap
                if k_adr and np.isfinite(adr[d, j]):
                    w = min(w, k_adr * adr[d, j] / 100)
            elif mode == 'close_causal':
                fill, s = F.c[d, j], l[d, j]
                w = cfg.get('ep_stop_cap', .10) if kind == 'ep_c' else cap
                mult = cfg.get('ep_adr_mult', 1.) if kind == 'ep_c' else k_adr
                if mult and np.isfinite(adr[d, j]):
                    w = min(w, mult * adr[d, j] / 100)
            elif cfg.get('ep_orh_adr'):
                # v5.2 opening-range buffer: the buy-stop level (the open plus ep_orh_adr ADRs, level[d, j]) is
                # known at the open and the day traded up to it (mask); the stop is known at the fill: the open
                # less min(ep_stop_cap, ep_adr_mult ADRs), no more than ep_stop_cap below the fill
                fill = level[d, j]
                cap_ep = cfg.get('ep_stop_cap', .10)
                w = cap_ep
                mult = cfg.get('ep_adr_mult', 1.0)
                wo = min(cap_ep, mult * adr[d, j] / 100) if mult is not None and np.isfinite(adr[d, j]) else cap_ep
                s = max(o[d, j] * (1 - wo), fill * (1 - cap_ep))
            else:
                fill = o[d, j]
                w = cfg.get('ep_stop_cap', .10)
                mult = cfg.get('ep_adr_mult', 1.0)            # None: the cap alone (a fixed stop below the open)
                if mult is not None and np.isfinite(adr[d, j]):
                    w = min(w, mult * adr[d, j] / 100)
                s = fill * (1 - w)
            if not (np.isfinite(fill) and fill > 0):
                continue
            s = bounded_stop(fill, s, w, smin)
            exit0 = float(s) if mode != 'close_causal' and l[d, j] <= s else None
            pr = prio[d, j]
            pr = pr if np.isfinite(pr) else 1e6
            if order:
                pr = pr + 1e7 * (order.index(kind) if kind in order else len(order))
            # 9:30 open fills (an opening print at or through the pivot, or an EP bought at the open) come
            # strictly before any order that only touches its level later in the day: slots, capital and the
            # daily count go to them first, whatever the day's highs turn out to be (v5.2 gate 1)
            if (mode == 'open_causal' and not cfg.get('ep_orh_adr')) or (mode == 'causal_stop' and o[d, j] >= piv):
                pr -= OPEN_FIRST
            pilot = cfg.get('pilot')
            out[d].append((pr, int(j), 1, float(fill), float(s), kind, exit0) + ((None, float(pilot)) if pilot else ()))

    lists_orders = True

    def resting_kinds(self, cfg):
        modes = cfg.get('entry_by_kind', {})
        return [k for k in cfg.get('setups', ()) if k in self.causal_kinds and k != 'ep_c'
                and modes.get(k, cfg.get('entry')) == 'causal_stop']

    def next_orders(self, A, cfg, *, engine=False):
        """The causal buy-stops armed for the last row (with_next_session), through the same setups, strength,
        market filter, ranking and reservation as build; the rest are conditional."""
        d = len(A['days']) - 1
        rows, conditional = self.overnight_orders(A, cfg, (d,), engine=engine)
        out = rows.get(d, [])
        return (out if engine else sorted(out, key=lambda x: (x['rank'], x['code']))), conditional

    def overnight_orders(self, A, cfg, days, *, engine):
        """Causal long orders on the requested sessions, with the configured reservation limit."""
        names = list(cfg.get('setups', ()))
        self.stop_buffers(cfg)
        self.causal_options(cfg, names)
        modes = {k: cfg.get('entry_by_kind', {}).get(k, cfg.get('entry', 'level')) for k in names}
        rests = self.resting_kinds(cfg)
        conditional = [dict(setup=k, at='close' if modes[k] in CLOSE_MODES else 'open' if modes[k] == 'open_causal'
                            else 'intraday') for k in names if k not in rests]
        if not rests:
            return {}, conditional
        gate = self.market_ok(A, cfg)
        if gate is not None:
            days = [d for d in days if gate[d]]
        if len(days) == 0:
            return {}, conditional
        setups = self.setups(A, dict(cfg, setups=rests))
        rows = self.resting_candidates(A, cfg, setups, self.strength_ok(A, cfg), days, engine=engine)
        return rows, conditional

    def resting_candidates(self, A, cfg, setups, ok, days, *, engine):
        """One prior-close nomination path for replay and next-session orders."""
        buffer, by_kind = self.stop_buffers(cfg)
        prio = self.priority(A, cfg)
        reserved = self.reserve(A, cfg, setups, prio)
        allowed = self.score_allowed(A, cfg)
        adr, atr = lag(A['F'].adr), None
        if cfg.get('gap_atr') is not None or cfg.get('lod_atr') is not None:
            atr = lag(A['F'].atr14)
        order = cfg.get('kind_order')
        rows = {}
        for kind, (_, _, stops) in setups.items():
            info = A['v5'][kind]
            armed = info['armed'] & self.kind_strength(A, cfg, kind, ok)
            if allowed is not None:
                armed &= allowed
            k_adr = cfg.get('max_stop_adr', {}).get(kind)
            k_buffer = by_kind.get(kind, buffer)
            for d in days:
                for j in np.flatnonzero(armed[d]):
                    if reserved is not None and int(j) not in reserved[d]:
                        continue
                    trigger, width = float(info['pivot'][d, j]), cfg.get('max_stop', .08)
                    if not trigger > 0:
                        continue
                    if k_adr and np.isfinite(adr[d, j]):
                        width = min(width, k_adr * adr[d, j] / 100)
                    rank = float(prio[d, j]) if np.isfinite(prio[d, j]) else 1e6
                    if order:
                        rank += 1e7 * (order.index(kind) if kind in order else len(order))
                    stop = stops[d, j]
                    if k_buffer:
                        stop -= k_buffer * (adr[d, j] / 100) * A['F'].c[d - 1, j]
                    smin = cfg.get('stop_min', .01)
                    initial = float(bounded_stop(trigger, stop, width, smin))
                    upper = trigger * (1 + cfg['gap_cap']) if cfg.get('gap_cap') is not None else None
                    lower = None
                    if atr is not None and np.isfinite(atr[d, j]):
                        if cfg.get('gap_atr') is not None:
                            limit = trigger + cfg['gap_atr'] * float(atr[d, j])
                            upper = limit if upper is None else min(upper, limit)
                        if cfg.get('lod_atr') is not None:
                            lower = trigger - cfg['lod_atr'] * float(atr[d, j])
                    if engine:
                        item = (rank, int(j), 1, trigger, initial, kind, None, cfg.get('pilot') or None,
                                lower, upper, float(stop) if np.isfinite(stop) else None, width, smin)
                    else:
                        item = dict(code=str(A['codes'][j]), side=1, setup=kind, type='stop', price=trigger,
                                    rank=rank, stop=initial, status='reserved' if reserved is not None else 'armed')
                        if cfg.get('pilot'):
                            item['cap'] = float(cfg['pilot'])
                        if upper is not None:
                            item['max_open_price'] = upper
                        if lower is not None:
                            item['min_open_price'] = lower
                    rows.setdefault(d, []).append(item)
        return rows

    def priority(self, A, cfg):
        """Lower goes first."""
        p = cfg.get('priority', 'strength')
        if p == 'pref':                                  # v5: best preference score as of t-1 first; equal
            score = lag(self.pref_raw(A, cfg))           # scores (the five-bin sum is coarse) by the tiebreak,
            tie = cfg.get('tiebreak')                    # also as of t-1: 'rs' composite RS percentile
            if tie == 'rs':
                score = score + TIE_RS * np.nan_to_num(lag(self.rs(A)))
            elif tie:
                raise ValueError(tie)
            return -score
        if p == 'strength':
            return -lag(S.strength(A['F']))
        if p == 'rs':
            return -lag(self.rs(A))
        if p == 'rvol':
            return -(A['F'].turnover / lag(A['F'].to20))
        if p == 'turnover':                              # the most liquid first (20-day turnover as of t-1)
            return -lag(A['F'].to20)
        if p == 'off_low':                               # "up the most off the 52-week lows" (8vX@00:23:48), t-1
            F = A['F']
            with np.errstate(invalid='ignore', divide='ignore'):
                return -lag(F.c / self.low52(F))
        raise ValueError(p)

    def market_ok(self, A, cfg):
        f = cfg.get('filter', '')
        gate = lag(FT.index_above(A['F'], int(f[3:]))) if f else None
        return self.etf_market_gate(A, cfg, gate)

    @staticmethod
    def etf_market_gate(A, cfg, gate):
        """Intersect the existing gate with the optional prior-close ETF checks."""
        tier, stage = cfg.get('etf_tier'), cfg.get('etf_stage')
        if tier is None and stage is None:
            return gate
        F = A['F']
        allowed = np.ones(len(F.c), bool) if gate is None else gate
        observed = RG.benchmark_tier(A) if tier is not None and A['market'] == 'us' else None
        sector = RG.etf_stages(A)['sector_mean'] if stage is not None else None
        if (tier is not None and observed is None) or (sector is not None and not np.isfinite(sector).all()):
            p = dict(days=A['days'], close=F.c, high=F.h, low=F.l, raw_close=F.raw)
            score, index_tier = RG.market_stage(p, F.to20, spans=(21, 50))
            if observed is None:
                observed = index_tier
            if sector is not None:
                sector = np.where(np.isfinite(sector), sector, lag(score))
        if tier is not None:
            allowed &= np.r_[False, observed[:-1] <= tier] if len(observed) else False
        if stage is not None:
            allowed &= sector >= stage
        return allowed

    def market_gate(self, A, cfg):
        return self.market_ok(A, cfg)

    def build(self, A, cfg, trace=None):
        self.causal_options(cfg, cfg.get('setups', ()))
        pool = self.pool(A, cfg)
        ok = self.strength_ok(A, cfg)
        masks = {k: (m & self.kind_strength(A, cfg, k, ok), lv, st)
                 for k, (m, lv, st) in self.setups(A, cfg).items()}                   # each carries its pool
        allowed = self.score_allowed(A, cfg)
        if allowed is not None:
            masks = {k: (m & allowed, lv, st) for k, (m, lv, st) in masks.items()}
        mask = np.zeros(pool.shape, bool)
        for m, _, _ in masks.values():
            mask |= m
        A['sig_all'] = mask                        # a new buy point on a name already held: his pyramid adds
        resting = self.resting_mode(cfg)
        rests = {k: masks[k] for k in self.resting_kinds(cfg) if k in masks} if resting else {}
        if resting and (not rests or cfg.get('priority') == 'rvol'):
            raise ValueError('resting orders need a causal_stop setup and prior-close priority')
        entries = self.entries(A, cfg, {k: v for k, v in masks.items() if k not in rests} if rests else masks)
        if trace is not None:
            trace.update(pool=pool, strength=ok, **{f'setup_{k}': m for k, (m, _, _) in masks.items()})
            trace['raw'] = entries
        gate = self.market_ok(A, cfg)
        if gate is not None:
            entries = [e if gate[d] else [] for d, e in enumerate(entries)]
        if resting and 'resting_orders' not in A:
            days = range(1, len(pool)) if gate is None else np.flatnonzero(gate[1:]) + 1
            rows = self.resting_candidates(A, cfg, rests, ok, days, engine=True)
            A['resting_orders'] = [rows.get(d, []) for d in range(len(pool))]
        if trace is not None:
            trace['filtered'] = entries
            trace['capped'] = entries              # the daily cap is the engine's (successful opens, as the board)
        costs = COSTS[A['market']]
        ro = {k: tuple(v) if isinstance(v, list) else v for k, v in cfg.get('rule_opts', {}).items()}
        kw = {'buy_cost': costs[0], 'sell_cost': costs[1], **ro}    # rule_opts may override the costs (robust)
        if resting:
            kw['resting'] = resting
        if (rotate := allocation.rotate_options(kw.get('rotate'))) and rotate['score'] == 'pref':
            A['pref'] = self.pref_raw(A, cfg)
        rules = Y.rules_with(Y.Rules(), max_new_long=cfg.get('max_new', 0), **kw)
        rules = replace(rules, intraday_kinds=tuple(rules.intraday_kinds) + self.intraday_kinds(cfg, list(masks)))
        # placebo names: each entry's random name comes from its own kind's pool (kind_pools) as of the day before,
        # the same information time as Martin Luk's pool (docs/TRADER_PROTOCOL_CN.md); never the day's own signals.
        # The returned pool is his pool with every kind's pool added (it holds every name a setup can take).
        kinds = self.kind_pools(A, cfg, list(masks))
        A['kind_pools'] = kinds
        placebo_pool = lag(pool | (self.ep_pool(A, cfg) if 'ep' in masks else False))
        for m in kinds.values():
            placebo_pool = placebo_pool | m
        return entries, rules, mask, placebo_pool

    def short_setups(self, A, sc):
        """His short side (RULES ⑧; 6aOnCK1gv2w@01:24:20-01:26:00, 8vX0kp766aA@00:31:00-00:33:00): "in a bear market
        ... rallies into a declining 200 day moving average, low-risk short points"; Micron shorted "on the gap down
        ... on earnings ... when it gapped away from the 200 day" after the 200-day "rejected it four times".

        r200     a sell-short limit at the 200-day line of the day before, armed when the name closed under a 200-day
                 that is falling (below its value 20 sessions earlier); filled when the day opens under the line and
                 trades up to it (shorts.level_entries)
        gap200   sold at the open of a gap down of at least `gap` (10%: his EP gap turned over) under a falling 200-day
                 that turned back at least `rejections` (1) rally in the last 60 sessions (a high at or above the line,
                 a close under it); the open is the day's first price, so this is decided at the open
        Pool: his long pool's floors (20-day turnover >= 20M USD, price >= 5, ADR >= 2%) as of t-1."""
        if self.short_library:                          # a short side from the shared library (SHORT_LIBRARY)
            return SHORT_LIBRARY[self.short_library](self, A, sc)
        F = A['F']
        with np.errstate(invalid='ignore', divide='ignore'):
            pool = lag(F.liquid(sc.get('turnover', 20e6)) & (F.adr >= sc.get('adr', 2.0)))
            s200 = F.sma(200)
            falling = s200 < lag(s200, 20)
            under = lag((F.c < s200) & falling)
            reject = (F.h >= s200) & (F.c < s200)
            n = np.zeros(F.c.shape)
            for k in range(1, 61):
                n += lag(reject, k)
            gap = (F.o / lag(F.c) - 1 <= -sc.get('gap', .10)) & under & (n >= sc.get('rejections', 1))
        out = {}
        names = sc.get('setups', ['r200', 'gap200'])
        if 'r200' in names:                          # r200_rej: the line already turned back this many rallies in
            k = sc.get('r200_rej', 0)                # the last 60 sessions ("rejected four times", Micron)
            out['r200'] = dict(armed=pool & under & (n >= k) if k else pool & under, level=lag(s200))
        if 'gap200' in names:
            out['gap200'] = dict(armed=pool & gap, at_open=True)
            if sc.get('gap_stop') == 'sma150':       # S2: MU "tapped the 150 and got within 20 cents of my stop":
                out['gap200']['stop_line'] = lag(F.sma(150)) * 1.01     # the stop just above yesterday's 150-day
        return out, pool

    def his_entry(self, A, d, j, cfg):
        """His ticker on his day with our execution: the close, stop at the day's low (at least stop_min, at most
        stop_cap below the fill: the same stop rule as entries)."""
        c, l = A['close'][d, j], A['low'][d, j]
        if not (np.isfinite(c) and np.isfinite(l) and c > 0):
            return None
        s = min(l, c * (1 - cfg.get('stop_min', .01)))
        if cfg.get('stop_cap', 0.0):
            s = max(s, c * (1 - cfg['stop_cap']))
        return (0.0, j, 1, c, s, 'his')


# ----- shared short-side library (moved unchanged from the trader studies, P5 batch D): a study names one in
# short_library; st is the study (for its measures, e.g. low52)
def wedge_shorts(st, A, sc):
    """His short side (RULES ⑨; OK6, OK7), the board's Wedge Pop / EMA Crossback turned over, close-confirmed:

    drop     Wedge Drop: within the last `ext_days` (10) sessions before t the close was at least `ext` (30%,
             his own measure of "extended": the long side sells a third 30% above the 10-day line) above the
             10-day line, yesterday closed at or above the lower of the 10 / 20 EMA and today closes below it
    dcross   Downside EMA Crossback: 2-20 sessions after a Wedge Drop, still under the 20 EMA (a close above it
             ends the drop), the first rally whose high reaches the falling 10 EMA and closes back under the
             20 EMA ('ready'); the short is the close of a later day (within 5) that closes below that rally
             day's low (the board's trigger over the ready day's high, mirrored)
    Pool: 20-day turnover >= `turnover` (100M, his long pool R6 A5) and price >= 5, ADR >= 3, as of t-1."""
    F = A['F']
    with np.errstate(invalid='ignore', divide='ignore'):
        pool = S.lag(F.liquid(sc.get('turnover', 100e6)) & (F.adr >= sc.get('adr', 3.0)))
        e10, e20 = F.ema(10), F.ema(20)
        bottom = np.fmin(e10, e20)
        ext = F.c >= (1 + sc.get('ext', .30)) * F.sma(10)
        n = sc.get('ext_days', 10)
        was_ext = np.zeros(ext.shape, bool)
        for k in range(1, n + 1):
            was_ext |= S.lag(ext, k)
        drop = pool & was_ext & (S.lag(F.c) >= S.lag(bottom)) & (F.c < bottom)
        ready_day = (F.h >= e10) & (F.c < e20) & (e10 < S.lag(e10))
        above20 = F.c > e20
    ready = np.zeros_like(drop)
    after = np.zeros_like(drop)                      # day t: a Wedge Drop 1-20 sessions back, not undone (t-1)
    since, used = np.full(drop.shape[1], -1), np.zeros(drop.shape[1], bool)
    for t in range(len(drop)):
        after[t] = (since >= 0) & (t - since >= 1) & (t - since <= 20)
        live = (since >= 0) & (t - since >= 2) & (t - since <= 20)
        ready[t] = live & ~used & ready_day[t]
        used |= ready[t]
        dead = above20[t] & (since >= 0) & (t > since)
        since = np.where(drop[t], t, np.where(dead, -1, since))
        used = np.where(drop[t] | dead, False, used)
    trig = np.zeros_like(drop)
    level, at = np.full(drop.shape[1], np.nan), np.full(drop.shape[1], -99)
    for t in range(len(drop)):                        # a later close under the ready day's low (within 5 days)
        with np.errstate(invalid='ignore'):
            trig[t] = (t - at >= 1) & (t - at <= 5) & (F.c[t] < level) & pool[t]
        at = np.where(trig[t], -99, at)               # once
        at, level = np.where(ready[t], t, at), np.where(ready[t], F.l[t], level)
    out = {}
    names = sc.get('setups', ['drop', 'dcross'])
    if 'drop' in names:
        out['drop'] = drop
    if 'dcross' in names:
        out['dcross'] = trig
    # S2 (his CAVA short, K42: "short CAVA today on the rejection at 50SMA ... my stop is today's high"): the
    # rally into a falling line after a Wedge Drop as a sell-short limit at the previous day's line, decided at
    # that close (shorts.level_entries): under the line yesterday, the line falling
    with np.errstate(invalid='ignore'):
        for name, line in (('lim20', e20), ('lim10', e10), ('lim50', F.sma(50))):
            if name in names:
                armed = pool & after & S.lag((F.c < line) & (line < S.lag(line)))
                out[name] = dict(armed=armed, level=S.lag(line))
    return out, pool


def failed_base_shorts(st, A, sc):
    """His short side, "100% Gil Morales" (RULES ⑧; zw96qkUn9_g@00:57:46): late-stage failed bases on former
    leaders ("when the market turns negative, the former big stocks", @01:24) -- "watching a stock violate that
    20-day exponential moving average ... a wedging type of price action on low volume into the moving average
    and I'm timing that intraday as it reverses".  Armed for day t on t-1 data: a former leader (the board's
    strength >= `leader` (0.9) on some day of the last 60), a close under the 20 EMA on some day of the last
    `violate` (10) sessions while it is still under it, and the rally into it on low volume (the last 3 sessions'
    average volume under the 50-day's).

    fb20     a sell-short limit at the previous day's 20 EMA (the rally reaches the line; shorts.level_entries)
    fb20c    close-confirmed: the day's high reaches the previous 20 EMA, the day closes red under it (his
             intraday reversal on daily bars), stop at the day's high
    Pool: his long pool's floors (20-day turnover >= 50M USD, price >= 5, ADR >= 3%) as of t-1."""
    F = A['F']
    with np.errstate(invalid='ignore', divide='ignore'):
        pool = S.lag(F.liquid(sc.get('turnover', 50e6)) & (F.adr >= sc.get('adr', 3.0)))
        e20 = F.ema(20)
        strong = S.strength(F) >= sc.get('leader', .9)
        under = F.c < e20
        leader = np.zeros(F.c.shape, bool)
        broke = np.zeros(F.c.shape, bool)
        for k in range(1, 61):
            leader |= S.lag(strong, k)
            if k <= sc.get('violate', 10):
                broke |= S.lag(under, k)
        quiet = S.lag(F.vol(3) < F.vol(50))
        armed = pool & leader & broke & S.lag(under) & quiet
        if sc.get('run'):                         # late stage: the 3-month high at least (1 + run) x the
            armed &= S.lag(F.hi(63) >= (1 + sc['run']) * st.low52(F))   # 52-week low (or since listing)
        level = S.lag(e20)
        red = (F.h >= level) & (F.c < level) & (F.c < F.o)
    out = {}
    names = sc.get('setups', ['fb20'])
    if 'fb20' in names:
        out['fb20'] = dict(armed=armed, level=level)
    if 'fb20c' in names:
        out['fb20c'] = armed & red
    return out, pool


SHORT_LIBRARY = dict(wedge=wedge_shorts, failed_base=failed_base_shorts)


class BurstStudy(SetupStudy):
    """SetupStudy for momentum bursts: tight breakouts and gaps of leaders, stop width in ADRs, a green-light
    risk scale and the parabolic short."""

    def setups(self, A, cfg):
        F = A['F']
        out = super().setups(A, dict(cfg, setups=[s for s in cfg.get('setups', [])
                                                  if s in ('brk52', 'pp', 'vcp') + self.causal_kinds]))
        names = cfg.get('setups', ['brk', 'ep'])
        if 'brk' not in names and 'ep' not in names:    # v5 causal kinds only: the board's screen is not read
            return out
        st = S.Qullamaggie().run(F)['setups']
        if 'brk' in names:
            x = [s for s in st if s.kind == 'triggered' and s.name == '突破'][0]
            out['brk'] = (x.mask, x.price, F.l)
        if 'ep' in names:
            x = [s for s in st if s.name == 'EP'][0]
            m = x.mask
            o = cfg.get('ep', {})
            with np.errstate(invalid='ignore', divide='ignore'):
                if 'min_gap' in o or 'liquid' in o or 'heavy' in o:   # the board's EP with its values replaced
                    m = (F.liquid(o.get('liquid', 20e6)) & (F.o / lag(F.c) - 1 >= o.get('min_gap', .10))
                         & (F.v >= o.get('heavy', 3.0) * lag(F.vol(20))))
                if o.get('quiet'):                              # S01: not up in the prior months
                    m = m & lag(F.ret(63) < o['quiet'])
                if o.get('gap'):
                    m = m & (F.o / lag(F.c) - 1 >= o['gap'])
            out['ep'] = (m, x.price, F.l)
        return out

    def kind_pools(self, A, cfg, kinds):
        """brk / ep run the board's screens.Qullamaggie, whose floors are fixed there (brk: 20M and ADR >= 4%; ep:
        20M, or ep['liquid'] when the EP's values are replaced)."""
        out = super().kind_pools(A, cfg, kinds)
        F, o = A['F'], cfg.get('ep', {})
        with np.errstate(invalid='ignore'):
            if 'brk' in kinds:
                out['brk'] = lag(F.liquid(20e6) & (F.adr >= 4))
            if 'ep' in kinds:
                out['ep'] = lag(F.liquid(o.get('liquid', 20e6) if ('min_gap' in o or 'liquid' in o or 'heavy' in o)
                                         else 20e6))
        return out

    def market_ok(self, A, cfg):
        """'light': his green light on the pool's equal-weight index (QQQ in his words): the 10-day line above the
        20-day and both rising, as of the day before (1AJIzXSkfyM@00:35:30, VdQSDGZBLQE@00:55:30)."""
        if cfg.get('filter') not in ('light', 'light_q'):
            return super().market_ok(A, cfg)
        F = A['F']
        weighted = cfg.get('filter') == 'light_q'       # 'light_q': the pool weighted by t-1 turnover, a QQQ-like

        def f():                                        # large-cap index (he reads the QQQ; no ETF in the panel)
            prev = lag(F.c)
            with np.errstate(invalid='ignore', divide='ignore'):
                ok = F.rank_pool & np.isfinite(prev)
                r = np.where(ok, F.c / prev - 1, np.nan)
                if weighted:
                    w = np.where(ok & np.isfinite(r), lag(F.to20), 0.0)
                    w = np.nan_to_num(w)
                    mean = (np.nan_to_num(r) * w).sum(axis=1) / np.maximum(w.sum(axis=1), 1e-9)
                else:
                    mean = np.nan_to_num(np.nanmean(r, axis=1))
                idx = np.cumprod(1 + mean)
            s10, s20 = S.rolling(idx[:, None], 10, 'mean')[:, 0], S.rolling(idx[:, None], 20, 'mean')[:, 0]
            with np.errstate(invalid='ignore'):
                return (s10 > s20) & (s10 > lag(s10)) & (s20 > lag(s20))
        return self.etf_market_gate(A, cfg, lag(F.get(('qull_light', weighted), f)))

    def named(self, A, pool, name):
        """'lighthalf': risk x1 on a green light (as of the day before), x0.5 otherwise ("fewer trades or smaller
        size", 1AJIzXSkfyM@00:36:30)."""
        if name == 'lighthalf':
            return np.where(self.market_ok(A, dict(filter='light')), 1.0, .5)
        return super().named(A, pool, name)

    def entries(self, A, cfg, masks):
        """The draft's entries, then his stop-width rule on the actual fill: skip when (fill - stop) / fill is wider
        than stop_adr[kind] ADRs as of the day before."""
        out = super().entries(A, cfg, masks)
        caps = cfg.get('stop_adr', {})
        if not caps:
            return out
        adr = lag(A['F'].adr)
        keep = []
        for d, lst in enumerate(out):
            keep.append([e for e in lst if e[5] not in caps or not np.isfinite(adr[d, e[1]])
                         or (e[3] - e[4]) / e[3] <= caps[e[5]] * adr[d, e[1]] / 100])
        return keep


    def short_setups(self, A, sc):
        """The parabolic short (RULES 4.3, S01): as of the day before, a name up at least `large` (50%) from its
        20-day low when large (20-day turnover >= large_turnover, 500M USD: no market caps in the data, a stated
        proxy) or `small` (300%) otherwise, after at least `streak` (3) up closes in a row; on day t it turns: 'red'
        (close below the open and below the prior close; his first red 5-minute bar / opening-range-low break on
        daily bars) or 'pdl' (close below the prior day's low).  Pool: 20-day turnover >= 20M USD and price >= 5 as
        of t-1 (his liquidity floor), which is also the placebo pool."""
        F = A['F']
        pool = lag(F.liquid(sc.get('turnover', 20e6)))
        with np.errstate(invalid='ignore', divide='ignore'):
            up = F.c > lag(F.c)
            streak = np.ones(up.shape, bool)
            for k in range(1, sc.get('streak', 3) + 1):
                streak &= lag(up, k)
            run = lag(F.c / F.lo(20) - 1)
            large = lag(F.to20) >= sc.get('large_turnover', 500e6)
            para = streak & (run >= np.where(large, sc.get('large', .5), sc.get('small', 3.0)))
            turn = {'red': (F.c < F.o) & (F.c < lag(F.c)), 'pdl': F.c < lag(F.l)}[sc.get('trigger', 'red')]
            red = (F.c < F.o) & (F.c < lag(F.c))
        names = sc.get('setups', ['para'])
        out = {}
        if 'para' in names:
            out['para'] = pool & para & turn
        if 'pbrk' in names:          # S2: his opening-range-low break as a sell-stop under yesterday's low, decided
            out['pbrk'] = dict(armed=pool & para, level=lag(F.l), below=True)   # after the close (shorts.py)
        if 'popen' in names:         # S2: the morning after the first red day, sold at the open
            out['popen'] = dict(armed=pool & lag(para & red), at_open=True)
        if 'pvwap' in names:         # S4: "first a drop, then the bounce to VWAP fails": the day after the first red
            out['pvwap'] = dict(armed=pool & lag(para & red),            # day, a limit at that day's typical price
                                level=lag((F.h + F.l + F.c) / 3),        # (VWAP proxy), stop above the top
                                stop_line=np.fmax(lag(F.h), lag(F.h, 2)) * 1.01)
        if 'ptop' in names:          # S3: the same, the stop just above the top (the higher of the last two highs)
            out['ptop'] = dict(armed=pool & lag(para & red), at_open=True,
                               stop_line=np.fmax(lag(F.h), lag(F.h, 2)) * 1.01)
        return out, pool


YEAR_TOL = 0.3          # |log((1 + ours) / (1 + his))|
BEHAVIOUR_TOL = 0.3     # |ours / his - 1|


def period_returns(curve, dates, periods):
    """{name: our return over [first, last]} for the periods the curve covers (None when it covers none of it)."""
    dates = np.asarray(dates).astype(str)
    out = {}
    for name, (a, b, _) in periods.items():
        idx = np.flatnonzero((dates >= a) & (dates <= b))
        if not len(idx):
            out[name] = None
            continue
        base = curve[idx[0] - 1] if idx[0] > 0 else 1.0
        out[name] = float(curve[idx[-1]] / base - 1)
    return out


def behaviour_of(tr, n_days):
    """The measures published by non-momentum styles, from closed trades over n_days sessions."""
    ret = np.array([t['ret'] for t in tr]) if tr else np.zeros(0)
    win = ret > 0
    years = max(n_days / 252, 1e-9)
    return dict(per_year=len(tr) / years, per_week=len(tr) / years / 52,
                win=float(win.mean()) if len(ret) else None,
                avg_win=float(ret[win].mean()) if win.any() else None,
                avg_loss=float(ret[~win].mean()) if (~win).any() else None,
                days=float(np.mean([t['days'] for t in tr])) if tr else None)


def deviations(ours, his):
    """{measure: |ours / his - 1|} over the measures he published (sign mismatches count as 1).  A (low, high) pair is
    a sourced range: 0 inside it, else the distance to the nearer end."""
    out = {}
    for k, h in his.items():
        o = ours.get(k)
        if o is None or h is None or h == 0:
            continue
        if isinstance(h, (tuple, list)):
            lo, hi = h
            h = lo if o < lo else hi if o > hi else o
        out[k] = abs(o / h - 1) if o * h > 0 else 1.0
    return out


def meets(goal, devs, total, placebo_median):
    """A replication counts only with his published trade count matched: no sourced count, no pass."""
    return bool(goal >= -1 and 'per_year' in devs and total > placebo_median)


def period_gaps(rets, periods, seg):
    """{name: |log((1 + ours) / (1 + his))|} for his periods inside the segment."""
    out = {}
    for name, (a, b, h) in periods.items():
        if h is None or a < seg[0] or b > seg[1] or rets.get(name) is None:
            continue
        o = rets[name]
        out[name] = abs(float(np.log((1 + o) / (1 + h)))) if 1 + o > 0 else 9.0
    return out


def goal_of(period_gap, devs):
    y = max(period_gap.values()) / YEAR_TOL if period_gap else 9.0
    b = max(devs.values()) / BEHAVIOUR_TOL if devs else 0.0
    return -max(y, b), y, b


class GoalMixin:
    """Put before Study in the bases; set `periods` and `goal_behaviour`."""
    periods = {}            # name -> (first ISO day, last ISO day, his return)
    goal_behaviour = {}     # measure -> his value (behaviour_of names)
    first_round = ''        # the first-round report shown on the scoreboard ('r3.json')

    def run(self, A, entries, seg, pool, rules, placebo=None, audit=False, track=None):
        st, tr = super().run(A, entries, seg, pool, rules, placebo, audit, track)
        if audit and '_curve' in st:
            d = A['days'].astype(str)
            dates = d[(d >= seg[0]) & (d <= seg[1])]
            curve = st['_curve']
            if len(dates) == len(curve):
                st['periods'] = period_returns(curve, dates, self.periods)
                st['goal_behaviour'] = behaviour_of(tr, len(dates))
        return st, tr

    def evaluate(self, A, cfg, ls, lv, placebo=None):
        st, tr = super().evaluate(A, cfg, ls, lv, placebo)
        pg = period_gaps(st.get('periods', {}), self.periods, self.full)
        dv = deviations(st.get('goal_behaviour', {}), self.goal_behaviour)
        st['goal'], st['goal_years'], st['goal_behav'] = goal_of(pg, dv)
        st['goal_parts'] = dict(periods=pg, behaviour=dv)
        st['meets'] = meets(st['goal'], dv, st['total'], st['placebo']['median'])
        return st, tr

    @staticmethod
    def passes(st, ref, gates):
        """Study.passes plus 'years' and 'behav'."""
        rest = [g for g in gates if g not in ('years', 'behav')]
        fails = Study.passes(st, ref, rest)
        for g, k in (('years', 'goal_years'), ('behav', 'goal_behav')):
            if g in gates and st.get(k, 9) > max(ref.get(k, 9), 1.0) + 1e-9:
                fails.append(g)
        return fails

    @staticmethod
    def board_row(st):
        row = Study.board_row(st)
        row.update(periods=st.get('periods'), goal=st.get('goal'), goal_years=st.get('goal_years'),
                   goal_behav=st.get('goal_behav'), gb=st.get('goal_behaviour'), meets=st.get('meets'))
        return row

    def render_scoreboard(self, rows):
        pct = lambda x: '—' if x is None else f'{x:+.1%}'
        num = lambda x, f='{:.1f}': '—' if x is None else f.format(x)
        names = list(self.periods)
        head = ['轮次', '带入'] + [f'{n}（他 {pct(self.periods[n][2])}）' for n in names] + \
            ['笔数 / 年', '胜率', '平均赚 / 亏', '持有天数', '年距离 / 0.3', '行为距离 / 0.3', '目标分', '安慰剂中位 / 排位', '达标']
        g = self.goal_behaviour
        his = ['他本人', ''] + [pct(self.periods[n][2]) for n in names] + \
            [num(g.get('per_year'), '{:.0f}'), num(g.get('win'), '{:.0%}'),
             f"{pct(g.get('avg_win'))} / {pct(g.get('avg_loss'))}", num(g.get('days')), '', '', '', '', '']
        lines = [f'# {self.name} 记分板', '',
                 '每轮自动写入（`studies.trader_replication.study.GoalMixin`）。选择段 2024-01-02 → 2025-12-31，全部样本内；'
                 '2026 列为已用过的验证段，只照报、不参与选择。目标分 = −max(年距离, 行为距离)，≥ −1 且跑赢安慰剂中位才算达标。', '',
                 '| ' + ' | '.join(head) + ' |', '|' + '---|' * len(head), '| ' + ' | '.join(his) + ' |']
        for r in rows:
            b = r.get('gb') or {}
            p = r.get('periods') or {}
            cells = [r['round'], r['chosen']] + [pct(p.get(n)) for n in names] + \
                [num(b.get('per_year', r.get('per_year')), '{:.0f}'), num(b.get('win', r.get('win')), '{:.0%}'),
                 f"{pct(b.get('avg_win', r.get('avg_win')))} / {pct(b.get('avg_loss', r.get('avg_loss')))}",
                 num(b.get('days')), num(r.get('goal_years'), '{:.2f}'), num(r.get('goal_behav'), '{:.2f}'),
                 num(r.get('goal'), '{:+.2f}'), f"{pct(r['placebo_median'])} / {r['placebo_rank']:.2f}",
                 {True: '是', False: '否'}.get(r.get('meets'), '—')]
            lines.append('| ' + ' | '.join(cells) + ' |')
        (self.root / 'notes' / 'SCOREBOARD_CN.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def baseline(self, report, key='chosen', label='R0'):
        """Score an earlier round's configuration with the goal and put it on the scoreboard as `label`."""
        A = self.arrays(self.home[0])
        ls, lv = self.ledger_sets(A)
        st, _ = self.evaluate(A, self.config(report, key), ls, lv, placebo=self.draws)
        rows = json.loads(self.scoreboard.read_text(encoding='utf-8')) if self.scoreboard.exists() else []
        rows = [r for r in rows if r['round'] != label]
        rows.insert(0, dict(round=label, chosen=f'{report}:{key}', ref='', **self.board_row(st)))
        self.scoreboard.write_text(json.dumps(rows, indent=1, default=float), encoding='utf-8')
        self.render_scoreboard(rows)
        print(label, report, key, 'goal', round(st['goal'], 3), st['goal_parts'], 'periods', st.get('periods'),
              'placebo', round(st['placebo']['median'], 3), 'total', round(st['total'], 3), flush=True)
        return st


def main(study, argv):
    """python -m studies.<id>.replicate round R3 | diagnose r3.json | robust r3.json | final r3.json |
    three r3.json | negations r3.json"""
    action = argv[1]
    if action == 'round':
        study.round(argv[2])
    elif action in ('diagnose', 'robust', 'final', 'three'):
        report = argv[2] if len(argv) > 2 else ''
        getattr(study, action)(report, argv[3] if len(argv) > 3 else 'chosen')
    elif action == 'negations':
        for r in study.stale_negations(argv[2]):
            print('STALE', r['round'], r['candidate'], r['reason'], r['changed'])
    else:
        raise SystemExit(main.__doc__)
