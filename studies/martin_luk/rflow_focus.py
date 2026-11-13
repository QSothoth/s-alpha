"""Causal pullback setups; only the executing account can qualify a K1 signal."""
import numpy as np

K1 = 'focus_pullback'
K1B = 'nominated_pullback'
KINDS = (K1, K1B)


def close_stop(fill, low, adr):
    """E6c's unchanged 1% floor and min(5%, prior ADR/2) cap; tested against its entry book."""
    width, cap = max(.01, (fill-low)/fill), min(.05, adr/200)
    if width > cap+1e-12:
        return None if cap < .01 else fill*(1-cap)
    return float(min(low, fill*.99))


def build(A, book, picks, rules):
    if not (rules.focus_pullback or rules.nominated_pullback):
        return book
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    columns = {code: j for j, code in enumerate(codes)}
    possible, nominated, result = set(), {}, []
    c, h, l, e9, e21, e50 = (A[k] for k in ('close', 'high', 'low', 'e9', 'e21', 'e50'))
    for d, original in enumerate(book):
        if d:
            nominated.update({columns[code]: d-1 for code in picks.get(days[d-1], ())})
        nominated = {j: born for j, born in nominated.items() if d-born <= 20}
        rows = list(original)
        if d >= 5:
            own = {e[1] for e in original if e[2] > 0}
            universe = (possible if rules.focus_pullback else set()) | (
                nominated.keys() if rules.nominated_pullback else set())
            for j in sorted(universe-own):
                values = (A['open'][d, j], h[d, j], l[d, j], c[d, j], h[d-1, j],
                          l[d-1, j], A['adr'][d-1, j], e9[d, j], e21[d, j], e50[d, j],
                          e21[d-5, j], c[d-1, j], e21[d-1, j])
                if not np.isfinite(values).all() or min(values[:7]) <= 0:
                    continue
                if not (e9[d, j] > e21[d, j] > e50[d, j] and e21[d, j] > e21[d-5, j]
                        and np.any(l[d-3:d, j] <= e9[d-3:d, j])
                        and c[d-1, j] >= e21[d-1, j] and c[d, j] > h[d-1, j]):
                    continue
                fill = float(c[d, j])
                stop = close_stop(fill, float(l[d, j]), float(A['adr'][d-1, j]))
                if stop is None:
                    continue
                # This is a causal superset for sizing inputs, never an account qualification.
                # Possible names persist because a later add can renew the actual fill clock.
                for kind, eligible in ((K1, rules.focus_pullback and j in possible),
                                       (K1B, rules.nominated_pullback and j in nominated)):
                    if eligible:
                        rows.append(((0, d, codes[j]), j, 1, fill, stop, kind, None, None, .30))
        possible.update(e[1] for e in rows if e[2] > 0)
        result.append(rows)
    return result


def resolve(orders, d, recent):
    """Resolve at the close using fills strictly before this session, including adds."""
    active = {j: born for j, born in recent.items() if 0 < d-born <= 20}
    originals = {e[1] for e in orders if e[2] > 0 and e[5] not in KINDS}
    focus = {e[1] for e in orders if e[5] == K1 and e[1] in active}
    result = []
    for e in orders:
        j, kind = e[1], e[5]
        if kind in KINDS and j in originals:
            continue
        if kind == K1:
            if j not in active:
                continue
            priority = (0, -active[j], str(j))
        elif kind == K1B:
            if j in focus:
                continue
            priority = (2, *e[0])
        else:
            priority = (1, *e[0])
        result.append((priority, *e[1:]))
    return result
