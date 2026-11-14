"""Causal R023 candidates; account fills alone extend nominated-name lifetimes."""
import numpy as np

from .rflow_focus import close_stop
from studies.trader_screens import screens

WATCH = 'persistent_close_pdh'
ROSTER = 'roster_close_pdh'
KINDS = (WATCH, ROSTER)


def nominations(A, picks):
    columns = {str(code): j for j, code in enumerate(A['codes'])}
    return {d: [columns[code] for code in picks.get(str(day), ())]
            for d, day in enumerate(A['days'])}


def roster(A):
    """Exact 60-session close gains, endpoints in [d-250, d-10], inclusive.

    ADR and the complete 20-session turnover mean are known at d-1.
    Work in 64-name blocks; keep only the eligibility mask for the whole panel.
    """
    close = A['close']
    result = np.zeros(close.shape, dtype=bool)
    for start in range(0, close.shape[1], 64):
        sl = slice(start, start+64)
        c = np.asarray(close[:, sl], dtype=float)
        wave = np.zeros(c.shape, dtype=bool)
        wave[60:] = (np.isfinite(c[60:]) & np.isfinite(c[:-60]) & (c[:-60] > 0)
                     & (c[60:] >= 2.5*c[:-60]))
        prefix = np.concatenate((np.zeros((1, c.shape[1]), dtype=int),
                                 np.cumsum(wave, axis=0)), axis=0)
        turnover = screens.rolling(np.asarray(A['_stage_panel']['turnover'][:, sl], dtype=float), 20, 'mean')
        for d in range(10, len(c)):
            proven = prefix[d-9] - prefix[max(0, d-250)] > 0
            result[d, sl] = proven & (A['adr'][d-1, sl] >= 4.) & (turnover[d-1] >= 5e7)
    return result


def build(A, book, picks, rules):
    if not (rules.persistent_watch or rules.historical_roster):
        return book
    nominated = nominations(A, picks)
    eligible = A.get('_roster')
    if rules.historical_roster and eligible is None:
        eligible = A['_roster'] = roster(A)
    possible, result = set(), []
    for d, original in enumerate(book):
        if d:
            possible.update(nominated.get(d-1, ()))
        rows = list(original)
        if d:
            own = {e[1] for e in original if e[2] > 0}
            universe = (possible if rules.persistent_watch else set()) | (
                set(np.flatnonzero(eligible[d])) if rules.historical_roster else set())
            for j in sorted(universe-own):
                values = [A[k][t, j] for k, t in (('open', d), ('high', d), ('low', d),
                    ('close', d), ('high', d-1), ('adr', d-1), ('e9', d), ('e21', d))]
                if not np.isfinite(values).all() or min(values) <= 0:
                    continue
                if not (A['close'][d, j] > A['high'][d-1, j] and A['e9'][d, j] > A['e21'][d, j]):
                    continue
                fill = float(A['close'][d, j])
                stop = close_stop(fill, float(A['low'][d, j]), float(A['adr'][d-1, j]))
                if stop is None:
                    continue
                for kind, allowed in ((WATCH, rules.persistent_watch and j in possible),
                                      (ROSTER, rules.historical_roster and eligible[d, j])):
                    if allowed:
                        rows.append(((0, d, str(A['codes'][j])), j, 1, fill, stop, kind, None, None, .30))
        result.append(rows)
    return result


def resolve(orders, d, recent):
    active = {j for j, born in recent.items() if 0 <= d-born <= 60}
    native = {e[1] for e in orders if e[2] > 0 and e[5] not in KINDS}
    watch = {e[1] for e in orders if e[5] == WATCH and e[1] in active}
    result = []
    for e in orders:
        j, kind = e[1], e[5]
        if kind in KINDS and j in native:
            continue
        if kind == WATCH and j not in active:
            continue
        if kind == ROSTER and j in watch:
            continue
        tier = 1 if kind == WATCH else 2 if kind == ROSTER else 0
        result.append(((tier, *e[0]), *e[1:]))
    return result


def inputs(A, picks, rules):
    return {'lifecycle_nominations': nominations(A, picks)} if rules.persistent_watch else {}
