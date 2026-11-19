"""Join frozen G1 openings to prior-close features and original PF1 scores."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import json
from math import log
import mmap
import os
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk.flow.rounds.AD1.prepare import reference_ranks
from studies.martin_luk.flow.rounds.DD1 import measure as archive
from studies.martin_luk.flow.rounds.PF0 import features as pf0, models as pf_models
from studies.martin_luk.flow.rounds.PF1 import build as pf1_build, fit as pf1_fit

OUT = archive.JOBS / 'pt1'
WORK = OUT / 'work'
HORIZON = 5
PF_NAMES = (*pf0.NAMES, pf1_build.OWN)
EXTRA_NAMES = ('swing_high_distance_adr', 'swing_low_distance_adr', 'vwap20_distance_adr',
               'watch_age', 'new_high60_age', 'volume_breakout_age', 'low50_lift_pct', 'base_break_age')
NAMES = PF_NAMES + EXTRA_NAMES
Q = pf0.dn.harness.J.Q


@dataclass(frozen=True)
class Probe:
    leverage: str
    seed: int
    trade_id: int
    code: str
    day: int
    exit: int
    kind: str
    fill: float
    segments: tuple[str, ...]
    first_add: int | None
    # First half-return achievement, with a separate last observable full horizon.
    half_day: int | None
    half_observed: bool


def write(path, value):
    with path.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')


def load_panel():
    directory, snap = pf0.r029_diagnose.inputs()
    frozen = archive.read('pf0/separability.json')
    days = snap['calendar']
    panel_path = Path(snap['panel'])
    pins = dict(frozen['input_sha256'])
    assert days[-1] == '2025-12-31' and panel_path.is_relative_to(directory)
    for path in (directory / 'selection-inputs.json',
                 *(panel_path / f'{field}.npy' for field in (*pf0.BARS.values(), 'days', 'codes'))):
        assert Q.sha(path) == pins[str(path.relative_to(directory))], path
    panel = {key: np.load(panel_path / f'{field}.npy', mmap_mode='r')[:len(days)]
             for key, field in pf0.BARS.items()}
    assert list(map(str, np.load(panel_path / 'days.npy', mmap_mode='r')[:len(days)])) == days
    codes = list(map(str, np.load(panel_path / 'codes.npy', mmap_mode='r')))
    return snap, panel, codes


def read_segments(snap, panel, by_code):
    doc = archive.read('orc1/results.json')
    assert doc['cutoff'] == snap['calendar'][-1]
    prices = {r['key']: r for r in doc['prices']}
    assert len(prices) == len(snap['legs']) == 28
    segments = {}
    for leg in snap['legs']:
        first, peak = leg['first'], leg['peak']
        key = leg['key']
        r = prices[key]
        code = pf0.match(leg['code'], by_code)
        assert (code, snap['calendar'][first], snap['calendar'][peak]) == (r['code'], r['start'], r['peak'])
        start_close, peak_close = r['prev_close'], r['peak_close']
        j = by_code[code]
        np.testing.assert_allclose(panel['c'][[first - 1, peak], j], [start_close, peak_close], rtol=1e-7)
        half = log(peak_close / start_close) / 2
        assert half > 0
        segments[key] = dict(code=code, first=first, peak=peak, half_log=half,
                             midpoint=(peak_close * start_close) ** .5)
    return segments


def reference_half(day, fill, close, legs):
    end = day + HORIZON
    if end >= len(close) or not (np.isfinite(close[day + 1:end + 1]) &
                                 (close[day + 1:end + 1] > 0)).all():
        return None, False
    first = []
    for leg in legs:
        lo, hi = max(day + 1, leg['first']), min(end, leg['peak'])
        if lo <= hi:
            hits = np.flatnonzero(np.log(close[lo:hi + 1].astype(float) / fill) >= leg['half_log'])
            if len(hits):
                first.append(lo + int(hits[0]))
    return min(first, default=None), True


def read_probes(days, panel, by_code, segments):
    keys = defaultdict(list)
    for key, leg in segments.items():
        keys[leg['code']].append(key)
    by_day = {day: i for i, day in enumerate(days)}
    seal = archive.read('kn4/manifest-pooled.json')
    assert seal['fold'] == 'pooled' and seal['count'] == 22 and tuple(seal['period']) == archive.PERIOD
    pins = {}
    old_hashes = archive.read('dd1/results.json')['input_hashes']
    for name in (*archive.ARMS['G1'], 'orc1/results.json'):
        pins[name] = archive.file_hash(name)
        assert pins[name] == old_hashes[name]
    probes = []
    for row, book in archive.accounts('G1'):
        assert row['fold'] == 'pooled' and row['manifest']['code'] == seal['fingerprint']
        assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
        assert Q.digest([book['trades'], book['curve']]) == book['sha256'] == row['ledger_sha256']
        assert row['manifest']['period'] == seal['period'] and row['first_target'] == .015
        fills = [t for t in book['trades'] if t['side'] > 0]
        entry_events = Counter((e['code'], e['day'], e['fill'], e['exit']) for e in book['entries'])
        assert entry_events == Counter((t['code'], t['entry'], t['fill'], t['exit']) for t in fills)
        assert all(0 < e['weight'] <= .015 + 1e-12 for e in book['entries'])
        for i, t in enumerate(fills):
            entry = t['executions'][0]
            assert entry['action'] == 'entry' and entry['time'] == t['entry']
            assert entry['shares'] > 0 and entry['price'] == t['fill'] > 0
            day, end = by_day[t['entry']], by_day[t['exit']]
            assert archive.PERIOD[0] <= days[day] <= days[end] <= archive.PERIOD[1]
            code, fill = t['code'], t['fill']
            valid = tuple(key for key in keys[code] if segments[key]['first'] <= day <= segments[key]['peak'])
            half_day, available = reference_half(day, fill, panel['c'][:, by_code[code]],
                                                 [segments[key] for key in keys[code]])
            first_add = next((by_day[event['time']] for event in t['executions'] if event['action'] == 'add'), None)
            probes.append(Probe(row['leverage'], row['seed'], i, code, day, end, t['kind'], fill,
                                valid, first_add, half_day, available))
    return probes, pins


def added_values(arrays):
    with np.errstate(all='ignore'):
        c, h, l, v = (np.asarray(arrays[k], float) for k in ('c', 'h', 'l', 'v'))
        roll, divide, lag = pf0.si.roll, pf0.si.divide, pf0.si.lag
        adr = roll(divide(h, l) - 1, 20)
        vwap20 = divide(roll((h + l + c) / 3 * v, 20, 'sum'), roll(v, 20, 'sum'))
        vwap_distance = divide(divide(c, vwap20) - 1, adr)
        lift = 100 * (divide(c, roll(l, 50, 'min')) - 1)
        high60 = h > lag(roll(h, 60, 'max'))
        break20 = c > lag(roll(h, 20, 'max'))
        volume_break = break20 & (v >= 1.5 * lag(roll(v, 20)))
        names = ('swing_high_distance_adr', 'swing_low_distance_adr',
                 'watch_age', 'new_high60_age', 'volume_breakout_age', 'base_break_age')
        result = {name: np.full(len(c), np.nan) for name in names}
        recent_high = recent_volume = recent_base = None
        first_event = latest_event = None
        swing_high = swing_low = np.nan
        for t in range(len(c)):
            if t >= 4:
                # The pivot at t−2 becomes visible on t, after both right-hand bars close.
                p = t - 2
                if (h[p] > h[t - 4:t + 1][[0, 1, 3, 4]]).all():
                    swing_high = h[p]
                if (l[p] < l[t - 4:t + 1][[0, 1, 3, 4]]).all():
                    swing_low = l[p]
            if not np.isfinite(c[t]) or c[t] <= 0:
                continue
            if high60[t]:
                recent_high = t
            if volume_break[t]:
                recent_volume = t
            if high60[t] or volume_break[t]:
                if latest_event is None or t - latest_event > 60:
                    first_event = t
                latest_event = t
            if break20[t] and np.argmax(h[t - 20:t][::-1]) >= 5:
                recent_base = t
            active = first_event if latest_event is not None and t - latest_event < 60 else None
            for name, event in zip(names[2:], (active, recent_high, recent_volume, recent_base), strict=True):
                if event is not None:
                    result[name][t] = t - event
            if adr[t] > 0:
                result[names[0]][t] = (c[t] / swing_high - 1) / adr[t]
                result[names[1]][t] = (c[t] / swing_low - 1) / adr[t]
    return dict(result, vwap20_distance_adr=vwap_distance, low50_lift_pct=lift)


def sessions_for(probes, by_code):
    pairs = {(d, by_code[p.code]) for p in probes
             for d in range(p.day, min(p.exit, p.day + HORIZON) + 1)}
    return np.asarray(sorted(pairs), dtype=np.int32).T


def features_for_pairs(panel, days, indices, cols, matrix, own, index):
    values = np.full((len(NAMES), len(indices)), np.nan, np.float32)
    rows = index['lookup'][indices - index['ixs'][0], cols]
    supported = rows >= 0
    assert np.array_equal(index['ixs'][indices - index['ixs'][0]], indices)
    assert np.array_equal(index['p'][indices - index['ixs'][0]], indices - 1)
    for i in range(len(pf0.NAMES)):
        values[i, supported] = matrix[i, rows[supported]]
    matrix._mmap.madvise(mmap.MADV_DONTNEED)
    values[len(pf0.NAMES), supported] = own[rows[supported]]
    stock_only = set(pf0.NAMES) - pf0.CROSS - {'market_stage', 'etf_stage'}
    benchmark = {k: pf0.etf_bars(path, days) for k, path in pf0.INDEX_FILES.items()}
    etfs = np.column_stack([benchmark[k]['close'] for k in pf0.ETF])
    etf_states = np.stack([pf0.states(pf0.stage(**benchmark[k])[0]) for k in pf0.ETF])
    market = pf0.states(np.mean([pf0.stage(**benchmark[k])[0] for k in ('QQQ', 'SPY')], axis=0))
    weeks = index['completed'][indices - index['ixs'][0]]
    assert (weeks < indices).all()
    prior = indices - 1
    qqq = benchmark['QQQ']['close']
    uniques = np.unique(cols)
    audit_cols = set(uniques[np.linspace(0, len(uniques) - 1, 7, dtype=int)])
    audits = []
    for j in uniques:
        positions = np.flatnonzero(cols == j)
        stop = int(prior[positions].max()) + 1
        series = {k: panel[k][:stop, j] for k in pf0.BARS} | {'days': days[:stop]}
        add = added_values(series)
        for i, name in enumerate(EXTRA_NAMES, len(PF_NAMES)):
            values[i, positions] = add[name][prior[positions]]
        missing = positions[~supported[positions]]
        check = positions[len(positions) // 2]
        verified = []
        if j in audit_cols:
            p = prior[check]
            short = {k: v[:p + 1] for k, v in series.items()}
            shortened = added_values(short)
            for name in EXTRA_NAMES:
                np.testing.assert_allclose(add[name][p], shortened[name][-1], equal_nan=True)
            verified.extend(EXTRA_NAMES)
        if len(missing):
            existing = pf0.stock_values(series, qqq[:stop])
            for name in stock_only:
                cutoffs = weeks if name in pf0.WEEKLY else prior
                values[pf1_fit.FI[name], missing] = existing[name][cutoffs[missing]]
            for pos in missing:
                p = prior[pos]
                c = series['c'][max(0, p - 65):p + 1, None]
                returns = 100 * (pf0.si.divide(c[5:], c[:-5]) - 1)
                values[len(pf0.NAMES), pos] = pf1_build.own_rank(returns[-1], returns[:-1])[0]
        if verified:
            audits.append(dict(col=int(j), decision=days[indices[check]], cutoff=days[prior[check]],
                               fields=verified))
    for p in np.unique(prior[~supported]):
        pos = np.flatnonzero((prior == p) & ~supported)
        wanted = cols[pos]
        window = slice(max(0, p - 252), p + 1)
        with np.errstate(all='ignore'):
            xs = pf0.si.cross_section(panel['c'][window].T, panel['h'][window].T, panel['l'][window].T,
                                      rows=wanted, block_size=64)
        for name in pf0.CROSS:
            values[pf1_fit.FI[name], pos] = xs[name]
        values[pf1_fit.FI['market_stage'], pos] = market[p]
        values[pf1_fit.FI['etf_stage'], pos], _ = pf0.etf_stage(panel['c'][:, wanted], etfs, etf_states, p)
    return values, rows, audits


def old_scores(values, supported, indices, cols, matrix, index, meta):
    frozen = archive.read('pf1/fits.json')['folds']
    saved = archive.read('ad1/probabilities.json')
    assert saved['data'] == meta['pins']
    assert saved['rows_sha256'] == Q.digest(meta['days'])
    assert saved['columns_sha256'] == Q.digest(meta['codes'])
    assert Q.sha(WORK / 'features.npy') == saved['features_sha256']
    assert archive.file_hash('ad1/logits.npy') == saved['logits_sha256']
    assert all(Q.sha(path) == sha for path, sha in saved['sources'].items() if '/pf1/' in path)
    labels_by_day = {int(d): codes for d, codes in meta['union'].items()}
    by_code = {code: j for j, code in enumerate(meta['codes'])}
    target = values[:len(pf0.NAMES), supported]
    archive_logits = np.load(archive.JOBS / 'ad1/logits.npy', mmap_mode='r')
    np.testing.assert_array_equal(np.isfinite(archive_logits[0, indices, cols]), supported)
    score = {}
    checks = {}
    for fold, model in frozen.items():
        sessions = pf1_fit.day_slices(index, meta, model['train_years'])
        fit = {d: sessions[d] for d in labels_by_day if d in sessions}
        fit_rows = np.concatenate([np.arange(s.start, s.stop) for s in fit.values()])
        hits = {int(index['lookup'][d - index['ixs'][0], by_code[code]])
                for d in fit for code in labels_by_day[d] if code in by_code}
        negative = np.setdiff1d(fit_rows, sorted(hits - {-1}), assume_unique=True)
        assert len(negative) == model['negative'] and len(fit_rows) - len(negative) == model['positive']
        reference, digest = reference_ranks(matrix, negative)
        assert digest == model['reference_sha256'], fold
        base, stages = pf_models.design(target, reference)
        params = np.asarray(model['fits']['LOG+'])
        result = np.full(len(indices), -np.inf)
        z = np.empty(len(base))
        pf_models.logistic_objective(base, stages, None, None, params, True, scores=z)
        result[supported] = z
        score[fold] = result
        checks[fold] = dict(reference_sha256=digest, training_positive=model['positive'],
                            training_negative=model['negative'])
        if fold == 'pooled':
            expected = archive_logits[0, indices[supported], cols[supported]]
            np.testing.assert_allclose(z, expected, rtol=0, atol=1e-5)
            checks[fold]['max_abs_ad1_difference'] = float(np.max(np.abs(z - expected)))
        del reference, base, stages
    # Independently verify scores using the original daily PF1 lists and target rows.
    wanted = {(meta['days'][d], meta['codes'][j]): i for i, (d, j) in enumerate(zip(indices, cols, strict=True))}
    checked = Counter()
    for row in archive.rows('pf1/watchlists.jsonl.gz'):
        name = row['fold']
        scores = dict(row['lists']['LOG+-40'])
        for code, target_row in row['targets'].items():
            old = target_row['scores']['LOG+']
            if old is not None:
                scores[code] = old
        for code, old in scores.items():
            pos = wanted.get((row['day'], code))
            if pos is not None:
                assert abs(old - score[name][pos]) < 1e-5, (name, code, row['day'])
                checked[name] += 1
    for fold in checks:
        checks[fold]['original_watchlist_pairs_checked'] = checked[fold]
        assert checked[fold] > 0
    return score, checks


def collect():
    snap, panel, codes = load_panel()
    days = snap['calendar']
    by_code = {symbol: j for j, symbol in enumerate(codes)}
    segments = read_segments(snap, panel, by_code)
    probes, pins = read_probes(days, panel, by_code, segments)
    indices, cols = sessions_for(probes, by_code)
    meta = json.loads((WORK / 'index.json').read_text())
    assert (meta['days'], meta['codes']) == (days, codes)
    with np.load(WORK / 'index.npz') as source:
        index = dict(source)
    matrix = np.load(WORK / 'features.npy', mmap_mode='r')
    own = np.load(WORK / 'own.npy', mmap_mode='r')
    features, rows, prefix_checks = features_for_pairs(panel, days, indices, cols, matrix, own, index)
    logits, score_checks = old_scores(features, rows >= 0, indices, cols, matrix, index, meta)
    digest_names = ('pf1/fits.json', 'pf1/watchlists.jsonl.gz', 'ad1/probabilities.json', 'ad1/logits.npy')
    pins.update({name: archive.file_hash(name) for name in digest_names})
    evidence = dict(pins=pins, feature_pins=meta['pins'], index_hashes=meta['index_hashes'],
                    pf1_checks=score_checks, prefix_checks=prefix_checks,
                    build_rss_mib=meta['rss_mib'],
                    collect_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                    probe_days=len(indices), pf1_eligible_probe_days=int((rows >= 0).sum()))
    np.savez_compressed(WORK / 'probes.npz', features=features, days=indices, cols=cols,
                        opens=panel['o'][indices, cols], **logits)
    write(WORK / 'probes.json', dict(probes=list(map(asdict, probes)), segments=segments, days=days,
                                    codes=codes, evidence=evidence))
    print(f'{len(probes)} probes on {len(indices)} scored stock-days', flush=True)


def build():
    pf1_build.OUT, pf1_build.WORK = OUT, WORK
    WORK.mkdir(exist_ok=True)
    pf1_build.main()


if __name__ == '__main__':
    import sys

    assert os.environ['RFLOW_SELECTION_ONLY'] == '1'
    command, = sys.argv[1:]
    {'build': build, 'collect': collect}[command]()
