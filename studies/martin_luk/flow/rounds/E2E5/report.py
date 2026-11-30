"""Verify the sealed comparison and generate the E2E5 report."""

import argparse
from collections import Counter
import csv
import json
from math import isclose
from pathlib import Path
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import groups, hard_lines, score_lines, show, stats_lines, table
from studies.martin_luk.flow.rounds.E2E2.report import outcome_lines
from studies.martin_luk.flow.rounds.E2E2.run import compare_rows
from studies.martin_luk.flow.rounds.KN1.report import pair_summary
from studies.martin_luk.flow.rounds.LK1 import likeness

from .inputs import JOBS, OUT, ROOT, controls, ea, identity, read_rows
from .measure import SIGNALS, WINDOWS
from .run import ARMS, LEVELS, METRICS, SEEDS, YEARS, hard_lines as hard_check
from .signals import BASE, CANDIDATES, DRAWDOWN_EXIT, EXTENSION_EXIT, EXTENSION_TRIM, VOLUME_EXIT

MAIN = 'L2.8'


def unique_key(row):
    return row['arm'], *identity(row)


def verify(out):
    manifest = ea.reading(out/'manifest.json')
    assert all(ea.Q.sha(path) == value for path, value in manifest['sources'].items())
    assert all(ea.Q.sha(out/name) == value for name, value in manifest['outputs'].items())
    signal_seal = ea.reading(out/'signal-manifest.json')
    assert all(ea.Q.sha(path) == value for path, value in signal_seal['files'].items())
    rows = list(read_rows(out/'accounts.jsonl'))
    by_key = {unique_key(row): row for row in rows}
    expected = {(arm, pool, level, seed) for arm in ARMS for level in LEVELS
                for pool in ('full', 'L0', 'N1') for seed in (SEEDS if pool == 'full' else (0,))}
    assert by_key.keys() == expected and len(rows) == len(expected) == manifest['count']
    read = set()
    fills = Counter()
    base = controls()
    for ledger in read_rows(out/'ledgers.jsonl.gz'):
        key = unique_key(ledger)
        assert key not in read
        read.add(key)
        row = by_key[key]
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert ledger['curve']['days'][0] == '2024-01-02' and ledger['curve']['days'][-1] == '2025-12-31'
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        assert hard_check(row) == row['hard']
        arm, *case = key
        assert manifest['masks'][str(row['seed'])] == row['mask_sha256']
        if arm == BASE:
            assert row['ledger_sha256'] == base[tuple(case)]['ledger_sha256']
            assert row['summary'] == base[tuple(case)]['summary']
        else:
            control = by_key[(BASE, *case)]
            assert row['vs_ridx'] == compare_rows(row, control, METRICS)
            events = Counter(e['action'] for t in ledger['trades'] for e in t['executions']
                             if e['action'] in (VOLUME_EXIT, EXTENSION_TRIM, EXTENSION_EXIT, DRAWDOWN_EXIT))
            assert dict(events) == row['policy']['fills']
            fills.update(events)
            if arm == 'T-D' and not row['policy']['active_days']:
                assert row['ledger_sha256'] == control['ledger_sha256']
    assert read == expected

    post = Counter()
    with (JOBS/'e2e4'/'attribution-trades-2025.csv').open(encoding='utf-8') as file:
        for record in csv.DictReader(file):
            post[record['leverage'], int(record['seed'])] += float(record['post_segment'])
    half = Counter()
    with (JOBS/'e2e4'/'segments-by-seed.csv').open(encoding='utf-8') as file:
        for record in csv.DictReader(file):
            half[record['leverage'], int(record['seed'])] += record['half'] == 'True'
    for level in LEVELS:
        for seed in SEEDS:
            row = by_key[BASE, 'full', level, seed]
            assert isclose(row['attribution']['post_peak'], post[level, seed], abs_tol=2e-8)
            assert row['attribution']['half_2025'] == half[level, seed]
    assert len(post) == len(half) == 22
    return rows, dict(ledgers=len(read), archived_controls=len(base), e2e4_post_checks=len(post),
                      complete_pairs=len(CANDIDATES)*len(LEVELS)*len(SEEDS),
                      diagnostic_pairs=len(CANDIDATES)*len(LEVELS)*2, fills=dict(fills),
                      signal_rss_mib=signal_seal['peak_rss_mib'], account_rss_mib=manifest['peak_rss_mib'])


def likeness_table(full):
    body = []
    for arm in ARMS:
        lines = likeness.render({level: {r['seed']: r['likeness'] for r in full[arm, level, False]}
                                 for level in LEVELS}).splitlines()
        body.extend(f'| {arm} {line}' for line in lines[2:])
    return '\n'.join([f'| 方案 {lines[0]}', f'| --- {lines[1]}', *body])


def spirit_rows(full):
    for row, group in zip(stats_lines(full), full.values(), strict=True):
        winners = [t for seed in group for t in seed['taste']]
        yield [*row, show(median(t['turnover']/1e6 for t in winners), '.0f'),
               show(median(t['adr'] for t in winners), '.2%'),
               f'{sum(t["known_leg"] for t in winners)}/{len(winners)}',
               show(fmean(r['top3_share'] for r in group), '.2%')]


def signals_table(out):
    rows = []
    with (out/'signals-by-segment.csv').open(encoding='utf-8') as file:
        details = list(csv.DictReader(file))
    assert len(details) == 22*28*len(SIGNALS)*len(WINDOWS)
    for sample in ('2025', '2024–25'):
        for level in LEVELS:
            for signal in SIGNALS:
                windows = {window: [r for r in details if r['leverage'] == level and r['signal'] == signal
                                    and r['window'] == window and (sample == '2024–25' or r['year'] == sample)]
                           for window in WINDOWS}
                counts = []
                for window in WINDOWS:
                    records = windows[window]
                    counts.append(f'{sum(int(r["hits"]) for r in records)} / '
                                  f'{sum(int(r["hits"]) > 0 for r in records)} / '
                                  f'{sum(int(r["eligible"]) for r in records)}')
                before = [float(r['below_peak']) for r in windows['before'] if r['below_peak']]
                after = [float(r['below_peak']) for r in windows['after'] if r['below_peak']]
                exit_gap = [float(r['versus_exit']) for r in windows['after'] if r['versus_exit']]
                rows.append([sample, level, signal, *counts,
                             *[show(median(values) if values else None, '+.2%')
                               for values in (before, after, exit_gap)]])
    return table(['段首年份', '档', '信号', '峰前', '峰日', '峰后 10 日',
                  '峰前次开低于峰收', '峰后次开低于峰收', '峰后次开较实际终末价'], rows)


def outcome_attribution(full):
    for (arm, level, _), rows in full.items():
        average = lambda name: fmean(r['attribution'][name] for r in rows)
        yield [arm, level, *[show(average(k), '+.2%') for k in (
            'inside', 'outside', 'post_peak', 'finance', 'nov_dec_pp', 'nov_dec')],
               show(average('half_2025')), show(fmean(r['summary']['half'] for r in rows)),
               show(fmean(r['summary']['money_share'] for r in rows), '.2%')]


def execution_counts(full):
    for (arm, level, _), rows in full.items():
        count = lambda reason: sum(r.get('policy', {}).get('fills', {}).get(reason, 0) for r in rows)
        closes = sum(len(r.get('policy', {}).get('active_days', ())) for r in rows)
        yield [arm, level, *map(count, (VOLUME_EXIT, EXTENSION_TRIM, EXTENSION_EXIT, DRAWDOWN_EXIT)), closes]


def diagnostics(rows):
    indexed = {unique_key(r): r for r in rows}
    for pool in ('L0', 'N1'):
        for level in LEVELS:
            for arm in ARMS:
                row = indexed[arm, pool, level, 0]
                summary = row['summary']
                yield [pool, arm, level, show(summary['v4']), show(indexed[arm, 'full', level, 0]['summary']['v4']),
                       *[show(summary['annual'][year]['return_'], '+.2%') for year in YEARS],
                       show(summary['compound'], '+.2%'), show(summary['drawdown'], '+.2%'),
                       show(summary['worst_month'], '+.2%'), show(summary['half'], '.0f'),
                       show(row['attribution']['half_2025'], '.0f'), show(row['attribution']['post_peak'], '+.2%'),
                       show(row['attribution']['nov_dec_pp'], '+.2%')]


def pct_delta(pair, key):
    return f'{pair[key]["delta"]*100:+.2f}'


def comparison_table(pairs):
    rows = []
    for (arm, level), pair in pairs.items():
        score = pair['v4']
        delta = f'{score["delta"]:+.2f} ± {score["se"]:.2f}（{score["positive"]}/11）'
        if abs(score['delta']) < 3:
            delta += '，噪声内'
        rows.append([arm, level, delta, pct_delta(pair, 'post_peak'),
                     show(pair['half_2025']['delta'], '+.2f'), show(pair['half']['delta'], '+.2f'),
                     *[pct_delta(pair, key) for key in ('nov_dec_pp', *YEARS, 'compound', 'drawdown',
                                                       'worst_month', 'money_share')]])
    return table(['方案', '档', 'v4 配对均差 ± 标准误（正差种子）', '段后净损益', '2025 半段', '两年半段',
                  '11–12 月贡献', '2024', '2025', '两年收益', '最大回撤', '最差月', '段内资金占比'], rows)


def make_report(rows, out, checks):
    full = groups(rows)
    pairs = {(arm, level): pair_summary([r['vs_ridx'] for r in full[arm, level, False]])
             for arm in CANDIDATES for level in LEVELS}
    support = [arm for arm in CANDIDATES if all(
        pairs[arm, level]['post_peak']['delta'] > 0
        and pairs[arm, level]['half_2025']['delta'] >= 0 and pairs[arm, level]['half']['delta'] >= 0
        and all(all(r['hard'].values()) for r in full[arm, level, False]) for level in LEVELS)]
    verdict = ('、'.join(support) + ' 同时满足两档回吐、半段与硬线条件。' if support
               else '三种取值均未同时满足两档回吐、半段与硬线条件，底座保留 R-idx。')
    extension, defence = (pairs[arm, MAIN] for arm in ('T-E', 'T-D'))
    def mean_attribution(arm, level, key):
        return fmean(r['attribution'][key] for r in full[arm, level, False])

    def mean_return(arm, level, year):
        return fmean(r['summary']['annual'][year]['return_'] for r in full[arm, level, False])

    avg_base = mean_attribution(BASE, MAIN, 'post_peak')
    summary = (
        f'全池 L2.8 的 R-idx 2025 年段后净损益为 {avg_base:+.2%}，'
        'T-V、T-E、T-D 的配对改善分别为 '
        + '、'.join(pct_delta(pairs[arm, MAIN], 'post_peak') for arm in CANDIDATES) + ' 个百分点。\n'
        '同档 2025 年半段数的配对变化依次为 '
        + '、'.join(show(pairs[arm, MAIN]['half_2025']['delta'], '+.2f') for arm in CANDIDATES)
        + ' 段，11–12 月对全年收益的配对变化依次为 '
        + '、'.join(pct_delta(pairs[arm, MAIN], 'nov_dec_pp') for arm in CANDIDATES) + ' 个百分点。\n'
        + verdict)
    supported_scope = '、'.join(support) if support else '无'
    sections = [
        '# E2E5 · 已证实赢家的高位离场',
        summary,
        '## 像不像他',
        likeness_table(full),
        'LK1 的年度胜率和平均赢亏按已平仓计算。收盘仓位峰值包含持有期间的价格漂移。' + likeness.sources(),
        '## 神似标尺',
        table(['方案', '档', '胜率（20–30%）', '平均赢（+18% 到 +25%）', '平均亏（−4% 到 −6%）',
               '盈亏比（3–4）', '平均持仓（5–8 只）', '赢家主动仓位中位', '赢家收盘峰值中位（20–30%）',
               '最大回撤（≤45%）', '两年收益', '前三大赢单的 20 日均额中位（百万美元）',
               '前三大赢单的 ADR 中位', '前三大赢单重叠公开段', '账户前三笔占正利润'], spirit_rows(full)),
        '审美取每个种子账面已平仓贡献最大的三笔多头，使用入场前一晚的 20 日均成交额和 ADR。'
        'Martin 的公开段首前夜两项中位数分别为 323 百万美元和 7.74%。'
        f'前三大赢单的公开段交叠用来衡量主升浪覆盖。 [E2E2 审美口径]({ROOT.parent}/E2E2/REPORT_CN.md)',
        '## 冻结 v4 各分项',
        table(['方案', '档', '年份', 'v4 合并', 'v4 年度', '收益', '覆盖', '盈亏比', '胜率', '多空'],
              score_lines(full)),
        '2024 年缺少可计分的公开多空样本。胜率项对胜率低于 30% 的账户记满分。两档实测胜率见上表。',
        '## 冻结 R-idx 的信号暴露',
        signals_table(out),
        '每个触发格依次是触发股日数、至少触发一次的段与种子组合数、仍有持仓且当收浮盈 ≥2R 的股日数。'
        '段与种子组合在同一窗内等权。峰日独列，峰后用 10 个交易日并截止 2025 年末。'
        '价差用每个组合最早有下一有效开盘价的触发计算，先分别除以峰日收盘或账本终末价，再取中位数。'
        'D 的价差只量价格位置，D 的实际动作由 9EMA 和加仓限制决定。'
        '报告中的段窗是完成账户后的评估标签。 [逐段信号](/root/replication-jobs/e2e5/signals-by-segment.csv)',
        '## 全池账户收益与硬线',
        table(['方案', '档', '2024', '2025', '2025 亏损种子', '两年复合', '最大回撤',
               '账户最差月均值', '最低单月（月 · 种子 · 收益）'], outcome_lines(full)),
        table(['方案', '档', '胜率超 35% 种子数 24/25', '不足 52 笔种子数 24/25', '同时最多', '每日最多',
               '单票最高主动仓位', '两年亏损种子', '最差两年收益'], hard_lines(full)),
        '账户收益和最大回撤先按种子度量，再等权。最差月先取各账户最低月，再对种子取均值。'
        '名义开仓档位用于新增订单预算。收盘权重可随价格和权益漂移。',
        '## 公开段损益与半段',
        table(['方案', '档', '2025 段内', '2025 段外', '2025 段后净损益', '2025 融资成本',
               '11–12 月对全年贡献', '11–12 月复合', '2025 半段（19 段）', '两年半段（28 段）',
               '两年钱在段上'], outcome_attribution(full)),
        '2025 年含费金额均除以各自 2024 年末权益。段后指仍与公开段在 2025 年交叠的同一笔交易最后一次交叠之后。'
        '段内金额包含跨年段在 2025 年的股日。11–12 月复合以 2025 年 10 月末权益为分母。'
        '净损益为正差时回吐减少。提前退出或占用不同的仓位也会改变样本构成，需并看段内损益与半段数。'
        ' [E2E4 归因](/root/replication-jobs/e2e4/REPORT_CN.md)',
        '## 全池同种子合同配对',
        comparison_table(pairs),
        '除 v4 和半段数以外均为百分点差。最大回撤正差表示变浅。2024–25 合并拟合使用冻结面板和 PF1 前夜先后规则。'
        '新卖单均由完成日触发，在下一有效开盘成交。原收盘首开仍是收盘前下单的代理。'
        ' [逐种子合同](/root/replication-jobs/e2e5/accounts.jsonl)',
        '## 三种退出的账户影响',
        'T-V 在两档都减少了段后净回吐。V 在 R-idx 的 2025 公开段只有峰前触发，'
        f'L2.8 的段内贡献从 {mean_attribution(BASE, MAIN, "inside"):+.2%} 降到 '
        f'{mean_attribution("T-V", MAIN, "inside"):+.2%}。'
        f'L1 有 {sum(not r["hard"]["profitable"] for r in full["T-V", "L1", False])} 个种子两年亏损。',
        'T-E 在 L2.8 的 2025 年收益增量主要来自段外净拖累减少 '
        f'{extension["outside"]["delta"]*100:.2f} 个百分点，'
        f'段内贡献增加 {extension["inside"]["delta"]*100:.2f} 个百分点。'
        f'L1 的段后回吐加深 {-pairs["T-E", "L1"]["post_peak"]["delta"]*100:.2f} 个百分点。',
        f'T-D 的 L2.8 两年多捕获 {defence["half"]["delta"]:.2f} 个半段，'
        f'2025 年 11–12 月复合亏损由 {mean_attribution(BASE, MAIN, "nov_dec"):+.2%} 缩至 '
        f'{mean_attribution("T-D", MAIN, "nov_dec"):+.2%}。'
        f'L1 的 2025 年收益由 {mean_return(BASE, "L1", "2025"):+.2%} 降到 '
        f'{mean_return("T-D", "L1", "2025"):+.2%}，半段数持平。'
        'T-D 两档的 v4 配对均差均在噪声内。',
        '## 新离场与防守覆盖',
        table(['方案', '档', 'V 全卖', 'E 减仓', 'E 余仓 EMA9', 'D EMA9 清仓', 'D 有效账户日'],
              execution_counts(full)),
        '成交笔数和防守天数为 11 个种子两年之和，涵盖全池所有标的。'
        'D 从完成日账户权益触发，暂停当收确认后原应安排到下一开盘的新增加仓。'
        '9EMA 为当前指定退出线，EMA9 低于 EMA21 时也按规则用 9EMA。'
        f' [预登记](PREREG_CN.md) · [原话⑥]({ROOT.parents[2]}/notes/RULES_CN.md)',
        '## L0 和 N1 种子 0',
        table(['提示池', '方案', '档', 'v4 原值', '全池种子 0 v4', '2024', '2025', '两年', '最大回撤',
               '最差月', '两年半段', '2025 半段', '段后净损益', '11–12 月贡献'], diagnostics(rows)),
        'L0 提供公开票和公开日期，N1 提供公开票。合同将二者记为不可比诊断，保留两边原值与拒配原因。',
        '## 复算与对账',
        f'完成 {checks["ledgers"]} 个账户，{checks["complete_pairs"]} 对全池比较及 '
        f'{checks["diagnostic_pairs"]} 对提示池诊断。{checks["archived_controls"]} 个 R-idx 的逐笔、'
        f'权益哈希和分数与 E2E2 相同。{checks["e2e4_post_checks"]} 个全池账户的段后归因和半段数与 E2E4 对齐。'
        f'信号统计峰值 RSS 为 {checks["signal_rss_mib"]:.1f} MiB，'
        f'账户回放为 {checks["account_rss_mib"]:.1f} MiB。',
        f'按预登记支持假设的取值为 {supported_scope}。复算说明与原始账本见 [复算](README_CN.md) 和 '
        '[本机产物](/root/replication-jobs/e2e5/verification.json)。',
    ]
    return '\n\n'.join(sections)+'\n'


def main(out):
    rows, checks = verify(out)
    (out/'verification.json').write_text(json.dumps(checks, indent=2)+'\n')
    (out/'REPORT_CN.md').write_text(make_report(rows, out, checks), encoding='utf-8')
    print(f'Verified {checks["ledgers"]} ledgers and {checks["complete_pairs"]} matched comparisons.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=Path, default=OUT)
    main(parser.parse_args().out)
