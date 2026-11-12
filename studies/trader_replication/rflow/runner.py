"""Run a preregistered evaluator one candidate and one phase at a time."""
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from . import events, machine, planlint, profile, rounds, scoring
from .adopt import ROOT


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
            cmd = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=900M', '-q',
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
        if accepted and (not require_g1 or g1 is True):
            if line == 'regime':
                score = item['stability']['minimum']
            else:
                score = decision['candidate']['score']
            eligible.append((score, name))
    return max(eligible, key=lambda pair: pair[0])[1] if eligible else None


def independent_g1(directory, current, plan, candidate, cfg):
    destination = directory/'rounds'/current['id']/'g1'/candidate
    destination.mkdir(parents=True, exist_ok=False)
    steps = profile.adapter(directory).g1_steps(directory, candidate, destination, plan)
    tag = next(item['name'] for item in cfg['datasets']['items'] if item['name'].startswith('trader-data-'))
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               TRADER_DATA_MODE='frozen', TRADER_DATA_TAG=tag, PYTHONUTF8='1',
               PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(destination.resolve()))
    for index, step in enumerate(steps, 1):
        if shutil.disk_usage(ROOT).free < 800*1024*1024:
            raise OSError('less than 800 MiB disk space remains')
        subprocess.run(['free', '-m'], check=True)
        print(f'独立 G1 {candidate}：{index}/{len(steps)}', flush=True)
        command = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=900M', '-q',
                   sys.executable, '-m', *step]
        with (destination/f'step-{index}.log').open('x', encoding='utf-8') as stream:
            subprocess.run(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)
    path = destination/'g1.json'
    checks = profile.read(path)['candidate']
    return {'sha256': rounds.digest(path), 'passed': g1_passed(checks)}


def expanded_plan(plan, controls, state_now, current, comparison, work):
    expanded = deepcopy(plan)
    expanded['candidates'].update({name: row['candidate'] for name, row in controls.items()})
    if not plan.get('worker'):
        numbers = [int(row['version'][1:]) for row in state_now['versions']
                   if row['version'].startswith('v') and row['version'][1:].isdigit()]
        expanded['_rflow'] = {'round': current['id'], 'version': f'v{max(numbers, default=-1)+1}',
                              'components': {key: row['version'] for key, row in state_now['components'].items()},
                              'reference': comparison, 'work': str(work.resolve()),
                              'inputs': str((work.parent/'inputs').resolve())}
    return expanded


def run_worker(directory, current, plan, cfg, candidate, phase):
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
    cmd = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=900M', '-q',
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
        evaluated_plan = expanded_plan(plan, controls, state_now, current, comparison, work)
        if '_rflow' in evaluated_plan:
            inputs = Path(evaluated_plan['_rflow']['inputs'])
            inputs.mkdir(parents=True, exist_ok=True)
            profile.adapter(directory).prepare(state_now, cfg, inputs, 'selection')
        expanded_path = work/'plan-expanded.json'
        with expanded_path.open('x', encoding='utf-8') as stream:
            json.dump(evaluated_plan, stream, ensure_ascii=False, allow_nan=False)
            stream.write('\n')
        evaluated_current = dict(current, plan_path=str(expanded_path.relative_to(directory)))
        started = {'round': current['id'], 'plan_sha256': current['plan_sha256']}
        if '_rflow' in evaluated_plan:
            started['input_sha256'] = rounds.input_fingerprints(inputs)
        events.append(directory, [{'type': 'run_started', 'data': started}])
        candidates = {name: run_worker(directory, evaluated_current, evaluated_plan, cfg, name, 'selection')
                      for name in plan['candidates']}
        ablations = {}
        for name, control in controls.items():
            item = run_worker(directory, evaluated_current, evaluated_plan, cfg, name, 'selection')
            if comparison is not None and item.get('reference') != comparison:
                raise ValueError('ablation comparison differs from the frozen reference')
            ablations[name] = {'parent': control['parent'], 'without': control['without'],
                               'result': item, 'decision': scoring.accept_by_score(item['record'],
                                                                                   item['reference'], cfg)}
        if comparison is not None:
            for item in candidates.values():
                if item.get('reference') != comparison:
                    raise ValueError('evaluator comparison differs from the frozen reference')
        evidence = {}
        if plan.get('g1_all'):
            for name in candidates:
                evidence[name] = independent_g1(directory, current, plan, name, cfg)
        while True:
            remaining = {name: item for name, item in candidates.items()
                         if name not in evidence or evidence[name]['passed']}
            selected = choose(plan, remaining, cfg, require_g1=False)
            if selected is None or selected in evidence:
                break
            evidence[selected] = independent_g1(directory, current, plan, selected, cfg)
        choose(plan, candidates, cfg, require_g1=True, proofs=evidence)
        holdout = None
        if selected is not None and current['kind'] == 'strategy':
            events.append(directory, [{'type': 'holdout_used', 'data': {'round': current['id']}}])
            if '_rflow' in evaluated_plan:
                profile.adapter(directory).prepare(state_now, cfg, inputs, 'holdout')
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
        events.append(directory, [{'type': 'run_finished', 'data': finished}])
    return {'selected': selected, 'result': str(path)}
