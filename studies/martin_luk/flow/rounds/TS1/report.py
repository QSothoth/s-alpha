"""Render the TS1 account tables using the frozen account comparison."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path
from statistics import fmean, median, stdev
from math import sqrt

from studies.martin_luk.flow.rounds.KN1.review import show, table
from studies.martin_luk.flow.rounds.LK1 import likeness

from .engine import ADR_STAGES, ARMS, NARROW, WINDOW
from .run import LEVELS, OUT, Q, SEEDS, YEARS, compare_rows, ex1, kn1, lk2

PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
POOLS = ('full', 'L0', 'N1')


def mean(values):
    numbers = [value for value in values if value is not None]
    return fmean(numbers) if numbers else None


def p(value):
    return show(value, '+.2%')


def paired(records):
    deltas = [r['delta'] for r in records]
    if deltas[0] is None:
        assert all(delta is None for delta in deltas)
        return dict(delta=None, reasons=records[0]['reasons'])
    assert len(deltas) == len(SEEDS)
    return dict(delta=fmean(deltas), se=stdev(deltas) / sqrt(len(deltas)),
                positive=sum(d > 0 for d in deltas))


def group_stats(rows):
    ts = [r['ts1'] for r in rows]
    summary = [r['summary'] for r in rows]
    data = {k: mean(s[k] for s in summary)
            for k in ('v4', 'compound', 'drawdown', 'money_share', 'half', 'segment_days', 'weight_days')}
    for key in ('win_rate', 'mean_win', 'mean_loss', 'payoff'):
        data[key] = mean(t['stats'][key] for t in ts)
    for key in ('concurrent', 'life', 'unconfirmed_life', 'winner_weight', 'confirmed', 'n'):
        data[key] = mean(t[key] for t in ts)
    for key in ('narrow', 'time', 'censored'):
        data[key] = mean(t['reasons'].get(key, 0) for t in ts)
    for key in ('lost', 'lost_g1_half'):
        data[key] = mean(len(t.get(key, [])) for t in ts)
    data['hard'] = hard = dict(
        max_win={year: max(s['annual'][year]['win'] for s in summary) for year in YEARS},
        min_entries={year: min(s['annual'][year]['entries'] for s in summary) for year in YEARS},
        max_hold=max(r['max_holdings'] for r in rows),
        max_daily=max(r['max_daily'] for r in rows),
        max_add_weight=max(t['max_add_weight'] for t in ts),
        worst=min(s['compound'] for s in summary),
        losses=sum(s['compound'] < 0 for s in summary),
    )
    hard['passed'] = (all(v <= .35 for v in hard['max_win'].values())
                      and all(v >= 52 for v in hard['min_entries'].values())
                      and hard['max_hold'] <= 15 and hard['losses'] == 0)
    data['annual'] = {year: dict(v4=mean(s['annual'][year]['v4'] for s in summary),
                                **{part: mean(s['annual'][year]['parts'][part] for s in summary) for part in PARTS})
                      for year in YEARS}
    data['daily_entries'] = mean(sum(s['annual'][year]['entries'] for year in YEARS) for s in summary) / 502
    data['cash_error'] = max(r['measures']['cash_error'] for r in rows)
    data['timely'] = mean(r['measures']['timely'] for r in rows)
    data['timely_weight'] = mean(r['measures']['timely_weight'] for r in rows)
    data['concentration'] = {year: mean(t['concentration'].get(year) for t in ts) for year in YEARS}
    for key in ('long_in_segment', 'long_outside'):
        data[key] = mean(r['measures']['attribution'][key] for r in rows)
    data['after'] = {}
    time_exits = sum(t['reasons'].get('time', 0) for t in ts)
    for horizon in ('1', '5', '10'):
        returns = [value for t in ts for value in t['time_returns'].get(horizon, [])]
        data['after'][horizon] = dict(count=len(returns), missing=time_exits-len(returns),
            mean=mean(returns), median=median(returns) if returns else None,
            up=mean(v > 0 for v in returns))
    if rows[0]['arm'] != 'G1':
        metrics = ('v4', 'compound', 'drawdown', 'money_share', 'half', 'loss', 'concurrent')
        data['pair'] = {k: paired([r['pair'][k] for r in rows]) for k in metrics}
        data['pair_annual'] = {year: {part: paired([r['pair'][year][part] for r in rows])
                                           for part in rows[0]['pair'][year]} for year in YEARS}
    return data


def collect(out):
    manifest = ex1.read(out / 'manifest.json')
    assert manifest['count'] == 104 and manifest['baseline_parity'] == 26 and manifest['t5_parity'] == 8
    groups = defaultdict(dict)
    for row in kn1.jsonl(out / 'accounts.jsonl'):
        key = row['pool'], row['arm'], row['leverage']
        assert row['seed'] not in groups[key]
        groups[key][row['seed']] = row
    expected = {(pool, arm, lev) for pool in POOLS for arm in ARMS for lev in LEVELS}
    assert groups.keys() == expected
    for (pool, _, _), rows in groups.items():
        assert set(rows) == set(SEEDS if pool == 'full' else (0,))
    return groups, {key: group_stats(list(rows.values())) for key, rows in groups.items()}, manifest


def pair_display(r, unit='score'):
    if unit == 'pp':
        return f"{100*r['delta']:+.2f} pp"
    if unit == 'count':
        return f"{r['delta']:+.2f}"
    noise = '（噪声内）' if abs(r['delta']) < 3 else ''
    return f"{r['delta']:+.2f} ± {r['se']:.2f}{noise}"


def supports(groups, arm):
    checks = {}
    for lev in LEVELS:
        row = groups['full', arm, lev]
        pair = row['pair']
        checks[lev] = dict(loss=-.06 <= row['mean_loss'] <= -.04, holdings=pair['concurrent']['delta'] < 0,
                           v4=pair['v4']['delta'] >= 0, profit=pair['compound']['delta'] >= 0,
                           hard=row['hard']['passed'])
    return checks


def publish(out, name, content):
    body = '\n'.join(content) + '\n'
    (out / name).write_text(body, encoding='utf-8')


def render(out, rows, stats, seal, contrasts):
    cases = [(pool, arm, lev, stats[pool, arm, lev]) for pool in POOLS for arm in ARMS for lev in LEVELS]
    full = [case for case in cases if case[0] == 'full']
    diagnostics = [case for case in cases if case[0] != 'full']
    progress = {arm: supports(stats, arm) for arm in ARMS[1:]}
    resolved = [arm for arm, levels in progress.items() if all(all(check.values()) for check in levels.values())]
    outcome = ('同时满足预登记条件的方案为 ' + '、'.join(resolved)) if resolved else '三组均未同时满足预登记条件'
    base, a, b, c = (stats['full', arm, 'L2.8'] for arm in ARMS)
    lines = ['# TS1 · 试仓两段式保护', '',
             f"全池 L2.8 平均亏损为 G1 {p(base['mean_loss'])}、TS-a {p(a['mean_loss'])}、TS-b {p(b['mean_loss'])}。",
             '同种子配对 v4 变化在 L2.8 为 ' + '／'.join(
                 f"{stats['full', arm, 'L2.8']['pair']['v4']['delta']:+.2f}" for arm in ARMS[1:])
             + ' 分，在 L1 为 ' + '／'.join(
                 f"{stats['full', arm, 'L1']['pair']['v4']['delta']:+.2f}" for arm in ARMS[1:]) + ' 分，顺序为 TS-a、TS-b、TS-c。',
             outcome + '。', '', '## 像不像他', '',
             '全池使用 2024–25 合并拟合。两档各 11 个同种子配对，所有值先按账户计算再等权取平均。相对差用 LK1 原脚本口径。', '']
    behavior = {arm: defaultdict(dict) for arm in ARMS}
    for ledger in likeness.read_rows(out / 'ledgers.jsonl.gz'):
        pool, arm, lev, seed = lk2.identity(ledger)
        if pool == 'full':
            assert seed not in behavior[arm][lev]
            behavior[arm][lev][seed] = likeness.measure(ledger, rows[pool, arm, lev][seed])
    for arm, group in behavior.items():
        assert set(group) == set(LEVELS) and all(set(seeds) == set(SEEDS) for seeds in group.values())
        lines.extend([f'### {arm}', '', likeness.render(group), ''])
    lines.extend([likeness.sources(), '', '## 神似标尺', '',
                  '胜负按全期已平多空逐笔含费收益。赢家仓位按闭合净赢多头的逐笔收盘峰值取中位，持仓均值包括空仓日。各项均为种子等权。', '',
                  *table(('方案', '杠杆', '胜率 20–30%', '平均赢 +18 至 +25%', '平均亏 −4 至 −6%',
                          '盈亏比 3–4', '同持 5–8 只', '赢家仓位 20–30%', '回撤 ≤45%', '两年净收益'),
                         ((arm, lev, show(s['win_rate'], '.2%'), p(s['mean_win']), p(s['mean_loss']),
                           show(s['payoff']), show(s['concurrent']), show(s['winner_weight'], '.2%'),
                           p(s['drawdown']), p(s['compound'])) for _, arm, lev, s in full)),
                  '', '## v4 和各分项', '',
                  'v4 和收益、覆盖、盈亏比、胜率、多空分项沿用冻结口径。2024 年没有可评分的多空分项。胜率分可封顶。', '',
                  *table(('池', '方案', '杠杆', '两年 v4', '年', '年度 v4', '收益分', '覆盖分', '盈亏比分', '胜率分', '多空分'),
                         ((pool, arm, lev, show(s['v4']), year, show(yearly['v4']),
                           *(show(yearly[k]) for k in PARTS))
                          for pool, arm, lev, s in cases for year, yearly in s['annual'].items())),
                  '', '### 全池配对', '',
                  '差值来自 contract.compare。正回撤差表示回撤变浅。标准误来自同一行情的 11 组配对掩码，反映种子差异。', '',
                  *table(('方案', '杠杆', 'v4 差 ± SE', '正差种子', '两年收益差', '回撤差',
                          '平均亏损差', '同持均值差', '段内资金差', '半段差'),
                         ((arm, lev, pair_display(r['v4']), f"{r['v4']['positive']}/11",
                           *(pair_display(r[k], 'pp') for k in ('compound', 'drawdown', 'loss')),
                           pair_display(r['concurrent'], 'count'), pair_display(r['money_share'], 'pp'),
                           pair_display(r['half'], 'count'))
                          for _, arm, lev, s in full if arm != 'G1' for r in (s['pair'],))),
                  '', 'TS-b 对 TS-a 单独检视 ADR 证实门槛的作用。TS-a 对 TS-c 同时包含低点证伪和五日证据变化。', '',
                  *table(('对照', '杠杆', 'v4 差 ± SE', '两年收益差', '平均亏损差', '同持均值差'),
                         ((label, lev, pair_display(c['v4']), pair_display(c['compound'], 'pp'),
                           pair_display(c['loss'], 'pp'), pair_display(c['concurrent'], 'count'))
                          for label, levels in contrasts.items() for lev, c in levels.items())),
                  '', '### 判定', '',
                  f"TS-c 在 L2.8 把试仓均值从 {base['life']:.2f} 日缩到 {c['life']:.2f} 日，"
                  f"日均首开从 {base['daily_entries']:.2f} 笔增至 {c['daily_entries']:.2f} 笔。"
                  f"收盘均值仍为 {c['concurrent']:.2f} 只，接近 15 只上限。"
                  f"平均亏损为 {p(c['mean_loss'])}，与 −4% 至 −6% 目标仍有距离。", '',
                  f"TS-b 的 L2.8 半段从 {base['half']:.2f} 增至 {b['half']:.2f}，"
                  f"段外多头贡献从 {p(base['long_outside'])} 变为 {p(b['long_outside'])}。"
                  f"两年收益由 {p(base['compound'])} 降至 {p(b['compound'])}。"
                  f"L1 有 {stats['full', 'TS-b', 'L1']['hard']['losses']} 个亏损种子。", '',
                  '## 硬线与账户诊断', '',
                  '各年用种子中的最高已平胜率、最少首开笔数。日首开和同持取所有种子的峰值。单票列用实际加仓后仓位，收盘漂移单列。'
                  'L0 喂票和日期，N1 喂事后票名，均为不可比诊断。表里将各诊断原值与同臂同杠杆的全池种子 0 并列。', '',
                  *table(('池', '方案', '杠杆', '两年收益', '最差种子', '两年亏损', '最高胜率 2024／25',
                          '最少首开 2024／25', '同持峰值', '日首开峰值', '加仓最高', '收盘单票最高', '四条硬线'),
                         ((pool, arm, lev, p(s['compound']), p(h['worst']), f"{h['losses']}/{len(accounts)}",
                           '／'.join(show(rate, '.2%') for rate in h['max_win'].values()),
                           '／'.join(map(str, h['min_entries'].values())), h['max_hold'], h['max_daily'],
                           show(h['max_add_weight'], '.2%'),
                           show(max(r['capital']['max_close_weight'] for r in accounts.values()), '.2%'),
                           '满足' if h['passed'] else '未满足')
                          for pool, arm, lev, s in cases for h in (s['hard'],)
                          for accounts in (rows[pool, arm, lev],))),
                  '', *table(('诊断池', '方案', '杠杆', '诊断 v4／全池 v4', '两年收益／全池',
                              '钱在他段上／全池', '半段／全池'),
                             ((pool, arm, lev, f"{d['v4']:.2f}／{f['v4']:.2f}", f"{p(d['compound'])}／{p(f['compound'])}",
                               f"{d['money_share']:.2%}／{f['money_share']:.2%}", f"{d['half']}／{f['half']}")
                              for pool, arm, lev, _ in diagnostics for d in (rows[pool, arm, lev][0]['summary'],)
                              for f in (rows['full', arm, lev][0]['summary'],))),
                  '', '## 保护、持有和主升段', '',
                  '试仓从首开计到首次证实或退出，入场日差为 0。未证实实退和未证实期末删失分别列示。'
                  '钱在他段上的比例按多头收盘权重日计算。窄证伪漏段要求峰前出场、曾在段内持有、到峰日无重开或其他在仓覆盖。', '',
                  'TS-a／b 的五日条件看是否收高于首仓成本加 0.5 ADR。TS-c 沿历史 T5 看五日内是否出现 A1 证实。'
                  '两种到期条件和低点保护共同影响 TS-a 与 TS-c 的差异。', '',
                  *table(('池', '方案', '杠杆', '日均首开', '试仓笔数', '证实笔数', '试仓日均', '未证实实退日均', '删失',
                          '低点证伪', '时间证伪', '钱在他段上', '半段 / 28', '窄证伪未再入段数', '其中 G1 半段失去'),
                         ((pool, arm, lev, *(show(s[k]) for k in ('daily_entries', 'n', 'confirmed', 'life', 'unconfirmed_life',
                                                                 'censored', 'narrow', 'time')),
                           show(s['money_share'], '.2%'), show(s['half']), show(s['lost']),
                           show(s['lost_g1_half']) if pool == 'full' else '—')
                          for pool, arm, lev, s in cases)),
                  '', *table(('方案', '杠杆', '及时成交', '及时且到 10%', '段内多头贡献', '段外多头贡献',
                              '前三笔占正利润 2024／25'),
                             ((arm, lev, show(s['timely']), show(s['timely_weight']), p(s['long_in_segment']),
                               p(s['long_outside']), '／'.join(show(v, '.2%') for v in s['concentration'].values()))
                              for _, arm, lev, s in full)),
                  '', '### 低点证伪后峰日前未再入的公开段', '',
                  '列出全池 11 种子中每段被清出的次数。逐账户段标识和出场日见逐种子账户。', '',
                  *table(('方案', '杠杆', '出现过的段 / 28', '公开段与种子次数'),
                         ((arm, lev, f"{len(counts)}/28", '、'.join(
                             f'{segment} × {n}' for segment, n in sorted(counts.items())) or '—')
                          for pool, arm, lev, _ in full if arm in ('TS-a', 'TS-b')
                          for counts in (Counter(e['segment'] for r in rows[pool, arm, lev].values()
                                                 for e in r['ts1']['lost']),))),
                  '', '### 时间证伪卖后', '',
                  '用实际卖出开盘价到 T+1／5／10 收盘，缺价或期末截尾保留缺失。相同股日可以在多个种子重复。', '',
                  *table(('池', '方案', '杠杆', '交易日', '有效样本', '缺价', '均值', '中位', '上涨比例'),
                         ((pool, arm, lev, horizon, d['count'], d['missing'], p(d['mean']), p(d['median']),
                           show(d['up'], '.2%')) for pool, arm, lev, s in cases if arm != 'G1'
                          for horizon, d in s['after'].items())),
                  '', '## 复算', '',
                  f"共核对 {seal['count']} 个账户。{seal['baseline_parity']} 个 G1 的逐笔成交及净值摘要与存档一致。"
                  f"{seal['t5_parity']} 个可匹配的历史 RT1 T5 账本与 TS-c 一致，涵盖全池种子 0–2 和 L0 种子 0。"
                  f"逐日现金复算最大误差为 {max(s['cash_error'] for s in stats.values()):.2g}，回放进程峰值 RSS {seal['rss_mib']:.1f} MiB。",
                  '', f"[预登记](PREREG_CN.md) · [十笔自审](SELF_REVIEW_CN.md) · [复算命令](README_CN.md) · "
                  f"[逐种子账户]({out / 'accounts.jsonl'}) · [账本]({out / 'ledgers.jsonl.gz'}) · "
                  f"[汇总和比较]({out / 'results.json'}) · [冻结输入]({out / 'manifest.json'})"])
    return lines, progress


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUT)
    out = parser.parse_args().output
    rows, stats, seal = collect(out)
    contrasts = {}
    for arm, base in (('TS-b', 'TS-a'), ('TS-a', 'TS-c')):
        contrasts[f'{arm} − {base}'] = {}
        for lev in LEVELS:
            pairs = [compare_rows(rows['full', arm, lev][seed], rows['full', base, lev][seed]) for seed in SEEDS]
            contrasts[f'{arm} − {base}'][lev] = {k: paired([r[k] for r in pairs])
                                                 for k in ('v4', 'compound', 'loss', 'concurrent')}
    lines, decisions = render(out, rows, stats, seal, contrasts)
    report_sources = {Path(module).name: Q.sha(module) for module in (__file__, likeness.__file__)}
    policies = {
        arm: dict(
            trial_stop='entry_low_at_close' if arm in NARROW else 'X3',
            time_exit=None if arm == 'G1' else dict(
                sessions=WINDOW, evidence='close_above_half_adr' if arm in NARROW else 'A1_confirmation'),
            confirmation=dict(unit='entry_prior_adr', thresholds=ADR_STAGES) if arm == 'TS-b'
            else dict(unit='initial_R', thresholds=(1., 2.)),
        )
        for arm in ARMS
    }
    result = dict(summary={'/'.join(k): v for k, v in stats.items()}, decisions=decisions,
                  policies=policies, contrasts=contrasts, sources=report_sources, manifest=seal['fingerprint'])
    with (out / 'results.json').open('x', encoding='utf-8') as stream:
        lk2.dn.write_row(stream, result)
    publish(out, 'REPORT_CN.md', lines)


if __name__ == '__main__':
    main()
