"""Selection-year daily-turnover control and prior-close stage input."""
from contextlib import contextmanager
import csv
import gzip
from pathlib import Path

import numpy as np

from studies.martin_luk import ie47_e1 as IE
from studies.trader_replication import standard_indicators


def gate_percentile(gate):
    return {'turnover20': 80, 'turnover20_50': 50, 'turnover20_60': 60,
            'turnover20_70': 70}[gate]


def cut_support(source, destination, cut):
    """Create physically truncated daily support for an independent G1 cut."""
    source, destination = Path(source), Path(destination)
    (destination/'us').mkdir(parents=True, exist_ok=False)
    for name, column in (('bars_raw.csv.gz', 'date'), ('actions.csv.gz', 'ex_date')):
        with gzip.open(source/'us'/name, 'rt', encoding='utf-8', newline='') as src, \
             gzip.open(destination/'us'/name, 'wt', encoding='utf-8', newline='') as dst:
            reader = csv.DictReader(src)
            writer = csv.DictWriter(dst, fieldnames=reader.fieldnames)
            writer.writeheader()
            for row in reader:
                if row[column] <= cut:
                    writer.writerow(row)


@contextmanager
def daily_inputs(panel, qqq, percentile=80):
    """Keep IE47's other gates and substitute turnover20 for option volume."""
    turnover = np.full(panel['turnover'].shape, np.nan, np.float32)
    for start in range(0, turnover.shape[1], 64):
        sl = slice(start, start+64)
        turnover[:, sl] = IE.roll_mean(panel['turnover'][:, sl].astype(float), 20)
    days, codes = list(map(str, panel['days'])), list(map(str, panel['codes']))
    def benchmark(code, requested_days, mode):
        if code != 'US.QQQ' or list(map(str, requested_days)) != days:
            raise ValueError('unexpected daily benchmark request')
        return np.asarray(qqq, float), {}
    def daily_turnover(requested_codes, requested_days, mode):
        if list(map(str, requested_codes)) != codes or list(map(str, requested_days)) != days:
            raise ValueError('unexpected daily turnover request')
        return turnover, {}
    before = IE.SP.benchmark, IE.SP.option_volume, IE.GATES
    IE.SP.benchmark, IE.SP.option_volume = benchmark, daily_turnover
    IE.GATES = tuple((name, percentile/100 if name == 'option_volume' else cutoff)
                     for name, cutoff in IE.GATES)
    try:
        yield
    finally:
        IE.SP.benchmark, IE.SP.option_volume, IE.GATES = before


def selection(snapshot, percentile=80):
    from studies import trader_data as TD

    folder = Path(snapshot['panel'])
    panel = {name: np.load(folder/(name+'.npy'), mmap_mode='r', allow_pickle=False)
             for name in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover', 'raw_close')}
    stop = len(snapshot['calendar'])
    panel = {key: value if key == 'codes' else value[:stop] for key, value in panel.items()}
    if list(map(str, panel['days'])) != snapshot['calendar']:
        raise ValueError('daily selection calendar differs')
    dataset = TD.FolderDataset(snapshot['daily_support'], 'us')
    with daily_inputs(panel, snapshot['qqq'], percentile):
        result = IE.selection(panel, dataset, 'frozen', profile=snapshot['selection_profile'])
    counts = np.bincount(result['row_t'], minlength=stop).tolist()
    picks = {str(i): result['picks'].get(day, []) for i, day in enumerate(snapshot['calendar'])}
    order = {str(t): [str(panel['codes'][j]) for j in kept]
             for t, kept in zip(result['night_indices'], result['kept'])}
    return {'picks': picks, 'counts': counts, 'upstream_order': order}


def entry_extensions(A, book):
    """Measure the previous-close extension for every offered long order."""
    days = len(A['close'])
    trace = np.full(A['close'].shape, np.nan)
    columns = {int(order[1]) for row in book for order in row if order[2] > 0}
    values = {}
    for j in columns:
        close = np.asarray(A['close'][:, j], float)
        empty = np.zeros(days)
        arrays = {'o': np.asarray(A['open'][:, j], float), 'h': np.asarray(A['high'][:, j], float),
                  'l': np.asarray(A['low'][:, j], float), 'c': close, 'v': empty, 't': empty}
        values[j] = standard_indicators.per_stock(arrays, np.ones(days), names=('ext_ema21_adr',))['ext_ema21_adr']
    for d, row in enumerate(book):
        for order in row:
            if order[2] <= 0:
                continue
            j = int(order[1])
            value = values[j][d-1] if d else np.nan
            trace[d, j] = value
    return trace


def filter_extension(A, book, maximum):
    """Filter long orders by the previous close; return the actual values read."""
    trace = entry_extensions(A, book)
    out = [[order for order in row if order[2] <= 0 or
            (np.isfinite(trace[d, int(order[1])]) and trace[d, int(order[1])] <= maximum)]
           for d, row in enumerate(book)]
    return out, trace


def market_decline(ohlcv):
    """Use the context profile's EMA21/EMA50 and ADR definition on the same bars."""
    from studies.trader_replication import standard_indicators

    arrays = {key: np.asarray(ohlcv[key], dtype=float) for key in ('o', 'h', 'l', 'c', 'v', 't')}
    values = standard_indicators.indicators(arrays, arrays['c'], names=('ext_ema21_adr', 'ext_ema50_adr'))
    a, b = values['ext_ema21_adr'], values['ext_ema50_adr']
    return np.where(np.isfinite(a+b), np.where((a > b) & (a < 0), 1, 0), -1).astype(np.int8)


def entry_overlays(A, book, trade, snapshot):
    """Apply prior-close market risk and entry ordering without altering short orders."""
    risk = trade.get('market_decline_risk')
    priority = trade.get('entry_priority') == 'ema21_adr'
    if risk is None and not priority:
        return book, {}
    state = market_decline(snapshot['qqq_ohlcv']) if risk is not None else None
    extension = entry_extensions(A, book) if priority else None
    result = []
    for d, row in enumerate(book):
        orders = []
        for order in row:
            if order[2] <= 0:
                orders.append(order)
                continue
            if risk is not None:
                if d == 0 or state[d-1] < 0:
                    raise ValueError('market stage unavailable before a long order')
                if state[d-1] == 1:
                    if risk == 0:
                        continue
                    order = list(order)
                    order.extend([None] * max(0, 10-len(order)))
                    order[9] = (1 if order[9] is None else order[9])*risk
                    order = tuple(order)
            orders.append(order)
        result.append(orders)
    traces = {}
    if state is not None:
        traces['market-state'] = state
    if extension is not None:
        traces['entry-extension'] = extension
    return result, traces
