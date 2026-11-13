"""Reconstruct the existing non-candidate diagnostics for selection-only v4 scoring."""
import hashlib
import json
from pathlib import Path

from studies.martin_luk import rflow_evaluator as E, rflow_shorts, wf02_joint, wf05_engine
from studies.martin_luk.flow.rescore_v4 import inputs, read_account, rescore, sha
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import compare
from studies.martin_luk.flow.rounds.R013_DIAGNOSE.run import patched_simulator
from studies.martin_luk.workflow import capital
from studies.trader_replication import funnel
from studies.trader_replication.rflow import profile, rounds, scoring

FLOW = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
ORIGINAL = FLOW/'rounds/R020_DIAGNOSE/results.json'
YEARS = ('2024', '2025')


def main():
    state = rounds.state(FLOW)
    if state['active_round'] or state['current_version'] != 'v5':
        raise ValueError('diagnosis requires v5 and no active round')
    cfg = profile.load(FLOW, selection_only=True)
    snapshot, _ = inputs(state)
    original = profile.read(ORIGINAL)
    if original['cutoff'] != snapshot['end']:
        raise ValueError('diagnostic cutoff differs')
    A = E.market(snapshot)
    days, codes = list(map(str, A['days'])), list(map(str, A['codes']))
    picks = {snapshot['calendar'][int(k)]: v for k,v in snapshot['picks'].items()}
    rules = wf05_engine.Rules(**profile.read(FLOW/'frozen/merge/R020_M2.json')['rules'])
    rules = capital.candidate_rules(rules, cfg['capital'], cfg['capital']['acceptance_profile'])
    longs, _, rules, metadata = wf02_joint.build(A, picks, rules)
    longs = E.watch_book(A, longs, picks, snapshot.get('merge_watch_retry'))
    longs, traces = E.rflow_daily.entry_overlays(A, longs, snapshot.get('merge_entry_overlay', {}), snapshot)
    if 'entry-extension' in traces:
        A['_entry_rank'] = traces['entry-extension']
    book, rules = rflow_shorts.build(A, snapshot['panel'], longs, rules, snapshot['short_mode'],
                                     max_daily=snapshot.get('short_daily_limit', 1))
    account_path = FLOW/'rounds/R020/work/selection-account-M2.json'
    baseline = read_account(account_path, 'candidate')
    if sha(account_path) != original['account_sha256']:
        raise ValueError('diagnostic baseline account SHA differs')
    simulator, namespace = patched_simulator()
    native = wf05_engine.simulate
    wf05_engine.simulate = simulator
    try:
        patched, _ = E.simulate(A, book, rules, metadata, snapshot['end'])
    finally:
        wf05_engine.simulate = native
    base_comparison = compare(baseline, patched)
    if not base_comparison['matched']:
        raise ValueError('disabled oracle changes v5 account: '+str(base_comparison['differences'][:5]))
    del patched
    code_index = {c:j for j,c in enumerate(codes)}
    legs = snapshot['legs']
    windows = {(d, code_index[g['code']]) for g in legs if g['code'] in code_index
               for d in range(g['first'], g['peak']+1)}
    def in_window(d, j, side):
        return side > 0 and (d, j) in windows
    def blocked(day):
        return day[:7] in {'2024-04', '2024-07', '2025-01', '2025-02', '2025-03',
                           '2025-04', '2025-11', '2025-12'}
    results = {}
    for name in ('baseline', 'O1', 'O2', 'O3', 'O5'):
        if name == 'baseline':
            account = baseline
        else:
            namespace['oracle_priority'] = in_window if name in ('O1', 'O2') else lambda *args: False
            namespace['oracle_unlimited'] = in_window if name == 'O2' else lambda *args: False
            chosen = [[e for e in row if not (name == 'O3' and e[2] > 0 and blocked(days[d]))
                       and not (name == 'O5' and (d, e[1]) not in windows)] for d,row in enumerate(book)]
            wf05_engine.simulate = simulator
            try:
                account, _ = E.simulate(A, chosen, rules, metadata, snapshot['end'])
            finally:
                wf05_engine.simulate = native
        old = original['results'][name]
        old_score = scoring.match_score(old['record'], cfg, standard='v3')
        old_comparison = compare(old['score'], old_score)
        if not old_comparison['matched']:
            raise ValueError(name+' saved v3 score differs: '+str(old_comparison['differences'][:3]))
        record, segments = rescore(account, old['record'], A, legs)
        old_coverage = funnel.holding_coverage(A, account, rules, legs)
        for year in YEARS:
            held = sum(row['peak_held'] is True for leg, row in zip(legs, old_coverage)
                       if leg['first_date'].startswith(year))
            if held != record['annual'][year]['peak_held']:
                raise ValueError(name+' original peak coverage differs: '+year)
        score = scoring.match_score(record, cfg, standard='v4')
        if score['score'] is None:
            raise ValueError(name+' v4 score missing')
        encoded = json.dumps(account, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        results[name] = {'record': record, 'score': score, 'segments': segments,
                         'account_sha256': hashlib.sha256(encoded.encode()).hexdigest(),
                         'v3_score_matched': old_comparison['matched'], 'old_coverage_matched': True}
        print(name, 'v3', round(old_score['score'], 4), 'v4', round(score['score'], 4), flush=True)
        if name != 'baseline':
            del account
    output = {'version': 'v5', 'standard': 'v4', 'cutoff': snapshot['end'],
              'components': {k:v.get('version') for k,v in state['components'].items()},
              'original_diagnosis': {'path': str(ORIGINAL.relative_to(FLOW)), 'sha256': sha(ORIGINAL)},
              'baseline_account': {'path': str(account_path.relative_to(FLOW)), 'sha256': sha(account_path)},
              'disabled_oracle_comparison': {k:v for k,v in base_comparison.items() if k != 'differences'},
              'results': results}
    profile.write(HERE/'results.json', output)
    descriptions = {'sorting': ('O1', '同成交时点先知排序'),
                    'capacity': ('O2', '先知排序并放宽名额'),
                    'timing': ('O3', '指定逆风月停新多'),
                    'selection': ('O5', '仅事后段内股票')}
    diagnosis = {'version': 'v5', 'standard': 'v4', 'components': output['components'],
                 'cutoff': snapshot['end'],
                 'source': {'path': str((HERE/'results.json').relative_to(FLOW)), 'sha256': sha(HERE/'results.json')},
                 'layers': {}}
    for layer, (name, description) in descriptions.items():
        result = results[name]
        diagnosis['layers'][layer] = {'description': description, 'score': result['score']['score'],
            'coverage': {year: {'held':result['record']['annual'][year]['peak_held'],
                                'segments':result['record']['annual'][year]['segments'],
                                'effective_coverage':result['record']['annual'][year]['effective_coverage'],
                                'capture_full_count':result['record']['annual'][year]['capture_full_count']}
                         for year in YEARS}}
    profile.write(FLOW/'overview-diagnosis.json', diagnosis)
    lines = ['# v5 分层诊断的 v4 重算', '',
             '原 R020_DIAGNOSE 文件保留不变。该诊断没有保存 O1、O2、O3、O5 的逐笔成交及权益曲线，不能直接从原汇总算有效覆盖。这里使用同一选择期输入，按原预登记重建这四个非候选情景。没有运行候选回测，也没有读取留出账户。', '',
             '基准使用已保存的 v5 账户。关闭先知逻辑的诊断模拟与基准逐字段对账，最大绝对差为 0。每个情景重建后核对原 v3 分数、年度收益、入场及平仓笔数、胜率、原盈亏比和峰前持有段数；均一致。重建账户的内容摘要保存在本目录 `results.json`，账户本身不另存。', '',
             '| 情景 | 说明 | v4 两年分 | 2024 收益 | 2024 有效覆盖 | 2025 收益 | 2025 有效覆盖 |',
             '|---|---|---:|---:|---:|---:|---:|']
    labels = {'baseline':'v5 基准', **{name:description for name,description in descriptions.values()}}
    for name in ('baseline', 'O1', 'O2', 'O3', 'O5'):
        result=results[name]; annual=result['record']['annual']
        lines.append(f"| {name} | {labels[name]} | {result['score']['score']:.2f} | {annual['2024']['return']:+.2%} | {annual['2024']['effective_coverage']:.2%} | {annual['2025']['return']:+.2%} | {annual['2025']['effective_coverage']:.2%} |")
    lines += ['', '## 吃到至少半段的段数', '', '| 情景 | 2024 | 2025 | 合计 |', '|---|---:|---:|---:|']
    for name in ('baseline', 'O1', 'O2', 'O3', 'O5'):
        a=results[name]['record']['annual']; x=a['2024']['capture_full_count'];y=a['2025']['capture_full_count']
        lines.append(f"| {name} | {x}/9 | {y}/19 | {x+y}/28 |")
    lines += ['', '2025 年另有 3 段待定，不计分母。先知情景使用事后段表，属于诊断，不是可交易策略或晋升候选。', '',
              '此诊断已满足全景页的分层诊断检查。另一个开轮条件仍未满足：当前情境画像登记的是 v4，不是 v5。现有画像生成器会先加载完整期行情和台账，再截取选择年。本次禁止读取留出记录，因此没有运行它，也没有将旧画像冒充为 v5；开轮前还须用仅含选择期的输入生成 v5 画像。', '',
              '复现：`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.rounds.R020_DIAGNOSE_V4.rescore`。需要已保存的 R020 选择期输入和账户。', '']
    (HERE/'REPORT_CN.md').write_text('\n'.join(lines), encoding='utf-8')


if __name__ == '__main__':
    main()
