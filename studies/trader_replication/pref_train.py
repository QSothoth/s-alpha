"""Train and cross-validate daily-stock preferences against alternatives armed on the same night."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path

import numpy as np

from . import panels, preference, systems, twin_kit
from .study import TIE_RS

END = '2025-12-31'


def groups(st, cfg, A, sessions):
    """Unique long candidates before reservation. Opening-gap signals have no overnight pivot."""
    sessions = sorted(set(sessions))
    if hasattr(st, 'book'):
        orders, _ = st.book(dict(A), cfg)
        return {d: sorted({e[1] for e in orders[d] if e[2] > 0}) for d in sessions}
    if not hasattr(st, 'overnight_orders'):
        raise ValueError('study has no resting book or causal setups')
    context = dict(A, v5={})
    orders, _ = st.overnight_orders(context, dict(cfg, orders=None), sessions, engine=True)
    return {d: sorted({e[1] for e in orders.get(d, ())}) for d in sessions}


@dataclass
class Samples:
    columns: tuple
    x: np.ndarray
    dates: np.ndarray
    codes: np.ndarray
    rs: np.ndarray
    ids: list
    training: np.ndarray
    targets: dict
    start: str
    end: str
    last: str
    digest: str
    incumbent: dict
    tiebreak: bool

    @property
    def positive(self):
        return np.array([bool(ids) for ids in self.ids], dtype=bool)


def samples(st, cfg, columns=None, *, market='us', start='2024-01-02', end=END, load_panel=None):
    """Collect one positive cell per dated long, nearest armed session to entry (earlier on ties).

    The loader must truncate before adjustment. Only in-window, same-calendar-year sessions are eligible.
    A possible positive on another night of its chart window is excluded from that night's negatives.
    """
    start, end = date.fromisoformat(start).isoformat(), date.fromisoformat(end).isoformat()
    if not start <= end <= END:
        raise ValueError('post-training selection must end by ' + END)
    st = systems._unwrap_study(st)
    A = (load_panel or panels.arrays)(market, upto=end, mode='frozen', bounded=True)
    if (A.get('mode') != 'frozen' or A.get('bounded_upto') != end or not len(A['days'])
            or not start <= str(A['days'][-1]) <= end):
        raise ValueError('unexpected frozen panel date range')
    A['F']._c = twin_kit.FeatureCache(24 << 20)
    A['F'].p = {}
    incumbent = cfg['pref_model']
    if isinstance(incumbent, str):
        incumbent = json.loads(preference.resolve_pref_path(st.reports, incumbent).read_text(encoding='utf-8'))
    columns = tuple(dict.fromkeys([*incumbent['columns'], *(columns or ())]))
    targets, windows = {}, {}
    for t, j, a, z, d in twin_kit.located(st, A, start, end):
        targets[t.id] = t.entry_date
        windows[t.id] = (j, d, [i for i in range(max(a, 1), z + 1)
                                if start <= A['days'][i] <= end and A['days'][i][:4] == t.entry_date[:4]])
    books = groups(st, cfg, A, {i for _, _, win in windows.values() for i in win})
    chosen, possible = {}, set()
    for trade, (j, d, win) in windows.items():
        armed = [i for i in win if j in books[i]]
        if armed:
            possible.update((i, j) for i in armed)
            chosen.setdefault((min(armed, key=lambda i: (abs(i-d), i)), j), []).append(trade)
    rows, training = [], []
    for d in sorted({i for i, _ in chosen}):
        cells = [(d, j) for j in books[d]]
        if len(cells) < 2:
            continue
        rows.extend(cells)
        # Ranking sees the entire book. Fitting needs an unambiguous alternative that night.
        has_negative = any(c not in possible for c in cells)
        training.extend(has_negative and (c in chosen or c not in possible) for c in cells)
    ds = np.array([d for d, _ in rows], dtype=np.intp)
    js = np.array([j for _, j in rows], dtype=np.intp)
    x = np.empty((len(rows), len(columns)))
    for i, name in enumerate(columns):
        values = st.features(A, columns=(name,), cfg=cfg)[name] if hasattr(st, 'features') else st.feature(A, name)
        x[:, i] = values[ds - 1, js]
        del values
    rs = st.rs(A)[ds - 1, js]
    return Samples(columns, x, np.asarray(A['days'])[ds], np.asarray(A['codes'])[js], rs,
                   [chosen.get(c, []) for c in rows], np.asarray(training, bool),
                   targets, start, end, str(A['days'][-1]), A['digest'],
                   incumbent, cfg.get('tiebreak') == 'rs')


def _model(data, rows, columns, penalty, stage_columns):
    cols = [data.columns.index(n) for n in columns]
    solver = preference.RankLogisticPreference(penalty=penalty, stage_columns=tuple(stage_columns))
    return solver.fit(data.x[rows][:, cols], data.positive[rows], columns,
                      objective='conditional', groups=data.dates[rows])


def fit(data, columns, *, penalty=1., stage_columns=(), path=None):
    """Fit a deployable JSON on the selection sample. Never embed training symbols in the scorer."""
    model = _model(data, data.training, columns, penalty, stage_columns)
    model['fit'] = dict(start=data.start, end=data.end, panel_last_day=data.last, data=data.digest,
                        bounded=True, objective='conditional', groups=model['fit_stats']['groups'],
                        negatives_per_group=model['fit_stats']['negatives_per_group'],
                        trades=sorted(t for ids, used in zip(data.ids, data.training) if used for t in ids))
    from .onboard import _validate_preference_model
    encoded = (json.dumps(model, indent=1, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    problems = _validate_preference_model(model, size_bytes=len(encoded))
    if problems:
        raise ValueError(', '.join(problems))
    if path is not None:
        Path(path).write_bytes(encoded)
    return model


def _ranks(data, rows, scores):
    ranks = {}
    for day in np.unique(data.dates[rows]):
        indices = np.flatnonzero(rows & (data.dates == day))
        # Non-finite preference sorts last, matching an unfundable/missing score.
        ordered = sorted(indices, key=lambda i: (-scores[i] if np.isfinite(scores[i]) else np.inf, data.codes[i]))
        for rank, i in enumerate(ordered, 1):
            ranks.update({ticket: rank for ticket in data.ids[i]})
    values = np.array(list(ranks.values()), dtype=float)
    return dict(n=len(values), ranks=ranks, mrr=float(np.mean(1 / values)),
                **{f'top{k}': float(np.mean(values <= k)) for k in (1, 3, 5)})


def cv(data, columns, *, penalty=1., stage_columns=()):
    """Two selection-year folds. The existing registered model is a fixed incumbent for both folds."""
    folds = {}
    for year, other in [('2024', '2025'), ('2025', '2024')]:
        test = np.char.startswith(data.dates.astype(str), year)
        train = np.char.startswith(data.dates.astype(str), other) & data.training
        target_n = sum(v.startswith(year) for v in data.targets.values())
        if not test.any() or not train.any():
            folds[year] = dict(targets=target_n, covered=int(sum(len(ids) for i, ids in enumerate(data.ids) if test[i])),
                               status='insufficient comparable groups')
            continue
        model = _model(data, train, columns, penalty, stage_columns)
        tie = TIE_RS * np.nan_to_num(data.rs) if data.tiebreak else 0.
        arms = dict(conditional=preference.score(data.x, model, data.columns) + tie,
                    incumbent=preference.score(data.x, data.incumbent, data.columns) + tie,
                    rs=np.nan_to_num(data.rs) if data.tiebreak else data.rs)
        folds[year] = dict(targets=target_n, train_year=other, groups=len(np.unique(data.dates[test])),
                           **{name: _ranks(data, test, scores) for name, scores in arms.items()})
    return folds
