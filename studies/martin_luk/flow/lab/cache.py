"""Open immutable feature inputs and reproduce the archived daily score grids."""
from dataclasses import dataclass
from hashlib import sha256 as hasher
import json
import mmap
from pathlib import Path
import pickle
import resource
import tempfile
from time import perf_counter

import numpy as np

from studies.martin_luk.flow.rounds.CY1.fit_lists import fit_rows, labels
from studies.martin_luk.flow.rounds.PF0 import features as pf0
from studies.martin_luk.flow.rounds.PF0 import models as logistic
from studies.martin_luk.flow.rounds.PF1.fit import capacity_cut, day_slices
from studies.martin_luk.flow.r029_diagnose import inputs as selection_inputs

from .guard import JOBS, L1, L2, ROOT, STOP, check_dates, index_prefix, install_guard, preflight_check, read_json, sha256

FREEZE = JOBS / 'fz1' / 'FREEZE.json'
HARNESS = ROOT / 'studies/martin_luk/flow/rounds/JS1/work/harness'
AD1 = JOBS / 'ad1' / 'logits.npy'
MODELS = ('PF1', 'S-a', 'S-b+', 'S-c+', 'M-b', 'M-c', 'M-c2')
FOLDS = {'pooled': ('2024', '2025'), 'forward': ('2024',), 'reverse-warm': ('2025',)}
STAGES = pf0.STAGES
FLOORED = {'S-c+', 'M-c', 'M-c2'}
INTERACTIONS = {'PF1', 'S-a'}


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _manifest(directory, files=None, verify_checksum=False):
    directory = Path(directory)
    path = directory / 'MANIFEST.json'
    info = read_json(path)
    check_dates((info['max_date'],))
    inventory = set(info['sha256'])
    if (files is not None and set(files) != inventory or
            inventory != {p.name for p in directory.iterdir()} - {path.name}):
        raise ValueError(f'Cache inventory differs from manifest: {path}')
    for item in (directory, path, *(directory / name for name in inventory)):
        if item.is_symlink() or item.stat().st_mode & 0o222:
            raise PermissionError(f'Cache input must be read-only: {item}')
    if verify_checksum:
        for name, expected in info['sha256'].items():
            if sha256(directory / name) != expected:
                raise ValueError(f'Cache checksum mismatch: {directory / name}')
    return info


@dataclass
class Features:
    manifest: dict
    meta: dict
    index: dict
    matrix: np.ndarray

    def __post_init__(self):
        self.dates = self.meta['days']
        self.codes = self.meta['codes']
        self.columns = {code: i for i, code in enumerate(self.codes)}
        self.sessions = day_slices(self.index, self.meta, FOLDS['pooled'])

    def rows(self, targets):
        use = {d: names for d, names in targets.items() if d in self.sessions}
        ids, positive = fit_rows(self.index, self.sessions, use, self.columns)
        return ids, positive, list(use)

    def lookup(self, day):
        return self.index['lookup'][day - self.index['ixs'][0]]


def open_l1_cache(cache_dir=L1, verify_checksum=False):
    folder = Path(cache_dir)
    manifest = _manifest(folder, ('features.npy', 'index.json', 'index.npz'), verify_checksum)
    meta = read_json(folder / 'index.json')
    days, codes = meta['days'], meta['codes']
    check_dates(days)
    if (days != sorted(set(days)) or days[-1] != manifest['max_date'] or
            days[0] != manifest['warmup_from'] or len(codes) != len(set(codes)) or
            len(codes) != manifest['stocks'] or manifest['columns'] != list(pf0.NAMES)):
        raise ValueError('Invalid L1 calendar or codes')
    with np.load(folder / 'index.npz', allow_pickle=False) as source:
        index = dict(source)
    sessions = index['ixs']
    np.testing.assert_array_equal(sessions, np.arange(days.index('2024-01-02'), len(days)))
    np.testing.assert_array_equal(index['p'], sessions - 1)
    np.testing.assert_array_equal(np.count_nonzero(index['lookup'] >= 0, axis=1), np.diff(index['offsets']))
    matrix = np.load(folder / 'features.npy', mmap_mode='r', allow_pickle=False)
    if (list(matrix.shape) != manifest['shape'] or str(matrix.dtype) != manifest['dtype'] or
            list(index['lookup'].shape) != manifest['lookup_shape'] or
            index['lookup'].shape != (len(sessions), len(codes)) or
            not np.all((0 <= index['completed']) & (index['completed'] <= index['p'])) or
            matrix.shape != (len(manifest['columns']), int(index['offsets'][-1]))):
        raise ValueError('Invalid L1 matrix or index')
    return Features(manifest, meta, index, matrix)


def validate_l1_cache(cache_dir=L1, verify_checksum=False):
    return open_l1_cache(cache_dir, verify_checksum).manifest


def index_bars(path, days):
    header, rows = index_prefix(path)
    fields = ('close', 'high', 'low')
    cols = [header.index(field) for field in fields]
    first = days[0]
    records = {row[0][:10]: [float(row[j]) for j in cols] for row in rows if row[0][:10] >= first}
    values = np.array([records.get(day, [np.nan] * len(fields)) for day in days])
    return dict(zip(fields, values.T, strict=True))


def build_l1_cache(out, cache_dir=L1):
    out, cache_dir = Path(out).resolve(), Path(cache_dir).absolute()
    preflight_check(out, (out,))
    directory, snap = selection_inputs()
    directory = directory.resolve()
    if cache_dir.exists():
        install_guard(directory, (out,), (cache_dir,))
        return validate_l1_cache(cache_dir, verify_checksum=True)
    temporary = Path(tempfile.mkdtemp(prefix='.l1-', dir=cache_dir.parent))
    try:
        preflight_check(out, (out, temporary))
        install_guard(directory, (out, temporary, cache_dir), (), tuple(pf0.INDEX_FILES.values()))
        freeze = read_json(FREEZE)
        pins = freeze['inputs']['pins']
        panel_path = Path(snap['panel'])
        names = (*pf0.BARS.values(), 'days', 'codes')
        for path in (directory / 'selection-inputs.json', *(panel_path / f'{n}.npy' for n in names)):
            if sha256(path) != pins[str(path.relative_to(directory))]:
                raise ValueError(f'Frozen panel checksum mismatch: {path}')
        arrays = {n: np.load(panel_path / f'{n}.npy', mmap_mode='r', allow_pickle=False) for n in names}
        days, codes = arrays['days'].tolist(), arrays['codes'].tolist()
        check_dates(days)
        if days[-1] != STOP or days != snap['calendar']:
            raise ValueError('Frozen panel calendar differs from snapshot')
        benchmark = {name: index_bars(path, days) for name, path in pf0.INDEX_FILES.items()}
        hashes = {name: hasher(np.stack(tuple(values.values())).tobytes()).hexdigest()
                  for name, values in benchmark.items()}
        source = read_json(JOBS / 'pf0' / 'separability.json')
        if hashes != source['index_hashes'] or list(pf0.NAMES) != source['features']:
            raise ValueError('Benchmark prefix differs from frozen features')
        label_days = {day: set(rows) for fold in source['folds'].values() for day, rows in fold['detail'].items()}
        union = {d: label_days.get(days[d], set()) for d in range(days.index('2024-01-02'), len(days))}
        panel = {k: arrays[name] for k, name in pf0.BARS.items()}
        material = pf0.build(snap, dict(panel, codes=codes), union, benchmark, matrix_limit_mib=420)
        matrix = material.pop('values')
        shape = list(matrix.shape)
        np.save(temporary / 'features.npy', matrix, allow_pickle=False)
        del matrix
        prefixes = material.pop('prefixes')
        np.savez(temporary / 'index.npz', **material)
        meta = dict(days=days, codes=codes, warmup_from=days[0], prefixes=prefixes, index_hashes=hashes,
                    pins=pins, ledger_sha256=freeze['inputs']['selection_ledger_sha256'],
                    rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
        write_json(temporary / 'index.json', meta)
        manifest = dict(max_date=days[-1], warmup_from=days[0], last_feature_asof=days[int(max(material['p']))],
                        columns=list(pf0.NAMES), shape=shape, dtype='float32', stocks=len(codes),
                        lookup_shape=list(material['lookup'].shape), build_commit=freeze['source_revision'],
                        sha256={path.name: sha256(path) for path in temporary.iterdir()})
        publish_cache(temporary, cache_dir, manifest, validate_l1_cache)
    finally:
        remove_staging(temporary)
    preflight_check(out, (out,))
    return manifest


def context_data(directory, *, labels_only=False):
    """Read the pinned selection snapshot. Only the inference path needs its arrays."""
    pins = read_json(FREEZE)['inputs']
    manifest = read_json(HARNESS / 'manifest.json')
    if manifest['protocol'] != 2 or manifest['selection_end'] != STOP or manifest['files'] != pins['context_files']:
        raise ValueError('Invalid selection context manifest')
    names = ('context.pickle',) if labels_only else ('context.pickle', 'derived.npz')
    for name in names:
        if sha256(HARNESS / name) != manifest['files'][name]:
            raise ValueError(f'Context checksum mismatch: {name}')

    loaded = {}

    class ContextReader(pickle.Unpickler):
        def persistent_load(self, ref):
            if labels_only:
                return None
            if ref not in loaded:
                if ref[0] == 'mmap':
                    _, path, dtype, shape, offset = ref
                    candidate = Path(path).resolve()
                    if not candidate.is_relative_to(directory):
                        raise ValueError(f'Context array outside the snapshot: {candidate}')
                    loaded[ref] = np.asarray(np.memmap(candidate, dtype=dtype, mode='r', shape=shape, offset=offset))
                elif ref[0] == 'npz':
                    loaded[ref] = saved[ref[1]]
                else:
                    raise ValueError('Unsupported context array reference')
                loaded[ref].flags.writeable = False
            return loaded[ref]

    with (HARNESS / 'context.pickle').open('rb') as stream:
        if labels_only:
            ctx = ContextReader(stream).load()
        else:
            with np.load(HARNESS / 'derived.npz', allow_pickle=False) as saved:
                ctx = ContextReader(stream).load()
    check_dates(ctx['days'])
    rows = tuple(ctx['rows'])
    for row in rows:
        check_dates(row[k] for k in ('entry_date', 'window_lo', 'window_hi'))
    if ctx['days'][-1] != STOP or ctx['ledger_sha'] != pins['selection_ledger_sha256'] or ctx['pins'] != pins['pins']:
        raise ValueError('Selection snapshot differs from the frozen inputs')
    return ctx


def archived_fits(fold):
    first = JOBS / 'sl2' / f'fit-{fold}.json'
    second = JOBS / 'sl4' / f'fit-{fold}.json'
    one, two = (read_json(p) for p in (first, second))
    if one['training'] != list(FOLDS[fold]) or two['training'] != one['training']:
        raise ValueError(f'Archived training years differ for {fold}')
    for name in one['arms'].keys() & two['arms'].keys():
        if one['arms'][name] != two['arms'][name]:
            raise ValueError(f'Archived fits disagree: {fold}/{name}')
    if fold == 'pooled':
        third = read_json(JOBS / 'sl3' / 'fit.json')['arms']
        for name, record in third.items():
            if record != one['arms'][name]:
                raise ValueError(f'Archived SL3 fit differs: {name}')
    return one, {**one['arms'], **two['arms']}


def targets_for(fold, full, context, panel):
    if fold == 'pooled':
        targets = {}
        for g in context['snap']['legs']:
            for day in range(g['first'], (g['first'] + g['peak']) // 2 + 1):
                targets.setdefault(day, set()).add(g['code'])
        by_day = {day: d for d, day in enumerate(full.dates)}
        for row in context['rows']:
            if row['side'] == 'long' and row['entry_date']:
                code = pf0.match(row['ticker'], full.columns) or pf0.full_code(row['ticker'], 'us')
                targets.setdefault(by_day[row['entry_date']], set()).add(code)
        return dict(sorted(targets.items())), []
    year, = FOLDS[fold]
    dates = [d for d in full.sessions if full.dates[d].startswith(year)]
    lo, hi = dates[0], dates[-1] + 1
    high, close = (np.load(panel / f'{name}.npy', mmap_mode='r', allow_pickle=False)
                   for name in ('high', 'close'))
    targets, _, censored = labels(full.dates[lo:hi], context['rows'], full.columns, high[lo:hi], close[lo:hi])
    return {lo + d: names for d, names in targets.items()}, censored


def prior_liquidity(turnover, day, floor=50_000_000):
    window = turnover[day-20:day]
    return np.isfinite(window).all(axis=0) & (window.mean(axis=0, dtype=np.float64) >= floor)


def turnover_rows(full, turnover, floor=50_000_000):
    keep = np.zeros(full.matrix.shape[1], dtype=bool)
    for d, rows in full.sessions.items():
        keep[rows] = prior_liquidity(turnover, d, floor)[full.lookup(d) >= 0]
    return keep


def references(matrix, columns, market):
    ranks, digest = [], hasher()
    if not len(market):
        raise ValueError('Training fold has no reference rows')
    for i in columns:
        observed = matrix[i, market]
        values = np.sort(observed[np.isfinite(observed)])
        ranks.append(values)
        digest.update(len(values).to_bytes(8, 'little'))
        digest.update(values.tobytes())
        matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return ranks, digest.hexdigest()


def design(values, ranks, interactions, liquidity_square):
    base, states = logistic.design(values, ranks)
    if not interactions:
        dummies = (states[:, :, None] == np.arange(4 * len(STAGES))).any(axis=1)
        base = np.column_stack((base, dummies))
        if not liquidity_square:
            base[:, 2 * len(ranks)] = 0.
    return base, states


def score_days(full, sessions, columns, ranks, params, interactions, keep, grid=None, *,
               liquidity_square=False):
    scored = []
    for i, (d, span) in enumerate(sessions.items()):
        stocks = np.flatnonzero(full.lookup(d) >= 0)
        ids = np.arange(span.start, span.stop)
        if keep is not None:
            stocks, ids = stocks[keep[span]], ids[keep[span]]
        base, states = design(full.matrix[np.ix_(columns, ids)], ranks, interactions, liquidity_square)
        values = np.empty(len(ids), dtype=np.float32)
        logistic.logistic_objective(base, states, None, None, params, interactions, scores=values)
        if not np.isfinite(values).all():
            raise ValueError(f'Non-finite score for {full.dates[d]}')
        if grid is not None:
            grid[d, stocks] = values
        scored.append(values)
        if i % 16 == 0:
            full.matrix._mmap.madvise(mmap.MADV_DONTNEED)
    return scored


def make_grid(path, full, targets, fold, record, model, keep, ad1):
    train = {d: span for d, span in full.sessions.items() if full.dates[d][:4] in FOLDS[fold]}
    columns = [full.manifest['columns'].index(name) for name in record['columns']]
    if record['columns'][-len(STAGES):] != list(STAGES):
        raise ValueError(f'Unexpected archived feature list: {model}')
    ids, labels, label_days = full.rows(targets)
    if keep is not None:
        ids, labels = ids[keep[ids]], labels[keep[ids]]
    ranks, digest = references(full.matrix, columns[:-len(STAGES)], ids[~labels])
    expected = (record['positive'], record['negative'], record['fit_sessions'], record['reference_sha256'])
    actual = (int(labels.sum()), int((~labels).sum()), [full.dates[d] for d in label_days], digest)
    if actual != expected:
        raise ValueError(f'Archived training evidence differs: {fold}/{model}: {actual[:-1]}')
    shape = len(full.dates), len(full.codes)
    pooled = fold == 'pooled'
    original = ad1[int(not pooled)] if model == 'PF1' else None
    dtype = np.float32
    if original is not None:
        for start in range(0, shape[0], 32):
            part = original[start:start+32]
            if not np.array_equal(part.astype(np.float32), part, equal_nan=True):
                dtype = original.dtype
                break
    grid = np.lib.format.open_memmap(path, mode='w+', dtype=dtype, shape=shape)
    grid[:] = np.nan
    params = np.asarray(record['params'], dtype=float)
    interactions = model in INTERACTIONS
    evaluation = tuple(year for year in FOLDS['pooled'] if pooled or year not in FOLDS[fold])
    if original is not None:
        grid[:] = original
        if fold == 'reverse-warm':
            grid[next(d for d in train):] = np.nan
    else:
        sessions = {d: span for d, span in full.sessions.items() if full.dates[d][:4] in evaluation}
        scores = score_days(full, sessions, columns, ranks, params, interactions, keep, grid)
        if pooled:
            cut, count = capacity_cut(np.concatenate(scores, dtype=np.float64), 10 * len(train))
            if (cut, count / len(train)) != (record['cut'], record['training_width']):
                raise ValueError(f'Archived cutoff differs: {fold}/{model}: {cut} vs {record["cut"]}')
    grid.flush()
    return dict(record, dtype=str(grid.dtype), shape=list(grid.shape), file=path.name, sha256=sha256(path),
                evaluation_years=list(evaluation), ad1_paired_fold=(model, fold) == ('PF1', 'forward'))


def validate_l2_cache(directory=L2, verify_checksum=False):
    directory = Path(directory)
    manifest = _manifest(directory, verify_checksum=verify_checksum)
    if manifest['l1_manifest_sha256'] != sha256(L1 / 'MANIFEST.json'):
        raise ValueError('L2 depends on a different L1 manifest')
    full = open_l1_cache()
    expected_shape = (len(full.dates), len(full.codes))
    if manifest['max_date'] != full.dates[-1] or set(manifest['folds']) != FOLDS.keys():
        raise ValueError('Unexpected L2 calendar or folds')
    original = open_ad1(full) if verify_checksum else None
    expected_files = set()
    for fold, records in manifest['folds'].items():
        _, archived = archived_fits(fold)
        if set(records) != set(MODELS):
            raise ValueError(f'Unexpected L2 models for {fold}')
        for model, record in records.items():
            path = directory / record['file']
            expected_files.add(f'{fold}-{model}.npy')
            grid = np.load(path, mmap_mode='r', allow_pickle=False)
            if (path.name != f'{fold}-{model}.npy' or grid.shape != expected_shape or
                    list(grid.shape) != record['shape'] or str(grid.dtype) != record['dtype'] or
                    record['sha256'] != manifest['sha256'][path.name] or
                    any(record[k] != v for k, v in archived[model].items())):
                raise ValueError(f'Invalid L2 grid: {path}')
            if original is not None and model == 'PF1' and fold in ('pooled', 'forward'):
                selected = original[int(fold == 'forward')]
                for start in range(0, len(full.dates), 32):
                    np.testing.assert_array_equal(grid[start:start + 32], selected[start:start + 32])
    if set(manifest['sha256']) != expected_files:
        raise ValueError('Unexpected L2 inventory')
    return manifest


def open_ad1(full):
    from studies.martin_luk.flow.r040_search import digest

    meta = read_json(AD1.with_name('probabilities.json'))
    if (meta['rows_sha256'] != digest(full.dates) or meta['columns_sha256'] != digest(full.codes)
            or meta['logits_sha256'] != sha256(AD1) or meta['data'] != full.meta['pins']):
        raise ValueError('Invalid AD1 score archive')
    original = np.load(AD1, mmap_mode='r', allow_pickle=False)
    if original.shape != (2, len(full.dates), len(full.codes)):
        raise ValueError('Unexpected AD1 matrix dimensions')
    return original


def publish_cache(temporary, destination, manifest, validate):
    write_json(temporary / 'MANIFEST.json', manifest)
    for path in temporary.iterdir():
        path.chmod(0o444)
    temporary.chmod(0o555)
    validate(temporary, verify_checksum=True)
    temporary.rename(destination)


def remove_staging(temporary):
    if temporary.exists():
        temporary.chmod(0o755)
        for path in temporary.iterdir():
            path.unlink()
        temporary.rmdir()


def build_l2_cache(out):
    started = perf_counter()
    out = Path(out).resolve()
    preflight_check(out, (out,))
    directory, snap = selection_inputs()
    directory = directory.resolve()
    if L2.exists():
        install_guard(directory, (out,), (L1, L2), (AD1,))
        return validate_l2_cache(verify_checksum=True)
    temporary = Path(tempfile.mkdtemp(prefix='.l2-', dir=L2.parent))
    try:
        preflight_check(out, (out, temporary))
        install_guard(directory, (out, temporary, L2), (L1, L2), (AD1,))
        full = open_l1_cache(verify_checksum=True)
        ctx = context_data(directory, labels_only=True)
        if ctx['days'] != full.dates or list(ctx['codes']) != full.codes or ctx['snap'] != snap:
            raise ValueError('L1 calendar, codes or snapshot differ from frozen inputs')
        panel = Path(snap['panel'])
        ad1 = open_ad1(full)
        turnover = np.load(panel / 'turnover.npy', mmap_mode='r', allow_pickle=False)
        keep = turnover_rows(full, turnover)
        folds = {}
        for fold in FOLDS:
            history, records = archived_fits(fold)
            targets, censored = targets_for(fold, full, ctx, panel)
            if history['censored'] != censored or history['ledger_sha'] != ctx['ledger_sha']:
                raise ValueError(f'Archived labels differ: {fold}')
            folds[fold] = {}
            for model in MODELS:
                path = temporary / f'{fold}-{model}.npy'
                folds[fold][model] = make_grid(path, full, targets, fold, records[model], model,
                                               keep if model in FLOORED else None, ad1)
                print(f'{fold} {model} verified in {perf_counter() - started:.1f}s', flush=True)
        manifest = dict(max_date=full.dates[-1], l1_manifest_sha256=sha256(L1 / 'MANIFEST.json'),
                        folds=folds, sha256={r['file']: r['sha256'] for rows in folds.values() for r in rows.values()})
        publish_cache(temporary, L2, manifest, validate_l2_cache)
    finally:
        remove_staging(temporary)
    preflight_check(out, (out,))
    return manifest
