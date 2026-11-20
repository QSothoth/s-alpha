"""Verify artifacts and render the DR1 paired report."""
import argparse
from collections import Counter, defaultdict
import csv
from itertools import product
from math import fsum, isclose, sqrt
import re
from statistics import fmean, median, stdev
from unittest.mock import patch

from studies.martin_luk.flow.rounds.E2E1.report import table
from studies.martin_luk.flow.rounds.E2E19.report import metrics
from studies.martin_luk.flow.rounds.LK1 import likeness
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines

from .run import (ARMS, BASE, BREADTH, FILES, LEVELS, LONG, METRICS, MODELS, OUT, PERIOD, PREFLIGHT,
                  ROOT, SEEDS, check_period, deep_red, ea, key, pair, require_limits, vr)
from .shorts import CAPS

PUBLIC_SHORT_SHARE = 11 / 41
SUITES = ('round', 'custody', 'watch-script', 'watch', 'martin', 'replication')
FIELDS = (
    ('v4', 'v4', '.2f'), ('short', '2025 多空分', '.2f'), ('2025', '2025 收益', '+.2%'),
    ('drawdown', '回撤', '.2%'), ('coverage_2025', '2025 覆盖分', '.2f'),
    ('half_2025', '2025 抓到半段', '.2f'), ('early_entry', '首半段成交', '.2f'),
    ('money_share', '段内资金占比', '.2%'), ('2024', '2024 收益', '+.2%'),
    ('compound', '两年累计', '+.2%'), ('inside', '2025 多头段内损益', '+.2%'),
    ('outside', '2025 多头段外损益', '+.2%'),
)


def ident(row):
    return row['variant'], *key(row)


def label(arm):
    return '底座' if arm == BASE else arm


def check():
    manifest = ea.reading(OUT/'manifest.json')
    assert tuple(manifest['period']) == PERIOD and tuple(manifest['seeds']) == SEEDS
    for path, digest in manifest['inputs'].items():
        assert ea.Q.sha(path) == digest
    assert set(manifest['outputs']) == set(FILES)
    for name, digest in manifest['outputs'].items():
        assert ea.Q.sha(OUT/name) == digest
    preflight = ea.reading(OUT/PREFLIGHT)
    assert preflight['proceed'] == (len(preflight['blocked']) <= 3)
    variants = (BASE, *ARMS) if preflight['proceed'] else (BASE,)
    expected = set(product(variants, LEVELS, SEEDS))
    rows = {ident(r): r for r in ea.read_rows(OUT/vr.ACCOUNTS)}
    assert rows.keys() == expected
    with (OUT/'lights.csv').open(newline='', encoding='utf-8') as stream:
        market = {r['day']: r for r in csv.DictReader(stream)}
    deep = {d for d, r in market.items()
            if deep_red(dict(index_below=int(r['index_below']), breadth=float(r['breadth'])))}
    assert len(deep) == preflight['deep']
    assert all(market[d]['deep_red'] == str(d in deep) for d in market)

    seen = set()
    totals = Counter()
    for tape in ea.read_rows(OUT/vr.LEDGERS):
        check_period(tape)
        arm, level, seed = case = ident(tape)
        assert case not in seen
        seen.add(case)
        assert tape['model'] == MODELS[level]
        row = rows[case]
        assert ea.dn.period_results(tape['curve']) == row['periods']
        days, equity = (tape['curve'][k] for k in ('days', 'equity'))
        year_open = equity[days.index('2024-12-31')]
        row['deep_pnl_2025'] = fsum(equity[n] - equity[n-1] for n, d in enumerate(days)
                                   if d.startswith('2025') and d in deep) / year_open
        for field, value in likeness.measure(tape, row).items():
            stored = row['likeness'][field]
            assert value == stored or isclose(value, stored, abs_tol=1e-12), (case, field)
        assert tape['curve']['days'] == list(market)
        for n, gate in enumerate(tape['gate']):
            assert market[gate['day']]['cutoff'] == gate['cutoff'] and gate['cutoff'] < gate['day']
            assert n == 0 or tape['curve']['days'][n-1] == gate['cutoff']
            if arm != BASE:
                assert gate['deep_red'] == (gate['day'] in deep)
                if gate['day'] in deep:
                    assert gate['entries'] == 0
        if arm in CAPS:
            assert tape['reference_sha256'] == rows[LONG, level, seed]['ledger_sha256']
            assert all(t['entry'] in deep for t in tape['trades'] if t['side'] < 0)
            assert isclose(row['deep_pnl_2025'], row['shorts']['2025']['weak_total'], abs_tol=1e-12)
            totals.update(row['audit'])
            totals['max_equity_error'] = max(totals['max_equity_error'], row['audit']['max_equity_error'])
    assert seen == expected

    checked_pairs, by_group = set(), defaultdict(list)
    for saved in ea.read_rows(OUT/'pairs.jsonl'):
        case = ident(saved)
        assert case not in checked_pairs and case[0] != BASE
        assert saved == pair(rows[case], rows[BASE, *case[1:]])
        checked_pairs.add(case)
        by_group[case[:2]].append(saved)
    assert checked_pairs == {case for case in expected if case[0] != BASE}
    groups = {(arm, level): [rows[arm, level, seed] for seed in SEEDS]
              for arm, level in product(variants, LEVELS)}
    return manifest, preflight, variants, groups, by_group, totals


def summarize_pair(rows, field, fmt):
    assert len(rows) == len(SEEDS)
    values = [r['metrics'][field] for r in rows]
    base = fmean(v['reference'] for v in values)
    trial = fmean(v['candidate'] for v in values)
    pairs = [v['candidate'] - v['reference'] for v in values]
    spread = stdev(pairs)/sqrt(len(pairs))
    scale = 100 if fmt.endswith('%') else 1
    summary = f'{base:{fmt}} → {trial:{fmt}}'
    delta = f'{fmean(pairs)*scale:+.2f} ± {spread*scale:.2f}（{sum(x > 0 for x in pairs)}/{len(pairs)}）'
    return summary, delta


def measure_list():
    for key, name, reference, fmt in likeness_metrics():
        yield key, name, PUBLIC_SHORT_SHARE if key == '2025/short_share' else reference, fmt


likeness_metrics = likeness.metrics


def by_month(groups, variants):
    for n in range(1, 13):
        key = f'2025-{n:02}'
        yield [key, *(fmean(r['periods']['returns']['month'][key] for r in groups[a, level])
                      for level, a in product(LEVELS, variants))]


def tests():
    for suite in SUITES:
        log = (OUT/f'test-{suite}.log').read_text(encoding='utf-8')
        record = re.findall(r'^Ran (\d+) tests? in [\d.]+s\n\nOK(?: \(([^\n]+)\))?$', log, re.MULTILINE)
        assert record, suite
        count, details = record[-1]
        yield [suite, count, details or '全通过']


def rendering(data, seal, reason):
    manifest, gate, variants, groups, pairs, totals = data
    assert seal == 'none' or seal in variants[1:]
    lead = []
    for arm in variants[1:]:
        lines = []
        for level in LEVELS:
            values = [summarize_pair(pairs[arm, level], name, fmt)[0]
                      for name, _, fmt in FIELDS[:4]]
            lines.append(f'{level} ' + '／'.join(values))
        lead.append(f'{arm}（{"，".join(lines)}）')
    first = ('3 种子底座 → 候选均值按 v4／2025 多空分／2025 收益／最大回撤排列，'
             + '、'.join(lead) + '。' if lead else '预检触发止跑，三组候选的配对读数没有生成。')
    second = (f'{gate["deep"]} 个深红交易日中，{len(gate["days"])} 天挡到他的首半段实际挂单触价，'
              f'涉及 {len(gate["blocked"])} 段，有 {len(gate["lost"])} 段在至少一个档位种子中失去全部原触价机会。')
    third = ('本轮没有候选进入 11 种子封存。' if seal == 'none' else f'建议 {seal} 进入 11 种子封存。')
    with patch.object(likeness, 'metrics', measure_list):
        lk = list(likeness_lines(groups, variants))

    annual = []
    taste = []
    for (arm, level), entries in groups.items():
        stats = metrics(entries)
        short_share = fmean(r['likeness']['2025/short_share'] for r in entries)
        short_pnl = fmean(r['attribution'].get('short', 0.) for r in entries)
        deep_pnl = fmean(r['deep_pnl_2025'] for r in entries)
        audit = sum(r.get('audit', {}).get('overlap_days', 0) for r in entries)
        annual.append([label(arm), level, *(f'{v:+.2%}' for v in stats['annual']),
                       f'{stats["annual_good"]}/3', f'{sum(all(r["hard"].values()) for r in entries)}/3',
                       f'{short_share:.2%}', f'{short_pnl:+.2%}', f'{deep_pnl:+.2%}', audit])
        winners = [t for row in entries for t in row['taste']]
        if winners:
            taste.append([label(arm), level, f'{median(t["turnover"] for t in winners)/1e6:.1f}',
                          f'{median(t["adr"] for t in winners):.2%}',
                          f'{sum(t["known_leg"] for t in winners)}/{len(winners)}',
                          f'{fmean(r["top3_share"] for r in entries):.2%}'])

    gate_rows = ([*key(r), len(r['hits']), sum(map(len, r['hits'].values())), r['blocked_triggers'],
                  sum(map(len, r['blocked'].values())),
                  '、'.join(f'{gate["segments"][s]["code"]} {"/".join(days)}'
                           for s, days in r['blocked'].items()) or '—',
                  '、'.join(gate['segments'][s]['code'] for s in r['lost']) or '—']
                 for r in gate['cases'])
    monthly = table(['月份', *(f'{level} {label(a)}' for level, a in product(LEVELS, variants))],
                    ([m, *(f'{v:+.2%}' for v in numbers)] for m, *numbers in by_month(groups, variants)))
    comparison = table(['取值', '档位', '指标', '底座 → 候选', '配对均差 ± 标准误（正差种子）'],
                       ([arm, level, name, *summarize_pair(pairs[arm, level], field, fmt)]
                        for arm, level in product(variants[1:], LEVELS) for field, name, fmt in FIELDS))
    budget = []
    for arm, level in product(CAPS, LEVELS):
        entries = groups.get((arm, level))
        if not entries:
            continue
        for year in ea.YEARS:
            sources = [r['shorts'][year] for r in entries]
            budget.append([arm, level, year, sum(x['shorts'] for x in sources),
                           f'{fmean(x["share"] for x in sources):.2%}',
                           f'{fmean(x["marked"] for x in sources):+.2%}',
                           max(r['short_limits']['peak_count'] for r in entries),
                           f'{max(r["short_limits"]["peak_open_gross"] for r in entries):.2%}',
                           f'{max(r["short_limits"]["peak_close_gross"] for r in entries):.2%}',
                           sum(r['short_limits']['over_cap_days'] for r in entries),
                           sum(r['short_limits']['over_total_days'] for r in entries)])

    report = '\n\n'.join((
        '# DR1 · 深红灯与正股空头', first, second, third,
        '## LK1 · 像不像他与神似标尺',
        table(['方案', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
              ([label(a), *fields] for a, *fields in lk)),
        ('空头首开占比取当年新仓笔数。Martin 的 2025 年参照是公开样本 11/41（26.83%），'
         '访谈中的约三成指利润贡献。段内资金占比的分母沿 LK1 使用多头仓位日。'
         '神似八项沿 LK1，年度正收益先看均值，逐种子稳定性见下表。 '
         + likeness.sources()),
        '## 配对与取舍', reason, comparison,
        ('每个档位用同一底座及股日掩码逐种子配对。L2.8 为 QO1/PF1，L1 为 SL3/S-a。收益、占比及回撤差以百分点计，'
         '回撤正差表示变浅。种子共享行情。冻结股票池含事后成分，合同只给选择期诊断和两侧原值。 '
         '[逐种子配对](pairs.jsonl)'),
        table(['取值', '档位', '2024 收益', '2025 收益', '两年各盈种子', '硬线全过',
               '2025 空头首开', '2025 空头盯市贡献', '2025 深红日净值贡献', '多空同票共存日'], annual),
        '深红日贡献按当日净值变化求和，再除以 2025 年初净值。空头全年贡献含深红结束后剩余空仓的盈亏。',
        table(['取值', '档位', '前三多头赢家成交额中位（百万美元）', '前夜 ADR 中位',
               '前三多头赢家与公开段重合', '前三笔占正利润'], taste),
        '## 2025 逐月净值盈亏', monthly, '每格为三个种子的当月净值涨跌均值，已计各账户的交易、融资和空头借券费用。',
        '## 深红预检与空头实测',
        table(['起日', '止日', '交易日数'], ([r['first'], r['last'], r['days']] for r in gate['intervals'])),
        table(['档位', '种子', '首半段原触价段数', '首半段原触价次数', '深红挡所有多头触价',
               '公开段触价被挡次数', '被挡段与日期', '全部机会被挡的段'], gate_rows),
        (f'{len(gate["segments"])} 段的首半段按交易日中点截至（含），同一段同一天可在多个账户出现。'
         f'预检用时 {gate["seconds"]:.2f} 秒，含读冻结账本。'
         f'全池共有 {gate["short_signal_count"]} 个去种子掩码前的深红可排空头形态。 [逐段](preflight.json)'),
        table(['取值', '档位', '年份', '空头首开合计', '首开占比', '年初权益归一空头损益',
               '两年峰值空仓数', '两年开仓时峰值空头毛敞口', '两年收盘峰值空头毛敞口',
               '两年超空头上限日', '两年收盘超档位总毛额日'], budget),
        ('仓位预算在空头开仓瞬间核对。后两列是三个种子的收盘种子日合计。'
         '多头加仓及持仓延续其静态账本，短仓价格波动和相对净值变化进入收盘敞口。'
         f'2025 年有 {gate["deep_by_year"].get("2025", 0)} 个深红日，每日最多两笔空头首开，'
         f'每个种子的空头首开笔数上限为 {2 * gate["deep_by_year"].get("2025", 0)}。'),
        '## 出处',
        table(['机制或尺度', '依据', '本轮取法'], [
            ['弱市减仓与大盘开关', '[用户原话](/opt/opend-us-options/docs/USER_VIEWS_CN.md) · [RG1](../rg1/REPORT_CN.md)',
             f'前收双指数低于 50EMA，且宽度 <{BREADTH:.0%}，仅停新多'],
            ['首破后首次反抽及收盘止损', f'[Martin 访谈⑧]({ROOT.parents[2]}/notes/RULES_CN.md) · [E2E3](../e2e3/REPORT_CN.md)',
             '50EMA、下行 9/21EMA、弱周线，开盘成交及第 2、3 日回补'],
            ['空头 26.83% 比较值', '[E2E3 公开样本](../e2e3/REPORT_CN.md)', '2025 公开 41 笔中 11 笔空头'],
            ['两档底座和种子', '[QO1](../qo1/REPORT_CN.md) · [SL3](../sl3/REPORT_CN.md)',
             'PF1、S-a，均为 K-pre + C-50 + 前夜资金截单'],
            ['阈值、预算、并行仓数', '[DR1 任务书](../task-dr1-deepred-short.md) · [预登记](PREREG_CN.md)',
             '宽度 30%，空头 25%／40%，最多同时 4 只'],
        ]),
        '[账本与源码凭据](manifest.json) · [自审](SELF_REVIEW_CN.md)',
    )) + '\n'

    review = '\n\n'.join((
        '# DR1 自审',
        '## 灯色与截止时点',
        ('逐日核对 502 个交易日的灯色截点等于前一交易日。RG1 宽度只用前收及截至前收的各票 50EMA，'
         'QQQ/IWM 标志同样取 d−1。定向测试改动当日收盘和当日指数标志，灯色保持一致。'
         '候选在深红日的多头成交数逐日为零，黄灯沿底座的 R-idx 名额与毛敞口。'
         '两档三种子分别在原引擎还原底座，逐笔成交与逐日权益摘要和原档案相同。 [灯色](lights.csv)'),
        '## 正股空头成交、止损和预算',
        (f'逐笔核对 {int(totals["entry"])} 笔空头首开和 {int(totals["executable"])} 条实际开盘成交。'
         f'每条执行价格在当日 OHLC 区间内。止损锚等于前一信号日高点，首次开盘已达锚的不卖空。'
         f'共有 {int(totals["short_close_stop"])} 笔在收盘确认破锚后按下一有效开盘回补，'
         f'其中 {int(totals["stop_covers_above_anchor"])} 笔回补价高于锚。'
         f'持有期盘中触锚而收盘未越过的标的日有 {int(totals["intraday_only_touch_days"])} 个，仍沿收盘规则。'
         f'其余沿第 2、3 个交易日分批回补。含借券及手续费的逐日权益重建最大绝对误差 '
         f'{totals["max_equity_error"]:.2g}。'),
        ('空头成交使用开盘价、合并权益和开盘时可知的多仓价值。多头在其自身账本上继续定仓，'
         '空头盈亏按 E2E3 方法叠加。两组空头预算保留同一多头成交路径，'
         '组合收盘漂移另列。'
         '逐日核对空头同时 ≤4、每日首开 ≤2、组合同时 ≤15，以及每次开空的 0.5% 首开风险和毛额。'
         '借券按年化 3% 记账，可借数量及实际费率未纳入回放。'),
        '## 选择期与资源',
        (f'只用 2024–25 与 2023 暖机，未读 2026。指数按无预读二进制流停在 {PERIOD[-1]}，'
         '凭据记录截止字节与选择行摘要。S-a 依封存模型参数重建评分，市场和股票面板日期仅到选择期终点。'
         '混合全期输入由选择期运行与测试守卫锁住。每个正式计算和测试进程用 CPU 1 的 80%、'
         f'850 MiB、无交换和单任务，回放峰值 RSS {manifest["peak_rss_mib"]:.1f} MiB。'
         '特征与分数工作数组已清理。 [运行凭据](manifest.json) · [阶段日志](stage-status.log)'),
        '## 测试',
        table(['套件', '用例数', '结果'], tests()),
        '守卫跳过需要完整期间资料、额外子进程或线程的用例。定向用例验证混合资料在实际打开前被拒绝。',
    )) + '\n'
    return report, review


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seal', choices=('none', *ARMS))
    parser.add_argument('--reason')
    args = parser.parse_args()
    require_limits()
    data = check()
    if args.seal is None:
        for (arm, level), rows in data[4].items():
            print(arm, level, {name: summarize_pair(rows, name, fmt) for name, _, fmt in FIELDS}, flush=True)
        for (arm, level), rows in data[3].items():
            print(arm, level, 'annual positives', metrics(rows)['annual_good'], 'hard', [r['hard'] for r in rows],
                  'shorts', [r.get('short_limits') for r in rows], flush=True)
        return
    assert args.reason
    for name, content in zip(('REPORT_CN.md', 'SELF_REVIEW_CN.md'),
                             rendering(data, args.seal, args.reason), strict=True):
        (OUT/name).write_text(content, encoding='utf-8')


if __name__ == '__main__':
    main()
