"""Pure replay and transition guards for a replication workflow."""
from copy import deepcopy


ROUND_STEPS = {
    'plan_registered': ('OPENED', 'PLANNED'),
    'review_passed': ('PLANNED', 'REVIEWED'),
    'preregistered': ('REVIEWED', 'PREREGISTERED'),
    'run_started': ('PREREGISTERED', 'RUNNING'),
    'run_finished': ('RUNNING', 'RAN'),
    'verified': ('RAN', 'VERIFIED'),
    'recorded': ('VERIFIED', 'RECORDED'),
}

NONBLOCKING_DECISIONS = frozenset(('fidelity thresholds', 'return gap threshold',
                                   'long/short behaviour', 'forward shadow recording'))
FIDELITY_FIELDS = ('fidelity_min_log_gap_gain', 'fidelity_max_year_gap_loss')


def initial():
    return {'lifecycle': 'NEW', 'rounds': {}, 'active_round': None,
            'components': {}, 'versions': [], 'current_version': None, 'history': [],
            'approvals': {}, 'run_history': []}


def pending_merge(state):
    current = next((v for v in state['versions'] if v['version'] == state['current_version']), None)
    if not current or not current.get('components'):
        return False
    return any(state['components'].get(line, {}).get('version') != version
               for line, version in current['components'].items())


def pending_decisions(state):
    """Normalize legacy names; unknown legacy decisions remain blocking."""
    return [dict(item=row, blocking=row not in NONBLOCKING_DECISIONS) if isinstance(row, str) else row
            for row in state.get('required_decisions', [])]


def transition(state, event):
    """Return a new state or reject an illegal event; never alter the input."""
    state = deepcopy(state)
    kind = event['type']
    payload = event.get('data', {})
    if kind == 'adopted':
        if state['lifecycle'] != 'NEW':
            raise ValueError('trader already initialized')
        state.update(deepcopy(payload))
        if state['lifecycle'] not in ('READY', 'ITERATING', 'CHECKPOINT', 'BLOCKED'):
            raise ValueError('invalid adopted lifecycle')
    elif kind == 'drafted':
        if state['lifecycle'] != 'NEW':
            raise ValueError('trader already initialized')
        state['lifecycle'] = 'DRAFTED'
    elif kind in ('approved', 'decision_recorded'):
        item = payload.get('item')
        owner_decision = (kind == 'decision_recorded' and payload.get('by') == 'owner'
                          and item in ('fidelity thresholds', 'return gap threshold')
                          and isinstance(payload.get('authority'), str) and payload['authority'].strip())
        if payload.get('by') != 'user' and not owner_decision:
            raise ValueError('only the user can approve; owner decisions require user authorization')
        pending = pending_decisions(state)
        names = {row['item'] for row in pending}
        if state['lifecycle'] == 'NEW' or (item not in names and
                (kind != 'approved' or item not in NONBLOCKING_DECISIONS |
                 {'profile', 'datasets', 'rules', 'thresholds'})):
            raise ValueError('invalid approval or pending decision')
        if state['active_round'] and state['rounds'][state['active_round']]['step'] == 'RUNNING':
            raise ValueError('cannot approve changes during a run')
        if kind == 'decision_recorded':
            if not isinstance(payload.get('value'), str) or not payload['value'].strip():
                raise ValueError('decision requires a value')
            state.setdefault('decisions', {})[item] = deepcopy(payload)
        else:
            if item == 'fidelity thresholds' and (not isinstance(payload.get('values'), dict) or
                    set(payload['values']) != set(FIDELITY_FIELDS)):
                raise ValueError('fidelity approval requires both current threshold values')
            state['approvals'][item] = deepcopy(payload)
        state['required_decisions'] = [row for row in pending if row['item'] != item]
        if state['lifecycle'] == 'DRAFTED' and all(k in state['approvals'] for k in ('profile', 'datasets')):
            state['lifecycle'] = 'APPROVED'
    elif kind == 'bootstrap_completed':
        if state['lifecycle'] != 'APPROVED':
            raise ValueError('bootstrap requires approved profile and data')
        state['lifecycle'] = 'READY'
    elif kind == 'history_imported':
        if state['lifecycle'] == 'NEW':
            raise ValueError('initialize before importing history')
        state['history'].append(deepcopy(payload))
    elif kind == 'standard_change':
        changes = state.get('standard_changes', [])
        if (state['lifecycle'] == 'NEW' or state['active_round'] or
                payload.get('version') != state['current_version'] or not state['current_version'] or
                payload.get('by') not in ('user', 'owner') or
                not isinstance(payload.get('authority'), str) or not payload['authority'].strip() or
                not isinstance(payload.get('from'), str) or not payload['from'].strip() or
                not isinstance(payload.get('to'), str) or not payload['to'].strip() or
                payload['from'] == payload['to'] or
                (changes and changes[-1]['to'] != payload['from']) or
                not isinstance(payload.get('before'), dict) or not isinstance(payload.get('after'), dict)):
            raise ValueError('standard change requires authority, a current version, scores and no active round')
        state.setdefault('standard_changes', []).append(deepcopy(payload))
    elif kind == 'g1_checked':
        version = payload.get('version')
        if version not in state.get('g1', {}) or payload.get('status') not in ('passed', 'failed', 'unchecked'):
            raise ValueError('G1 result requires a known version and status')
        state['g1'][version] = deepcopy(payload)
    elif kind == 'round_opened':
        rid = payload['id']
        if state['lifecycle'] not in ('READY', 'ITERATING') or state['active_round']:
            raise ValueError('trader is not ready to open a round')
        if rid in state['rounds']:
            raise ValueError('round already exists')
        if payload.get('kind') not in ('strategy', 'patch', 'bootstrap'):
            raise ValueError('invalid round kind')
        if 'layer_check_version' in payload:
            from .layers import TARGETS
            baseline = payload.get('layer_baseline')
            if (payload['layer_check_version'] != 1 or not isinstance(baseline, dict) or
                    baseline.get('largest_loss_layer') not in TARGETS):
                raise ValueError('new round requires a supported timing-layer baseline')
        if payload['kind'] == 'strategy' and 'g1' in state:
            g1 = state['g1'].get(state['current_version'])
            if not isinstance(g1, dict) or g1.get('status') != 'passed':
                raise ValueError('current version has not passed its G1 checks')
        state['rounds'][rid] = dict(payload, step='OPENED', reviews=0, holdout_used=False)
        state['active_round'] = rid
        state['lifecycle'] = 'ITERATING'
    elif kind in ROUND_STEPS or kind in ('review_rejected', 'holdout_used', 'aborted'):
        rid = payload.get('round')
        if not rid or rid != state['active_round']:
            raise ValueError('event must refer to the active round')
        current = state['rounds'][rid]
        step = current['step']
        if kind in ROUND_STEPS:
            before, after = ROUND_STEPS[kind]
            if step != before:
                raise ValueError(f'{kind} requires {before}, got {step}')
            if kind == 'preregistered' and not payload.get('plan_sha256'):
                raise ValueError('preregistration needs a plan hash')
            if kind == 'run_started' and payload.get('plan_sha256') != current.get('plan_sha256'):
                raise ValueError('plan changed after preregistration')
            if kind == 'plan_registered' and current.get('layer_check_version') == 1:
                from . import layers
                names = payload.get('layer_candidates')
                if not isinstance(names, list) or not names:
                    raise ValueError('new rounds require candidate layer targets')
                layers.validate_targets({**payload, 'candidates': dict.fromkeys(names)}, current['layer_baseline'])
            current.update({k: deepcopy(v) for k, v in payload.items() if k != 'round'})
            current['step'] = after
            if kind == 'recorded':
                state['active_round'] = None
                for line, component in payload.get('components', {}).items():
                    state['components'][line] = deepcopy(component)
                if 'version' in payload:
                    if payload['version']['version'] in {v['version'] for v in state['versions']}:
                        raise ValueError('version already exists')
                    if any(state['components'].get(line, {}).get('version') != value
                           for line, value in payload['version']['components'].items()):
                        raise ValueError('version does not match the frozen components')
                    state['versions'].append(deepcopy(payload['version']))
                    state['current_version'] = payload['version']['version']
                    if 'g1' in payload:
                        state.setdefault('g1', {})[state['current_version']] = deepcopy(payload['g1'])
                if 'history' in payload:
                    state['history'].append(deepcopy(payload['history']))
                    if current['kind'] == 'strategy':
                        state['run_history'].append(deepcopy(payload['history']))
        elif kind == 'review_rejected':
            if step != 'PLANNED':
                raise ValueError('review requires a planned round')
            current['reviews'] += 1
            current['review_reason'] = payload.get('reason')
            current['step'] = 'OPENED'
        elif kind == 'holdout_used':
            if step != 'RUNNING' or current['holdout_used']:
                raise ValueError('holdout can be used once during a run')
            current['holdout_used'] = True
        else:
            if step not in ('OPENED', 'PLANNED', 'REVIEWED', 'PREREGISTERED', 'RUNNING', 'RAN', 'VERIFIED'):
                raise ValueError('cannot abort this round')
            if not payload.get('reason'):
                raise ValueError('abort requires a reason')
            current.update(step='ABORTED', reason=payload['reason'])
            state['active_round'] = None
            if 'history' in payload:
                state['history'].append(deepcopy(payload['history']))
    elif kind == 'component_caches_repaired':
        current = state['rounds'].get(payload.get('round'), {})
        recorded = current.get('components', {})
        repaired = payload.get('components', {})
        if (state['active_round'] or current.get('step') != 'RECORDED' or
                not recorded or set(repaired) != set(recorded) or
                payload.get('version') != state['current_version'] or
                payload.get('version') != current.get('version', {}).get('version') or
                payload.get('result_sha256') != current.get('result_sha256')):
            raise ValueError('cache repair requires the current recorded components')
        for line, row in repaired.items():
            component = state['components'].get(line, {})
            pin = row.get('cache', {})
            sha = pin.get('sha256', '')
            if (component != recorded[line] or row.get('version') != component.get('version') or
                    pin.get('path') != f"frozen/{line}/{component.get('version')}.json" or
                    not isinstance(sha, str) or len(sha) != 64 or
                    any(c not in '0123456789abcdef' for c in sha)):
                raise ValueError('invalid component cache repair: '+line)
        for line, row in repaired.items():
            state['components'][line]['cache'] = deepcopy(row['cache'])
        current['cache_repair'] = deepcopy(payload)
    elif kind == 'checkpoint':
        if state['active_round'] or state['lifecycle'] not in ('READY', 'ITERATING'):
            raise ValueError('checkpoint requires no active round')
        state['lifecycle'] = 'CHECKPOINT'
        state['checkpoint'] = deepcopy(payload)
    elif kind == 'resumed':
        if state['lifecycle'] != 'CHECKPOINT' or any(row['blocking'] for row in pending_decisions(state)):
            raise ValueError('checkpoint has unresolved blocking user decisions')
        state['lifecycle'] = 'ITERATING'
        if not payload.get('preserve_run_history'):
            state['run_history'] = []
    elif kind == 'success':
        if state['active_round'] or state['lifecycle'] not in ('READY', 'ITERATING', 'CHECKPOINT'):
            raise ValueError('success requires a completed round')
        state['lifecycle'] = 'SUCCESS'
    elif kind == 'blocked':
        if state['lifecycle'] == 'NEW' or not payload.get('reason'):
            raise ValueError('block requires an initialized trader and reason')
        state['before_block'] = state['lifecycle']
        state['lifecycle'] = 'BLOCKED'
        state['block_reason'] = payload['reason']
    elif kind == 'resolved':
        if state['lifecycle'] != 'BLOCKED':
            raise ValueError('trader is not blocked')
        state['lifecycle'] = state.pop('before_block')
        state.pop('block_reason', None)
    else:
        raise ValueError(f'unknown event: {kind}')
    return state


def replay(events):
    state = initial()
    for event in events:
        state = transition(state, event)
    return state
