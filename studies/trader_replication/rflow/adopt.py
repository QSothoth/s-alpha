"""Import Martin's existing facts without changing his historical files."""
import hashlib
import json
from pathlib import Path
import re

from . import events, machine

ROOT = Path(__file__).resolve().parents[3]


def trader_paths(trader):
    if not isinstance(trader, str) or not re.fullmatch(r'[a-z0-9_]+', trader):
        raise ValueError('invalid trader name')
    home = ROOT / 'studies' / trader
    if trader != 'martin_luk' and not (home/'flow/profile.json').is_file():
        raise ValueError('trader has no registered flow profile')
    return home / 'workflow', home / 'flow'


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def wf06_backlog(directory):
    items = [
        {'id': 'WF06-T1', 'mechanism': 'holding_position_cap', 'line': 'trading',
         'direction': '持仓期间收盘超过单只上限时减仓', 'status': 'parked'},
        {'id': 'WF06-T2', 'mechanism': 'add_hard_stop_risk_cap', 'line': 'trading',
         'direction': '证实加仓按硬止损限制全仓亏损', 'status': 'parked'},
    ]
    for row in items:
        row.update(source='studies/martin_luk/workflow/rounds/WF06/PLAN_CN.md',
                   requires_user_approval=True, estimated_legs=None)
    (directory/'backlog.jsonl').write_text(
        ''.join(json.dumps(row, ensure_ascii=False)+'\n' for row in items), encoding='utf-8')


def adopt(trader):
    if trader != 'martin_luk':
        raise ValueError('historical adoption currently supports martin_luk only')
    old, new = trader_paths(trader)
    if (new / 'events.jsonl').exists():
        raise ValueError('journal already exists; adoption will not overwrite it')
    state, cfg, versions = (load(old / name) for name in ('state.json', 'config.json', 'versions.json'))
    current = next(v for v in versions if v['version'] == state['current_version'])
    for line, version in current['components'].items():
        if state['components'][line]['version'] != version:
            raise ValueError(f'{line} differs between state and current version')
    source_hashes = {name: hashlib.sha256((old / name).read_bytes()).hexdigest()
                     for name in ('state.json', 'config.json', 'versions.json', 'attempts.jsonl')}
    data = {'lifecycle': 'ITERATING', 'components': state['components'], 'versions': versions,
            'current_version': state['current_version'], 'source_hashes': source_hashes,
            'rounds': {
                'WF04': {'id': 'WF04', 'kind': 'strategy', 'step': 'ABORTED', 'reason': 'review_rejected'},
                'WF06': {'id': 'WF06', 'kind': 'strategy', 'step': 'ABORTED',
                         'reason': 'refactor; historical plan retained in workflow/rounds/WF06'}},
            'active_round': None, 'history': [],
            'required_decisions': [{'item': item, 'blocking': False} for item in
                                   ('fidelity thresholds', 'return gap threshold',
                                    'long/short behaviour', 'forward shadow recording')],
            'g1': {'v1': 'pending', 'v2': 'pending'}}
    if machine.pending_merge(machine.transition(machine.initial(), {'type': 'adopted', 'data': data})) != state['pending_merge']:
        raise ValueError('derived pending_merge differs from historical state')
    rows = [json.loads(line) for line in (old / 'attempts.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    batch = [{'type': 'adopted', 'data': data}]
    batch.extend({'type': 'history_imported', 'data': row} for row in rows)
    result = events.append(new, batch)
    stale = cfg.get('components', {})
    report = ('# Martin 迁移记录\n\n'
              '历史判定和账户数字取原始凭据；WF04、WF06 在新流程标记中止，原目录不改。\n\n'
              f'旧 `config.components` 为 `{json.dumps(stale, ensure_ascii=False)}`，'
              '其中选股 IE9 和衔接 master_allocate 已过期；当前指针来自旧 state 和版本账。\n\n'
              'WF01/W1E、WF02/W2A 按当轮规则均为 branch；按现行保真规则重判会变为 '
              'accepted / fidelity，不回改原判。WF05/J3 按当轮常规条件接受。\n\n'
              'WF00 报告 v1 的 2025 漏斗 L0/L1 为 0/5；机器凭据和重算为 1/4，'
              '按机器凭据核对，原报告不改。\n\n'
              'WF06 的持仓上限和加仓风险方向保留在原任务书，未开启新轮。\n')
    (new / 'MIGRATION_CN.md').write_text(report, encoding='utf-8')
    wf06_backlog(new)
    return result
