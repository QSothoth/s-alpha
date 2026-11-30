"""Martin-specific frozen comparisons for the replication workflow."""
import hashlib
import json
import csv
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from studies.martin_luk.workflow import adapter as D, frozen_cache as F
from studies.trader_replication import funnel, regime


def overview(directory, current, cfg):
    from studies.martin_luk import rflow_overview
    return rflow_overview.overview(directory, current, cfg)


def process_evidence(directory, current, cfg, *, account_path=None, input_round=None, rules=None):
    """Recompute report-only evidence from the registered selection inputs."""
    import numpy as np
    from studies.martin_luk import stage_refresh
    from studies.trader_replication.rflow import diagnostics, layers, profile, rounds

    directory = Path(directory)
    if account_path is None:
        version, account_path = stage_refresh.recorded_account(directory, current)
        input_round = version['name'].split('_', 1)[0]
    round_state = current['rounds'][input_round]
    snapshot = profile.read(rounds.input_path(directory, round_state)/'selection-inputs.json')
    panel = Path(snapshot['panel'])
    A = {name: np.load(panel/f'{name}.npy', mmap_mode='r', allow_pickle=False)
         for name in ('days', 'codes', 'close', 'high')}
    if list(map(str, A['days'])) != snapshot['calendar'] or str(A['days'][-1]) > snapshot['end']:
        raise ValueError('process reports require the frozen selection-only calendar')
    account = profile.read(account_path)
    if account['candidate']['curve']['days'][-1] > snapshot['end']:
        raise ValueError('process reports require a selection-only account')
    if rules is None:
        rules = local_cache(directory, cfg, 'merge', current['components']['merge'])['rules']
    picks = {snapshot['calendar'][int(k)]: v for k, v in snapshot['picks'].items()}
    candidate_name = Path(account_path).stem.removeprefix('selection-account-')
    replacement = Path(account_path).with_name(f'selection-picks-{candidate_name}.json')
    if replacement.is_file():
        picks = {snapshot['calendar'][int(k)]: v for k, v in profile.read(replacement)['picks'].items()}
    return {'layers': layers.measure(A, account, snapshot['legs'], cfg['selection_years']),
            'rates': diagnostics.measure(account, A=A, picks=picks, rules=rules),
            'account_sha256': rounds.digest(account_path)}


def process_report(directory, rid):
    from studies.trader_replication.rflow import diagnostics, layers, profile, rounds

    directory = Path(directory)
    current = rounds.state(directory)
    cfg = profile.load(directory, selection_only=True)
    folder = directory/'rounds'/rid
    plan, result = profile.read(folder/'plan.json'), profile.read(folder/'result.json')
    if plan['compare'] != current['current_version']:
        raise ValueError('round process report comparison is no longer the current version')
    base = process_evidence(directory, current, cfg)
    lines = ['## 逐层时点表与台账发生率', '', f"### 现行 {plan['compare']}", '',
             *layers.render(base['layers']), '', *diagnostics.render(base['rates']), '']
    for name in plan['candidates']:
        rules = result['candidates'][name]['frozen_cache']['merge']['rules']
        evidence = process_evidence(directory, current, cfg,
            account_path=folder/'work'/f'selection-account-{name}.json', input_round=rid, rules=rules)
        lines += [f'### 候选 {name} 相对 {plan["compare"]}', '',
                  *layers.render(evidence['layers'], base['layers']), '',
                  *diagnostics.render(evidence['rates']), '']
    return lines


def build_context_profile(directory):
    from studies.martin_luk import stage_refresh
    from studies.trader_replication.rflow import rounds

    if Path(directory).resolve() != (D.HOME/'flow').resolve():
        raise ValueError('Martin context profile requires the registered flow directory')
    if shutil.disk_usage(D.ROOT).free < 800*1024*1024:
        raise OSError('less than 800 MiB disk space remains')
    subprocess.run(['free', '-m'], check=True)
    stage_refresh.build(directory, rounds.state(directory))


def context_identity(directory, state):
    from studies.martin_luk import stage_refresh

    return stage_refresh.identity(directory, state)


def round_report(directory, rid):
    from studies.martin_luk import round_context, stage_profile
    from studies.trader_replication.rflow import profile

    directory = Path(directory).resolve()
    folder = directory/'rounds'/rid
    plan = profile.read(folder/'plan.json')
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               PYTHONDONTWRITEBYTECODE='1')
    for candidate in plan['candidates']:
        account = folder/'work'/f'selection-account-{candidate}.json'
        output = folder/f'context-{candidate}.json'
        if not account.is_file() or output.exists():
            raise ValueError('missing candidate account or context output already exists: '+candidate)
        inputs = [stage_profile.indicator_identity(directory), D.sha(account), D.sha(stage_profile.LEDGER),
                  D.sha(directory/'rounds/R003/work/selection-account-S1.json'),
                  D.sha(directory/'rounds/R004/diagnostic-evidence.json'),
                  D.sha(directory/'behaviour/2024.json')]
        key = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
        cache = directory/'cache/context_summary'/f'{key}.json'
        pin = cache.with_suffix('.sha256')
        if cache.exists() or pin.exists():
            if not cache.is_file() or not pin.is_file() or D.sha(cache) != pin.read_text().strip():
                raise ValueError('context summary cache is incomplete or changed: '+str(cache))
            shutil.copyfile(cache, output)
        else:
            subprocess.run(['free', '-m'], check=True)
            subprocess.run(['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
                            sys.executable, '-m', 'studies.martin_luk.stage_profile', '--flow', str(directory),
                            '--account', str(account), '--output', str(output)], cwd=D.ROOT, env=env, check=True)
            summary = profile.read(output)
            if summary['sources']['account_sha256'] != D.sha(account):
                raise ValueError('candidate context does not match the account')
            cache.parent.mkdir(parents=True, exist_ok=True)
            with cache.open('xb') as stream:
                stream.write(output.read_bytes())
            with pin.open('x', encoding='utf-8') as stream:
                stream.write(D.sha(cache)+'\n')
    round_context.main(rid, directory)


def fingerprint_paths(cfg):
    return [D.HOME/name for name in ('notes/RULES_CN.md', 'reports/ie47_profile.json', 'ie47_e1.py', 'rflow_overview.py',
                                     'rflow_evaluator.py', 'rflow_focus.py', 'rflow_lifecycle.py', 'rflow_credibility.py', 'rflow_daily.py', 'rflow_g1.py', 'rflow_g1_support.py', 'rflow_shorts.py', 'rflow_selection_seed.py',
                                     'stage_profile.py', 'stage_report.py', 'stage_refresh.py', 'round_context.py',
                                     'replicate.py', 'luk.py', 'selection.py', 'e16_research.py', 'wf03_trading.py',
                                     'wf03_engine.py', 'wf01_joint.py', 'wf02_joint.py',
                                     'wf05_joint.py', 'wf05_engine.py')] + [D.ROOT/name for name in (
        'studies/trader_replication/shorts.py', 'studies/trader_replication/compare.py',
        'studies/trader_replication/standard_indicators.py', 'studies/trader_replication/stage.py',
        'studies/trader_replication/martin_continue_bv.py', 'studies/trader_replication/martin_continue_do.py',
        'studies/trader_screens/screens.py')]


def validate_plan(plan, cfg):
    from studies.martin_luk import rflow_evaluator

    return rflow_evaluator.validate_plan(plan, cfg)


def data_identity(cfg):
    pinned = {k: v for k, v in cfg['datasets'].items() if k != 'approved_by_user'}
    # Evaluation-only additions cannot change or be read by a frozen strategy.
    for key in ('items', 'change_log'):
        if key in pinned:
            pinned[key] = [item for item in pinned[key] if item.get('scope') != 'evaluation_only']
    encoded = json.dumps(pinned, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def cache_code_identity():
    code = dict(F.identity()[0])
    for name in ('wf03_trading.py', 'wf03_engine.py', 'wf01_joint.py', 'wf02_joint.py', 'e16_research.py',
                 'wf05_joint.py', 'wf05_engine.py', 'rflow_evaluator.py', 'rflow_adapter.py', 'rflow_daily.py', 'rflow_shorts.py'):
        path = D.HOME/name
        code[str(path.relative_to(D.ROOT))] = D.sha(path)
    replay = D.ROOT/'studies/trader_replication/rflow/replay.py'
    code[str(replay.relative_to(D.ROOT))] = D.sha(replay)
    indicators = D.ROOT/'studies/trader_replication/standard_indicators.py'
    code[str(indicators.relative_to(D.ROOT))] = D.sha(indicators)
    return code


def frozen(cfg, line, version):
    if data_identity(cfg) != F.identity()[1]:
        raise ValueError('dataset lock differs from the frozen cache identity')
    return F.load(line, version)


def local_cache(directory, cfg, line, component):
    pin = component.get('cache')
    if not pin:
        return None
    directory = Path(directory).resolve()
    path = (directory/pin['path']).resolve()
    if not path.is_relative_to(directory/'frozen') or D.sha(path) != pin['sha256']:
        raise ValueError('flow frozen cache path or SHA mismatch')
    cache = D.read(path)
    if (cache['line'] != line or cache['version'] != component['version'] or
            cache['data_identity'] != data_identity(cfg) or not cache.get('code_identity')):
        raise ValueError('flow frozen cache identity mismatch')
    return cache


def frozen_input(directory, state, cfg, line):
    component = state['components'][line]
    cache = local_cache(directory, cfg, line, component)
    if not cache:
        return frozen(cfg, line, component['version'])
    result = deepcopy(frozen(cfg, line, cache['input_version']))
    result['account.json']['rules'] = cache['rules']
    for key in ('short_mode', 'watch_retry', 'short_daily_limit', 'entry_overlay'):
        if key in cache:
            result[key] = cache[key]
    return result


def save_cache(directory, state, cfg, line, component, details):
    source_line = 'merge' if line == 'conversion' else line
    previous = state['components'][source_line]
    old = local_cache(directory, cfg, source_line, previous)
    base_version = old['input_version'] if old else previous['version']
    expected = sum(funnel.behaviour_gap(details['behaviour_stats'][str(year)], cfg['behaviour_card'][str(year)],
                                        cfg['hard_lines']['behaviour_tolerance'])['within']
                   for year in cfg['selection_years'])
    if details['reference']['selection']['behaviour_within'] != expected:
        raise ValueError('frozen reference behaviour does not match its source statistics')
    value = {'line': line, 'version': component['version'], 'data_identity': data_identity(cfg),
             'code_identity': cache_code_identity(),
             'input_version': base_version, **details}
    path = Path(directory)/'frozen'/line/(component['version']+'.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))+'\n'
    if path.exists():
        if path.read_text(encoding='utf-8') != encoded:
            raise ValueError('a different frozen cache already exists')
    else:
        with path.open('x', encoding='utf-8') as stream:
            stream.write(encoded)
    return {'path': str(path.relative_to(directory)), 'sha256': D.sha(path)}


def selection_seed(state, cfg, directory):
    """Find a recorded, physically truncated input with the same frozen upstream."""
    from studies.trader_replication.rflow import events, machine, rounds

    journal = events.read(Path(directory)/'events.jsonl')
    current = state['components']
    def caches_and_bases(components):
        caches = {line: local_cache(directory, cfg, line, components[line]) for line in ('selection', 'trading', 'merge')}
        return caches, {line: cache['input_version'] if cache else components[line]['version']
                        for line, cache in caches.items()}
    caches, bases = caches_and_bases(current)
    def selected_data(cache):
        pin = cache['selection_data']
        path = (Path(directory)/pin['path']).resolve()
        if (not path.is_relative_to(Path(directory).resolve()/'rounds') or path.parent.name != 'work' or
                not path.name.startswith('selection-picks-') or path.suffix != '.json' or
                not path.is_file() or D.sha(path) != pin['sha256']):
            raise ValueError('recorded selection data is missing or changed')
        return D.read(path)
    for index in range(len(journal)-1, -1, -1):
        event = journal[index]
        if event['type'] != 'run_started':
            continue
        rid = event['data']['round']
        recorded = state['rounds'].get(rid, {})
        if recorded.get('step') != 'RECORDED':
            continue
        previous = machine.replay(journal[:index])['components']
        old_caches, old_bases = caches_and_bases(previous)
        if (previous['regime']['version'] != current['regime']['version'] or
                previous['selection']['version'] not in (current['selection']['version'], bases['selection']) or
                not any(old_caches.values()) or
                any(old_bases[line] != bases[line] for line in ('trading', 'merge'))):
            continue
        source = rounds.input_path(directory, recorded)
        pins = recorded.get('input_sha256', {})
        names = ['selection-inputs.json'] + [f'selection-panel/{name}.npy' for name in
                 ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'raw_close', 'turnover')] + [
                 f'selection-bench/{name}.npy' for name in ('open', 'high', 'low', 'close', 'adr', 'e9', 'e21')]
        if all(name in pins and (source/name).is_file() for name in names):
            if any(not caches[line] and previous[line]['version'] != current[line]['version']
                   for line in ('trading', 'merge')):
                continue
            return {'source': str(source.resolve()), 'round': rid, 'sha256': {name: pins[name] for name in names},
                    'rules': {line: caches[line]['rules'] if caches[line] else None for line in ('trading', 'merge')},
                    'short_mode': caches['merge'].get('short_mode') if caches['merge'] else None,
                    'watch_retry': {line: cache.get('watch_retry') if cache else None
                                    for line, cache in caches.items()},
                    'short_daily_limit': caches['merge'].get('short_daily_limit', 1) if caches['merge'] else 1,
                    'entry_overlay': {line: caches[line].get('entry_overlay', {}) if caches[line] else {}
                                      for line in ('trading', 'merge')},
                    'selection_patch': (selected_data(caches['selection'])
                                        if caches['selection'] and previous['selection']['version'] !=
                                        current['selection']['version'] else None),
                    'selection_gate': caches['selection'].get('selection_gate') if caches['selection'] else None,
                    'end': max(map(str, cfg['selection_years']))+'-12-31'}
    raise ValueError('no compatible recorded selection-only input is available')


def benchmark_ohlcv(cfg, calendar):
    """Mechanically slice the pinned QQQ bars to the supplied calendar."""
    path = D.ROOT/'data/martin-luk-benchmarks-v1/US.QQQ.csv'
    name = str(path.relative_to(D.ROOT))
    pins = {item['path']: item['sha256'] for item in cfg['datasets'].get('artifacts', [])}
    if name not in pins or D.sha(path) != pins[name]:
        raise ValueError('QQQ daily bars are not pinned or changed')
    wanted, rows = set(calendar), {}
    with path.open(newline='', encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            day = row['time_key'][:10]
            if day in wanted:
                if day in rows:
                    raise ValueError('duplicate QQQ day')
                rows[day] = row
    return {key: [float(rows[day][column]) if day in rows and rows[day][column] else None for day in calendar]
            for key, column in (('o', 'open'), ('h', 'high'), ('l', 'low'), ('c', 'close'),
                                ('v', 'volume'), ('t', 'turnover'))}


def selection_job(state, cfg, directory):
    job = selection_seed(state, cfg, directory)
    seed = Path(job['source'])/'selection-inputs.json'
    if D.sha(seed) != job['sha256']['selection-inputs.json']:
        raise ValueError('selection seed changed before benchmark slicing')
    calendar = D.read(seed)['calendar']
    job['qqq_ohlcv'] = benchmark_ohlcv(cfg, calendar)
    return job


def selection_cache(state, cfg, directory):
    """Reuse identical pinned inputs; the manifest also checks every cached byte."""
    from studies.trader_replication.rflow import profile, rounds

    directory = Path(directory).resolve()
    job = selection_job(state, cfg, directory)
    snapshot = D.read(Path(job['source'])/'selection-inputs.json')
    for key in ('panel', 'bench_panel', 'daily_support'):
        snapshot.pop(key, None)
    identity_job = {key: value for key, value in job.items() if key not in ('source', 'round', 'sha256')}
    identity_job['sha256'] = {key: value for key, value in job['sha256'].items() if key != 'selection-inputs.json'}
    identity = {'snapshot': snapshot, 'job': identity_job, 'data': data_identity(cfg),
                'support': D.sha(directory/'selection_support/manifest.json'),
                'preparation': {name: D.sha(D.HOME/name) for name in ('rflow_adapter.py', 'rflow_selection_seed.py')},
                'selection_profile': D.sha(D.HOME/'reports/ie47_profile.json')}
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    key = hashlib.sha256(encoded).hexdigest()
    path = directory/'cache'/'inputs'/key
    manifest = path.parent/(key+'.json')
    if path.exists() or manifest.exists():
        if not path.is_dir() or not manifest.is_file() or rounds.input_fingerprints(path) != profile.read(manifest):
            raise ValueError('input cache is incomplete or changed: '+str(path))
        return path
    path.mkdir(parents=True)
    prepare_selection(state, cfg, path, job=job)
    profile.write(manifest, rounds.input_fingerprints(path), compact=True)
    return path


def prepare_selection(state, cfg, work, *, job=None):
    directory = Path(work).resolve().parents[2]
    job = job or selection_job(state, cfg, directory)
    path = work/'selection-job.json'
    generated = [path, work/'selection-panel', work/'selection-bench', work/'daily', work/'selection-inputs.json',
                 work/'selection-isolation.json']
    if any(target.exists() for target in generated):
        raise ValueError('selection preparation output already exists')
    with path.open('x', encoding='utf-8') as stream:
        json.dump(job, stream, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        stream.write('\n')
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               PYTHONDONTWRITEBYTECODE='1')
    try:
        subprocess.run(['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
                        sys.executable, '-m', 'studies.martin_luk.rflow_selection_seed',
                        str(directory), str(work.resolve())], cwd=D.ROOT, env=env, check=True)
    except (OSError, subprocess.CalledProcessError):
        for target in generated:
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        raise
    return work/'selection-inputs.json'


def prepare(state, cfg, work, phase):
    """Materialize only the requested period from pinned, already-computed inputs."""
    import numpy as np
    from studies.trader_data import supplemental

    if phase == 'selection':
        return prepare_selection(state, cfg, work)
    if phase != 'holdout':
        raise ValueError('unknown evaluation phase')
    components = state['components']
    directory = Path(work).resolve().parents[2]
    selection_cache = local_cache(directory, cfg, 'selection', components['selection'])
    selection_version = selection_cache['input_version'] if selection_cache else components['selection']['version']
    selection = frozen(cfg, 'selection', selection_version)['inputs.json']
    regime_cache = frozen(cfg, 'regime', components['regime']['version'])['states.json']
    trading = frozen_input(directory, state, cfg, 'trading')
    merge = frozen_input(directory, state, cfg, 'merge')
    calendar = selection['calendar']
    if regime_cache['calendar'] != calendar or trading['inputs.json']['calendar'] != calendar:
        raise ValueError('frozen input calendars differ')
    year = str(cfg['holdout']['year'])
    days = [day for day in calendar if day.startswith(year)]
    if not days:
        raise ValueError('frozen calendar does not cover the holdout')
    end = days[-1]
    stop = sum(day <= end for day in calendar)
    source = D.REPORTS/'e1_work/selection.npz'
    name = str(source.relative_to(D.ROOT))
    pins = {item['path']: item['sha256'] for item in cfg['datasets']['artifacts']}
    if name not in pins or D.sha(source) != pins[name]:
        raise ValueError('selection pool source is not pinned by the dataset lock')
    with np.load(source) as data:
        rows = data['row_t']
        counts = np.bincount(rows[rows < stop], minlength=stop).tolist()
    panel = D.REPORTS/'u1_work/panel'
    benchmark = supplemental.BENCHMARKS/'US.QQQ.csv'
    if not any(benchmark.resolve().is_relative_to((D.ROOT/item['path']).resolve())
               for item in cfg['datasets']['items']):
        raise ValueError('benchmark is outside the dataset lock')
    wanted, closes = set(calendar[:stop]), {}
    with benchmark.open(encoding='utf-8') as stream:
        for row in csv.DictReader(stream):
            day = row['time_key'][:10]
            if day in wanted:
                closes[day] = float(row['close'])
    leg_path = D.ROOT/cfg['legs']['path']
    if D.sha(leg_path) != cfg['legs']['sha256']:
        raise ValueError('frozen segment SHA mismatch')
    all_legs = D.read(leg_path)['legs']
    legs = [leg for leg in all_legs if leg['peak']-1 < stop]
    pending = pending_counts(all_legs, calendar, regime_cache['label'], stop, cfg['selection_years'])
    def clipped(items):
        return {key: value for key, value in items.items() if int(key) < stop-1}
    snapshot = {'end': end, 'calendar': calendar[:stop], 'counts': counts, 'panel': str(panel.resolve()),
                'qqq': [closes.get(day) for day in calendar[:stop]],
                'qqq_ohlcv': benchmark_ohlcv(cfg, calendar[:stop]),
                'selection_gate': selection_cache.get('selection_gate') if selection_cache else None,
                'selection_profile': D.read(D.HOME/'reports/ie47_profile.json'),
                'legs': legs, 'pending_legs': pending,
                'picks': clipped(selection['source_picks']),
                'upstream_order': clipped(selection['upstream_order']),
                'states': regime_cache['label'][:stop],
                'combined': clipped(trading['inputs.json']['combined']),
                'bench_prices': {kind: {code: {index: price for index, price in values.items()
                                               if int(index) < stop}
                                        for code, values in groups.items()}
                                 for kind, groups in trading['prices.json'].items()},
                'trading_rules': trading['account.json']['rules'],
                'merge_rules': merge['account.json']['rules'],
                'short_mode': merge.get('short_mode'),
                'trading_watch_retry': trading.get('watch_retry'),
                'merge_watch_retry': merge.get('watch_retry'),
                'trading_entry_overlay': trading.get('entry_overlay', {}),
                'merge_entry_overlay': merge.get('entry_overlay', {}),
                'short_daily_limit': merge.get('short_daily_limit', 1),
                'source_sha256': pins[name]}
    path = work/f'{phase}-inputs.json'
    with path.open('x', encoding='utf-8') as stream:
        json.dump(snapshot, stream, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        stream.write('\n')
    return path


def guarded_sources(cfg, plan, phase):
    sections = {section for change in plan['candidates'].values() for section in change}
    denied = []
    if not sections & {'selection', 'signal', 'universe'}:
        denied += [D.REPORTS/'e1_work/selection.npz', D.REPORTS/'s0_work/picks']
    if not sections & {'regime', 'switch'}:
        denied.append(D.OUT/'regime.json')
    if phase == 'selection':
        denied += [D.ROOT/'data', D.REPORTS/'u1_work/panel', F.FROZEN,
                   D.FLOW/'config.json', D.FLOW/'state.json', D.FLOW/'versions.json', D.FLOW/'rounds']
        denied += [D.ROOT/item['path'] for item in cfg['datasets']['items']]
        denied += [D.ROOT/item['path'] for item in cfg['datasets'].get('derived_caches', [])]
        denied += [D.ROOT/item['path'] for item in cfg['datasets'].get('artifacts', [])]
    return denied


def g1_steps(directory, candidate, destination, plan):
    if plan.get('worker'):
        raise ValueError('independent G1 is not available for a custom evaluator')
    common = 'studies.trader_replication.rflow.g1_martin'
    candidate_module = 'studies.martin_luk.rflow_g1'
    dest, flow = str(destination.resolve()), str(directory.resolve())
    cuts = ('2024-09-30', '2025-09-30', '2025-12-31')
    return ([[common, 'data-check', dest, '--flow', flow]] +
            [[common, 'selection', dest, '--cut', cut, '--flow', flow] for cut in cuts] +
            [[common, 'compare-selection', dest]] +
            [[candidate_module, flow, candidate, dest, '--cut', cut] for cut in cuts] +
            [[common, 'compare-execution', dest]])


def pending_counts(legs, calendar, states, stop, years):
    result = {str(year): {name: 0 for name in regime.NAMES} for year in years}
    for leg in legs:
        if leg['first'] < stop <= leg['peak']-1:
            year = calendar[leg['first']][:4]
            if year in result:
                result[year][states[leg['first']]] += 1
    return result


def add_pending(result, pending):
    for year, counts in pending.items():
        annual = result['annual'][year]
        annual['peak_unknown'] += sum(counts.values())
        for name, count in counts.items():
            annual['by_state'][name]['n'] += count
            annual['by_state'][name]['peak_unknown'] += count
    return result


def trading_reference(state, cfg):
    from studies.trader_replication.rflow import replay

    components = state['components']
    version = components['trading']['version']
    files = frozen(cfg, 'trading', version)
    inputs, account = files['inputs.json'], files['account.json']
    years = list(map(str, cfg['selection_years']))
    if inputs['selection_version'] != components['selection']['version'] or years != inputs['selection_years']:
        raise ValueError('frozen trading cache has a different selection or cutoff')
    states = frozen(cfg, 'regime', components['regime']['version'])['states.json']
    full_calendar, all_legs = inputs['calendar'], inputs['legs']
    if states['calendar'] != full_calendar:
        raise ValueError('frozen cache calendars differ')
    end = inputs['selection_end']
    stop = sum(day <= end for day in full_calendar)
    calendar = full_calendar[:stop]
    legs = [leg for leg in all_legs if leg['peak']-1 < stop]
    pending = pending_counts(all_legs, full_calendar, states['label'], stop, years)
    prices = {kind: {code: {index: price for index, price in values.items() if int(index) < stop}
                     for code, values in groups.items()} for kind, groups in files['prices.json'].items()}
    manifest = D.read(F.FROZEN/'trading'/version/'manifest.json')
    record, rules = account['record'], F.bench_rules(manifest, account['rules'])
    training = [trade for trade in record['trades'] if trade['exit'] <= end]
    crossing = sorted((trade for trade in record['trades'] if trade['entry'] <= end < trade['exit']),
                      key=lambda trade: trade['entry'])
    for trade in crossing:
        cash, shares = 0., 0.
        executions = []
        for event in trade['executions']:
            if event['time'] > end:
                break
            executions.append(event)
            quantity, price = event['shares'], event['price']
            if event['action'] in ('entry', 'add'):
                shares += quantity
                cash -= quantity*price*(1+rules.buy_cost)
            else:
                shares -= quantity
                cash += quantity*price*(1-rules.sell_cost)
        mark = inputs['selection_end_marks'][trade['code']]
        cash += shares*mark*(1-rules.sell_cost)
        executions.append({'time': end, 'action': 'end', 'shares': shares, 'price': mark})
        training.append(dict(trade, exit=end, executions=executions, why='end', pnl=cash))
    curve = record['curve']
    used = sum(day <= end for day in curve['days'])
    selected = {'trades': training, 'curve': {'days': curve['days'][:used], 'equity': curve['equity'][:used]}}
    scoring = {'calendar': calendar, 'legs': legs, 'behaviour_card': cfg['behaviour_card'],
               'tolerance': cfg['hard_lines']['behaviour_tolerance']}
    result = replay.bench_score(selected, rules, scoring, prices, {'label': states['label'][:stop]})
    return add_pending(result, pending)


def reference(state, cfg, line, directory=None):
    if line == 'regime':
        return None
    if 'user' in cfg:
        from studies.trader_replication.rflow import versions
        current = next(v for v in state['versions'] if v['version'] == state['current_version'])
        account = versions.selection_account(current, cfg, directory)
        return {'annual': {str(year): account['annual'][str(year)] for year in cfg['selection_years']}}
    components = state['components']
    years = list(map(str, cfg['selection_years']))
    if directory is not None and line in components:
        cache = local_cache(directory, cfg, line, components[line])
        if cache:
            result = deepcopy(cache['reference'])
            result['selection']['behaviour_within'] = sum(funnel.behaviour_gap(
                cache['behaviour_stats'][year], cfg['behaviour_card'][year],
                cfg['hard_lines']['behaviour_tolerance'])['within'] for year in years)
            return result
    if line == 'selection':
        old = D.read(D.FLOW/'state.json')['components']
        if any(components[name]['version'] != old[name]['version'] for name in ('selection', 'regime')):
            raise ValueError('selection cache has no compatible score')
        frozen(cfg, 'selection', components['selection']['version'])
        result = F.selection_score()
        return {'annual': {year: result['annual'][year] for year in years}}
    if line == 'trading':
        return trading_reference(state, cfg)
    measured = frozen(cfg, 'merge', components['merge']['version'])['funnel.json']
    end = max(years)+'-12-31'
    rows = [row for row in measured['per_leg'] if row['year'] in years and row['coverage']['peak_eve'] <= end]
    weights = [row['coverage']['peak_weight'] for row in rows if row['coverage']['peak_held'] is True]
    import numpy as np
    return {'annual': {year: {
                'peak_held': sum(row['year'] == year and row['coverage']['peak_held'] is True for row in rows),
                'return': measured['annual'][year]['account']['return']} for year in years},
            'selection': {'behaviour_within': sum(funnel.behaviour_gap(
                measured['annual'][year]['account'], cfg['behaviour_card'][year],
                cfg['hard_lines']['behaviour_tolerance'])['within'] for year in years),
                          'peak_weight_median': float(np.median(weights)) if weights else None},
            'uses_bar_turnover_selection': False}
