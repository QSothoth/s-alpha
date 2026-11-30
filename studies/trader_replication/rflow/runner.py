"""Run a preregistered evaluator one candidate and one phase at a time."""
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from . import events, machine, planlint, profile, rounds, scoring
from .adopt import ROOT
from ..contract import holdout as holdout_ledger


def holdout_ledger_for(directory, cfg):
    """The trader's ledger, studies/<trader>/notes/HOLDOUT_LEDGER.jsonl, for a flow inside the repository; a flow
    elsewhere (a test's temporary directory) keeps its own ledger next to its events."""
    directory = Path(directory).resolve()
    study = cfg.get('study') or directory.parent.name
    inside = (ROOT/'studies'/study).resolve() in directory.parents
    path = holdout_ledger.path_for(study) if inside else directory/'HOLDOUT_LEDGER.jsonl'
    return holdout_ledger.Ledger(study, path)


def open_holdout(directory, cfg, round_id):
    """Register the holdout year in the trader's ledger before any holdout worker runs; refuses dates already
    looked at by any earlier round or tool (docs/TRADER_PROTOCOL_CN.md section 8)."""
    if not cfg.get('holdout', {}).get('year'):
        raise ValueError('profile must declare holdout.year before a holdout can be opened')
    year = str(cfg['holdout']['year'])
    tags = ','.join(item.get('release_tag') or item.get('name', '?')
                    for item in cfg.get('datasets', {}).get('items', [])) or 'unknown'
    ledger = holdout_ledger_for(directory, cfg)
    ledger.open_final(f'{year}-01-01', f'{year}-12-31', f'rflow:{round_id}', tags)


def run_timing_tests(directory, current, plan, cfg):
    work = directory/'rounds'/current['id']/'work'
    work.mkdir(parents=True, exist_ok=True)
    tag = next(item['name'] for item in cfg['datasets']['items'] if item['name'].startswith('trader-data-'))
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               TRADER_DATA_MODE='frozen', TRADER_DATA_TAG=tag, PYTHONUTF8='1',
               PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(work.resolve()))
    lock_path = Path('/tmp/trader-replication-rflow.lock')
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('another replication calculation is running') from exc
        for name in plan['timing_tests']:
            if shutil.disk_usage(ROOT).free < 800*1024*1024:
                raise OSError('less than 800 MiB disk space remains')
            subprocess.run(['free', '-m'], check=True)
            cmd = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
                   sys.executable, '-m', 'studies.trader_replication.rflow.timing', str(directory.resolve()),
                   name, str(work.resolve())]
            subprocess.run(cmd, cwd=ROOT, env=env, check=True)


def g1_passed(g1):
    from studies.trader_replication import gate

    try:
        lookahead = g1['lookahead']
        return (all(g1[k]['ok'] is True for k in ('data', 'lookahead', 'fills', 'win_rate'))
                and g1['win_rate']['status'] == 'checked'
                and 0 <= g1['win_rate']['win'] <= gate.MAX_WIN and g1['win_rate']['trades'] >= gate.MIN_TRADES
                and g1['fills']['executions'] > 0 and g1['fills']['n_bad'] == 0
                and all(lookahead[part]['ok'] is True and
                        {row['cut'] for row in lookahead[part]['cuts'] if row['ok'] is True} == set(gate.CUTS)
                        for part in ('upstream', 'downstream')))
    except (KeyError, TypeError, ValueError):
        return False


def choose(plan, candidates, cfg, require_g1=True, proofs=None):
    from studies.trader_replication import pipeline

    line = 'merge' if plan['line'] == 'joint' else plan['line']
    rule = 'max_primary_then_first' if line == 'regime' else 'max_score_then_first'
    if plan.get('selection_rule') != rule:
        raise ValueError('plan must preregister selection_rule='+rule)
    eligible = []
    for name, item in candidates.items():
        g1 = (proofs.get(name, {}).get('passed') if proofs is not None else
              g1_passed(item.get('g1', {})) if require_g1 else None)
        decision = (pipeline.freeze_switch(item['stability'], item['split'], cfg) if line == 'regime' else
                    scoring.accept_by_score(item['record'], item['reference'], cfg, g1=g1))
        item['decision'] = decision
        accepted = decision['status'] in ('accepted', 'eligible', 'frozen')
        if accepted and name not in plan.get('diagnostic_candidates', []) and (not require_g1 or g1 is True):
            if line == 'regime':
                score = item['stability']['minimum']
            else:
                score = decision['candidate']['score']
            eligible.append((score, name))
    return max(eligible, key=lambda pair: pair[0])[1] if eligible else None


def guarded_choose(plan, candidates, cfg, *, directory, work, index, require_g1=True, proofs=None):
    years = set(map(str, cfg['selection_years']))
    settings = {key: deepcopy(cfg[key]) for key in ('user', 'accept', 'reference_accounts', 'selection_years')
                if key in cfg}
    cards = cfg['behaviour_card']
    settings['behaviour_card'] = {key: value for key, value in cards.items() if key in years}
    if 'by_state' in cards:
        settings['behaviour_card']['by_state'] = {key: value for key, value in cards['by_state'].items() if key in years}
    settings['datasets'] = {'items': []}
    selection = {}
    for name, row in candidates.items():
        if plan['line'] == 'regime':
            item = {'stability': {key: row['stability'].get(key) for key in ('minimum', 'lookahead_ok')},
                    'split': {account: {year: value for year, value in rows.items() if year in years}
                              for account, rows in row['split'].items()}}
        else:
            item = {key: {'annual': {year: value for year, value in row[key].get('annual', {}).items()
                                     if year in years}} for key in ('record', 'reference')}
            if 'credibility' in row['record']:
                item['record']['credibility'] = row['record']['credibility']
        if 'g1' in row:
            item['g1'] = row['g1']
        selection[name] = item
    request = work/f'choice-{index}.json'
    response = work/f'choice-{index}-result.json'
    profile.write(request, {'plan': {'line': plan['line'], 'selection_rule': plan['selection_rule'],
                                     'diagnostic_candidates': plan.get('diagnostic_candidates', [])},
                            'candidates': selection, 'cfg': settings,
                            'require_g1': require_g1, 'proofs': proofs}, compact=True)
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(work.resolve()))
    subprocess.run(['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
                    sys.executable, '-m', 'studies.trader_replication.rflow.choice',
                    str(directory.resolve()), str(request.resolve()), str(response.resolve())],
                   cwd=ROOT, env=env, check=True)
    chosen = profile.read(response)
    for name, decision in chosen['decisions'].items():
        candidates[name]['decision'] = decision
    return chosen['selected']


def independent_g1(directory, current, plan, candidate, cfg):
    destination = directory/'rounds'/current['id']/'g1'/candidate
    destination.mkdir(parents=True, exist_ok=False)
    scratch_root = directory/'tmp'/'g1'/current['id']/candidate
    scratch_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix='run-', dir=scratch_root))
    try:
        return _independent_g1(directory, current, plan, candidate, cfg, destination, scratch)
    except Exception:
        print(f'独立 G1 失败，临时文件保留于：{scratch}', flush=True)
        raise


def _independent_g1(directory, current, plan, candidate, cfg, destination, scratch):
    state_now, active = rounds.active(directory)
    rounds.guard(directory, active, cfg)
    if active['id'] != current['id'] or json.loads(rounds.plan_bytes(directory, active)) != plan:
        raise ValueError('G1 round or plan changed')
    profile.write(scratch/'manifest.json', {'round': active['id'], 'plan': plan, 'candidate': candidate,
                  'input_path': active.get('input_path'),
                  'selection_version': state_now['components']['selection']['version']}, compact=True)
    steps = profile.adapter(directory).g1_steps(directory, candidate, scratch, plan)
    tag = next(item['name'] for item in cfg['datasets']['items'] if item['name'].startswith('trader-data-'))
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               TRADER_DATA_MODE='frozen', TRADER_DATA_TAG=tag, PYTHONUTF8='1',
               PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(scratch.resolve()))
    inputs = rounds.input_path(directory, active)
    subprocess.run(['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
                    sys.executable, '-m', 'studies.martin_luk.rflow_g1_support', 'stage',
                    str(directory.resolve()), str(inputs.resolve()), str(scratch.resolve())],
                   cwd=ROOT, env=env, check=True)
    for index, step in enumerate(steps, 1):
        if shutil.disk_usage(ROOT).free < 800*1024*1024:
            raise OSError('less than 800 MiB disk space remains')
        subprocess.run(['free', '-m'], check=True)
        print(f'独立 G1 {candidate}：{index}/{len(steps)}', flush=True)
        command = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
                   sys.executable, '-m', *step]
        with (scratch/f'step-{index}.log').open('x', encoding='utf-8') as stream:
            subprocess.run(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)
    checks = profile.read(scratch/'g1.json')['candidate']
    passed = g1_passed(checks)
    for name in ('manifest.json', 'g1.json', 'data-check.json', 'selection-comparison.json'):
        source = scratch/name
        if source.is_file():
            shutil.copyfile(source, destination/name)
    for source in scratch.rglob('checks.json'):
        target = destination/source.relative_to(scratch)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    path = destination/'g1.json'
    proof = {'sha256': rounds.digest(path), 'passed': passed}
    if passed:
        shutil.rmtree(scratch)
    else:
        print(f'独立 G1 未通过，临时文件保留于：{scratch}', flush=True)
    return proof


def expanded_plan(plan, controls, state_now, current, comparison, work):
    expanded = deepcopy(plan)
    expanded['candidates'].update({name: row['candidate'] for name, row in controls.items()})
    if not plan.get('worker'):
        numbers = [int(row['version'][1:]) for row in state_now['versions']
                   if row['version'].startswith('v') and row['version'][1:].isdigit()]
        expanded['_rflow'] = {'round': current['id'], 'version': f'v{max(numbers, default=-1)+1}',
                              'components': {key: row['version'] for key, row in state_now['components'].items()},
                              'reference': comparison, 'work': str(work.resolve()),
                              'inputs': str(rounds.input_path(work.parents[2], current).resolve())}
    return expanded


def baseline_ablation(directory, plan, control, comparison):
    """Only the registered Martin evaluator defines an empty overlay as baseline."""
    return (not plan.get('worker') and not control['candidate'] and comparison is not None
            and profile.adapter(directory).__name__ == 'studies.martin_luk.rflow_adapter')


def run_worker(directory, current, plan, cfg, candidate, phase):
    if phase == 'holdout' and plan.get('selection_only'):
        raise ValueError('selection-only plan forbids a holdout worker')
    work = directory/'rounds'/current['id']/'work'
    work.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(ROOT).free < 800*1024*1024:
        raise OSError('less than 800 MiB disk space remains')
    subprocess.run(['free', '-m'], check=True)
    output = work/f'{phase}-{candidate}.json'
    if output.exists():
        raise ValueError('worker output already exists; refusing to overwrite it')
    worker_path = (ROOT/current.get('worker_path', plan.get('worker', ''))).resolve()
    tag = next(item['name'] for item in cfg['datasets']['items'] if item['name'].startswith('trader-data-'))
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               TRADER_DATA_MODE='frozen', TRADER_DATA_TAG=tag, PYTHONUTF8='1',
               PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(work.resolve()))
    cmd = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=850M', '-q',
           sys.executable, '-m', 'studies.trader_replication.rflow.worker', str(directory.resolve()),
           str(worker_path), str((directory/current['plan_path']).resolve()), candidate, phase, str(output.resolve())]
    subprocess.run(cmd, cwd=ROOT, env=env, check=True)
    return profile.read(output)


def run(directory):
    from studies.trader_replication import pipeline

    directory = Path(directory)
    state_now, current = rounds.active(directory)
    cfg = profile.load(directory)
    rounds.guard(directory, current, cfg)
    plan = json.loads(rounds.plan_bytes(directory, current))
    if current['step'] != 'PREREGISTERED':
        raise ValueError('run requires a preregistered round')
    worker_name = current.get('worker_path', plan.get('worker'))
    if not worker_name or not current.get('worker_sha256'):
        raise ValueError('no reviewed evaluator was registered')
    worker = planlint._paths(ROOT, [worker_name])[0]
    if rounds.digest(worker) != current['worker_sha256']:
        raise ValueError('evaluator changed after preregistration')
    line = 'merge' if current['line'] == 'joint' else current['line']
    rule = 'max_primary_then_first' if line == 'regime' else 'max_score_then_first'
    if plan.get('selection_rule') != rule:
        raise ValueError('selection rule was not preregistered')
    lock_path = Path('/tmp/trader-replication-rflow.lock')
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('another replication calculation is running') from exc
        if shutil.disk_usage(ROOT).free < 800*1024*1024:
            raise OSError('less than 800 MiB disk space remains')
        subprocess.run(['free', '-m'], check=True)
        line = 'merge' if current['line'] == 'joint' else current['line']
        comparison = rounds.reference(directory, state_now, cfg, line)
        controls = planlint.ablations(plan)
        work = directory/'rounds'/current['id']/'work'
        work.mkdir(parents=True, exist_ok=True)
        adapter = profile.adapter(directory) if not plan.get('worker') else None
        if adapter is not None and hasattr(adapter, 'selection_cache'):
            inputs = adapter.selection_cache(state_now, cfg, directory)
            current = dict(current, input_path=str(inputs.relative_to(directory.resolve())))
        evaluated_plan = expanded_plan(plan, controls, state_now, current, comparison, work)
        if '_rflow' in evaluated_plan:
            inputs = Path(evaluated_plan['_rflow']['inputs'])
            if 'input_path' not in current:
                inputs.mkdir(parents=True, exist_ok=True)
                adapter.prepare(state_now, cfg, inputs, 'selection')
        expanded_path = work/'plan-expanded.json'
        with expanded_path.open('x', encoding='utf-8') as stream:
            json.dump(evaluated_plan, stream, ensure_ascii=False, allow_nan=False)
            stream.write('\n')
        evaluated_current = dict(current, plan_path=str(expanded_path.relative_to(directory)))
        started = {'round': current['id'], 'plan_sha256': current['plan_sha256']}
        if '_rflow' in evaluated_plan:
            started['input_sha256'] = rounds.input_fingerprints(inputs)
            if 'input_path' in current:
                started['input_path'] = current['input_path']
        events.append(directory, [{'type': 'run_started', 'data': started}])
        candidates = {name: run_worker(directory, evaluated_current, evaluated_plan, cfg, name, 'selection')
                      for name in plan['candidates']}
        ablations = {}
        evaluated = {name: (plan['candidates'][name], item) for name, item in candidates.items()}
        for name, control in controls.items():
            equivalent = baseline_ablation(directory, plan, control, comparison)
            reused = next((source for source, (change, _) in evaluated.items()
                           if change == control['candidate']), None)
            if equivalent:
                item = {'record': comparison, 'reference': comparison}
            elif reused is not None:
                item = deepcopy(evaluated[reused][1])
                profile.write(work/f'selection-{name}.json', item, compact=True)
            else:
                item = run_worker(directory, evaluated_current, evaluated_plan, cfg, name, 'selection')
                evaluated[name] = (control['candidate'], item)
            if comparison is not None and item.get('reference') != comparison:
                raise ValueError('ablation comparison differs from the frozen reference')
            ablations[name] = {'parent': control['parent'], 'without': control['without'],
                               'result': item, 'decision': scoring.accept_by_score(item['record'],
                                                                                   item['reference'], cfg)}
            if equivalent:
                ablations[name]['equivalent_to_reference'] = True
            elif reused is not None:
                ablations[name]['reused_from'] = reused
        if comparison is not None:
            for item in candidates.values():
                if item.get('reference') != comparison:
                    raise ValueError('evaluator comparison differs from the frozen reference')
        evidence = {}
        if plan.get('g1_all'):
            for name in candidates:
                evidence[name] = independent_g1(directory, current, plan, name, cfg)
        choice_index = 0
        while True:
            remaining = {name: item for name, item in candidates.items()
                         if name not in evidence or evidence[name]['passed']}
            choice_index += 1
            selected = guarded_choose(plan, remaining, cfg, directory=directory, work=work,
                                      index=choice_index, require_g1=False)
            if selected is None or selected in evidence:
                break
            evidence[selected] = independent_g1(directory, current, plan, selected, cfg)
        guarded_choose(plan, candidates, cfg, directory=directory, work=work,
                       index=choice_index+1, require_g1=True, proofs=evidence)
        holdout = None
        if selected is not None and current['kind'] == 'strategy' and not plan.get('selection_only'):
            open_holdout(directory, cfg, current['id'])
            events.append(directory, [{'type': 'holdout_used', 'data': {'round': current['id']}}])
            if '_rflow' in evaluated_plan:
                holdout_inputs = directory/'rounds'/current['id']/'holdout-inputs'
                holdout_inputs.mkdir(parents=True, exist_ok=False)
                adapter.prepare(state_now, cfg, holdout_inputs, 'holdout')
                holdout_plan = deepcopy(evaluated_plan)
                holdout_plan['_rflow']['inputs'] = str(holdout_inputs.resolve())
                holdout_path = work/'plan-holdout.json'
                profile.write(holdout_path, holdout_plan, compact=True)
                evaluated_current = dict(evaluated_current, plan_path=str(holdout_path.relative_to(directory)))
            holdout = run_worker(directory, evaluated_current, evaluated_plan, cfg, selected, 'holdout')
        result = {'selected': selected, 'candidates': candidates, 'ablations': ablations,
                  'holdout': holdout, 'g1': evidence}
        path = directory/'rounds'/current['id']/'result.json'
        with path.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False, allow_nan=False)
            stream.write('\n')
        finished = {'round': current['id'], 'g1_sha256': {name: proof['sha256'] for name, proof in evidence.items()}}
        if '_rflow' in evaluated_plan:
            finished['input_sha256'] = rounds.input_fingerprints(inputs)
            if holdout is not None:
                finished['holdout_input_sha256'] = rounds.input_fingerprints(holdout_inputs)
        events.append(directory, [{'type': 'run_finished', 'data': finished}])
    return {'selected': selected, 'result': str(path)}
