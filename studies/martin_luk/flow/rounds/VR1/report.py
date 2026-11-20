"""Reconcile the sealed accounts and report matched selection-period differences."""
from collections import Counter, defaultdict
from itertools import product
from math import fsum, isclose, sqrt
import re
from statistics import fmean, stdev
from unittest.mock import patch

from studies.martin_luk.flow.rounds.DN1.review import score_audit
from studies.martin_luk.flow.rounds.E2E1.report import score_lines, show, table
from studies.martin_luk.flow.rounds.E2E19.report import SPIRIT, TITLES, metrics, taste_rows
from studies.martin_luk.flow.rounds.E2E20.report import NAMES, entry_table
from studies.martin_luk.flow.rounds.E2E21.report import HARD_LABELS, label
from studies.martin_luk.flow.rounds.LK1 import likeness

from .run import (
    ACCOUNTS, ARMS, BASE, CLOSE, COMPARISONS, EXPECTED, LEDGERS, LEVELS, PATHS,
    OUT, PERIOD, PRIOR, SEEDS, base, compare_pair, e19, e21, ea, prepare,
)

PAIRED_GROUPS = tuple(product(ARMS[1:], LEVELS, PATHS))
REQUIRED = 'v4', 'coverage_2024', 'coverage_2025'
DISPLAY = {
    'v4': ('v4', 1), 'coverage_2024': ('覆盖 2024', 1), 'coverage_2025': ('覆盖 2025', 1),
    'half': ('半段', 1), 'money_share': ('段内资金', 100), 'compound': ('两年累计', 100),
    'drawdown': ('最大回撤', 100), 'mean_win': ('平均赢', 100), 'payoff': ('盈亏比', 1),
    'winner_peak': ('赢家仓位', 100), 'holding': ('持仓均值', 1),
}


def paired_stats(pairs):
    assert {p['candidate'][2] for p in pairs} == set(SEEDS) and len(pairs) == len(SEEDS)
    stats = {}
    for name in DISPLAY:
        records = [pair['metrics'][name] for pair in pairs]
        differences = [r['candidate'] - r['reference'] for r in records]
        stats[name] = dict(mean=fmean(differences), se=stdev(differences)/sqrt(len(differences)),
                           positive=sum(d > 0 for d in differences))
    base_losses = {p['reference'][2] for p in pairs if p['metrics']['compound']['reference'] < 0}
    trial_losses = {p['candidate'][2] for p in pairs if p['metrics']['compound']['candidate'] < 0}
    new_losses = sorted(trial_losses - base_losses)
    blocked = [DISPLAY[key][0] for key in REQUIRED if stats[key]['mean'] <= 0]
    return dict(metrics=stats, baseline_losses=sorted(base_losses), losses=sorted(trial_losses),
                new_losses=new_losses, blocked=blocked, advances=not (blocked or new_losses))


def reconcile(row, ledger, context):
    trades, curve = ledger['trades'], ledger['curve']
    days = set(curve['days'])
    assert len(days) == len(curve['days']) and sorted(days) == curve['days']
    assert likeness.measure(ledger, row) == row['likeness']
    assert likeness.annual_stats(trades) == row['trade_stats']
    assert ea.dn.period_results(curve) == row['periods']
    with ea.coverage_origin(context, PERIOD[0]):
        score_audit(ledger, row, context)
    assert ea.summarize(row) == row['summary']
    assert e19.hard_lines(row) == row['hard']
    buy, sell = (row['settings'][k] for k in ('buy_cost', 'sell_cost'))
    end_fees = []
    events = 0
    for trade in trades:
        net_shares, cash = 0., 0.
        assert trade['side'] == 1
        executed = trade['executions']
        assert executed[0]['action'] == 'entry' and executed[0]['time'] == trade['entry']
        assert executed[-1]['action'] == trade['why'] and executed[-1]['time'] == trade['exit']
        for event in executed:
            price, size, action, day = (event[k] for k in ('price', 'shares', 'action', 'time'))
            assert day in days and trade['entry'] <= day <= trade['exit'] and price > 0 and size > 0
            opening = action in ('entry', 'add')
            net_shares += size if opening else -size
            cash += size*price*(-(1+buy) if opening else (1-sell))
            if action == 'end':
                end_fees.append(size*price*sell)
            else:
                events += 1
        assert abs(net_shares) < 1e-9 and isclose(cash, trade['pnl'], abs_tol=1e-9)
    error = abs(fsum(t['pnl'] for t in trades) + fsum(end_fees) - ledger['margin']
                - (curve['equity'][-1] - 1))
    assert error < 1e-8
    return dict(trades=len(trades), events=events, end_marks=len(end_fees), error=error)


def difference(summary, key):
    s = summary['metrics'][key]
    multiplier = DISPLAY[key][1]
    return f'{s["mean"]*multiplier:+.2f} ± {s["se"]*multiplier:.2f}（{s["positive"]}/{len(SEEDS)}）'


def render(groups, paired):
    stats = {k: metrics(v) for k, v in groups.items()}
    deltas, spirit_changes = [], []
    for arm, level, path in PAIRED_GROUPS:
        p = paired[arm, level, path]
        text = '／'.join(f'{p["metrics"][key]["mean"]:+.2f}' for key in REQUIRED)
        deltas.append(f'{label(arm, path)} {level} {text}')
        before = stats[PRIOR, level, path]
        after = stats[arm, level, path]
        changes = [f'{s[0]}{"达标" if b else "跌出标尺"}'
                   for s, a, b in zip(SPIRIT, before['passes'], after['passes'], strict=True) if a != b]
        detail = '、'.join(changes) or '达标项相同'
        spirit_changes.append(f'{label(arm, path)} {level} {before["fit"]}/8→{after["fit"]}/8（{detail}）')
    advances = {(arm, level): all(paired[arm, level, path]['advances'] for path in PATHS)
                for arm, level in product(ARMS[1:], LEVELS)}
    winners = [arm for arm in ARMS[1:] if all(advances[arm, level] for level in LEVELS)]
    verdict = ('两档均达到 VR1 替换条件的配置为 ' + '、'.join(winners) if winners
               else '保留 K-pre，两项变体均未满足跨两档的替换条件')
    keyed = {(label(arm, path), level): rows for (arm, level, path), rows in groups.items()}
    keyed_stats = {(label(arm, path), level): value for (arm, level, path), value in stats.items()}
    labeled = {(name, level, False): rows for (name, level), rows in keyed.items()}
    names = {name: name for name, _ in keyed}
    with patch.dict(NAMES, names), patch.dict(TITLES, names):
        lk1_table = entry_table(keyed, keyed_stats)
        taste = list(taste_rows(labeled))
    hard = []
    for (arm, level, path), rows in groups.items():
        for row in rows:
            failed = [HARD_LABELS[k] for k, ok in row['hard'].items() if not ok]
            if failed:
                hard.append([label(arm, path), level, row['seed'], '、'.join(failed),
                             show(row['summary']['compound'], '+.2%')])
    body = [
        '# VR1 · C-50 与 X-2c 配对复核',
        '相对同档同口径 K-pre 的 11 种子配对均值差（v4／2024 覆盖／2025 覆盖，单位为分）为 '
        + '、'.join(deltas) + '。',
        '神似标尺达标变化为 ' + '、'.join(spirit_changes)
        + '，平均赢、盈亏比、赢家仓位、持仓和回撤的数值见首表。',
        verdict + '。',
        '## LK1 像不像他与神似标尺',
        lk1_table,
        '括号内为相对 Martin 公开值或区间的差。神似标尺按档内种子均值判断，✓ 为达标。'
        '两年都赚钱要求两年度均值各为正。收盘仓位含价格漂移，30% 硬线按主动成交后的仓位判断。',
        '## 逐种子配对',
        '表内为候选减 K-pre 的配对均值 ± 样本标准误，括号内是严格正差的种子数。'
        '标准误衡量同一市场路径上成交掩码扰动的离散程度。收益、回撤、资金与仓位差用百分点。',
        table(['配置与口径', '档', *(DISPLAY[k][0] for k in REQUIRED), '半段', '段内资金', '两年累计', '最大回撤'], [
            [label(arm, path), level,
             *[difference(paired[arm, level, path], k) for k in (*REQUIRED, 'half', 'money_share', 'compound', 'drawdown')]]
            for arm, level, path in PAIRED_GROUPS
        ]),
        table(['配置与口径', '档', '平均赢', '盈亏比', '赢家仓位', '持仓均值'], [
            [label(arm, path), level,
             *[difference(paired[arm, level, path], k) for k in ('mean_win', 'payoff', 'winner_peak', 'holding')]]
            for arm, level, path in PAIRED_GROUPS
        ]),
        '## 按档判定',
        table(['配置', '档', '原文口径未达项', '保护口径未达项', '该档判定'], [
            [arm, level, *[
                '、'.join(p['blocked'] + (['新增亏损种子 ' + '、'.join(map(str, p['new_losses']))]
                                          if p['new_losses'] else [])) or '全部满足'
                for path in PATHS for p in (paired[arm, level, path],)
            ], '前进' if advances[arm, level] else '保留 K-pre']
            for arm, level in product(ARMS[1:], LEVELS)
        ]),
        '亏损以两年累计净收益小于零定义，新增指同一口径同一种子由非负转负。'
        '分数按 2024 和 2025 年度覆盖分分别判定。两种口径均须满足三项均值严格上升且无新增亏损。',
        '## 账户原值与公开段资金',
        table(['配置与口径', '档', 'v4', '2024／25 覆盖', '半段', '段内资金', '2024 收益', '2025 收益',
               '两年累计', '最大回撤', '两年累计亏损种子', '守全部硬线'], [
            [label(arm, path), level, show(m['v4']), '／'.join(map(show, m['coverage'])),
             show(m['half']), show(m['money_share'], '.2%'),
             *[show(x, '+.2%') for x in (*m['annual'], m['compound'])], show(m['drawdown'], '.2%'),
             '、'.join(str(r['seed']) for r in rows if r['summary']['compound'] < 0) or '无',
             f'{sum(all(r["hard"].values()) for r in rows)}/{len(rows)}']
            for (arm, level, path), rows in groups.items() for m in (stats[arm, level, path],)
        ]),
    ]
    if hard:
        body.append(table(['配置与口径', '档', '种子', '未达硬线', '两年累计'], hard))
    body.extend([
        table(['配置与口径', '档', '年', '合并 v4', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'],
              score_lines(labeled)),
        table(['配置与口径', '档', '前三赢单前夜成交额中位（百万美元）', '前三赢单前夜 ADR 中位',
               '前三赢单碰到公开段', '前三赢单占总赢利', '2025 段内账户贡献', '2025 段外账户贡献', '2025 半段'],
              taste),
        '原文首仓在入场日收盘后启用入场日 Low。参考行在首仓成交后启用前日 Low，同日止损所得最后入账。'
        'C-50 只改入场日 CLoc 阈值，X-2c 只改达到 2R 后的普通 21EMA 离场。'
        'E8-c 使用确认日收盘代理，沿用历史原值。R-idx 冻结名单含事后成分，PF1 在选择期合并拟合。'
        '合同将这些配对标为诊断，保留正式差分为空。这里的差值取自合同核对后的同口径两侧读数。',
        '[预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · [逐种子合同记录](comparisons.jsonl) · [运行清单](manifest.json)',
    ])
    return '\n\n'.join(body)+'\n'


def main():
    base.require_systemd_limits()
    out = OUT
    manifest = ea.reading(out/'manifest.json')
    assert tuple(manifest['period']) == PERIOD
    assert all(ea.Q.sha(out/name) == sha for name, sha in manifest['outputs'].items())
    rows, groups = {}, defaultdict(list)
    for row in ea.read_rows(out/ACCOUNTS):
        key = e21.identity(row)
        assert key not in rows
        rows[key] = row
        groups[key[0], key[1], key[-1]].append(row)
    assert rows.keys() == EXPECTED and len(rows) == manifest['count']
    groups = {k: sorted(groups[k], key=lambda r: r['seed']) for k in
              (*product(ARMS, LEVELS, PATHS), *((BASE, level, CLOSE) for level in LEVELS))}
    context, *_ = prepare()
    assert context['pins'] == manifest['pins']
    reviewed, totals, error = set(), Counter(), 0.
    for ledger in ea.read_rows(out/LEDGERS):
        key = e21.identity(ledger)
        assert key not in reviewed
        findings = reconcile(rows[key], ledger, context)
        error = max(error, findings.pop('error'))
        totals.update(findings)
        fills = rows[key].get('vr1_audit', {})
        totals['first_day_stops'] += fills.get('first_day_stops', 0)
        totals['trail'] += fills.get('trail', 0)
        reviewed.add(key)
    assert reviewed == rows.keys()

    pair_groups, paired_keys = defaultdict(list), set()
    for pair in ea.read_rows(out/COMPARISONS):
        key, control = tuple(pair['candidate']), tuple(pair['reference'])
        assert key not in paired_keys and control == (PRIOR, *key[1:])
        assert ea.Q.digest(pair) == ea.Q.digest(compare_pair(rows[key], rows[control]))
        pair_groups[key[0], key[1], key[-1]].append(pair)
        paired_keys.add(key)
    assert paired_keys == {k for k in EXPECTED if k[0] in ARMS[1:]}
    paired = {k: paired_stats(v) for k, v in pair_groups.items()}
    test_notes = []
    for log in sorted(out.glob('test-*.log')):
        status = re.findall(r'^Ran .*|^OK.*|^FAILED.*', log.read_text(encoding='utf-8'), re.M)
        if status:
            test_notes.append(f'- {log.name} · ' + ' · '.join(status))
    source = manifest['counts']
    review = '\n\n'.join([
        '# VR1 · 自审',
        f'核对 {len(reviewed)} 个账户。K-pre 原文 22 个沿 E2E19，保护 22 个沿 E2E21，'
        f'E8-c 收盘代理 22 个沿 E2E19，C-50 和 X-2c 共重放 {source["vr1"]} 个。'
        f'其中 {len(manifest["reproduced"])} 个与封存重叠账户的逐笔账本摘要、v4 分项、交易统计、LK1 与硬线一致。',
        f'逐账户从磁盘复核账本摘要和报告行，重算交易统计、年度收益、回撤、冻结分项与硬线。'
        f'核对 {totals["trades"]:,} 笔交易、{totals["events"]:,} 次实际模拟成交及 '
        f'{totals["end_marks"]:,} 次期末合成标记的股数与费后现金流。'
        f'已平净损益加回期末合成卖出费、扣除融资后与期末净值核对，最大误差 {error:.3g} 个初始净值单位。',
        f'K-pre、C-50、X-2c 逐笔核对前夜挂单、日 K 成交价、保护及收盘信号时点。'
        f'参考口径有 {totals["first_day_stops"]:,} 次首仓成交日保护退出，'
        f'X-2c 有 {totals["trail"]:,} 次连续两日确认退出。{len(paired_keys)} 对合同重算一致，'
        '同档同种子核对股票池、行情、场景、时点、费用、设置和成交掩码。日 K 无法区分同日真实成交先后。',
        '研究输入使用 2023 暖机及 2024–25 选择期。QQQ、SPY、IWM 无预读地停在 2025-12-31，'
        '只对选择期读数计算摘要，随后锁定原始混期路径。用封存的逐日指数闸门核对回放。'
        '台账从已封存的选择期上下文读取。未读取 2026 行情、交易或留出结果，未对含 2026 数据的源文件做整文件哈希。'
        '全部测试使用选择期守卫。回放单进程、CPU 1／80%、850 MiB 内存上限及无交换。',
        f'回放峰值 RSS {manifest["peak_rss_mib"]:.1f} MiB。首次运行的设置对比遇到 JSON 数组与运行时元组的表示差异，'
        '改用既有轮次的规范摘要后完整重跑。',
        '## 选择期测试\n\n' + '\n'.join(test_notes),
        '[运行清单](manifest.json) · [账户](accounts.jsonl) · [压缩账本](ledgers.jsonl.gz) · [合同记录](comparisons.jsonl)',
    ])+'\n'
    (out/'REPORT_CN.md').write_text(render(groups, paired), encoding='utf-8')
    (out/'SELF_REVIEW_CN.md').write_text(review, encoding='utf-8')
    base.pools.DUMP(out/'verification.json', dict(
        accounts=len(reviewed), comparisons=len(paired_keys), ledger_totals=totals, max_cash_error=error,
        paired=[dict(arm=k[0], leverage=k[1], path=k[2], **p) for k, p in paired.items()],
        reports={file: ea.Q.sha(out/file) for file in ('REPORT_CN.md', 'SELF_REVIEW_CN.md')},
    ))
    print(f'Verified {len(reviewed)} accounts and {len(paired_keys)} matched pairs.', flush=True)


if __name__ == '__main__':
    main()
