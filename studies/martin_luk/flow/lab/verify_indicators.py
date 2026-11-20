"""V1 exact checks against standard indicators and the frozen feature columns."""
from pathlib import Path
from time import perf_counter

import numpy as np

from studies.trader_replication import fast_indicators as fast, standard_indicators as standard

from . import cache
from .guard import L1, check_dates, install_guard, preflight_check, read_json, sha256

OLD_COLUMNS = cache.pf0.NAMES[:-len(cache.STAGES)]


def auxiliary(arrays, names, selected):
    c, h, low = (arrays[k] for k in ('c', 'h', 'l'))
    out = {}
    if 'best_prior60_gain_pct' in names:
        ret = 100*(standard.divide(c, standard.lag(c, 60))-1)
        values = np.full(len(c), np.nan)
        for t in range(10, len(c)):
            part = ret[max(0, t-250):t-9]
            if np.isfinite(part).any():
                values[t] = np.nanmax(part)
        out['best_prior60_gain_pct'] = values
    if 'low20_lift' in names:
        out['low20_lift'] = standard.divide(c, standard.roll(c, 20, 'min'))-1
    if 'drawdown5_adr' in names:
        adr = selected['adr20_pct']
        out['drawdown5_adr'] = standard.divide(
            100*(standard.divide(standard.lag(standard.roll(h, 5, 'max')), c)-1), standard.lag(adr))
    if 'stock_stage' in names:
        out['stock_stage'] = cache.pf0.states(cache.pf0.stage(c, h, low)[0])
    if 'price' in names:
        out['price'] = arrays['raw_c']
    return out


def stock_columns(arrays, qqq, names, calendar):
    requested = set(names)
    standard_names = requested.intersection(standard.PER_STOCK_NAMES)
    if 'drawdown5_adr' in requested:
        standard_names.add('adr20_pct')
    values = fast.per_stock(arrays, qqq, names=tuple(sorted(standard_names)), calendar_ctx=calendar)
    values.update(auxiliary(arrays, requested, values))
    return {name: values[name] for name in names}


def verify(out, mode):
    out = Path(out).resolve()
    disk = preflight_check(out, (out,))
    directory, snap = cache.selection_inputs()
    directory = directory.resolve()
    index = cache.pf0.INDEX_FILES['QQQ']
    install_guard(directory, (out,), (L1,), (index,))
    full = cache.open_l1_cache(verify_checksum=mode == 'verify')
    freeze = read_json(cache.FREEZE)
    if sha256(L1/'MANIFEST.json') != freeze['cache']['manifest_sha256']:
        raise ValueError('L1 manifest differs from freeze')
    path = Path(snap['panel'])
    panel = {}
    for key, name in cache.pf0.BARS.items():
        array = path/f'{name}.npy'
        if sha256(array) != full.meta['pins'][str(array.relative_to(directory))]:
            raise ValueError(f'Panel checksum differs: {array}')
        panel[key] = np.load(array, mmap_mode='r', allow_pickle=False)
    days = full.dates
    check_dates(days)
    qqq = cache.index_bars(index, days)['close']
    n = int(full.index['p'][-1])+1
    calendar = fast.prepare_calendar(days[:n])
    _, models = cache.archived_fits('pooled')
    sl4 = models['M-c']['columns'][:-len(cache.STAGES)]
    subset = (*sl4, 'stock_stage')
    assert len(subset) == 35 and len(OLD_COLUMNS) == 105
    stock_names = tuple(k for k in subset if k not in cache.pf0.CROSS)
    cross_names = tuple(k for k in subset if k in cache.pf0.CROSS)
    candidates = [i for i in np.flatnonzero(np.any(full.index['lookup'] >= 0, axis=0))
                  if full.codes[i] not in cache.pf0.AUDIT]
    sample = [full.columns[c] for c in sorted(cache.pf0.AUDIT)]
    sample.extend(candidates[i] for i in np.linspace(0, len(candidates)-1, 25, dtype=int))
    sessions = np.linspace(0, len(full.sessions)-1, 10, dtype=int)
    columns = {name: i for i, name in enumerate(full.manifest['columns'])}
    stock_cells = cross_cells = 0

    started = perf_counter()
    with np.errstate(all='ignore'):
        for j in sample:
            arrays = {k: a[:n, j] for k, a in panel.items()}
            arrays['days'] = days[:n]
            if mode != 'new':
                old = cache.pf0.stock_values(arrays, qqq[:n])
            if mode != 'old':
                new = stock_columns(arrays, qqq[:n], stock_names, calendar)
            if mode != 'verify':
                stock_cells += sum(len(a) for a in (old if mode == 'old' else new).values())
                continue
            complete = fast.per_stock(arrays, qqq[:n], calendar_ctx=calendar)
            for name, values in standard.per_stock(arrays, qqq[:n]).items():
                np.testing.assert_array_equal(complete[name], values, err_msg=f'{full.codes[j]} {name}')
            for name in stock_names:
                np.testing.assert_array_equal(new[name], old[name], err_msg=f'{full.codes[j]} {name}')
            real = np.flatnonzero(full.index['lookup'][:, j] >= 0)
            positions = full.index['lookup'][real, j]
            for name in (*OLD_COLUMNS, 'stock_stage'):
                if name in cache.pf0.CROSS:
                    continue
                lag = full.index['completed' if name in cache.pf0.WEEKLY else 'p'][real]
                measured = new[name] if name in new else complete.get(name, old.get(name))
                np.testing.assert_array_equal(np.asarray(measured[lag], dtype=np.float32),
                                              full.matrix[columns[name], positions],
                                              err_msg=f'L1 {full.codes[j]} {name}')
                stock_cells += len(real)
        stock_s = perf_counter()-started

        start = perf_counter()
        for i in sessions:
            d = int(full.index['p'][i])
            rows = np.flatnonzero(full.index['lookup'][i] >= 0)
            window = slice(max(0, d-252), d+1)
            bar = [panel[k][window].T for k in ('c', 'h', 'l')]
            if mode != 'new':
                old = standard.cross_section(*bar, rows=rows, block_size=64)
            if mode != 'old':
                new = fast.cross_section(*bar, rows=rows, block_size=64, names=cross_names)
            if mode != 'verify':
                cross_cells += sum(len(a) for a in (old if mode == 'old' else new).values())
                continue
            complete = fast.cross_section(*bar, rows=rows, block_size=64)
            for name in old:
                np.testing.assert_array_equal(complete[name], old[name], err_msg=f'{days[d]} {name}')
            for name in cross_names:
                np.testing.assert_array_equal(new[name], old[name], err_msg=f'{days[d]} {name}')
            for name in cache.pf0.CROSS:
                np.testing.assert_array_equal(complete[name].astype(np.float32),
                                              full.matrix[columns[name], full.index['lookup'][i, rows]],
                                              err_msg=f'L1 {days[d]} {name}')
                cross_cells += len(rows)
        cross_s = perf_counter()-start
    result = dict(mode=mode, stock_count=len(sample), stock_codes=[full.codes[j] for j in sample],
                  cross_count=len(sessions), cross_days=[days[int(full.index['p'][i])] for i in sessions],
                  selected_stock_columns=stock_names, selected_cross_columns=cross_names,
                  stock_cells=stock_cells, cross_cells=cross_cells, stock_s=stock_s, cross_s=cross_s,
                  projected_market_s=stock_s * len(full.codes)/len(sample) + cross_s*len(full.sessions)/len(sessions),
                  cache_files=len(full.manifest['sha256']), disk_gib=min(disk.values()))
    cache.write_json(out/'indicators.json', result)
    print(f'{mode}: {stock_cells} stock cells and {cross_cells} cross cells; '
          f'{stock_s:.3f}s + {cross_s:.3f}s', flush=True)
    return result
