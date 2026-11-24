"""Build Martin's selection-period context profile from frozen daily bars."""
from collections import Counter, OrderedDict, defaultdict
import argparse
import csv
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import resource
import sys

import numpy as np

from studies.trader_replication import stage, standard_indicators

ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT / 'studies/martin_luk/flow'
DATA = ROOT / 'data'
DAILY = DATA / 'trader-data-v1/us'
BENCH = DATA / 'martin-luk-benchmarks-v1'
ETF = DATA / 'martin-luk-etf-v1'
LEDGER = ROOT / 'studies/martin_luk/notes/trades.csv'
ACCOUNT = FLOW / 'rounds/R003/work/selection-account-S1.json'
DIAGNOSIS = FLOW / 'rounds/R004/diagnostic-evidence.json'
NAMES = standard_indicators.DEFAULT_NAMES + ('adr20_pct', 'dollar_vol20_M', 'gap_today_adr', 'rvol20')
LABELS = ('上升', '松动', '下跌', '修复')
PEER = {'correlation': 0.5, 'lookback': 60, 'history': 200, 'minimum': 3}


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def install_market_guard(account_path=ACCOUNT):
    """Allow only approved daily market files and the explicit evaluation inputs."""
    allowed_data = {DAILY/name for name in ('bars_raw.csv.gz', 'actions.csv.gz', 'universe.json')}
    allowed_data |= {BENCH/(code+'.csv') for code in ('US.QQQ', 'US.IWM')}
    allowed_data |= {ETF/(code+'.csv') for code in ('US.GLD', 'US.SLV', 'US.USO', 'US.GDX', 'US.TQQQ')}
    allowed_data |= {folder/'CHECKSUMS.sha256' for folder in (DAILY.parent, BENCH, ETF)}
    allowed_data = {path.resolve() for path in allowed_data}
    allowed_evaluation = {path.resolve() for path in (LEDGER, ACCOUNT, account_path, DIAGNOSIS, FLOW/'datasets.lock.json')}
    allowed_evaluation |= {(FLOW/'behaviour'/f'{y}.json').resolve() for y in ('2024', '2025')}
    data_root, studies_root = DATA.resolve(), (ROOT/'studies').resolve()
    indicator_cache = (FLOW/'cache/context_indicators').resolve()

    def guard(event, args):
        if event != 'open' or isinstance(args[0], int):
            return
        path = Path(os.fsdecode(args[0])).resolve()
        flags = args[2]
        writing = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        if writing:
            return
        if path.is_relative_to(data_root) and path not in allowed_data:
            raise PermissionError('context profile may read approved daily market files only')
        if (path.is_relative_to(studies_root) and path.suffix in ('.csv', '.json', '.jsonl', '.npy', '.npz', '.gz')
                and path not in allowed_evaluation and not path.is_relative_to(indicator_cache)):
            raise PermissionError('context profile may read registered evaluation inputs only')
    sys.addaudithook(guard)


def verify_inputs():
    with (FLOW/'datasets.lock.json').open(encoding='utf-8') as stream:
        items = {row['name']: row for row in json.load(stream)['items']}
    specs = [(DAILY.parent, 'trader-data-v1', ('us/bars_raw.csv.gz', 'us/actions.csv.gz', 'us/universe.json')),
             (BENCH, 'martin-luk-benchmarks-v1', ('US.QQQ.csv', 'US.IWM.csv'))]
    etf_available = 'martin-luk-etf-v1' in items and ETF.is_dir()
    if etf_available:
        specs.append((ETF, 'martin-luk-etf-v1', tuple('US.'+s+'.csv' for s in ('GLD', 'SLV', 'USO', 'GDX', 'TQQQ'))))
    for folder, name, files in specs:
        manifest = folder/'CHECKSUMS.sha256'
        if sha(manifest) != items[name]['checksums_sha256']:
            raise ValueError(name+': checksum manifest changed')
        expected = {}
        for line in manifest.read_text(encoding='utf-8').splitlines():
            digest, filename = line.split(maxsplit=1)
            expected[filename.lstrip('*')] = digest
        for filename in files:
            if filename not in expected or sha(folder/filename) != expected[filename]:
                raise ValueError(name+': daily source checksum mismatch: '+filename)
    return etf_available


def read_series(path, days):
    by_day = {}
    with path.open(newline='', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            day = row['time_key'][:10]
            if day <= '2025-12-31':
                by_day[day] = row
    arrays = {}
    for key, column in (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'),
                        ('v', 'volume'), ('t', 'turnover')):
        arrays[key] = np.array([float(by_day[day][column]) if day in by_day else np.nan for day in days])
    arrays['days'] = np.asarray(days)
    return arrays


def classify(row):
    a, b = row.get('ext_ema21_adr'), row.get('ext_ema50_adr')
    if a is None or b is None or not np.isfinite(a+b):
        return None
    return LABELS[(0 if a >= 0 else 1) if a <= b else (3 if a >= 0 else 2)]


def finite(value):
    try:
        return float(value) if value is not None and np.isfinite(float(value)) else None
    except (TypeError, ValueError):
        return None


def usable_day(entry):
    return entry.get('precision') != 'window'


def completed_week(days, t):
    current = date.fromisoformat(days[t])
    current_week = current.isocalendar()[:2]
    end = t if current.weekday() == 4 else t-1
    while end >= 0 and date.fromisoformat(days[end]).isocalendar()[:2] == current_week and current.weekday() != 4:
        end -= 1
    if end < 0:
        return None, None
    week = date.fromisoformat(days[end]).isocalendar()[:2]
    start = end
    while start > 0 and date.fromisoformat(days[start-1]).isocalendar()[:2] == week:
        start -= 1
    return start, end


def describe(rows, name):
    vals = [r[name] for r in rows if r.get(name) is not None and np.isfinite(r[name])]
    return {'n': len(rows), 'available': len(vals), 'median': float(np.median(vals)) if vals else None,
            'mean': float(np.mean(vals)) if vals else None}


def summarise(rows):
    out = {'n': len(rows)}
    for name in ('market', 'iwm', 'stock', 'peer'):
        states = Counter(r.get(name+'_stage') for r in rows)
        out[name] = {'available': sum(v for k, v in states.items() if k is not None),
                     'missing': states.get(None, 0), 'stages': {s: states.get(s, 0) for s in LABELS},
                     'stable': sum(r.get(name+'_stable') is True for r in rows),
                     'stability_n': sum(r.get(name+'_stable') is not None for r in rows)}
        for key in ('ext_ema21_adr', 'ext_ema50_adr', 'smc_bos', 'smc_choch'):
            out[name][key] = describe(rows, name+'_'+key)
    for key in ('dollar_vol20_M', 'adr20_pct', 'turnover_pct', 'adr_pct', 'gap_today_adr',
                'gap_previous_adr', 'relative_volume', 'stop_adr', 'listing_days', 'held',
                'scope_width', 'recent_early_stop_rate'):
        out[key] = describe(rows, key)
    for key in ('stop_touched', 'stop_recovered', 'reentered_10', 'in_snapshot', 'warmed', 'is_etf'):
        values = [r[key] for r in rows if r.get(key) is not None]
        out[key] = {'n': len(values), 'yes': sum(bool(v) for v in values)}
    return out


def monthly(rows):
    groups = defaultdict(list)
    for row in rows:
        if (not usable_day(row) and row.get('window_lo', '')[:7] != row.get('window_hi', '')[:7]):
            continue
        groups[row['day'][:7]].append(row)
    result = {}
    for month, values in sorted(groups.items()):
        codes = Counter(row['code'] for row in values)
        intervals = [row['interval'] for row in values if row.get('interval') is not None]
        result[month] = {'trades': len(values), 'repeat_entries': sum(max(0, n-1) for n in codes.values()),
                         'median_interval': float(np.median(intervals)) if intervals else None}
    return result


def equity_months(curve):
    ends = {}
    for day, value in zip(curve['days'], curve['equity']):
        ends[day[:7]] = float(value)
    prior, result = 1., {}
    for month, value in sorted(ends.items()):
        result[month] = value/prior-1 if prior else None
        prior = value
    return result


def indicator_identity(flow):
    paths = (Path(flow)/'datasets.lock.json', Path(__file__), Path(stage.__file__),
             ROOT/'studies/trader_replication/standard_indicators.py',
             *(ROOT/'studies/trader_data'/name for name in ('__init__.py', 'dataset.py', 'panel.py')))
    value = {'data_and_code': [sha(path) for path in paths], 'names': NAMES,
             'cutoff': '2025-12-31'}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def cached_indicators(folder, identity, key, calculate):
    folder = Path(folder)/identity
    folder.mkdir(parents=True, exist_ok=True)
    filename = hashlib.sha256(str(key).encode()).hexdigest()
    path, pin = folder/(filename+'.npz'), folder/(filename+'.json')
    if path.exists() or pin.exists():
        if not path.is_file() or not pin.is_file() or json.loads(pin.read_text())['sha256'] != sha(path):
            raise ValueError('indicator cache is incomplete or changed: '+str(path))
        with np.load(path, allow_pickle=False) as data:
            if set(data.files) != set(NAMES):
                raise ValueError('indicator cache has unexpected columns: '+str(path))
            return {name: data[name] for name in NAMES}
    values = calculate()
    with path.open('xb') as stream:
        np.savez(stream, **values)
    with pin.open('x', encoding='utf-8') as stream:
        json.dump({'sha256': sha(path)}, stream)
    return values


def run(account_path=ACCOUNT):
    # Keep one process below the requested 900 MB even if a future input grows.
    cap = 850 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(resource.RLIMIT_AS, (min(cap, hard) if hard != resource.RLIM_INFINITY else cap, hard))
    from studies.trader_data import FolderDataset, panel as panel_module
    account_path = Path(account_path).resolve()
    if account_path != ACCOUNT.resolve() and (not account_path.is_relative_to((FLOW/'rounds').resolve()) or
            account_path.parent.name != 'work' or not account_path.name.startswith('selection-account-') or
            account_path.suffix != '.json'):
        raise ValueError('candidate account must be a selection-period round account')
    install_market_guard(account_path)
    etf_available = verify_inputs()
    panel = panel_module.assemble(FolderDataset(DATA/'trader-data-v1', 'us'))
    end = int(np.searchsorted(panel['days'], '2025-12-31', side='right'))
    for key in panel:
        if key != 'codes':
            panel[key] = panel[key][:end].copy()
    days, codes = list(map(str, panel['days'])), list(map(str, panel['codes']))
    di, ci = {d: i for i, d in enumerate(days)}, {c: i for i, c in enumerate(codes)}
    qqq, iwm = (read_series(BENCH/(name+'.csv'), days) for name in ('US.QQQ', 'US.IWM'))
    market = {'market': qqq, 'iwm': iwm}
    with LEDGER.open(newline='', encoding='utf-8') as stream:
        original = list(csv.DictReader(stream))
    with account_path.open(encoding='utf-8') as stream:
        account = json.load(stream)['candidate']
    if account_path == ACCOUNT.resolve():
        baseline_account = account
    else:
        with ACCOUNT.open(encoding='utf-8') as stream:
            baseline_account = json.load(stream)['candidate']
    with DIAGNOSIS.open(encoding='utf-8') as stream:
        diagnosis = json.load(stream)
    his = [{'day': row['entry_date'], 'code': 'US.'+row['ticker'], 'side': row['side'],
            'id': row['id'], 'precision': row['precision'], 'stop_pct': finite(row['stop_pct']),
            'window_lo': row['window_lo'], 'window_hi': row['window_hi']}
           for row in original if row['entry_date'][:4] in ('2024', '2025')]
    ours = [{'day': row['entry'], 'code': row['code'], 'side': 'long' if row['side'] > 0 else 'short',
             'id': str(i), 'trade': row} for i, row in enumerate(account['trades'])
            if row['entry'][:4] in ('2024', '2025')]
    filled = {(r['day'], r['code'], r['kind']): r for r in account['attempts'] if r['reason'] == 'filled'}
    for row in ours:
        entry = filled.get((row['day'], row['code'], row['trade']['kind']))
        row['held'] = entry['positions']+1 if entry is not None else None
        row['owner'] = 'v4'
    for entries in (his, ours):
        previous = {}
        for row in sorted(entries, key=lambda r: (r['day'], r['id'])):
            t = di.get(row['day'])
            row['interval'] = t-previous[row['code']] if t is not None and row['code'] in previous else None
            if t is not None:
                previous[row['code']] = t

    pool_cache, object_cache, peer_cache, factors_cache, feedback_cache = {}, {}, {}, {}, {}
    values_cache = OrderedDict()
    indicator_cache = FLOW/'cache/context_indicators'
    indicator_key = indicator_identity(FLOW)
    def stock_arrays(j):
        return {key: panel[field][:, j] for key, field in
                (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'),
                 ('v', 'volume'), ('t', 'turnover'))} | {'days': panel['days']}

    def object_values(arrays, t, key, benchmark):
        if key not in values_cache:
            label = codes[key] if isinstance(key, int) else key
            values_cache[key] = cached_indicators(indicator_cache, indicator_key, label,
                                                  lambda: standard_indicators.indicators(arrays, benchmark, names=NAMES))
            if len(values_cache) > 128:
                values_cache.popitem(last=False)
        else:
            values_cache.move_to_end(key)
        values = values_cache[key]
        return {name: finite(values[name][t]) for name in NAMES}

    def state_of(arrays, t, key, benchmark):
        cache_key = (key, t)
        if cache_key in object_cache:
            return object_cache[cache_key]
        row = object_values(arrays, t, key, benchmark)
        label = classify(row)
        # A perturbation of only the current close changes EMA by alpha times the change.
        stable = None
        if t > 0 and label is not None and np.isfinite(arrays['c'][t-1:t+1]).all():
            close, adr = float(arrays['c'][t]), row['adr20_pct']/100
            if adr > 0:
                e21 = close/(1+row['ext_ema21_adr']*adr)
                e50 = close/(1+row['ext_ema50_adr']*adr)
                alternatives = []
                for delta in (-.01, .01):
                    shifted = close*(1+delta)
                    e21_shift = e21 + 2/22*(shifted-close)
                    e50_shift = e50 + 2/51*(shifted-close)
                    alternatives.append(LABELS[(0 if shifted >= e21_shift else 1)
                                               if e21_shift >= e50_shift else
                                               (3 if shifted >= e21_shift else 2)])
                stable = all(value == label for value in alternatives)
        result = (row, label, stable)
        object_cache[cache_key] = result
        return result

    def pool(t):
        if t not in pool_cache:
            a, b = completed_week(days, t)
            if b is None or b < 21:
                pool_cache[t] = np.array([], dtype=int)
            else:
                with np.errstate(all='ignore'):
                    dollar = panel['close'][b].astype(float)*panel['volume'][a:b+1].astype(float).sum(axis=0)
                    gain = panel['close'][b] / panel['close'][b-21]
                    valid = np.isfinite(gain) & np.isfinite(panel['close'][t]) & (panel['close'][t] > 0)
                pool_cache[t] = np.flatnonzero((dollar > 3e8) & valid)
        return pool_cache[t]

    def factors(t):
        if t not in factors_cache:
            sl = slice(max(0, t-19), t+1)
            with np.errstate(all='ignore'):
                ranges = panel['high'][sl].astype(float)/panel['low'][sl]-1
                amounts = panel['turnover'][sl].astype(float)
                goodr, gooda = np.isfinite(ranges), np.isfinite(amounts)
                adr = np.divide(np.where(goodr, ranges, 0).sum(0), goodr.sum(0),
                                out=np.full(len(codes), np.nan), where=goodr.sum(0)>=15)*100
                amount = np.divide(np.where(gooda, amounts, 0).sum(0), gooda.sum(0),
                                   out=np.full(len(codes), np.nan), where=gooda.sum(0)>=15)/1e6
            factors_cache[t] = (adr, amount)
        return factors_cache[t]

    def percentile(value, values):
        values = values[np.isfinite(values)]
        if value is None or not len(values):
            return None
        return float((np.sum(values < value)+.5*np.sum(values == value))/len(values))

    def add_state(result, prefix, state):
        values, label, stability = state
        result.update({prefix+'_'+name: value for name, value in values.items()})
        result[prefix+'_stage'], result[prefix+'_stable'] = label, stability

    def tag(entry):
        result = {key: value for key, value in entry.items() if key != 'trade'}
        day, code = entry['day'], entry['code']
        if not usable_day(entry):
            result['missing_reason'] = 'entry date is an interval, not a known day'
            return result
        if day not in di or di[day] == 0:
            result['missing_reason'] = 'entry date absent from daily calendar'
            return result
        d, t = di[day], di[day]-1
        result['scope_width'] = len(pool(t))
        if entry.get('owner') == 'v4':
            if t not in feedback_cache:
                prior = sorted((r for r in ours if r['day'] in di and di[r['day']] <= t-2),
                               key=lambda r: (r['day'], r['id']))[-5:]
                stopped = []
                for row in prior:
                    trade = row['trade']
                    exit_day = trade.get('exit')
                    stopped.append(exit_day in di and di[exit_day] <= min(t, di[row['day']]+2)
                                   and 'stop' in str(trade.get('why', '')))
                feedback_cache[t] = sum(stopped)/len(stopped) if stopped else None
            result['recent_early_stop_rate'] = feedback_cache[t]
        for name, arrays in market.items():
            add_state(result, name, state_of(arrays, t, name, qqq['c']))
        j = ci.get(code)
        result['is_etf'] = code in {'US.GLD', 'US.SLV', 'US.USO', 'US.GDX', 'US.TQQQ', 'US.QQQ'}
        result['in_snapshot'] = j is not None
        if j is None:
            result['missing_reason'] = 'not in frozen stock snapshot'
            return result
        arrays = stock_arrays(j)
        add_state(result, 'stock', state_of(arrays, t, j, qqq['c']))
        valid_days = np.flatnonzero(np.isfinite(panel['close'][:t+1, j]))
        result['listing_days'] = int(t-valid_days[0]+1) if len(valid_days) else None
        result['warmed'] = result['listing_days'] >= 201 if result['listing_days'] is not None else None
        result['adr20_pct'] = result.get('stock_adr20_pct')
        result['dollar_vol20_M'] = result.get('stock_dollar_vol20_M')
        adr, amount = factors(t)
        scope = pool(t)
        result['adr_pct'] = percentile(result['adr20_pct'], adr[scope])
        result['turnover_pct'] = percentile(result['dollar_vol20_M'], amount[scope])
        day_values = object_values(arrays, d, j, qqq['c'])
        result['gap_today_adr'] = day_values['gap_today_adr']
        result['gap_previous_adr'] = result.get('stock_gap_today_adr')
        previous = result.get('stock_rvol20')
        previous_volume = finite(arrays['v'][t])
        current_volume = finite(arrays['v'][d])
        result['relative_volume'] = (current_volume*previous/previous_volume
                                     if current_volume is not None and previous_volume and previous else None)
        peer_key = (t, j)
        if peer_key not in peer_cache:
            basket, n = stage.peer_basket(panel, t, j, scope, **PEER)
            if basket is None:
                peer_cache[peer_key] = (None, n)
            else:
                local_benchmark = qqq['c'][t-len(basket['c'])+1:t+1]
                local_values = standard_indicators.indicators(basket, local_benchmark, names=NAMES)
                row = {name: finite(values[-1]) for name, values in local_values.items()}
                # Avoid caching the full basket after computing its single as-of value.
                label = classify(row)
                stable = None
                if label is not None and row['adr20_pct']:
                    c = float(basket['c'][-1]); adr0 = row['adr20_pct']/100
                    e21 = c/(1+row['ext_ema21_adr']*adr0); e50 = c/(1+row['ext_ema50_adr']*adr0)
                    labels = []
                    for delta in (-.01, .01):
                        cp = c*(1+delta); e21p = e21+2/22*(cp-c); e50p = e50+2/51*(cp-c)
                        labels.append(LABELS[(0 if cp >= e21p else 1) if e21p >= e50p else (3 if cp >= e21p else 2)])
                    stable = all(x == label for x in labels)
                peer_cache[peer_key] = ((row, label, stable), n)
        peer, result['peer_count'] = peer_cache[peer_key]
        if peer is not None:
            add_state(result, 'peer', peer)
        trade = entry.get('trade')
        if trade:
            fill, stop = finite(trade.get('fill')), finite(trade.get('stop'))
            if fill and stop and result['adr20_pct']:
                result['stop_adr'] = abs(fill-stop)/fill/(result['adr20_pct']/100)
                low, high, close = (finite(panel[key][d, j]) for key in ('low', 'high', 'close'))
                if low is not None and high is not None and close is not None:
                    result['stop_touched'] = low <= stop if entry['side'] == 'long' else high >= stop
                    result['stop_recovered'] = ((close > stop if entry['side'] == 'long' else close < stop)
                                                if result['stop_touched'] else None)
            exit_day = trade.get('exit')
            if 'stop' in str(trade.get('why', '')) and exit_day in di:
                end_index = di[exit_day]+10
                result['reentered_10'] = any(other['code'] == code and exit_day < other['day'] and
                                             other['day'] in di and di[other['day']] <= end_index for other in ours)
        elif entry.get('stop_pct') is not None and result.get('adr20_pct'):
            result['stop_adr'] = entry['stop_pct']/result['adr20_pct']
        return result

    def paired(entries, label):
        actual, baseline = [], []
        for i, entry in enumerate(entries):
            actual.append(tag(entry))
            d = di.get(entry['day'])
            candidates = pool(d-1) if usable_day(entry) and d is not None and d > 0 else []
            if len(candidates):
                key = f"{label}|{entry['id']}|{entry['day']}".encode()
                index = int.from_bytes(hashlib.sha256(key).digest()[:8], 'big') % len(candidates)
                base = {'day': entry['day'], 'code': codes[candidates[index]], 'side': entry['side'],
                        'id': label+'-'+entry['id'], 'owner': entry.get('owner')}
                baseline.append(tag(base))
            else:
                baseline.append({'day': entry['day'], 'side': entry['side'], 'missing_reason': 'empty daily pool'})
            if (i+1) % 100 == 0:
                print(label, i+1, '/', len(entries), flush=True)
        return actual, baseline

    his_tags, his_base = paired(his, 'trader')
    our_tags, our_base = paired(ours, 'v4')
    groups = {}
    for year in ('2024', '2025'):
        for half in ('year', 'H1', 'H2'):
            for side in ('long', 'short'):
                key = year+'/'+half+'/'+side
                def keep(rows):
                    return [r for r in rows if r['day'][:4] == year and r['side'] == side and
                            (half == 'year' or (int(r['day'][5:7]) <= 6) == (half == 'H1'))]
                groups[key] = {name: summarise(keep(rows)) for name, rows in
                               (('trader', his_tags), ('trader_base', his_base),
                                ('v4', our_tags), ('v4_base', our_base))}
    calendar = {}
    for year in ('2024', '2025'):
        prior = [i-1 for i, day in enumerate(days) if day[:4] == year and i > 0]
        calendar[year] = {name: stage.state_distribution(
            (state_of(arrays, t, name, qqq['c'])[1] for t in prior), LABELS)
            for name, arrays in market.items()}
        calendar[year]['scope_width'] = stage.distribution(
            ({'width': len(pool(t))} for t in prior), 'width')
    segment_tags = []
    for row in diagnosis['missing_segments']:
        code, start, end = row['key'].split(':')
        trade = row.get('first_trade')
        if trade:
            day = trade['entry']
        else:
            attempts = [a for a in baseline_account['attempts'] if a['code'] == code and start <= a['day'] <= end
                        and a['reason'] == row['reason']]
            day = attempts[0]['day'] if attempts else row.get('pick_first') or row.get('filtered_first') or start
        tagged = tag({'day': day, 'code': code, 'side': 'long', 'id': row['key']})
        segment_tags.append({'key': row['key'], 'reason': row['reason'], 'day': day,
                             'market': tagged.get('market_stage'), 'stock': tagged.get('stock_stage'),
                             'peer': tagged.get('peer_stage'), 'peer_count': tagged.get('peer_count'),
                             'in_snapshot': tagged.get('in_snapshot'), 'listing_days': tagged.get('listing_days'),
                             'warmed': tagged.get('warmed')})
    with (FLOW/'behaviour/2024.json').open(encoding='utf-8') as stream:
        return24 = json.load(stream)['annual']['return']
    return {'groups': groups, 'calendar': calendar, 'monthly': {'trader': monthly(his_tags), 'v4': monthly(our_tags),
                                          'v4_equity_return': equity_months(account['curve'])},
            'segment_context': segment_tags,
            'account_multiple_estimate': {'2024': 1., '2025': 1+return24},
            'sources': {'ledger_sha256': sha(LEDGER), 'account_sha256': sha(account_path),
                        'etf_available': etf_available,
                        'diagnosis_sha256': sha(DIAGNOSIS)},
            'sample': {'trader': len(his), 'v4': len(ours),
                       'trader_precision': dict(Counter(row['precision'] for row in his)),
                       'excluded_undated': sum(not row['entry_date'] for row in original)},
            'max_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--flow', type=Path, default=FLOW)
    parser.add_argument('--account', type=Path, default=ACCOUNT)
    parser.add_argument('--output', type=Path, default=FLOW/'stage-profile-selection.json')
    args = parser.parse_args()
    FLOW = args.flow.resolve()
    ACCOUNT = FLOW/'rounds/R003/work/selection-account-S1.json'
    DIAGNOSIS = FLOW/'rounds/R004/diagnostic-evidence.json'
    path = args.output.resolve()
    if args.account.resolve() != ACCOUNT.resolve() and not path.is_relative_to(args.account.resolve().parent.parent):
        raise ValueError('candidate summary must stay in its round directory')
    summary = run(args.account)
    if args.account.resolve() == ACCOUNT.resolve():
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf-8')
    else:
        with path.open('x', encoding='utf-8') as stream:
            json.dump(summary, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
    print('wrote', path, 'peak RSS KiB', summary['max_rss_kib'], flush=True)
