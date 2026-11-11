"""Round commands; events carry every state transition."""
import hashlib
import json
import math
from pathlib import Path
import re

from . import events, machine, planlint, profile, versions
from .adopt import ROOT


def state(directory):
    return machine.replay(events.read(Path(directory)/'events.jsonl'))


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fingerprint(directory, cfg, root=ROOT):
    directory, root = Path(directory), Path(root)
    manifest = profile.read(directory/'profile.json')
    paths = [directory/'profile.json', directory/'datasets.lock.json',
             *(directory/name for name in manifest['behaviour_card_files'].values()),
             root/'skills/trader-replication/references/RULES_CORE_CN.md',
             root/'studies/martin_luk/notes/RULES_CN.md', root/cfg['legs']['path'],
             *(root/'studies/trader_replication'/name for name in ('pipeline.py', 'funnel.py', 'mainleg.py'))]
    h = hashlib.sha256()
    for path in sorted(paths, key=str):
        h.update(str(path.relative_to(root)).encode())
        h.update(digest(path).encode())
    return h.hexdigest()


def active(directory):
    current = state(directory)
    rid = current['active_round']
    if not rid:
        raise ValueError('no active round')
    return current, current['rounds'][rid]


def guard(directory, current, cfg):
    if fingerprint(directory, cfg) != current['fingerprint']:
        raise ValueError('profile, data lock, or pinned rules changed during the round')
    for name, expected in current.get('code_sha256', {}).items():
        if digest(ROOT/name) != expected:
            raise ValueError('preregistered evaluator code changed: '+name)


def plan_bytes(directory, current):
    path = Path(directory)/current['plan_path']
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != current['plan_sha256']:
        raise ValueError('plan changed after registration')
    if current.get('why_sha256') and digest(path.parent/'WHY_CN.md') != current['why_sha256']:
        raise ValueError('design rationale changed after registration')
    return data


def reference(directory, state_now, cfg, line):
    """Build the comparison from the pinned current cache, never from candidate output."""
    from studies.martin_luk.workflow import frozen_cache

    old = ROOT/'studies/martin_luk/workflow'
    legacy_config = profile.read(old/'config.json')
    legacy_config.pop('components', None)
    if legacy_config != cfg:
        raise ValueError('legacy evaluator cannot yet use a changed profile')
    legacy_state = profile.read(old/'state.json')
    if line == 'regime':
        return None
    component = state_now['components'][line]
    if 'accept_reference' in component:
        return component['accept_reference']
    required = {'selection': ('selection', 'regime'), 'trading': ('trading', 'selection', 'regime'),
                'conversion': ('merge',), 'merge': ('merge',)}[line]
    if any(state_now['components'][name]['version'] != legacy_state['components'][name]['version'] for name in required):
        raise ValueError('new frozen component lacks its acceptance reference')
    if line == 'selection':
        result = frozen_cache.selection_score()
        return {'annual': {str(year): result['annual'][str(year)] for year in cfg['selection_years']}}
    if line == 'trading':
        return frozen_cache.bench_score()['training']
    import numpy as np
    frozen = state_now['components']['merge']['version']
    measured = frozen_cache.load('merge', frozen)['funnel.json']
    rows = measured['per_leg']
    weights = [row['coverage']['peak_weight'] for row in rows if row['coverage']['peak_held'] is True]
    return {'annual': {str(year): {
                'peak_held': sum(row['year'] == str(year) and row['coverage']['peak_held'] is True for row in rows),
                'return': measured['annual'][str(year)]['account']['return']} for year in cfg['selection_years']},
            'selection': {'behaviour_within': sum(measured['annual'][str(year)]['behaviour_gap']['within']
                                                   for year in cfg['selection_years']),
                          'peak_weight_median': float(np.median(weights)) if weights else None},
            'uses_bar_turnover_selection': False}


def open_round(directory, line, scope='common', kind='strategy'):
    from studies.trader_replication import datasets
    from studies.trader_replication import profile as profile_check

    directory = Path(directory)
    cfg = profile.load(directory)
    current = state(directory)
    if line not in (*planlint.SECTIONS, 'joint') or kind not in ('strategy', 'patch', 'bootstrap'):
        raise ValueError('invalid line or round kind')
    if kind == 'strategy' and machine.pending_merge(current) and line != 'joint':
        raise ValueError('accepted components require a merge round first')
    numbers = [int(m.group(1)) for name in current['rounds'] if (m := re.fullmatch(r'R(\d+)', name))]
    rid = f'R{max(numbers, default=0)+1:03d}'
    payload = {'id': rid, 'line': line, 'scope': scope, 'kind': kind,
               'review_limit': cfg['checkpoint']['review_failures'], 'fingerprint': fingerprint(directory, cfg)}
    machine.transition(current, {'type': 'round_opened', 'data': payload})
    _, errors = profile_check.inspect(cfg)
    if errors:
        raise ValueError('profile check failed: '+str(errors[:5]))
    checked = datasets.check(cfg)
    if not checked['can_start_round']:
        raise ValueError('dataset check failed: '+str(checked['errors'][:5]))
    events.append(directory, [{'type': 'round_opened', 'data': payload}])
    (directory/'rounds'/rid).mkdir(parents=True, exist_ok=True)
    return rid


def plan(directory, source, why_source):
    directory = Path(directory)
    state_now, current = active(directory)
    if current['step'] != 'OPENED':
        raise ValueError('plan can only be registered before review')
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    data, why = Path(source).read_bytes(), Path(why_source).read_text(encoding='utf-8')
    candidate = json.loads(data)
    if any(candidate.get(k) != current[k] for k in ('line', 'scope', 'kind')):
        raise ValueError('plan line, scope, and kind must match the open round')
    result = planlint.validate(candidate, why, state_now, cfg)
    target = directory/'rounds'/current['id']
    target.mkdir(parents=True, exist_ok=True)
    (target/'plan.json').write_bytes(data)
    (target/'WHY_CN.md').write_text(why, encoding='utf-8')
    payload = {'round': current['id'], 'plan_path': str((target/'plan.json').relative_to(directory)),
               'plan_sha256': hashlib.sha256(data).hexdigest(), 'why_sha256': digest(target/'WHY_CN.md')}
    events.append(directory, [{'type': 'plan_registered', 'data': payload}])
    return result


def abort_data(directory, current, reason):
    if not reason:
        raise ValueError('abort requires a reason')
    mechanism = ''
    if current.get('plan_path'):
        try:
            mechanism = ', '.join(json.loads(plan_bytes(directory, current))['mechanism'])
        except (OSError, ValueError, KeyError, TypeError):
            mechanism = '计划凭据不可用'
    return {'round': current['id'], 'reason': reason,
            'history': {'id': current['id'], 'line': current['line'], 'scope': current['scope'],
                        'verdict': 'aborted', 'mechanism': mechanism, 'reason': reason}}


def abort(directory, reason):
    _, current = active(directory)
    return events.append(directory, [{'type': 'aborted', 'data': abort_data(directory, current, reason)}])


def review(directory, passed, reason=None):
    from studies.trader_replication import pipeline

    directory = Path(directory)
    _, current = active(directory)
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    plan_bytes(directory, current)
    if not passed and not reason:
        raise ValueError('a rejected review requires a reason')
    event = {'type': 'review_passed' if passed else 'review_rejected',
             'data': {'round': current['id'], 'reason': reason}}
    batch = [event]
    if not passed:
        latest = {'review_failures': current['reviews']+1, 'rounds_in_run': 0}
        outcome = pipeline.checkpoint([], latest, cfg)
        if any(row['rule'] == 'review_failures' for row in outcome['reasons']):
            batch += [{'type': 'aborted', 'data': abort_data(directory, current, 'review_rejected')},
                      {'type': 'checkpoint', 'data': {'reasons': outcome['reasons']}}]
    return events.append(directory, batch)


def prereg(directory):
    from studies.trader_replication import datasets

    directory = Path(directory)
    _, current = active(directory)
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    plan = json.loads(plan_bytes(directory, current))
    names = list(plan.get('code_paths') or [])
    if plan.get('worker'):
        names.append(plan['worker'])
    names.extend(plan.get('timing_tests') or [])
    code = planlint._paths(ROOT, names)
    for path in code:
        if 'load_hourly' in path.read_text(encoding='utf-8'):
            raise ValueError('hourly data is not allowed')
    scan = datasets.scan(cfg, files=[str(path.relative_to(ROOT)) for path in code])
    if not scan['ok']:
        raise ValueError('dataset scan failed: '+str(scan['violations']))
    if plan['needs_code']:
        from . import runner
        runner.run_timing_tests(directory, current, plan, cfg)
    hashes = {str(path.relative_to(ROOT)): digest(path) for path in code}
    payload = {'round': current['id'], 'plan_sha256': current['plan_sha256'], 'code_sha256': hashes}
    if plan.get('worker'):
        payload['worker_sha256'] = hashes[str((ROOT/plan['worker']).resolve().relative_to(ROOT))]
    return events.append(directory, [{'type': 'preregistered', 'data': payload}])


def verify(directory):
    from studies.trader_replication import pipeline
    from . import runner

    directory = Path(directory)
    state_now, current = active(directory)
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    plan = json.loads(plan_bytes(directory, current))
    result_path = directory/'rounds'/current['id']/'result.json'
    result = profile.read(result_path)
    selected = result.get('selected')
    if set(result['candidates']) != set(plan['candidates']):
        raise ValueError('result does not contain exactly the registered candidates')
    line = 'merge' if current['line'] == 'joint' else current['line']
    comparison = reference(directory, state_now, cfg, line)
    work = result_path.parent/'work'
    controls = planlint.ablations(plan)
    expanded = json.loads(json.dumps(plan))
    expanded['candidates'].update({name: row['candidate'] for name, row in controls.items()})
    if profile.read(work/'plan-expanded.json') != expanded:
        raise ValueError('generated ablation plan differs from the preregistered plan')
    if set(result.get('ablations', {})) != set(controls):
        raise ValueError('result does not contain the generated ablations')
    for name, control in controls.items():
        item = result['ablations'][name]
        if item['parent'] != control['parent'] or item['without'] != control['without']:
            raise ValueError('ablation no longer matches its parent candidate')
        if item['result'] != profile.read(work/f'selection-{name}.json'):
            raise ValueError('ablation result differs from the worker output')
        if comparison is not None and item['result'].get('reference') != comparison:
            raise ValueError('ablation comparison differs from the frozen reference')
        if item['decision'] != pipeline.accept('merge', item['result']['record'], item['result']['reference'], cfg):
            raise ValueError('ablation decision changed during verification')
    for name, item in result['candidates'].items():
        saved = profile.read(work/f'selection-{name}.json')
        if {k: v for k, v in item.items() if k != 'decision'} != saved:
            raise ValueError('candidate result differs from the worker output')
        if comparison is not None and item.get('reference') != comparison:
            raise ValueError('candidate comparison differs from the frozen reference')
    recalculated = runner.choose(plan, json.loads(json.dumps(result['candidates'])), cfg,
                                 machine.fidelity_approved(state_now, cfg))
    if recalculated != selected:
        raise ValueError('selected candidate differs from the preregistered selection rule')
    if selected is not None:
        item = result['candidates'][selected]
        decision = (pipeline.freeze_switch(item['stability'], item['split'], cfg) if line == 'regime' else
                    pipeline.accept(line, item['record'], item['reference'], cfg))
        if decision != item['decision']:
            raise ValueError('decision changed during verification')
        accepted = decision['status'] in ('accepted', 'frozen')
        if accepted and not runner.g1_passed(item.get('g1', {})):
            raise ValueError('accepted candidate has not passed G1')
        if decision.get('mode') == 'fidelity' and not machine.fidelity_approved(state_now, cfg):
            raise ValueError('fidelity acceptance requires explicit user approval')
        if accepted and not item.get('components'):
            raise ValueError('accepted candidate lacks frozen components')
        if accepted and current['line'] == 'joint' and not item.get('version_entry'):
            raise ValueError('accepted merge lacks a version scorecard')
        if current['kind'] == 'strategy':
            if not current['holdout_used'] or result.get('holdout') != profile.read(work/f'holdout-{selected}.json'):
                raise ValueError('holdout evidence is missing or differs from the worker output')
    elif result.get('holdout') is not None or current['holdout_used']:
        raise ValueError('holdout was run without an eligible selection')
    return events.append(directory, [{'type': 'verified', 'data': {
        'round': current['id'], 'result_sha256': digest(result_path)}}])


def record(directory):
    from studies.trader_replication import pipeline
    from . import runner

    directory = Path(directory)
    state_now, current = active(directory)
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    plan_bytes(directory, current)
    result_path = directory/'rounds'/current['id']/'result.json'
    if digest(result_path) != current.get('result_sha256'):
        raise ValueError('result changed after verification')
    result = profile.read(result_path)
    selected = result.get('selected')
    item = result['candidates'].get(selected) if selected is not None else None
    if item:
        line = 'merge' if current['line'] == 'joint' else current['line']
        decision = (pipeline.freeze_switch(item['stability'], item['split'], cfg) if line == 'regime' else
                    pipeline.accept(line, item['record'], item['reference'], cfg))
        if decision != item['decision']:
            raise ValueError('decision changed after verification')
        if decision.get('mode') == 'fidelity' and not machine.fidelity_approved(state_now, cfg):
            raise ValueError('fidelity acceptance requires explicit user approval')
        if decision['status'] in ('accepted', 'frozen') and not runner.g1_passed(item.get('g1', {})):
            raise ValueError('accepted candidate has not passed G1')
    accepted = bool(item and item['decision']['status'] in ('accepted', 'frozen'))
    verdict = 'accepted' if accepted else 'branch'
    history = {'id': current['id'], 'line': current['line'], 'status': verdict, 'progress': accepted,
               'cell': str(current['line'])+':'+str(current['scope']),
               'holdout_return': (result.get('holdout') or {}).get('return'),
               'review_failures': current['reviews']}
    payload = {'round': current['id'], 'history': {**history,
               'mechanism': ', '.join(json.loads(plan_bytes(directory, current))['mechanism']),
               'verdict': verdict, 'selected': selected}}
    if accepted:
        payload['components'] = json.loads(json.dumps(item['components']))
        for component_line, component in payload['components'].items():
            if component_line == 'regime':
                continue
            if current['line'] != 'joint' or component_line == 'merge':
                component['accept_reference'] = item['record']
            else:
                reference_by_line = item.get('line_references', {})
                if component_line not in reference_by_line:
                    raise ValueError('joint result lacks a changed line acceptance reference')
                component['accept_reference'] = reference_by_line[component_line]
        bar = next((v['components'] for v in state_now['versions'] if v['version'] == 'v0'), {})
        if any(component.get('version') == bar.get(line) for line, component in payload['components'].items()
               if line in ('selection', 'trading', 'conversion') and line in bar):
            raise ValueError('reference components cannot become a frozen line')
        if current['line'] == 'joint':
            payload['version'] = item['version_entry']
            numbers = [int(v['version'][1:]) for v in state_now['versions']
                       if v['version'].startswith('v') and v['version'][1:].isdigit()]
            if payload['version']['version'] != f'v{max(numbers, default=-1)+1}':
                raise ValueError('new merge version is not the next version number')
            scorecard = payload['version']['scorecard']
            for leverage in ('L1', 'L2', 'L2.8'):
                for year in (*map(str, cfg['selection_years']), str(cfg['holdout']['year'])):
                    row = scorecard[leverage][year]
                    if any(not isinstance(row[key], (int, float)) or not math.isfinite(row[key])
                           for key in ('return', 'max_gross', 'peak_held', 'segments')):
                        raise ValueError('version scorecard contains missing or non-finite values')
            acceptance = cfg['capital']['acceptance_profile']
            if any(scorecard[acceptance][str(year)]['return'] != item['record']['annual'][str(year)]['return']
                   for year in cfg['selection_years']):
                raise ValueError('version annual return differs from the accepted candidate')
            if any(payload['version']['components'].get(line) == bar.get(line)
                   for line in ('selection', 'trading', 'conversion') if line in bar):
                raise ValueError('reference components cannot become the base of a new version')
            payload['g1'] = {'version': payload['version']['version'], 'status': 'passed', 'checks': item['g1']}
        allowed = {'merge'} if current['line'] == 'joint' else {current['line']}
        if current['line'] == 'joint':
            plan = json.loads(plan_bytes(directory, current))
            sections = plan['candidates'][selected]
            allowed |= {line for line, names in planlint.SECTIONS.items() if set(sections) & names}
        if set(payload['components']) - allowed:
            raise ValueError('accepted candidate changes an undeclared component')
    updated = events.append(directory, [{'type': 'recorded', 'data': payload}])
    if 'version' in payload:
        profile.write(directory/'G1.json', {name: row['checks'] for name, row in updated['g1'].items()
                                           if isinstance(row, dict) and 'checks' in row}, compact=True)
    versions.render(updated, directory/'VERSIONS_CN.md')
    checkpoint(directory)
    return verdict


def checkpoint(directory):
    from studies.trader_replication import pipeline

    directory = Path(directory)
    current = state(directory)
    if current['active_round']:
        raise ValueError('checkpoint requires no active round')
    cfg = profile.load(directory)
    history = [dict(row, line='merge' if row['line'] == 'joint' else row['line'])
               for row in current.get('run_history', [])]
    latest = dict(history[-1], rounds_in_run=len(history)) if history else {'rounds_in_run': 0}
    outcome = pipeline.checkpoint(history, latest, cfg)
    pending = machine.pending_decisions(current)
    report = ['# 检查点', '', f"当前版本：{current['current_version']}。", '',
              f"停止条件：{json.dumps(outcome['reasons'], ensure_ascii=False)}。",
              '待用户决定：' + ('、'.join(row['item'] + ('（阻断）' if row['blocking'] else '（不阻断）')
                                      for row in pending) if pending else '无') + '。', '', '## 结论', '']
    (directory/'CHECKPOINT_CN.md').write_text('\n'.join(report), encoding='utf-8')
    if outcome['stop'] and current['lifecycle'] not in ('CHECKPOINT', 'SUCCESS'):
        events.append(directory, [{'type': 'checkpoint', 'data': {'reasons': outcome['reasons']}}])
    return outcome
