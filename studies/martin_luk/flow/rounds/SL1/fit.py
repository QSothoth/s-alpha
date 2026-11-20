"""Fit the preregistered PF1 subsets and publish bounded daily score grids."""
from hashlib import sha256
import mmap
from pathlib import Path
import sys
from types import SimpleNamespace
from tempfile import TemporaryFile
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.PFH1 import fit as pfh
from studies.martin_luk.flow.rounds.PFH1 import prepare

from .build import OUT, PREREG, WORK, check_panel, disk, require_limits

pf0, models, q = pfh.pf0, pfh.models, pfh.q
YEARS, CROSS = pfh.YEARS, pfh.CROSS
BASE, ARMS = 'PF1', ('S-a', 'S-b', 'S-c')
FLOOR = 50_000_000
CORE = (
    'ext_ema9_adr', 'ext_ema50_adr', 'ema_stack', 'ema21_slope10_pct',
    'avwap_base_low_adr', 'avwap_base_high_adr', 'avwap_big_gap_adr',
    'base_length', 'from_high252_pct', 'over_prior_high_adr',
    'rising_swing_lows', 'unfilled_gap_above_distance_adr',
    'theme_strength_percentile', 'theme_peers_scope', 'theme_peers_moving',
    'theme_peer_ret5', 'theme_peer_ret1',
    'inside_day', 'nr7', 'contract3_adr', 'adr20_pct',
)
TECHNICAL = {
    BASE: tuple(models.TECHNICAL),
    'S-a': tuple(name for name in models.TECHNICAL if name not in pfh.FAMILIES['volatility']),
    'S-b': CORE, 'S-c': CORE,
}
STAGES = tuple(pf0.STAGES)
LEVELS = ('L2.8', 'L1')


def prior_liquidity(turnover, day):
    window = turnover[day-20:day]
    assert len(window) == 20
    return np.isfinite(window).all(axis=0) & (window.mean(axis=0, dtype=np.float64) >= FLOOR)


def turnover_rows(data, turnover):
    keep = np.zeros(data.matrix.shape[1], dtype=bool)
    for d, rows in data.sessions.items():
        keep[rows] = prior_liquidity(turnover, d)[data.lookup(d) >= 0]
    return keep


def references(matrix, columns, market):
    ranks, digest = [], sha256()
    assert len(market)
    for i in columns:
        observed = matrix[i, market]
        values = np.sort(observed[np.isfinite(observed)])
        ranks.append(values)
        digest.update(len(values).to_bytes(8, 'little'))
        digest.update(values.tobytes())
        matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return ranks, digest.hexdigest()


def basis(values, ranks, with_interactions):
    raw, states = models.design(values, ranks)
    if with_interactions:
        return raw, states
    state_columns = states[:, :, None] == np.arange(4 * len(STAGES))
    dummy = state_columns.any(axis=1)
    return np.column_stack((raw, dummy)), states


def estimate(matrix, columns, ids, labels, ranks, interactions):
    assert len(labels) > labels.sum() > 0
    with TemporaryFile(dir=WORK) as stream:
        width = 1 + 3 * len(ranks) + (0 if interactions else 4 * len(STAGES))
        inputs = np.memmap(stream, mode='w+', dtype=np.float32, shape=(len(ids), width))
        states = np.empty((len(ids), len(STAGES)), dtype=np.intp)
        for start in range(0, len(ids), models.BLOCK):
            sl = slice(start, start + models.BLOCK)
            inputs[sl], states[sl] = basis(matrix[np.ix_(columns, ids[sl])], ranks, interactions)
            if start % (8 * models.BLOCK) == 0:
                matrix._mmap.madvise(mmap.MADV_DONTNEED)
                inputs._mmap.madvise(mmap.MADV_DONTNEED)
        inputs.flush()
        return models.fit_logistic(inputs, states, labels, interactions)


def score_days(data, sessions, columns, ranks, params, interactions, keep, grid=None):
    results = []
    for i, (d, sl) in enumerate(sessions.items()):
        stocks = np.flatnonzero(data.lookup(d) >= 0)
        ids = np.arange(sl.start, sl.stop)
        assert np.array_equal(data.lookup(d)[stocks], ids)
        if keep is not None:
            stocks, ids = stocks[keep[sl]], ids[keep[sl]]
        design, states = basis(data.matrix[np.ix_(columns, ids)], ranks, interactions)
        scores = np.empty(len(ids), dtype=np.float32)
        models.logistic_objective(design, states, None, None, params, interactions, scores=scores)
        assert np.isfinite(scores).all()
        if grid is not None:
            grid[d, stocks] = scores
        results.append(scores)
        if i % 16 == 0:
            data.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return results


def run_arm(arm, training, evaluation, targets, season, turnover, archive, folder):
    disk()
    technical = TECHNICAL[arm]
    columns = np.array([pf0.NAMES.index(n) for n in (*technical, *STAGES)])
    train_dates = {d: sl for d, sl in training.sessions.items() if training.dates[d][:4] in season}
    ids, labels, label_days = training.rows(targets)
    assert all(d in train_dates for d in label_days)
    interactions = arm in (BASE, 'S-a')
    train_keep = test_keep = None
    if arm == 'S-c':
        train_keep = turnover_rows(training, turnover)
        ids, labels = ids[train_keep[ids]], labels[train_keep[ids]]
        test_keep = train_keep if training is evaluation else turnover_rows(evaluation, turnover)
    ranks, digest = references(training.matrix, columns[:len(technical)], ids[~labels])
    if archive is None:
        params, check = estimate(training.matrix, columns, ids, labels, ranks, interactions)
    else:
        params, check = np.asarray(archive['params']), archive['fit']
    grid = np.lib.format.open_memmap(folder / f'{arm}.npy', mode='w+', dtype=np.float32,
                                     shape=(len(evaluation.dates), len(evaluation.codes)))
    grid[:] = np.nan
    pooled = season == YEARS
    values = score_days(training, train_dates, columns, ranks, params, interactions, train_keep,
                        grid if pooled else None)
    cut, count = pfh.capacity_cut(np.concatenate(values, dtype=np.float64), 10 * len(train_dates))
    if archive is not None:
        assert cut == archive['cut'], (arm, cut, archive['cut'])
    if not pooled:
        dates = {d: sl for d, sl in evaluation.sessions.items() if evaluation.dates[d][:4] not in season}
        assert train_dates.keys().isdisjoint(dates)
        score_days(evaluation, dates, columns, ranks, params, interactions, test_keep, grid)
    grid.flush()
    print(arm, season, int(labels.sum()), int((~labels).sum()), check, 'RSS', pfh.rss(), flush=True)
    return dict(params=params.tolist(), cut=cut, fit=check, reference_sha256=digest,
                columns=list(technical) + list(STAGES),
                positive=int(labels.sum()), negative=int((~labels).sum()),
                training_width=count / len(train_dates), fit_sessions=[training.dates[d] for d in label_days],
                cutoff_period=[training.dates[min(train_dates)], training.dates[max(train_dates)]])


def prepared():
    check_panel(*pfh.selected_input())
    with patch.multiple(prepare, OUT=OUT, WORK=WORK, PREREG=PREREG,
                        qo=SimpleNamespace(require_limits=require_limits)):
        return prepare.execution_inputs()


def labels():
    path = WORK / 'labels.json'
    if not path.exists():
        context = prepared()[0]
        fields = ('days', 'codes', 'rows', 'ledger_sha', 'pins')
        with path.open('x', encoding='utf-8') as stream:
            prepare.ea.dn.write_row(stream, {**{k: context[k] for k in fields}, 'legs': context['snap']['legs']})
    return q.read(path)


def main(fold):
    require_limits()
    own = labels()
    directory, snap = pfh.selected_input()
    check_panel(directory, snap)
    q.OUT = OUT
    q.guard(directory, (WORK.resolve(),))
    with patch.object(pfh, 'WORK', WORK):
        full = pfh.Features('full')
        training = pfh.Features('cold') if fold == 'reverse' else full
    assert own['days'] == full.dates == training.dates and own['codes'] == full.codes == training.codes
    assert own['pins'] == full.meta['pins'] == training.meta['pins']
    assert own['ledger_sha'] == full.meta['ledger_sha256'] == training.meta['ledger_sha256']
    folder = Path(snap['panel'])
    turnover = np.load(folder / 'turnover.npy', mmap_mode='r', allow_pickle=False)
    if fold == 'pooled':
        targets = pfh.pooled_targets(own['legs'], own['rows'], full)
        season, censored = YEARS, []
    else:
        train = '2024' if fold == 'forward' else '2025'
        outcomes = [np.load(folder / f'{name}.npy', mmap_mode='r', allow_pickle=False)
                    for name in ('high', 'close')]
        targets, _, censored = pfh.year_targets(train, own['rows'], full, *outcomes)
        season = (train,)
    scores = WORK / f'scores-{fold}'
    scores.mkdir()
    if fold == 'reverse-warm':
        warm = q.read(OUT.with_name('cy1') / 'fits.json')['fits']['2025']
        history = dict(scores={'full': dict(params=warm['params'], cut=warm['cutoffs']['K10'][0],
                                            fit=warm['check'])},
                       reference_sha256=warm['check']['reference_sha256'],
                       negative=warm['negative'])
    else:
        history = q.read(OUT.with_name('pfh1') / 'fits.json')[fold]
    records = {}
    for arm in (BASE, *ARMS):
        prior = history['scores']['full'] if arm == BASE else None
        if fold == 'pooled' and arm == 'S-a':
            prior = history['scores']['omit-volatility']
        records[arm] = run_arm(arm, training, full, targets, season, turnover, prior, scores)
    assert records[BASE]['reference_sha256'] == history['reference_sha256']
    assert records[BASE]['negative'] == history['negative']
    if fold != 'reverse-warm':
        assert records[BASE]['positive'] == history['positive']
    with (OUT / f'fit-{fold}.json').open('x', encoding='utf-8') as stream:
        pf0.dn.write_row(stream, dict(arms=records, warmup=training.meta['warmup_from'],
                                     prefixes=full.meta['prefixes'], index_hashes=full.meta['index_hashes'],
                                     pins=own['pins'], ledger_sha=own['ledger_sha'], censored=censored,
                                     feature_rss_mib=training.meta['rss_mib'], rss_mib=pfh.rss()))


if __name__ == '__main__':
    mode, = sys.argv[1:]
    assert mode in ('pooled', *CROSS, 'reverse-warm')
    main(mode)
