"""Causal native-trigger union and finite likelihood nomination memory for R033."""
from studies.martin_luk import rflow_likelihood as L

MODES = frozenset(('R33U', 'R33M', 'R33UM'))


def augment(A, selected, native_book, mode):
    if mode not in MODES:
        raise ValueError('unsupported coverage mode')
    codes, days = list(map(str, A['codes'])), list(map(str, A['days']))
    ci = {c: j for j, c in enumerate(codes)}
    result = {}
    for key, today in selected.items():
        d = int(key)
        native = [codes[e[1]] for e in sorted(native_book[d], key=lambda e: e[0]) if e[2] > 0] \
            if mode in ('R33U', 'R33UM') else []
        memory = []
        if mode in ('R33M', 'R33UM'):
            recent = {code for t in range(max(1, d-10), d) for code in selected.get(str(t), [])}
            for code in sorted(recent - set(today)):
                j = ci[code]
                c, o, low = (float(A[k][d, j]) for k in ('close', 'open', 'low'))
                e9, e21 = (float(A[k][d, j]) for k in ('e9', 'e21'))
                pullback = e9 > e21 and low <= e9 < c and c > o
                breakout = c > float(A['high'][d-1, j])
                if pullback or breakout:
                    memory.append(code)
        # Native triggers have price confirmation; H4 order then memory code order is fixed.
        result[key] = list(dict.fromkeys(native + today + memory))
    return result


def select(cube, A, fitted, mode, native_book, fit_mode='crossfit'):
    selected = L.select(cube, list(map(str, A['days'])), list(map(str, A['codes'])), fitted, 'L4', fit_mode)
    selected = augment(A, selected, native_book, mode)
    # Memory and native arms retain the same causal basic eligibility as the H4 arm.
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    return {key: [c for c in names if cube[int(key), ci[c], L.FI['basic']] == 1]
            for key, names in selected.items()}
