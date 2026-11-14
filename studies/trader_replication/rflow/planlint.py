"""Validate a proposed round before preregistration."""
from copy import deepcopy
import math
from pathlib import Path
import re

from .adopt import ROOT
from . import context

SECTIONS = {'selection': {'universe', 'signal', 'selection'}, 'trading': {'trade', 'trading'},
            'conversion': {'allocate', 'conversion'}, 'regime': {'switch', 'regime'}}


def ablations(plan):
    """Build deterministic, selection-year controls for each joint candidate change."""
    if plan['line'] != 'joint':
        return {}
    result = {}
    for name, candidate in plan['candidates'].items():
        paths = []

        def collect(value, path):
            if isinstance(value, dict):
                for key, child in value.items():
                    collect(child, path+[key])
            else:
                paths.append(path)

        collect(candidate, [])
        for index, path in enumerate(paths, 1):
            label = f'{name}__ablation_{index}'
            if label in plan['candidates'] or label in result:
                raise ValueError('candidate name collides with a generated ablation')
            reduced = deepcopy(candidate)
            parents = []
            node = reduced
            for key in path[:-1]:
                parents.append((node, key))
                node = node[key]
            del node[path[-1]]
            for parent, key in reversed(parents):
                if parent[key]:
                    break
                del parent[key]
            result[label] = {'parent': name, 'without': path, 'candidate': reduced}
    return result


def _paths(root, names, *, tests=False):
    allowed = (root/'studies/martin_luk', root/'studies/trader_replication')
    result = []
    for name in names:
        path = (root/name).resolve()
        if not any(path.is_relative_to(folder.resolve()) for folder in allowed) or not path.is_file():
            raise ValueError('code or test path is missing or outside the allowed directories')
        if path.suffix != '.py' or (tests and (not path.name.startswith('test_') or
                                               any(not part.isidentifier() for part in path.relative_to(root).with_suffix('').parts))):
            raise ValueError('execution timing tests must be Python test files')
        result.append(path)
    return result


def has_hourly_reference(path):
    return ('load_' + 'hourly') in path.read_text(encoding='utf-8')


def validate(plan, why, state, cfg, root=ROOT):
    root = Path(root)
    context.validate_factors(plan.get('context_factors'))
    if '_rflow' in plan:
        raise ValueError('_rflow is reserved for runtime inputs')
    line, scope, kind = plan.get('line'), plan.get('scope'), plan.get('kind')
    if line not in (*SECTIONS, 'joint') or not scope or kind not in ('strategy', 'patch', 'bootstrap'):
        raise ValueError('line, scope, and kind are required')
    selection_rule = 'max_primary_then_first' if line == 'regime' else 'max_score_then_first'
    if plan.get('selection_rule') != selection_rule:
        raise ValueError('selection rule must be '+selection_rule)
    if isinstance(scope, dict):
        if line != 'joint' or set(scope)-set(SECTIONS) or any(not isinstance(v, str) or not v for v in scope.values()):
            raise ValueError('joint scope must map lines to nonempty states')
    elif not isinstance(scope, str):
        raise ValueError('scope must be a state or a joint line map')
    if not why.strip() or len(why.encode('utf-8')) > 4096:
        raise ValueError('design rationale exceeds the documented size limit')
    for key in ('mechanism', 'quotes', 'profile_items'):
        value = plan.get(key)
        if not isinstance(value, list) or not value or any(not isinstance(x, str) or not x.strip() for x in value):
            raise ValueError(f'{key} must contain nonempty strings')
    upper = plan.get('upper_bound')
    if not isinstance(upper, dict) or not isinstance(upper.get('value'), (int, float)) \
            or isinstance(upper['value'], bool) or not math.isfinite(upper['value']) \
            or not isinstance(upper.get('how'), str) or not upper['how'].strip():
        raise ValueError('upper bound requires a finite value and explanation')
    if plan.get('compare') != state['current_version']:
        raise ValueError('compare must be the current complete version')
    candidates = plan.get('candidates')
    if not isinstance(candidates, dict) or not 1 <= len(candidates) <= 5:
        raise ValueError('one to five candidates are required')
    if any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name) for name in candidates):
        raise ValueError('candidate names must contain only letters, digits, underscores, or hyphens')
    diagnostic = plan.get('diagnostic_candidates', [])
    if (not isinstance(diagnostic, list) or any(not isinstance(name, str) for name in diagnostic) or
            len(diagnostic) != len(set(diagnostic)) or set(diagnostic)-set(candidates)):
        raise ValueError('diagnostic_candidates must name registered candidates')
    permitted = set().union(*SECTIONS.values()) if line == 'joint' else SECTIONS[line]
    for candidate in candidates.values():
        if not isinstance(candidate, dict) or not candidate or set(candidate) - permitted:
            raise ValueError('candidate changes an undeclared line')
        for section_name, section in candidate.items():
            if not isinstance(section, dict):
                raise ValueError('candidate sections must be objects')
            for state_name, overrides in section.get('by_state', {}).items():
                if state['components'].get('regime', {}).get('status') != 'frozen':
                    raise ValueError('state overrides require a frozen regime')
                if not isinstance(overrides, dict) or len(overrides) > cfg['regime']['max_overrides_per_line_state']:
                    raise ValueError('state override exceeds the profile limit')
            owner = next(name for name, keys in SECTIONS.items() if section_name in keys)
            section_scope = scope.get(owner, 'common') if isinstance(scope, dict) else scope
            if section_scope != 'common' and len(section) > cfg['regime']['max_overrides_per_line_state']:
                raise ValueError('state override exceeds the profile limit')
            cap = cfg['capital']
            spec = cap['profiles'][cap['acceptance_profile']]
            pending = [section]
            while pending:
                value = pending.pop()
                for key, expected in (('max_gross', spec['initial']), ('maintenance', spec['maintenance']),
                                      ('margin_rate', spec['margin_rate'])):
                    if key in value and value[key] != expected:
                        raise ValueError(f'{key} differs from the capital profile')
                if 'deleverage' in value and value['deleverage'] not in cap['deleverage_methods']:
                    raise ValueError('deleverage method is outside the profile')
                pending.extend(child for child in value.values() if isinstance(child, dict))
    state_scopes = scope.values() if isinstance(scope, dict) else (scope,)
    if any(value != 'common' for value in state_scopes) and state['components'].get('regime', {}).get('status') != 'frozen':
        raise ValueError('state-specific scope requires a frozen regime')
    history_line = 'joint' if line == 'joint' else line
    for row in state.get('history', []):
        previous = str(row.get('mechanism') or '').casefold()
        if row.get('line') == history_line and row.get('verdict') == 'branch' and any(
                tag.casefold() in previous for tag in plan['mechanism']):
            if '差别' not in why:
                raise ValueError('repeated failed mechanism requires a 差别 section')
    if not isinstance(plan.get('needs_code'), bool):
        raise ValueError('needs_code must be a boolean')
    if not isinstance(plan.get('g1_all', False), bool):
        raise ValueError('g1_all must be a boolean')
    if not isinstance(plan.get('selection_only', False), bool):
        raise ValueError('selection_only must be a boolean')
    if plan['needs_code']:
        code = _paths(root, plan.get('code_paths') or [])
        tests = _paths(root, plan.get('timing_tests') or [], tests=True)
        if not code or not tests:
            raise ValueError('new code requires an execution timing test')
        for path in tests:
            text = path.read_text(encoding='utf-8')
            if not re.search(r'\bdef test_', text) or not re.search(r'\bassert\b|\.assert\w+\(', text):
                raise ValueError('execution timing test must contain a test and an assertion')
        for path in code:
            if has_hourly_reference(path):
                raise ValueError('hourly data is not allowed')
        from studies.trader_replication import datasets
        scan = datasets.scan(dict(cfg, root=str(root)), files=[str(p.relative_to(root.resolve())) for p in code])
        if not scan['ok']:
            raise ValueError('dataset scan failed: '+str(scan['violations']))
    return {'ok': True, 'line': line, 'scope': scope, 'candidate_count': len(candidates),
            'ablation_count': len(ablations(plan))}
