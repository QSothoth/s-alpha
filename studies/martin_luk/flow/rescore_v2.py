"""Render a retrospective comparison from saved selection-period evidence."""
import json
from pathlib import Path

from studies.trader_replication.rflow import profile, rounds, scoring, versions


FLOW = Path(__file__).resolve().parent
ROUNDS = ('R005', 'R006', 'R008', 'R009', 'R011', 'R012')
YEARS = ('2024', '2025')


def main():
    cfg, state = profile.load(FLOW), rounds.state(FLOW)
    if tuple(map(str, cfg['selection_years'])) != YEARS:
        raise ValueError('selection years changed')
    saved_versions = {v['version']: v for v in state['versions']}
    baseline = versions.selection_account(saved_versions['v4'], cfg, FLOW)
    base_score = scoring.match_score(baseline, cfg, standard='v2')['score']
    rows = []
    for name in ('v1', 'v2', 'v3', 'v4'):
        record = versions.selection_account(saved_versions[name], cfg, FLOW)
        g1 = state.get('g1', {}).get(name, {}).get('status', 'unchecked')
        rows.append((name, record, scoring.match_score(record, cfg, standard='v1'), g1, False))
    for rid in ROUNDS:
        result = json.loads((FLOW/'rounds'/rid/'result.json').read_text(encoding='utf-8'))
        for name, item in result['candidates'].items():
            record = item['record']
            old = scoring.match_score(record, cfg, standard='v1')
            if old != item['decision']['candidate']:
                raise ValueError(f'{rid}/{name}: saved v1 score does not match recorded actual values')
            proof = result.get('g1', {}).get(name)
            g1 = 'passed' if proof and proof.get('passed') else 'failed' if proof else 'unchecked'
            rows.append((f'{rid}/{name}', record, old, g1, True))
    print('# 匹配度 v2 事后重算\n')
    print('2026-11-12 按 owner 裁定，使用已有选择期记录事后换尺重算，没有重跑回测。'
          '旧口径 v1 的结果、报告和原判均不改写。v2 高出 v4 至少 2 分的候选仅列为'
          '“待重新预登记并核验”，不直接转正；硬线和独立 G1 仍须按新轮次核验。')
    print('\n每格分数依次为两年平均、2024 年、2025 年；差值按未四舍五入的两年平均计算。'
          '收益和覆盖使用 L2.8 选择期记录，2024 分母 9 段，2025 分母 19 段，另有 3 段待定。'
          '年度不亏与每年笔数分别要求两年均通过；胜率硬线按两年已平仓笔数加权。'
          'G1 栏只描述当轮已有凭据，不是重新预登记后的核验。')
    print('\n候选的旧分来自各轮 `result.json`，脚本同时用其中的 `record.annual` 复算 v1 并逐项核对。'
          'v1–v4 使用事件中的版本记录和 `selection_evidence.json`、`score_evidence.json` 的选择期凭据；'
          'v3 和 v4 分别对应 R002/T1、R003/S1。R007 和 R010 在预登记前中止，没有候选结果。'
          'R008 和 R009 均保留各自的结果记录。')
    print('\n复现：`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 '
          '.venv/bin/python -m studies.martin_luk.flow.rescore_v2`。\n')
    print('| 版本或候选 | v1 均值 / 2024 / 2025 | v2 均值 / 2024 / 2025 | 相对 v4 | '
          '2024 收益 / 覆盖 | 2025 收益 / 覆盖 | 年度不亏 | 胜率 ≤35% | 每年 ≥52 笔 | 当轮 G1 | 事后标记 |')
    print('|---|---:|---:|---:|---:|---:|---|---|---|---|---|')
    for name, record, old, g1, candidate in rows:
        decision = scoring.accept_by_score(record, baseline, cfg, standard='v2')
        new = decision['candidate']
        if new['score'] is None or not all(c['ok'] for c in decision['checks'] if c['rule'] == 'segment_set'):
            raise ValueError(f'{name}: incomplete or noncomparable selection evidence')
        def score_text(score):
            return ' / '.join(f'{v:.2f}' for v in
                              (score['score'], *(score['annual'][year]['score'] for year in YEARS)))
        def evidence(year):
            row = record['annual'][year]
            return f"{row['return']:+.2%} / {row['peak_held']}/{row['segments']}"
        def check(rule):
            return '通过' if all(c['ok'] for c in decision['checks'] if c['rule'] == rule) else '不通过'
        gap = new['score'] - base_score
        mark = '待重新预登记并核验' if candidate and gap >= cfg['user']['matching']['min_gain'] - 1e-12 else '—'
        proof_text = {'passed': '通过', 'failed': '未通过', 'unchecked': '未检查'}[g1]
        print(f"| {name} | {score_text(old)} | {score_text(new)} | {gap:+.2f} | "
              f"{evidence('2024')} | {evidence('2025')} | {check('annual_return')} | "
              f"{check('win_rate')} | {check('entries')} | {proof_text} | {mark} |")


if __name__ == '__main__':
    main()
