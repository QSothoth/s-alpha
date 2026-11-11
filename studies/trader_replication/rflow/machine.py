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
    elif kind == 'approved':
        if payload.get('by') != 'user':
            raise ValueError('only the user can approve profile, data, or rules')
        item = payload.get('item')
        if state['lifecycle'] == 'NEW' or item not in ('profile', 'datasets', 'rules', 'thresholds'):
            raise ValueError('invalid approval')
        if state['active_round'] and state['rounds'][state['active_round']]['step'] == 'RUNNING':
            raise ValueError('cannot approve changes during a run')
        state['approvals'][item] = deepcopy(payload)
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
    elif kind == 'checkpoint':
        if state['active_round'] or state['lifecycle'] not in ('READY', 'ITERATING'):
            raise ValueError('checkpoint requires no active round')
        state['lifecycle'] = 'CHECKPOINT'
        state['checkpoint'] = deepcopy(payload)
    elif kind == 'resumed':
        if state['lifecycle'] != 'CHECKPOINT' or state.get('required_decisions'):
            raise ValueError('checkpoint has unresolved user decisions')
        state['lifecycle'] = 'ITERATING'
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
