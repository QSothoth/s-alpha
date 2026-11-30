"""Round commands; events carry every state transition."""
import hashlib
import json
import math
from pathlib import Path
import re

from . import context, events, layers, machine, overview, planlint, profile, scoring, versions
from .adopt import ROOT


def state(directory):
    return machine.replay(events.read(Path(directory)/'events.jsonl'))


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def input_fingerprints(directory):
    directory = Path(directory)
    return {str(path.relative_to(directory)): digest(path) for path in sorted(directory.rglob('*')) if path.is_file()}


def input_path(directory, current):
    directory = Path(directory).resolve()
    name = current.get('input_path')
    if name is None:
        return directory/'rounds'/current['id']/'inputs'
    path = (directory/name).resolve()
    if not path.is_relative_to(directory/'cache'/'inputs'):
        raise ValueError('prepared input reference is outside the input cache')
    return path


def fingerprint(directory, cfg, root=ROOT):
    directory, root = Path(directory).resolve(), Path(root).resolve()
    manifest = profile.read(directory/'profile.json')
    adapter = profile.adapter(directory)
    paths = [directory/'profile.json', directory/'datasets.lock.json',
             *(directory/name for name in manifest['behaviour_card_files'].values()),
             root/'skills/trader-replication/references/RULES_CORE_CN.md',
             root/cfg['legs']['path'], Path(adapter.__file__), *adapter.fingerprint_paths(cfg),
             *(root/'studies/trader_replication'/name for name in ('pipeline.py', 'funnel.py', 'mainleg.py', 'gate.py')),
             *(root/'studies/trader_replication/rflow'/name for name in ('rounds.py', 'runner.py', 'worker.py', 'choice.py', 'g1_martin.py', 'versions.py', 'planlint.py', 'overview.py', 'layers.py', 'diagnostics.py'))]
    paths.extend([context.CHECKLIST, root/'studies/trader_replication/rflow/context.py'])
    stage_report = manifest.get('stage', {}).get('report')
    if stage_report:
        paths.append(directory/stage_report)
    stage_summary = manifest.get('stage', {}).get('distribution', {}).get('summary')
    if stage_summary:
        paths.append(directory/stage_summary)
    paths.append(root/'studies/trader_replication/rflow/scoring.py')
    if (directory/'score_evidence.json').exists():
        paths.append(directory/'score_evidence.json')
    if (directory/'selection_evidence.json').exists():
        paths.append(directory/'selection_evidence.json')
    if (directory/'matching-v4.json').exists():
        paths.append(directory/'matching-v4.json')
    if (directory/'selection_support/manifest.json').exists():
        paths.append(directory/'selection_support/manifest.json')
    entries = []
    for path in paths:
        path = path.resolve()
        label = 'flow/'+str(path.relative_to(directory)) if path.is_relative_to(directory) else str(path.relative_to(root))
        entries.append((label, path))
    h = hashlib.sha256()
    for label, path in sorted(entries):
        h.update(label.encode())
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
    if 'input_sha256' in current:
        inputs = input_path(directory, current)
        if input_fingerprints(inputs) != current['input_sha256']:
            raise ValueError('prepared frozen inputs changed during the round')
    if 'holdout_input_sha256' in current:
        inputs = Path(directory)/'rounds'/current['id']/'holdout-inputs'
        if input_fingerprints(inputs) != current['holdout_input_sha256']:
            raise ValueError('prepared holdout inputs changed during the round')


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
    return profile.adapter(directory).reference(state_now, cfg, line, directory=directory)


def checkpoint_config(cfg):
    """Use the current user floor while leaving historical pipeline rules untouched."""
    return {**cfg, 'hard_lines': {**cfg['hard_lines'], 'annual_return_min':
            cfg['user']['matching']['hard_lines']['annual_return']}} if 'user' in cfg else cfg


def current_layers(directory, current, cfg):
    return profile.adapter(directory).process_evidence(directory, current, cfg)['layers']


def open_round(directory, line, scope='common', kind='strategy'):
    from studies.trader_replication import datasets
    from studies.trader_replication import profile as profile_check

    directory = Path(directory)
    cfg = profile.load(directory)
    current = state(directory)
    overview.require_current(directory, current)
    context.validate_profile(directory, cfg, current)
    if line not in (*planlint.SECTIONS, 'joint') or kind not in ('strategy', 'patch', 'bootstrap'):
        raise ValueError('invalid line or round kind')
    if kind == 'strategy' and machine.pending_merge(current) and line != 'joint':
        raise ValueError('accepted components require a merge round first')
    numbers = [int(m.group(1)) for name in current['rounds'] if (m := re.fullmatch(r'R(\d+)', name))]
    rid = f'R{max(numbers, default=0)+1:03d}'
    payload = {'id': rid, 'line': line, 'scope': scope, 'kind': kind,
               'review_limit': cfg['checkpoint']['review_failures'], 'fingerprint': fingerprint(directory, cfg)}
    payload.update(layer_check_version=1, layer_baseline=current_layers(directory, current, cfg))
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
    overview.validate_plan(candidate, overview.require_current(directory, state_now), cfg.get('holdout', {}).get('year'))
    layer_fields = {}
    if current.get('layer_check_version') == 1:
        baseline = current_layers(directory, state_now, cfg)
        if baseline != current['layer_baseline']:
            raise ValueError('current timing layers changed since opening the round')
        layer_fields = layers.validate_targets(candidate, baseline)
    if not candidate.get('worker'):
        profile.adapter(directory).validate_plan(candidate, cfg)
    target = directory/'rounds'/current['id']
    target.mkdir(parents=True, exist_ok=True)
    (target/'plan.json').write_bytes(data)
    (target/'WHY_CN.md').write_text(why, encoding='utf-8')
    payload = {'round': current['id'], 'plan_path': str((target/'plan.json').relative_to(directory)),
               'plan_sha256': hashlib.sha256(data).hexdigest(), 'why_sha256': digest(target/'WHY_CN.md'),
               **layer_fields}
    if layer_fields:
        payload['layer_candidates'] = list(candidate['candidates'])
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
    state_now, current = active(directory)
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    plan = json.loads(plan_bytes(directory, current))
    if passed:
        why = (directory/current['plan_path']).parent/'WHY_CN.md'
        planlint.validate(plan, why.read_text(encoding='utf-8'), state_now, cfg)
        overview.validate_plan(plan, overview.require_current(directory, state_now), cfg.get('holdout', {}).get('year'))
        overview.validate_sources(plan, directory.parent/'notes/RULES_CN.md')
    if not passed and not reason:
        raise ValueError('a rejected review requires a reason')
    event = {'type': 'review_passed' if passed else 'review_rejected',
             'data': {'round': current['id'], 'reason': reason}}
    batch = [event]
    if not passed:
        latest = {'review_failures': current['reviews']+1, 'rounds_in_run': 0}
        outcome = pipeline.checkpoint([], latest, checkpoint_config(cfg))
        if any(row['rule'] == 'review_failures' for row in outcome['reasons']):
            batch += [{'type': 'aborted', 'data': abort_data(directory, current, 'review_rejected')},
                      {'type': 'checkpoint', 'data': {'reasons': outcome['reasons']}}]
    result = events.append(directory, batch)
    if any(event['type'] == 'checkpoint' for event in batch):
        checkpoint(directory)
    return result


def prereg(directory):
    from studies.trader_replication import datasets

    directory = Path(directory)
    _, current = active(directory)
    cfg = profile.load(directory)
    guard(directory, current, cfg)
    plan = json.loads(plan_bytes(directory, current))
    names = list(plan.get('code_paths') or [])
    worker = plan.get('worker') or profile.evaluator(directory)
    if worker:
        names.append(worker)
    names.extend(plan.get('timing_tests') or [])
    code = planlint._paths(ROOT, names)
    for path in code:
        if planlint.has_hourly_reference(path):
            raise ValueError('hourly data is not allowed')
    scan = datasets.scan(cfg, files=[str(path.relative_to(ROOT)) for path in code])
    if not scan['ok']:
        raise ValueError('dataset scan failed: '+str(scan['violations']))
    if plan['needs_code']:
        from . import runner
        runner.run_timing_tests(directory, current, plan, cfg)
    hashes = {str(path.relative_to(ROOT)): digest(path) for path in code}
    payload = {'round': current['id'], 'plan_sha256': current['plan_sha256'], 'code_sha256': hashes}
    if worker:
        payload['worker_path'] = worker
        payload['worker_sha256'] = hashes[str((ROOT/worker).resolve().relative_to(ROOT))]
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
    expanded = runner.expanded_plan(plan, controls, state_now, current, comparison, work)
    if profile.read(work/'plan-expanded.json') != expanded:
        raise ValueError('generated ablation plan differs from the preregistered plan')
    if set(result.get('ablations', {})) != set(controls):
        raise ValueError('result does not contain the generated ablations')
    for name, control in controls.items():
        item = result['ablations'][name]
        if item['parent'] != control['parent'] or item['without'] != control['without']:
            raise ValueError('ablation no longer matches its parent candidate')
        if item.get('equivalent_to_reference') is True:
            if (not runner.baseline_ablation(directory, plan, control, comparison) or
                    item['result'] != {'record': comparison, 'reference': comparison}):
                raise ValueError('ablation is not equivalent to the frozen reference')
        elif item['result'] != profile.read(work/f'selection-{name}.json'):
            raise ValueError('ablation result differs from the worker output')
        if 'reused_from' in item:
            source = item['reused_from']
            if (source not in expanded['candidates'] or
                    expanded['candidates'][source] != control['candidate'] or
                    item['result'] != profile.read(work/f'selection-{source}.json')):
                raise ValueError('reused ablation does not match its source configuration and output')
        if comparison is not None and item['result'].get('reference') != comparison:
            raise ValueError('ablation comparison differs from the frozen reference')
        if item['decision'] != scoring.accept_by_score(item['result']['record'], item['result']['reference'], cfg):
            raise ValueError('ablation decision changed during verification')
    for name, item in result['candidates'].items():
        saved = profile.read(work/f'selection-{name}.json')
        if {k: v for k, v in item.items() if k != 'decision'} != saved:
            raise ValueError('candidate result differs from the worker output')
        if comparison is not None and item.get('reference') != comparison:
            raise ValueError('candidate comparison differs from the frozen reference')
    proof = result.get('g1', {})
    if {name: row['sha256'] for name, row in proof.items()} != current.get('g1_sha256', {}):
        raise ValueError('independent G1 evidence differs from the journal')
    for name, row in proof.items():
        evidence_path = result_path.parent/'g1'/name/'g1.json'
        if digest(evidence_path) != row['sha256'] or runner.g1_passed(profile.read(evidence_path)['candidate']) != row['passed']:
            raise ValueError('independent G1 evidence changed or is invalid')
    eligible = {name: item for name, item in result['candidates'].items()
                if name not in proof or proof[name]['passed']}
    recalculated = runner.choose(plan, json.loads(json.dumps(eligible)), cfg, require_g1=False)
    if recalculated != selected:
        raise ValueError('selected candidate differs from the preregistered selection rule')
    rescored = json.loads(json.dumps(result['candidates']))
    runner.choose(plan, rescored, cfg, require_g1=True, proofs=proof)
    if any(rescored[name]['decision'] != item['decision'] for name, item in result['candidates'].items()):
        raise ValueError('candidate decision changed during verification')
    if selected is not None:
        item = result['candidates'][selected]
        decision = (pipeline.freeze_switch(item['stability'], item['split'], cfg) if line == 'regime' else
                    scoring.accept_by_score(item['record'], item['reference'], cfg,
                                            g1=proof.get(selected, {}).get('passed')))
        if decision != item['decision']:
            raise ValueError('decision changed during verification')
        accepted = decision['status'] in ('accepted', 'frozen')
        if accepted and (selected not in proof or not proof[selected]['passed']):
            raise ValueError('accepted candidate has not passed G1')
        if accepted and not item.get('components'):
            raise ValueError('accepted candidate lacks frozen components')
        if accepted and line != 'regime' and not plan.get('selection_only') and not (
                item.get('version_entry') or (result.get('holdout') or {}).get('version_entry')):
            raise ValueError('accepted candidate lacks a version scorecard')
        if plan.get('selection_only'):
            if result.get('holdout') is not None or current['holdout_used']:
                raise ValueError('selection-only round contains holdout evidence')
        elif current['kind'] == 'strategy':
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
    plan = json.loads(plan_bytes(directory, current))
    if 'context_factors' in plan:
        context.validate_report(directory/'rounds'/current['id']/'REPORT_CN.md', plan)
    result_path = directory/'rounds'/current['id']/'result.json'
    if digest(result_path) != current.get('result_sha256'):
        raise ValueError('result changed after verification')
    result = profile.read(result_path)
    selected = result.get('selected')
    item = result['candidates'].get(selected) if selected is not None else None
    if item:
        line = 'merge' if current['line'] == 'joint' else current['line']
        proof = result.get('g1', {}).get(selected, {})
        decision = (pipeline.freeze_switch(item['stability'], item['split'], cfg) if line == 'regime' else
                    scoring.accept_by_score(item['record'], item['reference'], cfg, g1=proof.get('passed')))
        if decision != item['decision']:
            raise ValueError('decision changed after verification')
        evidence_path = result_path.parent/'g1'/selected/'g1.json'
        if (decision['status'] in ('accepted', 'frozen') and
                (not proof.get('passed') or digest(evidence_path) != current.get('g1_sha256', {}).get(selected) or
                 not runner.g1_passed(profile.read(evidence_path)['candidate']))):
            raise ValueError('accepted candidate has not passed G1')
    accepted = bool(item and item['decision']['status'] in ('accepted', 'frozen') and not plan.get('selection_only'))
    verdict = 'accepted' if accepted else 'branch'
    history = {'id': current['id'], 'line': current['line'], 'status': verdict, 'progress': accepted,
               'cell': str(current['line'])+':'+str(current['scope']),
               'holdout_return': (result.get('holdout') or {}).get('return'),
               'review_failures': current['reviews']}
    if plan.get('selection_only'):
        history['selection_only'] = True
        history['promotion_deferred'] = bool(item and item['decision']['status'] in ('accepted', 'frozen'))
    if accepted and current['line'] != 'regime':
        history['success'] = scoring.succeeded(item['decision']['candidate'], cfg)
    payload = {'round': current['id'], 'history': {**history,
               'mechanism': ', '.join(json.loads(plan_bytes(directory, current))['mechanism']),
               'verdict': verdict, 'selected': selected}}
    if accepted:
        payload['components'] = json.loads(json.dumps(item['components']))
        for component_line, component in payload['components'].items():
            if component_line == 'regime':
                continue
            if component_line == 'merge' or component_line not in item.get('line_references', {}):
                component['accept_reference'] = item['record']
            else:
                reference_by_line = item.get('line_references', {})
                if component_line not in reference_by_line:
                    raise ValueError('joint result lacks a changed line acceptance reference')
                component['accept_reference'] = reference_by_line[component_line]
        if current['line'] != 'regime':
            payload['version'] = item.get('version_entry') or result['holdout']['version_entry']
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
            for year in map(str, cfg['selection_years']):
                actual, selected_row = scorecard[acceptance][year], item['record']['annual'][year]
                for key in ('return', 'win', 'payoff', 'trades', 'closed', 'short_share'):
                    a, b = actual.get(key), selected_row.get(key)
                    if a is None and b is None:
                        continue
                    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or not math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12):
                        raise ValueError('version scorecard differs from accepted selection evidence: '+year+' '+key)
                pending = selected_row['peak_pending']
                if (actual['segments'] != selected_row['segments'] + pending or
                        not 0 <= actual['peak_held'] - selected_row['peak_held'] <= pending):
                    raise ValueError('version coverage differs from accepted selection evidence: '+year)
            payload['version']['selection_annual'] = item['record']['annual']
            payload['g1'] = {'version': payload['version']['version'], 'status': 'passed',
                             'checks': profile.read(result_path.parent/'g1'/selected/'g1.json')['candidate']}
        allowed = {'merge'} if current['line'] == 'joint' else {current['line'], 'merge'}
        if current['line'] == 'joint':
            plan = json.loads(plan_bytes(directory, current))
            sections = plan['candidates'][selected]
            allowed |= {line for line, names in planlint.SECTIONS.items() if set(sections) & names}
        if set(payload['components']) - allowed:
            raise ValueError('accepted candidate changes an undeclared component')
        plan = json.loads(plan_bytes(directory, current))
        if not plan.get('worker'):
            adapter = profile.adapter(directory)
            for component_line, component in payload['components'].items():
                details = item.get('frozen_cache', {}).get(component_line)
                if not details or details['reference'] != component['accept_reference']:
                    raise ValueError('accepted component lacks matching frozen reference inputs')
                component['cache'] = adapter.save_cache(directory, state_now, cfg, component_line, component, details)
    updated = events.append(directory, [{'type': 'recorded', 'data': payload}])
    if 'version' in payload:
        profile.write(directory/'G1.json', {name: row['checks'] for name, row in updated['g1'].items()
                                           if isinstance(row, dict) and 'checks' in row}, compact=True)
    versions.render(updated, directory/'VERSIONS_CN.md')
    checkpoint(directory)
    overview.refresh(directory)
    return verdict


def repair_cache(directory, rid):
    """Restore omitted native-component cache pins without changing a recorded decision."""
    from . import runner

    directory = Path(directory)
    journal = events.read(directory/'events.jsonl')
    state_now = machine.replay(journal)
    current = state_now['rounds'].get(rid, {})
    if state_now['active_round'] or current.get('step') != 'RECORDED':
        raise ValueError('cache repair requires a recorded round and no active round')
    matches = [(i, row['data']) for i, row in enumerate(journal)
               if row['type'] == 'recorded' and row.get('data', {}).get('round') == rid]
    if len(matches) != 1:
        raise ValueError('recorded round event is missing or duplicated')
    index, recorded = matches[0]
    if (recorded.get('history', {}).get('verdict') != 'accepted' or
            recorded.get('version', {}).get('version') != state_now['current_version']):
        raise ValueError('cache repair requires the current accepted version')
    plan = json.loads(plan_bytes(directory, current))
    if plan.get('worker') or not plan.get('needs_code') or current['line'] == 'regime':
        raise ValueError('cache repair requires a native evaluator with registered new code')
    for name, expected in {**current.get('code_sha256', {}), **plan.get('framework_sha256', {})}.items():
        if digest(ROOT/name) != expected:
            raise ValueError('preregistered evaluator code changed: '+name)
    inputs = input_path(directory, current)
    if input_fingerprints(inputs) != current.get('input_sha256'):
        raise ValueError('prepared frozen inputs changed since the round')
    result_path = directory/'rounds'/rid/'result.json'
    if digest(result_path) != current.get('result_sha256'):
        raise ValueError('result changed after verification')
    result = profile.read(result_path)
    selected = result.get('selected')
    if selected != recorded['history']['selected'] or selected not in plan['candidates']:
        raise ValueError('recorded selection differs from the registered result')
    item = result['candidates'][selected]
    if {k: v for k, v in item.items() if k != 'decision'} != profile.read(result_path.parent/'work'/f'selection-{selected}.json'):
        raise ValueError('candidate result differs from the worker output')
    if current['kind'] == 'strategy' and (not current['holdout_used'] or
            result.get('holdout') != profile.read(result_path.parent/'work'/f'holdout-{selected}.json')):
        raise ValueError('holdout evidence differs from the worker output')
    proof = result.get('g1', {}).get(selected, {})
    evidence_path = result_path.parent/'g1'/selected/'g1.json'
    if (not proof.get('passed') or proof.get('sha256') != current.get('g1_sha256', {}).get(selected) or
            digest(evidence_path) != proof['sha256'] or not runner.g1_passed(profile.read(evidence_path)['candidate'])):
        raise ValueError('accepted candidate has not passed G1')
    cfg = profile.load(directory)
    if (scoring.accept_by_score(item['record'], item['reference'], cfg, g1=True,
                                standard=item['decision'].get('standard', 'v1')) != item['decision'] or
            item['decision']['status'] != 'accepted'):
        raise ValueError('recorded decision differs from the verified result')
    components = recorded.get('components', {})
    if not components or set(components) != set(item['components']):
        raise ValueError('recorded components differ from the verified result')
    adapter = profile.adapter(directory)
    for line, component in components.items():
        expected = item['components'][line]
        reference = item['record'] if line == 'merge' else item.get('line_references', {}).get(line, item['record'])
        if component != {**expected, 'accept_reference': reference}:
            raise ValueError('recorded component differs from the verified result: '+line)
        if state_now['components'].get(line, {}).get('version') != component['version']:
            raise ValueError('recorded component is no longer current: '+line)
    pins = [state_now['components'][line].get('cache') for line in components]
    if all(pins):
        for line in components:
            adapter.local_cache(directory, cfg, line, state_now['components'][line])
        return state_now
    if any(pins):
        raise ValueError('recorded component cache pins are incomplete')
    before = machine.replay(journal[:index])
    repaired = {}
    for line, component in components.items():
        details = item.get('frozen_cache', {}).get(line)
        if not details or details['reference'] != component['accept_reference']:
            raise ValueError('accepted component lacks matching frozen reference inputs')
        repaired[line] = {'version': component['version'],
                          'cache': adapter.save_cache(directory, before, cfg, line, component, details)}
    return events.append(directory, [{'type': 'component_caches_repaired', 'data': {
        'round': rid, 'version': state_now['current_version'], 'result_sha256': current['result_sha256'],
        'components': repaired}}])


def checkpoint_layers(directory, table, *, same_checkpoint=False):
    """Update only the generated block and preserve the existing A–G answers."""
    target = Path(directory)/'CHECKPOINT_CN.md'
    text = target.read_text(encoding='utf-8') if target.exists() else '# 检查点\n'
    pattern = r'<!-- rflow-timing: (.+?) -->\n.*?<!-- /rflow-timing -->\n?'
    match = re.search(pattern, text, re.S)
    previous = json.loads(match[1]) if match else None
    prior = previous.get('previous') if previous and same_checkpoint else (
        previous['current'] if previous else None)
    current = table['largest_loss_layer']
    change = ('首次基线，无上一检查点' if prior is None else
              ('没变' if current == prior else '变了')+f'（上一检查点：{prior}）')
    metadata = json.dumps({'current': current, 'previous': prior}, ensure_ascii=False)
    block = '\n'.join([f'<!-- rflow-timing: {metadata} -->', '## 重算逐层时点表', '',
                        *layers.render(table), '', f'最大损失层：{current}，相比上一检查点{change}。',
                        '<!-- /rflow-timing -->', ''])
    text = re.sub(pattern, lambda _: block, text, count=1, flags=re.S) if match else text+'\n'+block
    target.write_text(text, encoding='utf-8')
    return {'largest_loss_layer': current, 'previous': prior, 'annual': table['annual']}


def checkpoint(directory, *, manual=False, write_report=True):
    from studies.trader_replication import pipeline

    directory = Path(directory)
    current = state(directory)
    if current['active_round']:
        raise ValueError('checkpoint requires no active round')
    cfg = profile.load(directory)
    history = [dict(row, line='merge' if row['line'] == 'joint' else row['line'])
               for row in current.get('run_history', [])]
    for row in history:
        row['progress'] = row.get('status') == 'accepted'
    latest = dict(history[-1], rounds_in_run=len(history)) if history else {'rounds_in_run': 0}
    outcome = pipeline.checkpoint(history[:-1], latest, checkpoint_config(cfg))
    outcome['pending_merge'] = machine.pending_merge(current)
    pending = machine.pending_decisions(current)
    report = ['# 检查点', '', f"当前版本：{current['current_version']}。", '',
              f"停止条件：{json.dumps(outcome['reasons'], ensure_ascii=False)}。",
              '待用户决定：' + ('、'.join(row['item'] + ('（阻断）' if row['blocking'] else '（不阻断）')
                                      for row in pending) if pending else '无') + '。', '',
              '## 对照全景页的方向审查', '',
              *(f'{key}：待填写' for key in overview.NAMES), '']
    if write_report:
        table = current_layers(directory, current, cfg) if (directory/'profile.json').is_file() else None
        target = directory/'CHECKPOINT_CN.md'
        if current['lifecycle'] == 'CHECKPOINT' and target.exists():
            previous = target.read_text(encoding='utf-8')
            if not all(re.search(rf'^{key}[：:]', previous, re.M) for key in overview.NAMES):
                with target.open('a', encoding='utf-8') as stream:
                    stream.write('\n## 对照全景页的方向审查\n\n' +
                                 '\n'.join(f'{key}：待填写' for key in overview.NAMES) + '\n')
        else:
            previous = target.read_text(encoding='utf-8') if target.exists() else ''
            block = re.search(r'<!-- rflow-timing: .+?<!-- /rflow-timing -->\n?', previous, re.S)
            target.write_text('\n'.join(report)+(block[0] if block else ''), encoding='utf-8')
        if table is not None:
            outcome['timing_layers'] = checkpoint_layers(directory, table,
                same_checkpoint=current['lifecycle'] == 'CHECKPOINT')
    if (outcome['stop'] or manual) and current['lifecycle'] not in ('CHECKPOINT', 'SUCCESS'):
        events.append(directory, [{'type': 'checkpoint', 'data': {'reasons': outcome['reasons'], 'manual': manual,
            **({'timing_layers': outcome['timing_layers']} if 'timing_layers' in outcome else {})}}])
    return outcome


def resume(directory, reason=None):
    directory = Path(directory)
    current = state(directory)
    if current['lifecycle'] != 'CHECKPOINT':
        raise ValueError('resume requires a checkpoint')
    report = directory/'CHECKPOINT_CN.md'
    answers = reason if reason is not None else (report.read_text(encoding='utf-8') if report.exists() else '')
    overview.validate_checkpoint(answers)
    recovered = current.get('checkpoint', {}).get('manual') is False and not checkpoint(directory, write_report=False)['stop']
    data = {'preserve_run_history': True, 'reason': 'automatic checkpoint no longer meets stopping conditions'} if recovered else {}
    if not isinstance(answers, str) or not answers.strip() or len(answers.encode('utf-8')) > 4096:
        raise ValueError('resume rationale must contain 1 to 4096 bytes')
    data['reason'] = answers
    data['reason_sha256'] = hashlib.sha256(answers.encode('utf-8')).hexdigest()
    result = events.append(directory, [{'type': 'resumed', 'data': data}])
    overview.refresh(directory)
    return result
