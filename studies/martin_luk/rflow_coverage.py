"""Causal trigger supply and finite likelihood nomination memory."""
from studies.martin_luk import rflow_likelihood as L

UNION_MODES = frozenset(('R33U', 'R33M', 'R33UM'))
INFO_MODES = frozenset(('R35S', 'R35R', 'R35M', 'R35SRM'))
MODES = UNION_MODES | INFO_MODES


def augment(A, selected, native_book, mode):
    if mode not in UNION_MODES:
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
    if mode in INFO_MODES:
        return information_select(cube, A, fitted, mode, native_book, fit_mode)
    selected = L.select(cube, list(map(str, A['days'])), list(map(str, A['codes'])), fitted, 'L4', fit_mode)
    selected = augment(A, selected, native_book, mode)
    # Memory and native arms retain the same causal basic eligibility as the H4 arm.
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    return {key: [c for c in names if cube[int(key), ci[c], L.FI['basic']] == 1]
            for key, names in selected.items()}


def information_select(cube, A, fitted, mode, native_book, fit_mode='crossfit'):
    codes, days = list(map(str, A['codes'])), list(map(str, A['days']))
    ci = {c:j for j,c in enumerate(codes)}
    memory = mode in ('R35M', 'R35SRM')
    nominations = L.select(cube, days, codes, fitted, 'L4', fit_mode) if memory else {}
    selected = {}
    for d, day in enumerate(days):
        if not d or day[:4] not in ('2024','2025'):
            continue
        native = list(dict.fromkeys(codes[e[1]] for e in sorted(native_book[d],key=lambda e:e[0]) if e[2]>0))
        recent = {c for t in range(max(1,d-10),d) for c in nominations.get(str(t),[])} if memory else set()
        watched = [c for c in sorted(recent-set(native)) if cube[d,ci[c],L.FI['basic']]==1
                   and A['close'][d,ci[c]] > A['high'][d-1,ci[c]]]
        names = native + watched
        if mode in ('R35S','R35SRM'):
            scores = L.score_rows(cube[d],cube[d-1],fitted[fit_mode][day[:4]]['10'])
            # Python's stable sort preserves the original trigger order on equal scores.
            names.sort(key=lambda c:-scores[ci[c]])
        selected[str(d)] = names
    return selected


def information_book(A, picks, native_book, native_metadata, cube, fitted, mode):
    """Preserve real native stops/metadata; memory must break the prior day's high."""
    if mode not in INFO_MODES:
        raise ValueError('unsupported information entry mode')
    generated, metadata = L.entry_book(A,picks)
    metadata.update(native_metadata)
    days, codes = list(map(str,A['days'])), list(map(str,A['codes']))
    ci = {c:j for j,c in enumerate(codes)}
    book = [[] for _ in days]
    for d,day in enumerate(days):
        names = picks.get(day,[])
        if not names:
            continue
        native = {codes[e[1]]:e for e in native_book[d] if e[2]>0}
        fallback = {codes[e[1]]:e for e in generated[d]}
        scores = L.score_rows(cube[d],cube[d-1],fitted['crossfit'][day[:4]]['10'])
        extra_rank = max((e[0][0] for e in native.values()),default=-1)+1
        for rank,code in enumerate(names):
            entry = native.get(code,fallback.get(code))
            if entry is None:
                continue
            priority = entry[0]
            if mode in ('R35S','R35SRM'):
                priority = (rank,*priority[1:])
            elif code not in native:
                priority = (extra_rank+rank,*priority[1:])
            entry = (priority,*entry[1:])
            if mode in ('R35R','R35SRM') and code in native and scores[ci[code]] >= fitted['entry_p50'][day[:4]]:
                multiplier = entry[9] if len(entry)>9 and entry[9] is not None else 1.
                entry = (*entry[:9],2.*multiplier,*entry[10:]) if len(entry)>9 else (*entry,2.)
            book[d].append(entry)
        book[d].sort(key=lambda e:e[0])
    return book,metadata
