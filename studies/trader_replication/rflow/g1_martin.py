"""Read-only, date-sliced G1 replay for Martin's historical IE47 versions.

Run selection snapshots independently, then compare them. Execution snapshots
are kept in a caller-supplied scratch directory; no historical file is changed.
"""
import argparse
import hashlib
import json
import resource
from pathlib import Path

from .adopt import ROOT


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n', encoding='utf-8')


def selection(cut, directory, flow=None):
    import numpy as np
    from studies import trader_data as TD
    from studies.trader_data import panel
    from studies.martin_luk import ie47_e1 as IE

    settings = None
    if flow is not None:
        from . import profile, rounds, worker
        cfg = profile.load(flow, selection_only=True)
        manifest = profile.read(directory/'manifest.json')
        prepared_path = rounds.input_path(flow, {'id': manifest['round'], 'input_path': manifest.get('input_path')})/'selection-inputs.json'
        prepared = json.loads(prepared_path.read_text())
        candidate = manifest.get('candidate')
        change = manifest.get('plan', {}).get('candidates', {}).get(candidate, {})
        gate = change.get('selection', {}).get('gate') or prepared.get('selection_gate')
        daily_only = bool(gate)
        original_breadth = change.get('selection', {}).get('breadth') == 'v4'
        candidate_picks = flow/'rounds'/manifest['round']/'work'/f'selection-picks-{candidate}.json'
        settings = json.loads(IE.PROFILE.read_text(encoding='utf-8'))
        denied = [ROOT/item['path'] for item in cfg['datasets'].get('artifacts', [])]
        denied += [ROOT/item['path'] for item in cfg['datasets'].get('derived_caches', [])]
        denied += [ROOT/item['path'] for item in cfg['datasets']['items']]
        worker.install_guard(cfg, directory, 'selection', flow, denied,
                             [prepared_path, prepared_path.parent/'selection-panel'] +
                             ([candidate_picks] if change.get('selection', {}).get('gate') or
                               change.get('selection', {}).get('bands') or change.get('selection', {}).get('likelihood') else []))

    if flow is None:
        ds = TD.dataset('us', 'frozen', version='trader-data-v1')
        p = panel.build(ds, upto=cut, write_cache=False)
    else:
        support_folder = directory/'support'
        if daily_only:
            from studies.martin_luk import rflow_daily
            support_folder = directory/f'support-{cut}'
            rflow_daily.cut_support(directory/'support', support_folder, cut)
        ds = TD.FolderDataset(support_folder, 'us')
        panel_dir = directory/f'panel-{cut}'
        panel_dir.mkdir()
        source_panel = Path(prepared['panel'])
        stop = sum(day <= cut for day in prepared['calendar'])
        p = {}
        for key in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover'):
            values = np.load(source_panel/f'{key}.npy', mmap_mode='r')
            np.save(panel_dir/f'{key}.npy', values if key == 'codes' else values[:stop], allow_pickle=False)
            p[key] = np.load(panel_dir/f'{key}.npy', mmap_mode='r')
        support = json.loads((directory/'support/manifest.json').read_text())
        p.update(digest=support['dataset_digest'], dataset=ds.id)
    if flow is None:
        result = IE.selection(p, ds, 'frozen', profile=settings, progress=lambda message: print(message, flush=True))
    else:
        source = 'data/martin-luk-benchmarks-v1/US.QQQ.csv'
        pins = {item['path']: item['sha256'] for item in cfg['datasets'].get('artifacts', [])}
        if source not in pins:
            raise ValueError('the selection benchmark is not pinned')
        def selection_benchmark(code, days, mode):
            if code != 'US.QQQ' or list(map(str, days)) != prepared['calendar'][:stop]:
                raise ValueError('unexpected selection benchmark request')
            return np.asarray(prepared['qqq'][:stop], float), {source: pins[source]}
        def selection_options(codes, days, mode):
            if list(map(str, codes)) != list(map(str, p['codes'])) or list(map(str, days)) != prepared['calendar'][:stop]:
                raise ValueError('unexpected selection options request')
            values = np.load(directory/'support/options.npy', mmap_mode='r', allow_pickle=False)
            if values.shape != (len(prepared['calendar']), len(codes)):
                raise ValueError('selection options dimensions differ')
            return values[:stop], {}
        if daily_only:
            from studies.martin_luk import rflow_daily
            with rflow_daily.daily_inputs(p, prepared['qqq'][:stop], rflow_daily.gate_percentile(gate)):
                result = IE.selection(p, ds, 'frozen', profile=settings,
                                      progress=lambda message: print(message, flush=True))
        if not daily_only or original_breadth:
            previous, previous_options = IE.SP.benchmark, IE.SP.option_volume
            IE.SP.benchmark, IE.SP.option_volume = selection_benchmark, selection_options
            try:
                original = IE.selection(p, ds, 'frozen', profile=settings,
                                        progress=lambda message: print(message, flush=True))
            finally:
                IE.SP.benchmark, IE.SP.option_volume = previous, previous_options
            if not daily_only:
                result = original
    def fingerprints(selected):
        daily, offset = {}, 0
        for t, scope, kept, raw in zip(selected['night_indices'], selected['scopes'],
                                       selected['kept'], selected['raw']):
            end = offset + len(kept)
            h = hashlib.sha256()
            for array in (scope, kept, raw, selected['scores'][offset:end],
                          *[selected['values'][k][offset:end] for k in sorted(selected['values'])],
                          np.asarray([selected['regime'][t], selected['qqq'][t]])):
                h.update(np.ascontiguousarray(array).tobytes())
            daily[str(p['days'][t])] = h.hexdigest()
            offset = end
        return daily
    daily = fingerprints(result)
    risk_daily = fingerprints(original) if flow is not None and original_breadth else {}
    counts = np.bincount(result['row_t'], minlength=len(p['days'])).tolist()
    if flow is not None and change.get('selection', {}).get('bands'):
        from studies.martin_luk import rflow_bands
        band_work = directory/f'bands-{cut}'
        band_work.mkdir()
        band_snapshot = dict(prepared, panel=str(panel_dir), end=cut,
            calendar=list(map(str, p['days'])), qqq=prepared['qqq'][:stop],
            daily_support=str(support_folder))
        fitted = manifest['plan']['preference_bands']
        cube = rflow_bands.features(band_snapshot, band_work, directory/'support/options.npy', fitted['option_sha256'])
        picks = rflow_bands.select(cube, band_snapshot['calendar'], list(map(str, p['codes'])), fitted,
            change['selection']['bands'], 'crossfit', prepared['selection_profile'])
        for t, day in enumerate(band_snapshot['calendar']):
            raw = np.ascontiguousarray(cube[t]).tobytes()
            daily[day] = hashlib.sha256(daily.get(day, '').encode()+raw).hexdigest()
        del cube
        result['picks'] = {band_snapshot['calendar'][int(t)]: names for t, names in picks.items()}
    if flow is not None and change.get('selection', {}).get('likelihood'):
        import shutil
        from studies.martin_luk import rflow_likelihood as L, rflow_lookalikes as K, rflow_coverage as C
        likelihood_work = directory/f'likelihood-{cut}'
        likelihood_work.mkdir()
        shutil.copyfile(directory/'support/options.npy', likelihood_work/'band-options.npy')
        likelihood_snapshot = dict(prepared, panel=str(panel_dir), end=cut,
            calendar=list(map(str, p['days'])), qqq=prepared['qqq'][:stop],
            daily_support=str(support_folder))
        cube = L.build_features(likelihood_snapshot, likelihood_work)
        if change['selection']['likelihood'] in C.MODES:
            from studies.martin_luk import rflow_evaluator as E, wf02_joint, wf05_engine
            A = E.market(likelihood_snapshot)
            native_rules = wf05_engine.Rules(**{k: v for k, v in prepared['merge_rules'].items() if k in E.RULE_FIELDS})
            native_book, _, _, _ = wf02_joint.build(A, result['picks'], native_rules)
            if change['selection']['likelihood'] in C.INFO_MODES:
                from studies.martin_luk import rflow_daily
                result['native_picks'] = result['picks']
                native_book = E.watch_book(A,native_book,result['picks'],prepared.get('merge_watch_retry'))
                native_book, _ = rflow_daily.entry_overlays(A,native_book,prepared.get('merge_entry_overlay',{}),prepared)
            picks = C.select(cube, A, manifest['plan']['preference_likelihood'],
                change['selection']['likelihood'], native_book, manifest['plan'].get('likelihood_fit', 'crossfit'))
            del A, native_book
        else:
            picks = K.select(cube, likelihood_snapshot['calendar'], list(map(str, p['codes'])),
            manifest['plan']['preference_likelihood'], change['selection']['likelihood'],
            manifest['plan'].get('likelihood_fit', 'crossfit'), manifest['plan'].get('lookalike_preferences'))
        for t, day in enumerate(likelihood_snapshot['calendar']):
            daily[day] = hashlib.sha256(daily.get(day, '').encode()+np.ascontiguousarray(cube[t]).tobytes()).hexdigest()
        del cube
        result['picks'] = {likelihood_snapshot['calendar'][int(t)]: names for t,names in picks.items()}
    if flow is None:
        saved = json.loads((ROOT/'studies/martin_luk/reports/s0_work/picks/IE47.json').read_text())
    else:
        # The round's prepared copy contains only selection-period picks and no later cache.
        recorded = (json.loads(candidate_picks.read_text())['picks']
                    if change.get('selection', {}).get('gate') or change.get('selection', {}).get('bands') or change.get('selection', {}).get('likelihood') else prepared['picks'])
        saved = {prepared['calendar'][int(i)]: names for i, names in recorded.items()}
    mismatches = [day for day, names in result['picks'].items()
                  if (day < str(p['days'][-1]) or (flow is not None and change.get('selection', {}).get('likelihood'))) and saved.get(day, []) != names]
    risk_counts = (np.bincount(original['row_t'], minlength=len(p['days'])).tolist()
                   if flow is not None and original_breadth else counts)
    output = dict(cut=cut, digest=p['digest'], days=list(map(str, p['days'])),
                  picks=result['picks'], counts=counts,
                  **({'native_picks':result['native_picks']} if 'native_picks' in result else {}),
                  qqq=[float(x) if np.isfinite(x) else None for x in result['qqq']], daily=daily,
                  qqq_ohlcv=({key: values[:len(p['days'])] for key, values in prepared['qqq_ohlcv'].items()}
                             if flow is not None else None),
                  risk_counts=risk_counts, risk_daily=risk_daily,
                  historical_pick_mismatches=mismatches,
                  peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    save(directory/f'selection-{cut}.json', output)
    print(json.dumps({'cut': cut, 'nights': len(daily), 'historical_pick_mismatches': mismatches[:10],
                      'peak_rss_kib': output['peak_rss_kib']}), flush=True)


def compare_selection(directory):
    full = json.loads((directory/'selection-2025-12-31.json').read_text())
    cuts = []
    for cut in ('2024-09-30', '2025-09-30'):
        short = json.loads((directory/f'selection-{cut}.json').read_text())
        keys = sorted(set(full['daily']) | set(short['daily']))
        differences = [day for day in keys if day <= cut and full['daily'].get(day) != short['daily'].get(day)]
        risk_keys = sorted(set(full.get('risk_daily', {})) | set(short.get('risk_daily', {})))
        differences += [day for day in risk_keys if day <= cut and
                        full.get('risk_daily', {}).get(day) != short.get('risk_daily', {}).get(day)]
        if 'risk_counts' in full or 'risk_counts' in short:
            if ('risk_counts' not in full or 'risk_counts' not in short or 'days' not in short or
                    full['risk_counts'][:len(short['days'])] != short['risk_counts']):
                differences.append('risk_counts')
        differences += [day for day in short['picks'] if full['picks'].get(day) != short['picks'][day]]
        cuts.append(dict(cut=cut, ok=not differences and short['digest'] == full['digest']
                         and not short['historical_pick_mismatches'],
                         differing_days=sorted(set(differences))))
    result = {'ok': all(x['ok'] for x in cuts) and not full['historical_pick_mismatches'], 'cuts': cuts,
              'historical_pick_mismatches': full['historical_pick_mismatches'],
              'scope': 'IE47 selection: scopes, raw inputs, filtered pool, factors, scores, regime and picks',
              'adjustment_limit': 'panel is truncated after forward adjustment'}
    save(directory/'selection-comparison.json', result)
    print(json.dumps(result, ensure_ascii=False), flush=True)


def selection_actions(path, cut):
    import csv
    import gzip
    from collections import defaultdict

    result = defaultdict(set)
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        rows = csv.reader(stream)
        if next(rows) != ['code', 'ex_date', 'factor_a', 'factor_b']:
            raise ValueError('unexpected frozen actions header')
        for code, day, a, b in rows:
            if day <= cut:
                result[code].add((day, float(a), float(b)))
    return {code: sorted(values) for code, values in result.items()}


def compare_benchmark(calendar, expected, path, ohlcv=None):
    import csv
    import math

    wanted, values = set(calendar), {}
    with path.open(encoding='utf-8', newline='') as stream:
        for row in csv.DictReader(stream):
            day = row['time_key'][:10]
            if day in wanted:
                values[day] = row
    mismatches = [day for day, value in zip(calendar, expected, strict=True)
                  if (value is None) != (day not in values) or
                  (value is not None and not math.isclose(value, float(values[day]['close']), rel_tol=1e-12, abs_tol=0))]
    if ohlcv is not None:
        for key, column in (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'),
                            ('v', 'volume'), ('t', 'turnover')):
            mismatches += [day+':'+key for day, value in zip(calendar, ohlcv[key], strict=True)
                           if (value is None) != (day not in values or not values[day][column]) or
                           (value is not None and not math.isclose(value, float(values[day][column]),
                                                                   rel_tol=1e-12, abs_tol=0))]
    return {'ok': not mismatches, 'mismatches': mismatches[:5], 'count': len(mismatches)}


def compare_source(panel, path, adjusted, actions=None):
    """Compare one source symbol at a time without loading future bars into arrays."""
    import csv
    import gzip
    from itertools import groupby
    import numpy as np
    from studies.trend_breakout.panel import factors

    days = {str(day): i for i, day in enumerate(panel['days'])}
    codes = {str(code): j for j, code in enumerate(panel['codes'])}
    fields = ('open', 'high', 'low', 'close', 'volume', 'turnover') if adjusted else ('raw_close', 'turnover')
    mismatches, count, examples = {name: 0 for name in fields}, 0, []
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        rows = csv.reader(stream)
        if next(rows) != ['code', 'date', 'open', 'high', 'low', 'close', 'volume', 'turnover']:
            raise ValueError('unexpected frozen source header')
        for code, group in groupby(rows, key=lambda row: row[0]):
            if code not in codes:
                continue
            selected = [row for row in group if row[1] in days]
            if not selected:
                continue
            indices = np.array([days[row[1]] for row in selected])
            values = np.array([[float(x) for x in row[2:]] for row in selected])
            if adjusted:
                factor = factors(values[:, 3], np.array([row[1] for row in selected]), (actions or {}).get(code, []))
                close = panel['close'][indices, codes[code]]
                valid = np.flatnonzero(np.isfinite(close) & np.isfinite(values[:, 3]) & (values[:, 3] > 0))
                if not len(valid):
                    raise ValueError('no adjustment anchor for '+code)
                first = valid[0]
                scale = close[first]/(values[first, 3]*factor[first])
                factor *= scale
                values[:, :4] *= factor[:, None]
                with np.errstate(invalid='ignore', divide='ignore'):
                    values[:, 4] /= factor
                values[:, 1] = np.maximum(values[:, 1], np.maximum(values[:, 0], values[:, 3]))
                values[:, 2] = np.minimum(values[:, 2], np.minimum(values[:, 0], values[:, 3]))
                columns = dict(zip(fields, range(6)))
            else:
                columns = {'raw_close': 3, 'turnover': 5}
            count += len(indices)
            for name, column in columns.items():
                actual = panel[name][indices, codes[code]]
                bad = ~np.isclose(actual, values[:, column], rtol=1e-6, atol=1e-8, equal_nan=True)
                mismatches[name] += int(bad.sum())
                if bad.any() and len(examples) < 5:
                    examples.append({'code': code, 'day': selected[int(np.flatnonzero(bad)[0])][1], 'field': name})
    expected = int(np.isfinite(panel['close']).sum())
    return {'ok': count == expected and not any(mismatches.values()), 'rows': count,
            'panel_rows': expected, 'mismatches': mismatches, 'examples': examples}


def data_check(directory, flow=None):
    import numpy as np
    from studies import trader_data as TD
    from studies.trader_data import panel
    from studies.trader_replication import datasets, panels

    if flow is not None:
        from . import profile, rounds, worker
        cfg = profile.load(flow, selection_only=True)
        manifest = profile.read(directory/'manifest.json')
        change = manifest.get('plan', {}).get('candidates', {}).get(manifest.get('candidate'), {})
        prepared = json.loads((rounds.input_path(flow, {'id': manifest['round'], 'input_path': manifest.get('input_path')})/'selection-inputs.json').read_text())
        daily_only = bool(change.get('selection', {}).get('gate') or prepared.get('selection_gate'))
        original_breadth = change.get('selection', {}).get('breadth') == 'v4'
        pin = panels.pinned()
        sources = [(ROOT/item['path']).resolve() for item in cfg['datasets']['items']]
        denied = [ROOT/item['path'] for item in cfg['datasets'].get('artifacts', [])
                  if not any((ROOT/item['path']).resolve().is_relative_to(source) for source in sources)]
        denied += [ROOT/item['path'] for item in cfg['datasets'].get('derived_caches', [])]
        folder = Path(prepared['panel'])
        worker.install_guard(cfg, directory, 'selection', flow, denied, [folder])
        market = {key: np.load(folder/f'{key}.npy', mmap_mode='r') for key in
                  ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover', 'raw_close')}
        ds = TD.dataset('us', 'frozen', version='trader-data-v1')
        print('checking selection panel against frozen daily sources', flush=True)
        raw = compare_source(market, ds.sub/'bars_raw.csv.gz', False)
        actions = selection_actions(ds.sub/'actions.csv.gz', prepared['end'])
        adjusted = compare_source(market, ds.sub/'bars_raw.csv.gz', True, actions)
        benchmark = compare_benchmark(prepared['calendar'], prepared['qqq'],
                                      ROOT/'data/martin-luk-benchmarks-v1/US.QQQ.csv', prepared['qqq_ohlcv'])
        print('checking frozen dataset checksums', flush=True)
        clean_cfg = dict(cfg, datasets=dict(cfg['datasets'], artifacts=[], evaluation=[],
                                            items=[item for item in cfg['datasets']['items']
                                                   if item.get('scope') != 'evaluation_only' and
                                                   (not daily_only or original_breadth or
                                                    item['name'] != 'trader-options-v1')]))
        whitelist = datasets.check(clean_cfg, checksums_only=True)
        digest = ds.digest()
        result = {'ok': raw['ok'] and adjusted['ok'] and benchmark['ok'] and whitelist['ok']
                        and digest == pin['markets']['us'],
                  'raw': raw, 'adjusted': adjusted, 'benchmark': benchmark, 'whitelist': whitelist,
                  'adjustment_limit': 'per-symbol scale anchored to the selection panel; later actions are not verified',
                  'canonical_digest': digest, 'pinned_digest': pin['markets']['us'],
                  'peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
        save(directory/'data-check.json', result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return

    ds = TD.dataset('us', 'frozen', version='trader-data-v1')
    canonical = panel.build(ds, upto='2025-12-31', write_cache=False)
    saved = ROOT/'studies/martin_luk/reports/u1_work/panel'
    stop = len(canonical['days'])
    comparisons = {}
    for key in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover', 'raw_close'):
        original = np.load(saved/f'{key}.npy', mmap_mode='r')
        original = original if key == 'codes' else original[:stop]
        candidate = canonical[key]
        if original.shape != candidate.shape:
            comparisons[key] = False
        elif candidate.ndim == 1:
            comparisons[key] = bool(np.array_equal(candidate, original))
        else:
            comparisons[key] = all(np.allclose(candidate[:, start:start+64], original[:, start:start+64],
                                                rtol=1e-9, atol=1e-12, equal_nan=True)
                                   for start in range(0, candidate.shape[1], 64))
    print('market arrays compared', comparisons, flush=True)
    cfg = json.loads((ROOT/'studies/martin_luk/workflow/config.json').read_text())
    whitelist = datasets.check(cfg)
    pinned = panels.pinned()
    result = dict(ok=all(comparisons.values()) and whitelist['ok'] and
                     canonical['digest'] == pinned['markets']['us'],
                  canonical_digest=canonical['digest'], pinned_digest=pinned['markets']['us'],
                  market_array_comparisons=comparisons, whitelist=whitelist,
                  peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    save(directory/'data-check.json', result)
    print(json.dumps(result, ensure_ascii=False), flush=True)


def execution(cut, directory, *, candidate=None, base_rules=None, cfg=None, bench_inputs=None,
              panel_dir=None, short_mode=None, watch_retry=None, short_daily_limit=1, entry_overlay=None, blocked=None,
              likelihood_settings=None):
    import numpy as np
    from dataclasses import asdict, fields
    from studies.martin_luk import ie47_e1 as IE, p3_research as P3, wf02_joint, wf03_trading, wf05_engine, wf05_joint
    from studies.martin_luk.workflow import adapter as D, capital
    from studies.trader_data import supplemental
    from studies.trader_replication import gate, panels
    from studies.trader_screens import screens

    chosen = json.loads((directory/f'selection-{cut}.json').read_text())
    if panel_dir is not None:
        from studies.martin_luk import rflow_evaluator
        A = rflow_evaluator.market({'panel': str(panel_dir), 'calendar': chosen['days'],
                                    'qqq': chosen['qqq'], 'qqq_ohlcv': chosen.get('qqq_ohlcv'), 'counts': chosen.get('risk_counts', chosen['counts'])})
        stop = len(A['days'])
    else:
        panel = D.REPORTS/'u1_work/panel'
        calendar = np.load(panel/'days.npy', mmap_mode='r')
        stop = int(np.searchsorted(calendar, cut, side='right'))
        A = P3.market(stop=stop)
        if bench_inputs is None:
            for key in ('open', 'high', 'low', 'close'):
                A[key] = np.load(panel/f'{key}.npy', mmap_mode='r')[:stop]
            A['adr'] = np.full(A['close'].shape, np.nan)
            for start in range(0, A['close'].shape[1], 64):
                sl = slice(start, start+64)
                with np.errstate(all='ignore'):
                    A['adr'][:, sl] = screens.rolling(
                        A['high'][:, sl].astype(float)/A['low'][:, sl].astype(float)-1, 20, 'mean')*100
        else:
            A['adr'] = np.full(A['close'].shape, np.nan)
            for col in range(A['close'].shape[1]):
                with np.errstate(all='ignore'):
                    spread = np.asarray(A['high'][:, col], float)/np.asarray(A['low'][:, col], float)-1
                A['adr'][:, col] = P3.luk.rolling_mean(spread[:, None], 20)[:, 0]*100
        A['e9'], A['e21'], A['e50'] = (screens.ema(A['close'], n) for n in (9, 21, 50))
        qqq, _ = supplemental.benchmark('US.QQQ', A['days'], 'frozen')
        A['e8_scale'] = IE.regime_scale(qqq, chosen['counts'], IE.E8['E8c'])
    days = list(map(str, A['days']))
    if days != chosen['days']:
        raise ValueError('market and native selection calendars differ')
    picks = {day: chosen['picks'].get(day, []) for day in (days if candidate is not None and candidate.get('selection', {}).get('likelihood') else days[:-1])}
    cfg = cfg or D.read(D.FLOW/'config.json')
    if base_rules is None:
        base = D.rules_for('C062')
    else:
        known = {field.name for field in fields(wf05_engine.Rules)}
        base = wf05_engine.Rules(**{key: value for key, value in base_rules.items() if key in known})
    base = capital.candidate_rules(base, cfg['capital'], cfg['capital']['acceptance_profile'], 'weakest_first')
    if bench_inputs is None:
        book, _, base, metadata = wf02_joint.build(A, picks, base)
        if candidate is not None and candidate.get('selection', {}).get('bands'):
            from studies.martin_luk import rflow_bands
            book, metadata = rflow_bands.entry_book(A, picks, base, candidate['selection']['bands'])
        if candidate is not None and candidate.get('selection', {}).get('likelihood'):
            from studies.martin_luk import rflow_likelihood as L, rflow_coverage as C
            if candidate['selection']['likelihood'] in C.INFO_MODES:
                from studies.martin_luk import rflow_evaluator as E, rflow_daily
                native_picks = chosen['native_picks']
                native_book,_,_,native_metadata = wf02_joint.build(A,native_picks,base)
                native_book = E.watch_book(A,native_book,native_picks,watch_retry)
                native_book,_ = rflow_daily.entry_overlays(A,native_book,entry_overlay or {},chosen)
                cube = np.load(directory/f'likelihood-{cut}/likelihood-features.npy',mmap_mode='r')
                book,metadata = C.information_book(A,picks,native_book,native_metadata,cube,
                    likelihood_settings,candidate['selection']['likelihood'])
                del cube
            else:
                book, metadata = L.entry_book(A, picks, base)
        if candidate is not None and candidate.get('selection', {}).get('stop_band'):
            from studies.martin_luk import rflow_bands
            book = rflow_bands.narrow_book(book, candidate['selection']['stop_band'])
    else:
        offered = {int(t): names for t, names in bench_inputs['combined'].items() if int(t) < stop-1}
        book, metadata = wf03_trading.entry_book(A, offered), {}
    if candidate is None:
        rules = {'v1': wf05_engine.Rules(**asdict(base)),
                 'v2': wf05_joint.rules(base, q2=True, m3=True, p30=True)}
    else:
        from studies.martin_luk import rflow_evaluator
        rules = {'candidate': rflow_evaluator.configured_rules(base, candidate)}
        if rules['candidate'].pdh_entry:
            book, metadata = rflow_evaluator.pdh_book(A, picks)
        watch = candidate.get('trade', {}).get('watch_retry', watch_retry)
        from studies.martin_luk import rflow_coverage
        if candidate.get('selection',{}).get('likelihood') not in rflow_coverage.INFO_MODES:
            book = rflow_evaluator.watch_book(A, book, picks, watch)
    stage_trace = None
    if candidate is not None and candidate.get('trade', {}).get('max_extension_adr') is not None:
        from studies.martin_luk import rflow_daily
        book, stage_trace = rflow_daily.filter_extension(A, book, candidate['trade']['max_extension_adr'])
    overlay_trace = {}
    if candidate is not None:
        from studies.martin_luk import rflow_daily
        overlay = {**(entry_overlay or {}),
                   **{key: value for key, value in candidate.get('trade', {}).items()
                      if key in ('market_decline_risk', 'entry_priority')}}
        book, overlay_trace = rflow_daily.entry_overlays(A, book, overlay, chosen)
        if 'entry-extension' in overlay_trace:
            A['_entry_rank'] = overlay_trace['entry-extension']
    short_trace = {}
    if candidate is not None:
        mode = candidate.get('trade', {}).get('short_mode', short_mode)
        limit = candidate.get('trade', {}).get('short_daily_limit', short_daily_limit)
        if mode:
            if panel_dir is None:
                raise ValueError('short G1 requires an isolated date-sliced panel')
            from studies.martin_luk import rflow_shorts
            book, rules['candidate'] = rflow_shorts.build(A, panel_dir, book, rules['candidate'], mode,
                                                          short_trace, max_daily=limit)
    if candidate is not None:
        from studies.martin_luk import rflow_focus, rflow_lifecycle
        book = rflow_focus.build(A, book, picks, rules['candidate'])
        book = rflow_lifecycle.build(A, book, picks, rules['candidate'])
    if any(policy.proof_confirm_signal == 'wf03_confirm' for policy in rules.values()):
        A['wf03_confirm'] = wf03_trading.confirm_signal(A)
    for policy in rules.values():
        if policy.block_market_stage or policy.block_peer_stage or policy.tailwind_cap:
            from studies.martin_luk import r14_stage
            A['market_stage'], A['peer_stage'] = r14_stage.entry_stages(A, book, peers=policy.block_peer_stage)
        if policy.proof_add_signal:
            from studies.martin_luk import rflow_evaluator
            A[policy.proof_add_signal] = rflow_evaluator.proof_signal(A, policy.proof_add_signal)
        if policy.stage_accelerator:
            from studies.martin_luk import r14_stage
            A['stage_accelerator'] = r14_stage.acceleration(A, A['_stage_panel'], book)
    snapshot = directory/f'execution-{cut}'
    snapshot.mkdir(exist_ok=True)
    for key in ('e9', 'e21', 'e8_scale', *(['e50'] if 'e50' in A else []), *(['wf03_confirm'] if 'wf03_confirm' in A else [])):
        np.save(snapshot/f'{key}.npy', A[key], allow_pickle=False)
    if any(p.yield_mature_winner or p.fresh_ignition_order for p in rules.values()):
        np.save(snapshot/'adr.npy', A['adr'], allow_pickle=False)
    if '_roster' in A:
        np.save(snapshot/'roster.npy', A['_roster'], allow_pickle=False)
    for policy in rules.values():
        if policy.proof_add_signal:
            np.save(snapshot/f'{policy.proof_add_signal}.npy', A[policy.proof_add_signal], allow_pickle=False)
        if policy.stage_accelerator:
            np.save(snapshot/'stage-accelerator.npy', A['stage_accelerator'], allow_pickle=False)
    for key in ('market_stage', 'peer_stage'):
        if key in A:
            np.save(snapshot/f'{key}.npy', A[key], allow_pickle=False)
    for key, value in short_trace.items():
        np.save(snapshot/f'short-{key}.npy', value, allow_pickle=False)
    if stage_trace is not None:
        np.save(snapshot/'stage-extension.npy', stage_trace, allow_pickle=False)
    for key, value in overlay_trace.items():
        np.save(snapshot/f'{key}.npy', value, allow_pickle=False)
    save(snapshot/'book.json', D.clean(book))
    save(snapshot/'inputs.json', dict(days=days, picks=[picks.get(day, []) for day in days],
                                      rules={k: asdict(v) for k, v in rules.items()},
                                      short_trace=sorted(short_trace)))
    checks = {}
    if cut == '2025-12-31':
        for version, policy in rules.items():
            ema = {k: A[k] for k in ('e9', 'e21', 'e8_scale')}
            if policy.yield_mature_winner or policy.fresh_ignition_order:
                ema['adr'] = A['adr']
            if 'wf03_confirm' in A:
                ema['wf03_confirm'] = A['wf03_confirm']
            if policy.proof_add_signal:
                ema[policy.proof_add_signal] = A[policy.proof_add_signal]
            if policy.stage_accelerator:
                ema['stage_accelerator'] = A['stage_accelerator']
            for key in ('market_stage', 'peer_stage'):
                if key in A:
                    ema[key] = A[key]
            ema['always'] = np.broadcast_to(True, A['close'].shape)
            track = {'entry_attempts': []}
            px = P3.px(A)
            from studies.martin_luk import rflow_lifecycle
            px.update(rflow_lifecycle.inputs(A, picks, policy))
            if policy.climax_exit:
                px['turnover'] = A['_stage_panel']['turnover']
            if '_entry_rank' in A:
                px['entry_rank'] = A['_entry_rank']
            curve, dates, trades = wf05_engine.simulate(px, ema, policy, book,
                                      '2024-01-02', cut, audit=True, track=track)
            pin = panels.pinned()
            checks[version] = {
                'data': gate.check_data(panels.TAG, chosen['digest'], [str(dates[0]), str(dates[-1])],
                                        pin['tag'], pin['markets']['us'], ('2024-01-02', cut), A['days']),
                'fills': gate.check_fills(A, trades), 'win_rate': gate.check_win(trades),
                'trades': len(trades), 'equity_end': curve[-1],
            }
            if blocked is not None:
                checks[version]['data']['guard_blocked'] = blocked
                checks[version]['data']['ok'] &= all(blocked.values())
            print(json.dumps({'version': version, **checks[version]}, ensure_ascii=False), flush=True)
    save(snapshot/'checks.json', checks)
    print(json.dumps({'cut': cut, 'peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}), flush=True)


def compare_execution(directory):
    import numpy as np
    from studies.martin_luk import wf05_engine
    from studies.trader_replication import gate

    class Replay:
        def __init__(self, version):
            self.version = version

        def arrays(self, market, upto=None):
            folder = directory/f'execution-{upto or "2025-12-31"}'
            data = json.loads((folder/'inputs.json').read_text())
            data['days'] = np.asarray(data['days'])
            data['book'] = json.loads((folder/'book.json').read_text())
            names = ['e9', 'e21', 'e8_scale']
            if (folder/'adr.npy').exists():
                names.append('adr')
            if (folder/'e50.npy').exists():
                names.append('e50')
            if (folder/'roster.npy').exists():
                names.append('roster')
            for name in ('proof_a', 'proof_b'):
                if (folder/f'{name}.npy').exists():
                    names.append(name)
            if (folder/'wf03_confirm.npy').exists():
                names.append('wf03_confirm')
            if (folder/'stage-extension.npy').exists():
                names.append('stage-extension')
            for name in ('market-state', 'entry-extension'):
                if (folder/f'{name}.npy').exists():
                    names.append(name)
            data['ema'] = {k: np.load(folder/f'{k}.npy', mmap_mode='r') for k in names}
            for key in ('market_stage', 'peer_stage'):
                if (folder/f'{key}.npy').exists():
                    data['ema'][key] = np.load(folder/f'{key}.npy', mmap_mode='r')
            if (folder/'stage-accelerator.npy').exists():
                data['ema']['stage_accelerator'] = np.load(folder/'stage-accelerator.npy', mmap_mode='r')
            data['ema'].update({f'short-{k}': np.load(folder/f'short-{k}.npy', mmap_mode='r')
                                for k in data.get('short_trace', [])})
            data['chosen'] = json.loads((directory/f'selection-{upto or "2025-12-31"}.json').read_text())
            # The full native selection pool and all factor inputs are compared separately above.
            data['pool'] = np.asarray(data['chosen']['counts'])[:, None]
            return data

        def build(self, data, cfg, trace):
            trace['picks'] = [data['chosen']['picks'].get(str(day), []) for day in data['days']]
            mask = np.asarray([bool(row) for row in data['book']])[:, None]
            return data['book'], wf05_engine.Rules(**data['rules'][self.version]), mask, data['pool']

        def ema_inputs(self, data, pool, rules):
            return dict(data['ema'], always=np.broadcast_to(True, data['ema']['e9'].shape))

    upstream = json.loads((directory/'selection-comparison.json').read_text())
    verified_data = json.loads((directory/'data-check.json').read_text())
    checks = json.loads((directory/'execution-2025-12-31'/'checks.json').read_text())
    for version, result in checks.items():
        result['data']['panel_and_whitelist'] = verified_data
        result['data']['ok'] = result['data']['ok'] and verified_data['ok']
        downstream = gate.check_lookahead(Replay(version), {}, 'us')
        result['lookahead'] = {'ok': upstream['ok'] and downstream['ok'],
                               'upstream': upstream, 'downstream': downstream}
        result['ok'] = all(result[k]['ok'] for k in ('data', 'fills', 'win_rate', 'lookahead'))
    save(directory/'g1.json', checks)
    print(json.dumps(checks, ensure_ascii=False), flush=True)


def funnel_v2(directory):
    import numpy as np
    from studies.martin_luk import ie47_e1 as IE, p3_research as P3, wf02_joint, wf05_engine
    from studies.martin_luk.workflow import adapter as D, capital
    from studies.trader_data import supplemental
    from studies.trader_replication import funnel
    from studies.trader_screens import screens

    panel = D.REPORTS/'u1_work/panel'
    calendar = np.load(panel/'days.npy', mmap_mode='r')
    stop = int(np.searchsorted(calendar, '2026-10-16', side='right'))
    A = P3.market(stop=stop)
    for key in ('open', 'high', 'low', 'close'):
        A[key] = np.load(panel/f'{key}.npy', mmap_mode='r')[:stop]
    A['adr'] = np.full(A['close'].shape, np.nan)
    for start in range(0, A['close'].shape[1], 64):
        sl = slice(start, start+64)
        with np.errstate(all='ignore'):
            A['adr'][:, sl] = screens.rolling(
                A['high'][:, sl].astype(float)/A['low'][:, sl].astype(float)-1, 20, 'mean')*100
    A['e9'], A['e21'] = (screens.ema(A['close'], n) for n in (9, 21))
    qqq, _ = supplemental.benchmark('US.QQQ', A['days'], 'frozen')
    with np.load(D.REPORTS/'e1_work/selection.npz') as z:
        counts = np.bincount(z['row_t'], minlength=stop)[:stop]
        possible = {}
        for t, j in zip(z['row_t'], z['row_j']):
            if t < stop:
                possible.setdefault(int(t), []).append(str(A['codes'][j]))
    A['e8_scale'] = IE.regime_scale(qqq, counts, IE.E8['E8c'])
    cfg = D.read(D.FLOW/'config.json')
    raw_picks = D.read(D.ROOT/cfg['systems']['C062']['picks'])
    picks = {str(day): raw_picks.get(str(day), []) for day in A['days'][:-1]}
    policy = capital.candidate_rules(D.rules_for('C062'), cfg['capital'], 'L2.8', 'weakest_first')
    book, _, _, _ = wf02_joint.build(A, picks, policy)
    account = D.read(D.FLOW/'frozen/merge/WF05_J3/account.json')
    rules = wf05_engine.Rules(**account['rules'])
    measured = funnel.measure(A, account['record'], rules,
        {t: picks.get(str(day), []) for t, day in enumerate(A['days'][:-1])}, D.labels(),
        pool=D.CandidatePool(A['codes'], possible), raw=book, filtered=book, offered=book,
        states=D.state_labels(A), cards=cfg['behaviour_card'],
        tolerance=cfg['hard_lines']['behaviour_tolerance'], entry_delay=1)
    references = [D.read(D.FLOW/'frozen/merge/WF05_J3/funnel.json')]
    holdout = D.FLOW/'rounds/WF05/work/holdout_L2.8.json'
    if holdout.exists():
        references.append(D.read(holdout)['holdout_funnel'])
    actual = {row['key']: row for row in measured['per_leg']}
    differences = []
    for ref in references:
        for row in ref['per_leg']:
            found = actual.get(row['key'])
            if found is None or row['layer'] != found['layer'] or row['coverage']['peak_held'] != found['coverage']['peak_held']:
                differences.append({'key': row['key'], 'expected': row['layer'],
                                    'actual': found['layer'] if found else None})
    result = {'annual': {year: {'layers': row['layers'], 'peak_held': row['peak_held'], 'n': row['n']}
                         for year, row in measured['annual'].items()},
              'reference_legs': sum(len(ref['per_leg']) for ref in references),
              'differences': differences,
              'peak_rss_kib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    save(directory/'funnel-v2.json', result)
    print(json.dumps(result, ensure_ascii=False), flush=True)


def publish(directory):
    from . import events, machine, versions
    from .adopt import trader_paths

    _, destination = trader_paths('martin_luk')
    evidence = json.loads((directory/'g1.json').read_text())
    state = machine.replay(events.read(destination/'events.jsonl'))
    batch = []
    for version in ('v1', 'v2'):
        checks = evidence[version]
        status = ('unchecked' if checks['win_rate']['status'] == 'unchecked' else
                  'passed' if checks['ok'] else 'failed')
        row = {'version': version, 'status': status, 'checks': checks}
        previous = state['g1'].get(version)
        if isinstance(previous, dict) and previous != row:
            raise ValueError(f'{version} already has a different G1 result')
        if previous != row:
            batch.append({'type': 'g1_checked', 'data': row})
    if batch:
        state = events.append(destination, batch)
    save(destination/'G1.json', evidence)
    versions.render(state, destination/'VERSIONS_CN.md')
    print('已记录：' + '；'.join(f"{v} {state['g1'][v]['status']}" for v in ('v1', 'v2')))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('selection', 'compare-selection', 'data-check', 'execution',
                                           'compare-execution', 'funnel-v2', 'publish'))
    parser.add_argument('directory', type=Path)
    parser.add_argument('--cut')
    parser.add_argument('--flow', type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    if args.action in ('selection', 'execution'):
        if not args.cut:
            parser.error('this action requires --cut')
        if args.action == 'selection':
            selection(args.cut, args.directory, args.flow)
        else:
            execution(args.cut, args.directory)
    elif args.action == 'compare-selection':
        compare_selection(args.directory)
    elif args.action == 'data-check':
        data_check(args.directory, args.flow)
    elif args.action == 'compare-execution':
        compare_execution(args.directory)
    elif args.action == 'funnel-v2':
        funnel_v2(args.directory)
    else:
        publish(args.directory)


if __name__ == '__main__':
    main()
