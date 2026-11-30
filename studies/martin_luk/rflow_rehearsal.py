"""Rehearse WF05 in an isolated copy without modifying Martin's journal."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from studies.trader_replication.rflow import events, machine, planlint, replay, runner

ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'
WORKFLOW = ROOT/'studies/martin_luk/workflow'


class HistoricalMismatch(Exception):
    pass


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def make_copy(source, destination):
    source, destination = Path(source), Path(destination)
    shutil.copytree(source, destination)
    journal = events.read(destination/'events.jsonl')
    if not journal or journal[0]['type'] != 'adopted':
        raise ValueError('the copied journal has no adoption event')
    data = journal[0]['data']
    v1 = next(row for row in data['versions'] if row['version'] == 'v1')
    if v1['components']['trading'] != 'C062' or v1['components']['conversion'] != 'C062':
        raise ValueError('v1 does not use the expected frozen C062 base')
    data['versions'] = [row for row in data['versions'] if not (
        row['version'].startswith('v') and row['version'][1:].isdigit() and int(row['version'][1:]) > 1)]
    data['current_version'] = 'v1'
    for line, version in v1['components'].items():
        if data['components'][line]['version'] != version:
            data['components'][line] = {'version': version, 'status': 'frozen_component'}
    data['components']['merge'] = {'version': 'C062', 'status': 'frozen_component'}
    data['g1'] = {name: value for name, value in data['g1'].items() if name != 'v2'}
    journal = [event for event in journal if not (
        event['type'] == 'g1_checked' and event['data']['version'] == 'v2')]
    for index, event in enumerate(journal, 1):
        event['seq'] = index
    with (destination/'events.jsonl').open('w', encoding='utf-8') as stream:
        for event in journal:
            stream.write(json.dumps(event, ensure_ascii=False, separators=(',', ':'))+'\n')
    state = events.rebuild(destination)
    if state['current_version'] != 'v1' or machine.pending_merge(state):
        raise ValueError('the copied workflow did not rewind cleanly')
    return state


def rehearsal_plan():
    return {'line': 'joint', 'scope': 'common', 'kind': 'strategy',
            'mechanism': ['wf05_historical_rehearsal'],
            'quotes': ['WF05：收盘判止损、名额受限时替换弱仓、控制单只仓位'],
            'profile_items': ['capital', 'accept.merge'], 'compare': 'v1',
            'upper_bound': {'value': 3, 'how': '复核 WF05 已记录的联动轮，不产生新研究结论'},
            'candidates': {
                'J1': {'trade': {'q2': True}, 'allocate': {'c2': True}},
                'J2': {'trade': {'q2': True}, 'allocate': {'m3': True}},
                'J3': {'trade': {'q2': True}, 'allocate': {'m3': True, 'p30': True}}},
            'needs_code': False, 'selection_rule': 'max_primary_then_first'}


def compare_scorecards(actual, saved):
    for level in ('L1', 'L2', 'L2.8'):
        for year in ('2024', '2025', '2026'):
            if actual[level][year] != saved[level][year]:
                keys = set(actual[level][year]) | set(saved[level][year])
                differences = {key: (actual[level][year].get(key), saved[level][year].get(key)) for key in keys
                               if actual[level][year].get(key) != saved[level][year].get(key)}
                raise HistoricalMismatch(f'v2 {level} {year} scorecard differs: {differences}')


def compare_history(result):
    expected = json.loads((WORKFLOW/'rounds/WF05/accept_inputs.json').read_text())
    cfg, accept = replay.pinned()
    reference = expected['v1']
    for name in ('J1', 'J2', 'J3'):
        row = result['candidates'][name]
        saved = expected['candidates'][name]
        if row['reference'] != reference:
            raise HistoricalMismatch(f'{name} frozen reference differs from WF05')
        if row['record'] != saved['accept_record']:
            raise HistoricalMismatch(f'{name} acceptance inputs differ: {row["record"]} != {saved["accept_record"]}')
        if accept('merge', row['record'], reference, cfg) != saved['decision']:
            raise HistoricalMismatch(f'{name} historical decision differs')
        if row['decision']['status'] != saved['decision']['status']:
            raise HistoricalMismatch(f'{name} current decision differs from the recorded verdict')
    for name, expected_name in (('J3__ablation_1', 'A4'), ('J3__ablation_2', 'A5')):
        row, saved = result['ablations'][name]['result'], expected['ablations'][expected_name]
        if row['record'] != saved['accept_record'] or accept('merge', row['record'], reference, cfg) != saved['decision']:
            raise HistoricalMismatch(f'{name} differs from historical {expected_name}')
        if result['ablations'][name]['decision']['status'] != saved['decision']['status']:
            raise HistoricalMismatch(f'{name} current verdict differs from historical {expected_name}')
    if result['ablations']['J3__ablation_3']['result']['record'] != expected['candidates']['J2']['accept_record']:
        raise HistoricalMismatch('J3 without P30 differs from historical J2')
    expected_controls = planlint.ablations(rehearsal_plan())
    if set(result['ablations']) != set(expected_controls):
        raise ValueError('generated ablations are incomplete')
    if result['selected'] != 'J3' or not result['g1'].get('J3', {}).get('passed'):
        raise ValueError('J3 was not selected with independent G1')
    historical_versions = json.loads((WORKFLOW/'versions.json').read_text())
    saved = next(row for row in historical_versions if row['version'] == 'v2')['scorecard']
    actual = result['holdout']['version_entry']['scorecard']
    compare_scorecards(actual, saved)
    return 'J1/J2 branch，J3 accepted；7 个消融已生成；v2 九格记分卡逐字段一致。'


def check_g1(evidence):
    if not runner.g1_passed(evidence):
        raise ValueError('independent G1 did not pass')
    return '独立 G1 四项通过。'


def check_second_holdout(directory, rid):
    journal_path = directory/'events.jsonl'
    before = journal_path.read_bytes()
    journal = events.read(journal_path)
    indices = [i for i, row in enumerate(journal)
               if row['type'] == 'holdout_used' and row['data']['round'] == rid]
    if len(indices) != 1:
        raise ValueError('the copied round must have exactly one holdout event')
    state = machine.replay(journal[:indices[0]+1])
    event = {'type': 'holdout_used', 'data': {'round': rid}}
    try:
        machine.transition(state, event)
    except ValueError:
        pass
    else:
        raise ValueError('a second holdout was accepted while the run was active')
    try:
        events.append(directory, [event])
    except ValueError:
        pass
    else:
        raise ValueError('a second holdout event was appended')
    if journal_path.read_bytes() != before:
        raise ValueError('the rejected holdout changed the copied journal')
    return '第二次留出被拒，复制日志未变化。'


class Recorder:
    def __init__(self, root):
        self.root = root
        self.rows = []
        self.env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1',
                        PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', TRADER_DATA_MODE='frozen',
                        TRADER_DATA_TAG='trader-data-v1')

    def save(self, row):
        self.rows.append(row)
        (self.root/'steps.json').write_text(json.dumps(self.rows, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
        print(f"{row['step']}：输出 {row['output_bytes']} 字节，耗时 {row['seconds']:.3f} 秒，退出 {row['exit_code']}",
              flush=True)

    def action(self, name, description, fn):
        started = time.monotonic()
        try:
            message = str(fn())
        except Exception as exc:
            message = f'{type(exc).__name__}: {exc}'
            self.save({'step': name, 'command': description, 'output_bytes': len(message.encode()),
                       'seconds': time.monotonic()-started, 'exit_code': 1})
            raise
        print(message, flush=True)
        self.save({'step': name, 'command': description, 'output_bytes': len(message.encode()),
                   'seconds': time.monotonic()-started, 'exit_code': 0})

    def command(self, name, arguments, *, expect_failure=False):
        if shutil.disk_usage(ROOT).free < 800*1024*1024:
            raise OSError('less than 800 MiB disk space remains')
        command = ['systemd-run', '--scope', '-p', 'CPUQuota=60%', '-p', 'MemoryMax=900M', '-q',
                   sys.executable, '-m', 'studies.trader_replication.rflow', *arguments]
        log = self.root/f'{name}.log'
        started, size = time.monotonic(), 0
        print(f'运行 {name}：{shlex.join(command)}', flush=True)
        with log.open('xb') as output:
            process = subprocess.Popen(command, cwd=ROOT, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for chunk in iter(process.stdout.readline, b''):
                size += len(chunk)
                output.write(chunk)
                output.flush()
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            code = process.wait()
        self.save({'step': name, 'command': shlex.join(command), 'output_bytes': size,
                   'seconds': time.monotonic()-started, 'exit_code': code})
        if (code == 0) == expect_failure:
            raise ValueError(f'{name} returned unexpected exit code {code}; see {log}')
        return log


def main():
    if shutil.disk_usage(ROOT).free < 800*1024*1024:
        raise OSError('less than 800 MiB disk space remains')
    subprocess.run(['free', '-m'], check=True)
    scratch = Path(tempfile.mkdtemp(prefix='rflow-wf05-rehearsal-'))
    directory = scratch/'flow'
    recorder = Recorder(scratch)
    before = sha(FLOW/'events.jsonl')
    print('彩排目录：'+str(scratch), flush=True)
    recorder.action('copy', '复制 flow 并在副本中回退到 v1',
                    lambda: f"副本版本：{make_copy(FLOW, directory)['current_version']}")
    plan = rehearsal_plan()
    source, why = scratch/'plan.json', scratch/'WHY_CN.md'
    source.write_text(json.dumps(plan, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    why.write_text('差别：这是对既有 WF05 原配置的隔离彩排，只核对已有数字。\n', encoding='utf-8')
    def args(command, *extra):
        return [command, 'martin_luk', '--directory', str(directory), *extra]
    recorder.command('open', args('open', '--line', 'joint'))
    state = machine.replay(events.read(directory/'events.jsonl'))
    rid = state['active_round']
    recorder.command('plan', args('plan', '--file', str(source), '--why', str(why)))
    recorder.command('review', args('review', '--pass'))
    recorder.command('prereg', args('prereg'))
    registered = directory/'rounds'/rid/'plan.json'
    original = registered.read_bytes()
    registered.write_bytes(original+b' ')
    try:
        log = recorder.command('modified-plan', args('run'), expect_failure=True)
        if b'plan changed' not in log.read_bytes():
            raise ValueError('modified plan was not rejected for its hash')
    finally:
        registered.write_bytes(original)
    recorder.command('run', args('run'))
    result = json.loads((directory/'rounds'/rid/'result.json').read_text())
    recorder.action('history', '对照 WF05 当轮判定和 v2 记分卡', lambda: compare_history(result))
    evidence = json.loads((directory/'rounds'/rid/'g1/J3/g1.json').read_text())['candidate']
    recorder.action('g1', '独立 G1 四项及两个截点', lambda: check_g1(evidence))
    recorder.action('second-holdout', '尝试重复写入留出事件', lambda: check_second_holdout(directory, rid))
    recorder.command('verify', args('verify'))
    recorder.command('record', args('record'))
    recorder.command('checkpoint', args('checkpoint'))
    recorder.command('resume', args('resume'))

    def final_check():
        expected = (FLOW/'VERSIONS_CN.md').read_text(encoding='utf-8').splitlines()
        actual = (directory/'VERSIONS_CN.md').read_text(encoding='utf-8').splitlines()
        rows = lambda lines: [line for line in lines if line.startswith('| v2 |') and
                              any(f'| {level} |' in line for level in ('L1', 'L2', 'L2.8'))]
        if len(rows(expected)) != 9 or rows(actual) != rows(expected):
            raise HistoricalMismatch('generated v2 version table differs')
        if sha(FLOW/'events.jsonl') != before:
            raise ValueError('the real Martin journal changed during the rehearsal')
        state = machine.replay(events.read(directory/'events.jsonl'))
        if state['lifecycle'] != 'ITERATING' or state['current_version'] != 'v2':
            raise ValueError('the copied workflow did not resume at v2')
        return '版本表一致，副本已恢复，真实事件日志摘要未变。'

    recorder.action('final-check', '核对副本版本表、恢复状态和真实事件摘要', final_check)
    print('彩排结果与逐步记录：'+str(scratch/'steps.json'), flush=True)


if __name__ == '__main__':
    try:
        main()
    except HistoricalMismatch as exc:
        print('HISTORICAL_MISMATCH: '+str(exc), file=sys.stderr)
        sys.exit(2)
