"""Run an already designed, configuration-only round through the existing gates."""
import json
import math
import time
from pathlib import Path

from . import profile, rounds, runner


def timed(label, action):
    start = time.monotonic()
    print(f'开始 {label}', flush=True)
    try:
        return action()
    except Exception as exc:
        raise ValueError(f'{label} 失败：{exc}') from exc
    finally:
        print(f'耗时 {label}：{time.monotonic()-start:.2f} 秒', flush=True)


def summary(result):
    def number(value, fmt):
        return format(value, fmt) if isinstance(value, (int, float)) and math.isfinite(value) else '缺失'

    lines = ['| 候选 | 两年平均 | 分年匹配度 / 收益 / 覆盖 | 硬线 | G1 | 判定 |',
             '|---|---:|---|---|---|---|']
    for name, item in result['candidates'].items():
        decision = item['decision']
        score = decision['candidate']
        years = []
        for year, row in score['annual'].items():
            actual = row['parts']
            ret = actual['return']['actual']
            coverage = actual['coverage']['actual']
            target = actual['coverage']['target']
            years.append(f"{year}: {number(row['score'], '.2f')} / {number(ret, '+.1%')} / "
                         f"{coverage if coverage is not None else '缺失'}/{target if target is not None else '缺失'}")
        failed = [check['rule']+(' '+str(check['year']) if check.get('year') else '')
                  for check in decision['checks'] if not check['ok']]
        proof = result.get('g1', {}).get(name)
        g1 = ('通过' if proof['passed'] else '未通过') if proof else '未核验'
        lines.append(f"| {name} | {number(score['score'], '.2f')} | {'；'.join(years)} | "
                     f"{('未通过：'+','.join(failed)) if failed else '通过'} | {g1} | {decision['status']} |")
    return '\n'.join(lines)


def run(directory, plan_file, why_file, resume_why=None):
    directory = Path(directory).resolve()
    plan = profile.read(plan_file)
    if plan.get('needs_code') is not False:
        raise ValueError('auto requires needs_code=false')
    if not Path(why_file).read_text(encoding='utf-8').strip():
        raise ValueError('auto requires a nonempty design rationale')
    state = rounds.state(directory)
    if state['active_round']:
        raise ValueError('auto requires no active round')
    if state['lifecycle'] == 'CHECKPOINT':
        if not resume_why:
            raise ValueError('checkpoint requires --resume-why')
        reason = Path(resume_why).read_text(encoding='utf-8')
        if not reason.strip() or len(reason.encode('utf-8')) > 4096:
            raise ValueError('resume rationale must contain 1 to 4096 bytes')
        timed('resume', lambda: rounds.resume(directory, reason))
    rid = timed('open', lambda: rounds.open_round(directory, plan['line'], plan['scope'], plan['kind']))
    timed('plan', lambda: rounds.plan(directory, plan_file, why_file))
    timed('review（机器检查）', lambda: rounds.review(directory, True))
    timed('prereg', lambda: rounds.prereg(directory))
    timed('run', lambda: runner.run(directory))
    timed('verify', lambda: rounds.verify(directory))
    adapter = profile.adapter(directory)
    if not hasattr(adapter, 'round_report'):
        raise ValueError('report 失败：this trader has no round report generator')
    timed('report', lambda: adapter.round_report(directory, rid))
    result = profile.read(directory/'rounds'/rid/'result.json')
    table = summary(result)
    verdict = timed('record', lambda: rounds.record(directory))
    print(table, flush=True)
    print(f'轮次 {rid}；判定：{verdict}', flush=True)
    return {'round': rid, 'verdict': verdict}
