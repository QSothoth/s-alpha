"""Refresh a selection-period context profile for the recorded current account."""
from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from studies.martin_luk import stage_report
from studies.trader_replication.rflow import context

ROOT = Path(__file__).resolve().parents[2]


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def identity(directory, state):
    from studies.martin_luk import stage_profile

    _, account = recorded_account(directory, state)
    inputs = [Path(directory)/'datasets.lock.json', account, stage_profile.LEDGER,
              Path(directory)/'rounds/R004/diagnostic-evidence.json', Path(__file__),
              Path(stage_profile.__file__), Path(stage_report.__file__), context.CHECKLIST,
              ROOT/'studies/trader_replication/stage.py',
              ROOT/'studies/trader_replication/standard_indicators.py',
              *(ROOT/'studies/trader_data'/name for name in ('__init__.py', 'dataset.py', 'panel.py'))]
    return {'reference': context.reference(state), 'sha256': [digest(path) for path in inputs]}


def recorded_account(directory, state):
    reference = context.reference(state)
    version = next((row for row in state['versions'] if row['version'] == reference['version']), None)
    if not version:
        raise ValueError('no recorded current version for the context profile')
    for line, value in version['components'].items():
        if reference['components'].get(line) != value:
            raise ValueError('current components differ from the recorded selection account')
    match = re.fullmatch(r'(R\d+)_([A-Za-z0-9][A-Za-z0-9_.-]*)', version['name'])
    if not match:
        raise ValueError('current version has no registered selection account')
    rid, candidate = match.groups()
    history = state['rounds'].get(rid, {})
    if (history.get('step') != 'RECORDED' or history.get('history', {}).get('selected') != candidate or
            history['history'].get('status') != 'accepted'):
        raise ValueError('current version is not backed by an accepted recorded candidate')
    account = Path(directory)/'rounds'/rid/'work'/f'selection-account-{candidate}.json'
    if not account.is_file():
        raise ValueError('current version selection account is missing: '+str(account))
    return version, account


def make_summary(account):
    """Use the guarded daily-only evaluator in a separate, memory-capped process."""
    env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
               PYTHONDONTWRITEBYTECODE='1')
    with tempfile.TemporaryDirectory(dir=account.parent.parent) as tmp:
        output = Path(tmp)/'summary.json'
        subprocess.run([sys.executable, '-m', 'studies.martin_luk.stage_profile',
                        '--account', str(account.resolve()), '--output', str(output.resolve())],
                       cwd=ROOT, env=env, check=True)
        return json.loads(output.read_text(encoding='utf-8'))


def check_summary(summary, version, account):
    if summary['sources']['account_sha256'] != digest(account):
        raise ValueError('context summary account does not match current version')
    for year in ('2024', '2025'):
        expected = version['selection_annual'][year]
        count = sum(summary['groups'][f'{year}/year/{side}']['v4']['n'] for side in ('long', 'short'))
        months = [value for month, value in summary['monthly']['v4_equity_return'].items()
                  if month.startswith(year)]
        if (count != expected['trades'] or len(months) != 12 or
                not math.isclose(math.prod(1+value for value in months)-1, expected['return'],
                                 rel_tol=1e-10, abs_tol=1e-10)):
            raise ValueError('context summary differs from the recorded account: '+year)


def neutral_summary(summary, reference):
    result = deepcopy(summary)
    for group in result['groups'].values():
        group['system'], group['system_base'] = group.pop('v4'), group.pop('v4_base')
    monthly = result['monthly']
    monthly['system'], monthly['system_equity_return'] = monthly.pop('v4'), monthly.pop('v4_equity_return')
    result['sample']['system'] = result['sample'].pop('v4')
    result['reference'] = reference
    return result


def write_once(path, content):
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError('different context evidence already exists: '+str(path))
    else:
        with path.open('xb') as stream:
            stream.write(content)


def build(directory, state):
    directory = Path(directory).resolve()
    version, account = recorded_account(directory, state)
    reference = context.reference(state)
    summary = make_summary(account)
    check_summary(summary, version, account)
    neutral = neutral_summary(summary, reference)
    content = (json.dumps(neutral, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode()
    # Content-addressed outputs preserve every earlier recorded profile.
    summary_path = account.parent.parent/f"context-profile-{version['version']}-{hashlib.sha256(content).hexdigest()[:16]}.json"
    write_once(summary_path, content)
    summary_name = str(summary_path.relative_to(directory))
    report = stage_report.render(summary, version['version'], summary_name)
    report += ('\n摘要中的 `system` 和 `system_base` 分别表示本版本及其同池同日配对。'
               'R004 表仍是当时 v4 的历史诊断。\n')
    additional = [name for name in context.factor_ids() if name not in {f'F{i}' for i in range(9)}]
    if additional:
        report += '\n新增因素 '+', '.join(additional)+' 尚未有登记的量法，证据不足。\n'
    report_bytes = report.encode()
    report_path = directory/f"STAGE_PROFILE_{version['version']}_{hashlib.sha256(report_bytes).hexdigest()[:16]}_CN.md"
    write_once(report_path, report_bytes)
    selected = {}
    for year in ('2024', '2025'):
        group = neutral['groups'][f'{year}/year/long']
        selected[year] = {key: {'n': row['n'], 'stock_ema21_adr': row['stock']['ext_ema21_adr'],
                                'peer_coverage': row['peer']['available']}
                          for key, row in group.items()}
    path = directory/'profile.json'
    profile = json.loads(path.read_text(encoding='utf-8'))
    factors = {key: {'decision': '证据不足', 'basis': '依据本版本画像和当轮问题逐项判断。'}
               for key in context.factor_ids()}
    factors['F0'] = {'decision': '本轮使用', 'basis': '公开样本不完整且偏向赢单，需报告来源和样本量。'}
    profile['stage'] = {
        'reference': reference,
        'identity': identity(directory, state),
        'quotes': profile['regime']['words'],
        'distribution': {'selection': selected, 'summary': summary_name, 'sha256': digest(summary_path)},
        'mapping': {'objects': ['QQQ', 'IWM', 'same-day peers', 'stock', 'daily scope', 'own feedback'],
                    'indicators': ['ext_ema21_adr', 'ext_ema50_adr', 'smc_bos', 'smc_choch'],
                    'components': reference['components'],
                    'basis': '画像使用原话和选择年对照；策略采用项及其依据见对应组件的预登记计划。'},
        'factors': factors, 'report': report_path.name, 'sha256': digest(report_path)}
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    context.validate_profile(directory, profile, state)
    print('wrote', report_path)
