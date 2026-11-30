"""Rescore saved selection accounts; never load the holdout period."""
from collections import defaultdict
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path

import numpy as np

from studies.trader_replication import funnel
from studies.trader_replication.rflow import profile, rounds, scoring, versions

FLOW = Path(__file__).resolve().parent
ROOT = FLOW.parents[2]
YEARS = ('2024', '2025')
SOURCES = {
    'v1': ('studies/martin_luk/workflow/rounds/WF02/work/v1_replay.json', 'record'),
    'v2': ('studies/martin_luk/workflow/rounds/WF05/work/J3.json', 'record'),
    'v3': ('studies/martin_luk/flow/rounds/R003/work/selection-account-S1.json', 'baseline'),
    'v4': ('studies/martin_luk/flow/rounds/R003/work/selection-account-S1.json', 'candidate'),
    'v5': ('studies/martin_luk/flow/rounds/R020/work/selection-account-M2.json', 'candidate'),
}


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def inputs(state):
    folder = rounds.input_path(FLOW, state['rounds']['R020'])
    pinned = state['rounds']['R020']['input_sha256']
    source = folder/'selection-inputs.json'
    if sha(source) != pinned['selection-inputs.json']:
        raise ValueError('selection input SHA differs from R020')
    snapshot = profile.read(source)
    if snapshot['end'] != '2025-12-31' or max(snapshot['calendar']) > snapshot['end']:
        raise ValueError('selection inputs exceed cutoff')
    panel = Path(snapshot['panel'])
    A = {}
    for name in ('days', 'codes', 'close'):
        path = panel/(name+'.npy')
        if sha(path) != pinned['selection-panel/'+name+'.npy']:
            raise ValueError('selection panel SHA differs: '+name)
        A[name] = np.load(path, mmap_mode='r')
    if list(map(str, A['days'])) != snapshot['calendar']:
        raise ValueError('selection calendar differs')
    return snapshot, A


def read_account(path, key):
    account = profile.read(path)[key]
    days = account['curve']['days']
    if not days or max(days) > '2025-12-31' or any(t['entry'] > '2025-12-31' or
            t['exit'] > '2025-12-31' for t in account['trades']):
        raise ValueError('account exceeds selection cutoff: '+str(path))
    return account


def rescore(account, reference, A, legs, minimum=.1, full=.5):
    record = deepcopy(reference)
    per_leg = funnel.effective_coverage(A, account, legs, min_weight=minimum, full_capture=full)
    previous = 1.
    for year in YEARS:
        row = record['annual'][year]
        equity = [v for d, v in zip(account['curve']['days'], account['curve']['equity']) if d.startswith(year)]
        trades = [t for t in account['trades'] if t['entry'].startswith(year)]
        stats = funnel.trade_stats(trades, invested=True)
        if (not equity or len(trades) != row['trades'] or stats['closed'] != row['closed'] or
                abs(equity[-1]/previous-1-row['return']) > 1e-6 or
                (stats['win'] is not None and row['win'] is not None and
                 abs(stats['win']-row['win']) > 1e-6) or
                (stats['payoff'] is not None and row['payoff'] is not None and
                 abs(stats['payoff']-row['payoff']) > 1e-6)):
            raise ValueError('account does not match recorded annual evidence: '+year)
        previous = equity[-1]
        selected = [part for leg, part in zip(legs, per_leg) if leg['first_date'].startswith(year)]
        if sorted(x['key'] for x in selected) != sorted(row['segment_ids']):
            raise ValueError('account segment set differs: '+year)
        known = all(item['score'] is not None for item in selected) and bool(selected)
        row['payoff_invested'] = stats['payoff_invested']
        row['effective_coverage'] = sum(item['score'] for item in selected)/len(selected) if known else None
        row['capture_full_count'] = sum(item['capture'] >= full for item in selected) if known else None
    return record, per_leg


def segment_details(account, A, legs, measures, costs):
    calendar = list(map(str, A['days']))
    di, ci = {d:i for i,d in enumerate(calendar)}, {str(c):i for i,c in enumerate(A['codes'])}
    rows = []
    for leg, measure in zip(legs, measures):
        code, start, end = leg['code'], leg['first'], leg['peak']
        events = defaultdict(list)
        trades = [t for t in account['trades'] if t['side'] == 1 and t['code'] == code]
        for trade in trades:
            for event in trade['executions']:
                if event['action'] != 'end':
                    events[event['time']].append(event)
        shares = sum(e['shares']*(1 if e['action'] in ('entry', 'add') else -1)
                     for day, fills in events.items() if day < calendar[start] for e in fills)
        prior = shares*float(A['close'][start-1, ci[code]])
        cash = 0.
        for i in range(start, end+1):
            for e in events[calendar[i]]:
                buy = e['action'] in ('entry', 'add')
                amount = e['price']*e['shares']
                shares += e['shares']*(1 if buy else -1)
                cash += (-amount*(1+costs['buy_cost']) if buy else amount*(1-costs['sell_cost']))
        mark = max(0., shares)*float(A['close'][end, ci[code]])
        entries = [t['entry'] for t in trades if t['entry'] <= calendar[end] and t['exit'] >= calendar[start]]
        exits = [t for t in trades if calendar[start] <= t['exit'] <= calendar[end] and t['why'] != 'end']
        attempts = [a for a in account.get('attempts', []) if a['code'] == code and
                    calendar[start] <= a['day'] <= calendar[end] and
                    a.get('side', 1) > 0 and not a.get('kind', '').startswith('s_')]
        rows.append({**measure, 'start': calendar[start], 'peak': calendar[end],
                     'first_entry': min(entries) if entries else None,
                     'pnl': cash+mark-prior, 'attempts': len(attempts),
                     'last_exit': max(exits, key=lambda t:t['exit'])['why'] if exits else None})
    return rows


def text(value, spec='.2f'):
    return format(value, spec) if value is not None else '—'


def main():
    cfg, state = profile.load(FLOW, selection_only=True), rounds.state(FLOW)
    if tuple(map(str, cfg['selection_years'])) != YEARS or state['current_version'] != 'v5':
        raise ValueError('unexpected selection years or current version')
    snapshot, A = inputs(state)
    legs = snapshot['legs']
    rules = profile.read(FLOW/'frozen/merge/R020_M2.json')['rules']
    saved = {v['version']: v for v in state['versions']}
    evidence = {'cutoff': snapshot['end'], 'legs_sha256': cfg['legs']['sha256'],
                'coverage_min_weight': .1, 'coverage_full_capture': .5, 'versions': {}}
    records, scores, measurements = {}, {}, {}
    for name in ('v0', 'v1', 'v2', 'v3', 'v4', 'v5'):
        reference = versions.selection_account(saved[name], cfg, FLOW)
        old = scoring.match_score(reference, cfg, standard='v3')
        if name in SOURCES:
            relative, key = SOURCES[name]
            path = ROOT/relative
            account = read_account(path, key)
            record, measured = rescore(account, reference, A, legs)
            measurements[name] = measured
            if name == 'v5':
                detail = segment_details(account, A, legs, measured, rules)
                by_key = {x['key']: x for x in profile.read(FLOW/'overview-account-v5.json')['segments']}
                for item in detail:
                    item['peak_held'] = by_key[item['key']]['peak_held']
            evidence['versions'][name] = {'source': relative, 'account_key': key, 'sha256': sha(path),
                'annual': {year: {key: record['annual'][year].get(key) for key in
                           ('segment_ids', 'peak_pending', 'effective_coverage', 'capture_full_count', 'payoff_invested')}
                           for year in YEARS}}
            if name == 'v5':
                evidence['versions'][name]['segments'] = measured
            del account
        else:
            record = reference
        records[name] = record
        scores[name] = (old, scoring.match_score(record, cfg, standard='v4'))
    evidence['candidates'] = {}
    candidates = []
    for rid in ('R015', 'R018', 'R020'):
        plan = profile.read(FLOW/'rounds'/rid/'plan.json')
        for name in plan['candidates']:
            work = FLOW/'rounds'/rid/'work'
            account_path, record_path = work/f'selection-account-{name}.json', work/f'selection-{name}.json'
            if not account_path.is_file() or not record_path.is_file():
                candidates.append((rid, name, None, None, '缺逐笔账户或选择期评分记录'))
                continue
            account = read_account(account_path, 'candidate')
            candidate, _ = rescore(account, profile.read(record_path)['record'], A, legs)
            decision = scoring.accept_by_score(candidate, records['v5'], cfg)
            candidates.append((rid, name, decision['candidate'], decision['gain'], None))
            evidence['candidates'][rid+'/'+name] = {'source': str(account_path.relative_to(ROOT)),
                'sha256': sha(account_path), 'score': decision['candidate']['score'], 'gain': decision['gain']}
            del account
    profile.write(FLOW/'matching-v4.json', evidence)

    lines = ['# 匹配度 v4 选择期事后重算', '',
        '依据用户 2026-11-12 要求 owner 复核本轮迭代真实效果并完善后再开下一轮；衡量标准由 owner 确定（2026-11-11 授权）。只使用已保存的 2024–2025 选择期账户和原有截断行情，不重跑候选、不读取留出记录。v3、v4 在同一批 9 段和 19 段上比较，2025 另有 3 段待定。原判和旧报告不改。', '',
        '执行偏差：最初运行既有测试和原全景生成器时，程序整文件加载了包含留出部分的历史结果。第一次全量测试还短暂启动了旧指标缓存重建，发现后中断，不能排除读取了留出期行情。这些内容未用于本次重算或候选比较；后续测试使用选择期读取保护。', '',
        '复现：`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 /opt/opend-us-options/.venv/bin/python -m studies.martin_luk.flow.rescore_v4`；依赖已保存的选择期账户与 R020 截断输入，逐一核对原年度收益、笔数与盈亏比。', '',
        '## 版本与年度分项', '', '| 版本 | 标准 | 两年平均 | 年份 | 年度分 | 收益 | 覆盖 | 盈亏比 | 胜率 | 多空 |', '|---|---|---:|---|---:|---:|---:|---:|---:|---:|']
    for name in scores:
        for standard, result in zip(('v3','v4'), scores[name]):
            for year in YEARS:
                annual = result['annual'][year]
                parts = [text(annual['parts'][key]['score']) for key in ('return','coverage','payoff','win','short')]
                lines.append(f"| {name} | {standard} | {text(result['score'])} | {year} | {text(annual['score'])} | " + ' | '.join(parts) + ' |')
    lines += ['', '## 选择期证据', '', '| 版本 | 年份 | 收益 | 有效覆盖均分 | 吃到半段 / 已完成 | 峰前持有（旧） | 盈亏比 / 累计投入 |', '|---|---|---:|---:|---:|---:|---:|']
    for name, record in records.items():
        for year in YEARS:
            row = record['annual'][year]
            count = row.get('capture_full_count')
            lines.append(f"| {name} | {year} | {text(row['return'], '+.2%')} | {text(row.get('effective_coverage'), '.2%')} | {str(count)+'/'+str(row['segments']) if count is not None else '—'} | {row['peak_held']}/{row['segments']} | {text(row.get('payoff_invested'))} |")
    lines += ['', 'v0 没有找到单独截断到选择期末的完整成交和权益曲线，故有效覆盖与投入盈亏比均为缺失；不读取包含留出期的历史原始账户。其余版本来源及摘要见 `matching-v4.json`。段得分或收益所需凭据缺失时对应年度不计总分；多空本人样本不足的年份不计该项。', '',
              '## v5 逐段', '', '段涨幅为峰日收盘 / 起涨日前收盘减一；吃到比例按对数涨幅计算并截到 0–100%。段内盈亏按成交净现金流（含固定成交费用）和期初、期末收盘持仓估值计算，以初始账户权益为单位；融资费用不按单段分配。首次买入包含段初已持仓的入场；尝试计窗口内实际进入引擎的多头入场尝试。', '',
              '| 段 | 起涨 | 峰值 | 段涨幅 | 首次买入 | 吃到比例 | 最大收盘仓位 / 权益 | 段内盈亏 | 多头尝试 | 最后离场原因 | 峰前持有（旧） |', '|---|---|---|---:|---|---:|---:|---:|---:|---|---|']
    for item in detail:
        gain = math.exp(item['gain'])-1 if item['gain'] is not None else None
        lines.append(f"| {item['key'].split(':')[0]} | {item['start']} | {item['peak']} | {text(gain, '.1%')} | {item['first_entry'] or '—'} | {text(item['capture'], '.1%')} | {text(item['max_weight'], '.1%')} | {text(item['pnl'], '+.4f')} | {item['attempts']} | {item['last_exit'] or '—'} | {'是' if item['peak_held'] else '否'} |")
    missing = [(name, x['key'], x.get('missing')) for name, rows in measurements.items() for x in rows if x['score'] is None]
    lines += ['', '缺凭据段：' + ('；'.join(' / '.join(str(v) for v in x) for x in missing) if missing else '无') + '。', '',
              '## 参数敏感性（仅报告）', '', '| 版本 | 最低仓位 | 半段满分线 | 2024 有效覆盖 | 2025 有效覆盖 | 两年总分 |', '|---|---:|---:|---:|---:|---:|']
    for name in ('v4','v5'):
        path, key = SOURCES[name]
        account = read_account(ROOT/path, key)
        for minimum in (.05,.10,.15):
            for full in (1/3, .5, 2/3):
                record, _ = rescore(account, records[name], A, legs, minimum, full)
                result = scoring.match_score(record, cfg, standard='v4')
                lines.append(f"| {name} | {minimum:.0%} | {full:.2%} | {text(record['annual']['2024']['effective_coverage'], '.2%')} | {text(record['annual']['2025']['effective_coverage'], '.2%')} | {text(result['score'])} |")
        del account
    lines += ['', '## 已保留选择期账户的候选', '', '差值相对 v5 的 v4 两年平均；高出至少 2 分只标“待重新预登记并核验”，不改变原判，也不代表硬线和 G1 已重验。', '', '| 轮次 | 候选 | v4 均分 | 2024 | 2025 | 相对 v5 | 标记或缺失 |', '|---|---|---:|---:|---:|---:|---|']
    for rid, name, result, gain, missing_reason in candidates:
        mark = missing_reason or ('待重新预登记并核验' if gain is not None and gain >= 2-1e-12 else '—')
        lines.append(f"| {rid} | {name} | {text(result['score'] if result else None)} | {text(result['annual']['2024']['score'] if result else None)} | {text(result['annual']['2025']['score'] if result else None)} | {text(gain, '+.2f')} | {mark} |")
    gap = scores['v5'][1]['score'] - scores['v4'][1]['score']
    lines += ['', f"v4 标准下 v5 相对 v4 版本（R003/S1）{'仍高出至少 2 分' if gap >= 2-1e-12 else '未高出 2 分'}：{gap:+.2f} 分。v5 的原转正判定不变。", '']
    (FLOW/'RESCORE_V4_CN.md').write_text('\n'.join(lines), encoding='utf-8')
    print(json.dumps({'versions': {n: {'v3': a['score'], 'v4': b['score']} for n,(a,b) in scores.items()},
                      'full_capture': {y:records['v5']['annual'][y]['capture_full_count'] for y in YEARS},
                      'pending_candidates':[f'{r}/{n}' for r,n,_,g,_ in candidates if g is not None and g >= 2-1e-12],
                      'missing_segments':missing}, ensure_ascii=False))


if __name__ == '__main__':
    main()
