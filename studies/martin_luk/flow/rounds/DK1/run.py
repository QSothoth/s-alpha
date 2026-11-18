"""Replay only the DK1 configuration frozen after the upstream ceiling."""
from collections import Counter
from dataclasses import replace
import gzip
import hashlib
import json
import math
from pathlib import Path
import statistics
import time
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.DN1 import run as dn
from studies.trader_data.symbols import match
from studies.trader_replication import systems
from studies.trader_replication.contract import Manifest, compare

from . import structure, upstream

OUT = upstream.OUT
ARMS = ('DK0', 'DK-a', 'DK-b')
CONTEXT = Path(__file__).parent


def freeze(path, upstream_result):
    rows = upstream_result['choices']
    chosen = upstream_result['chosen']
    assert upstream.label(upstream.select(rows)[0]) == chosen
    profile = json.loads((CONTEXT.parents[2]/'notes/TRADER_PROFILE.json').read_text())
    from studies.trader_replication.contract.profile import provenance_table
    lines = ['# DK1 账户预登记', '',
             '| 机制 | 环节 | 档案状态 | 出处 |', '|---|---|---|---|']
    for row in provenance_table(profile):
        lines.append('| ' + ' | '.join(row) + ' |')
    lines.extend(['', '上游规则与账户之前已完成的定义见 [适配表](ADAPTATION_CN.md) 和 [上游预登记](UPSTREAM_CN.md)。',
                  '', f'这次冻结的选股／信号／排序开关为 **{chosen}**。每位 0 表示回退 DN-b，1 表示采用 DK1 对应适配。',
                  *['- ' + d for d in upstream_result['decision']], '',
                  f'上游原始记录 SHA256 为 `{hashlib.sha256((OUT/"upstream.json").read_bytes()).hexdigest()}`。', '',
                  '| 版本 | 上游 | 资金与保护 |', '|---|---|---|',
                  '| DK0 | DN-b，000 | DN-b |',
                  f'| DK-a | {chosen} | DN-b |',
                  f'| DK-b | {chosen} | 1.5% 首仓、0.5% 整笔止损预算、试仓池 1%、11 仓、每日共 4 笔、毛敞口 1.2；收盘确认和 DN-b 保护 |',
                  '',
                  '- 所有组使用相同冻结行情、时点代理与交易费率。策略敞口写入独立 settings，比较契约的 costs 仅登记相同买卖、融资、融券费率。',
                  '- 11 种子与 DN1 相同。种子 0 无扰动，其余 `default_rng(1000+seed)` 各丢弃 2% 日×股票候选。每个种子的去票均从 DK0 各入场年最高盈利的非台账代码取一只，三组共用。去票数据仅用于集中度压力诊断。种子 0 在 L1 下重放作融资参照。',
                  '- DK0 原版 11 种子与 DN1 的 DN-b 原版逐笔校验 SHA256。L1 校验种子 0。上游回退全部三层时 DK-a 仍按相同规则、相同种子运行并检查逐笔相等。',
                  '- 方向按上游 K=4、段内权重日、吃到半段和本人行为距离报告。行为中本人未公开的项只报绝对数。仓数距离用 3–4，峰值用 11，年笔数/胜率用 423/940 和 24.6%/22.2%，持有天数 7 仅作精选样本定位。DK1 得分门槛为配对 Δ>3 且 Δ>2SE。',
                  '- 日 K 代价单列同根路径未知、收盘近似、入场止损过宽拒单及收盘破线跳空。分数、持仓和交易行为以原版种子等权，2024–25 均已用于研究。',
                  '- 十笔审查看种子 0 原版，固定取 DK0 最早两笔不同多头形态、DK-a 最早另两种/或首两笔、DK-b 最早的多头止损、证实加仓、减仓、段内多头、早期止损空头及其他最早空头。冲突时顺序递补。按实际订单对应的决策记录、K 线与成交列表核对。',
                  ''])
    with path.open('x') as file:
        file.write('\n'.join(lines))


def replay(x, theta, f, scores, layers, arm, seed, mask, excluded, fingerprint, leverage='L2.8'):
    small = arm == 'DK-b'
    trace = seed == 0 and not excluded and leverage == 'L2.8'
    capture = {}
    execution_inputs = upstream.H.J.execution_inputs
    make_order_filter = dn.order_filters

    def inputs(context, t, lev, level, fold, window):
        A, book, rules, metadata, gate, regime, dynamic = execution_inputs(context, t, lev, level, fold, window)
        if small:
            assert not rules.cap_adds_entry
            rules = replace(rules, max_open=11, max_new_all=structure.DAILY_LIMIT, max_new_long=structure.DAILY_LIMIT,
                            max_gross=min(rules.max_gross, 1.2), trial_pool_risk=.01, joint_confirm_days=2,
                            joint_confirm_position=0.)
            gate.rules = rules
        return A, book, rules, metadata, gate, regime, dynamic

    def order_filter(A, gate, mode, candidate_mask, omitted):
        # Save the decisions while retaining DN1's unchanged execution lane.
        with patch.object(dn, 'order_filters', make_order_filter):
            module = structure.Orders(gate, f, scores, layers, candidate_mask, omitted, small, trace=trace)
        capture['orders'] = module
        return module.morning, module.close, module.rejected

    def snapshot(A, book, rules, metadata, end, **kwargs):
        account, track = simulate(A, book, rules, metadata, end, **kwargs)
        capture['track'] = track
        return account, track

    simulate = dn.evaluator.simulate
    with (patch.object(upstream.H.J, 'execution_inputs', inputs),
          patch.object(dn, 'order_filters', order_filter),
          patch.object(dn.evaluator, 'simulate', snapshot)):
        row, ledger = dn.replay(x, theta, 'DN-b', seed, leverage, mask, excluded, fingerprint)
    row['arm'] = ledger['arm'] = arm
    row['layers'] = upstream.label(layers)
    row['leverage'] = ledger['leverage'] = 'L1' if leverage == 'L1' else 'L1.2' if small else 'L2.8'
    raw_manifest = Manifest.from_dict(row['manifest'])
    rules = row['settings']
    rate_id = systems.stock_costs(*(rules[k] for k in ('buy_cost', 'sell_cost', 'margin_rate', 'borrow_rate')))
    pool = raw_manifest.pool if not excluded else {'kind': 'hindsight', 'id': 'DK0 top non-ledger code excluded by year'}
    row['manifest'] = replace(raw_manifest, costs=rate_id, pool=pool, tool='DK1').to_dict()

    orders = capture['orders']
    trades = ledger['trades']
    long = [t for t in trades if t['side'] > 0]
    setup = Counter(orders.setups[t['entry'], t['code']] for t in long)
    row['setups'] = dict(setup)
    row['short_count'] = len(trades)-len(long)
    row['adds'] = dict(positions=sum(any(e['action'] == 'add' for e in t['executions']) for t in long),
                       sizes=sum(e['action'] == 'add' for t in long for e in t['executions']))
    row['stop_over_2r'] = sum(t['why'] in dn.STOPS and t['r'] < -2 for t in long)
    row['mean_holdings'] = statistics.fmean(capture['track']['open'])
    assert row['max_daily'] <= rules['max_new_all']
    assert row['max_holdings'] <= rules['max_open']
    row['mean_gross'] = statistics.fmean(capture['track']['gross'])
    if trace:
        ledger['code_trace'] = capture['track']['daily_long_stops']
        ledger['entry_notes'] = [dict(ticker=t['code'], day=t['entry'], **orders.entry_notes[t['entry'], t['code']])
                                 for t in long]
    return row, ledger


def compare_pairs(rows, mode, arm):
    pairs = []
    for seed in dn.SEEDS:
        candidate, reference = (rows[arm_name, seed, mode] for arm_name in (arm, 'DK0'))
        pair = compare((Manifest.from_dict(candidate['manifest']), candidate),
                       (Manifest.from_dict(reference['manifest']), reference), lambda r: r['score']['score'])
        assert pair['kind'] == ('promotable' if mode == 'original' else 'diagnostic'), pair
        pairs.append(pair)
    differences = [p['delta'] for p in pairs if p['delta'] is not None]
    if differences:
        mean = statistics.fmean(differences)
        se = statistics.stdev(differences)/math.sqrt(len(differences))
    else:
        mean = se = None
    return dict(pairs=pairs, mean=mean, se=se, passes=mean is not None and mean > 3 and mean > 2*se)


def main():
    dn.resources(OUT)
    u = json.loads((OUT/'upstream.json').read_text())
    layers = tuple(v == '1' for v in u['chosen'])
    prereg = CONTEXT/'PREREG_CN.md'
    assert prereg.is_file(), 'Freeze the selected account configuration before replay'
    assert hashlib.sha256((OUT/'upstream.json').read_bytes()).hexdigest() in prereg.read_text()
    source_files = [CONTEXT/name for name in ('ADAPTATION_CN.md', 'UPSTREAM_CN.md', 'PREREG_CN.md',
                    'structure.py', 'upstream.py', 'run.py', 'test_timing.py')]
    source_files.extend(Path(module.__file__) for module in (dn, dn.harness, dn.harness.J, dn.evaluator, dn.system))
    sha = dn.harness.J.Q.sha
    fingerprint = dn.harness.J.Q.digest({str(p.relative_to(Path.cwd())): sha(p) for p in source_files})
    baseline = {}
    with (OUT.parent/'dn1/runs.jsonl').open() as f:
        for line in f:
            row = json.loads(line)
            if row['arm'] == 'DN-b' and row['mode'] == 'original':
                baseline[row['seed'], row['leverage']] = row['ledger_sha256']

    start = time.monotonic()
    with ((OUT/'runs.jsonl').open('x') as runs, (OUT/'ledgers.jsonl.gz').open('xb') as raw,
          gzip.open(raw, 'wt', compresslevel=3) as ledgers, (OUT/'results.json').open('x') as final):
        x = upstream.open_selection()
        f, scores, bands = upstream.prepare(x)
        assert bands == u['bands']
        own = {code for r in x['rows'] if (code := match(r['ticker'], x['codes'])) is not None}
        theta = dn.harness.config({})
        results = {}
        parity = 0

        def one(arm, seed, mask, excluded, leverage):
            nonlocal parity
            dn.resources(OUT)
            applied = upstream.BASE if arm == 'DK0' else layers
            row, ledger = replay(x, theta, f, scores, applied, arm, seed, mask, excluded, fingerprint, leverage)
            if arm == 'DK0' and not excluded:
                assert ledger['sha256'] == baseline[seed, leverage], (seed, leverage, ledger['sha256'])
                parity += 1
            dn.write_row(runs, row)
            dn.write_row(ledgers, ledger)
            print(arm, seed, row['mode'], row['leverage'], round(row['score']['score'], 3),
                  f'RSS {row["rss_mib"]:.0f} MiB', flush=True)
            return row, ledger['trades']

        for seed in dn.SEEDS:
            mask = None if seed == 0 else np.random.default_rng(1000+seed).random(x['A']['close'].shape) < .02
            excluded = {}
            for mode in ('original', 'removed'):
                for arm in ARMS:
                    row, trades = one(arm, seed, mask, excluded, 'L2.8')
                    results[arm, seed, mode] = row
                    if arm == 'DK0' and mode == 'original':
                        removal = dn.excluded_codes(trades, own)
                        assert set(removal) == set(dn.YEARS)
                    if arm == 'DK-a' and layers == upstream.BASE:
                        assert row['ledger_sha256'] == results['DK0', seed, mode]['ledger_sha256']
                    del trades
                excluded = removal
        cash = [one(arm, 0, None, {}, 'L1')[0] for arm in ARMS]
        comparisons = {mode: {arm: compare_pairs(results, mode, arm) for arm in ARMS[1:]}
                       for mode in ('original', 'removed')}
        dn.write_row(final, dict(accounts=len(results), DK0_DNb_parity=parity, L1=cash, comparisons=comparisons,
            chosen=u['chosen'], frozen_inputs=x['pins'], cache_files=dn.harness.cache_manifest()['files'],
            panel_codes=len(x['codes']), ledger_codes_mapped=len(own), ledger_codes=len({r['ticker'] for r in x['rows']}),
            segments=len(x['snap']['legs']), reachable_segments=sum(g['code'] in x['ci'] for g in x['snap']['legs']),
            config=theta, fingerprint=fingerprint, bands=bands, seconds=time.monotonic()-start))


if __name__ == '__main__':
    main()
