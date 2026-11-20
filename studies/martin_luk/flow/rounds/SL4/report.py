"""Reconcile all SL4 artifacts and render the Chinese round reports."""
import argparse
from collections import defaultdict
import csv
from itertools import product
from math import isclose
from pathlib import Path
from statistics import fmean, median

from studies.martin_luk.flow.rounds.LK1 import likeness
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines
from studies.martin_luk.flow.rounds.SL2.report import PAIR_FIELDS, SOURCE, YEAR_TITLES, pair_cell, table

from .cache import CACHE, OUT, ROOT, STOP, WORK, read_json, require_limits, sha, validate
from .fit import BASE, CANDIDATES, FOLDS, LIQUIDITY, MOMENTUM, POOL_REF, SA, STAGES, coefficients, models
from .replay import FAST, LEVELS, STATS, assert_selection, ea, pairing

MOMENTUM_SOURCES = {
    'beta60': ('原话代理', '① 只做走得快、有波幅的热门股。用最近 60 日对 QQQ 的 Beta 近似顺市弹性'),
    'best_prior60_gain_pct': ('原话代理／公开段', '② potent 和 leader 扫描。用此前一年内已结束的最大 60 日涨幅刻画曾领涨的票'),
    'sma200_slope10_pct': ('原话代理', '③ 周线趋势还好，④ 放弃均线下行。以 200 日 SMA 的 10 日变化刻画更长趋势'),
    'low20_lift': ('原话代理', '④ 底部第一次回调和更高低点。用收盘相对近 20 日最低收盘的抬升刻画短底位置'),
    'low252_distance_pct': ('原话代理', '③ 观察周线趋势，④ 周线大底。用收盘距近 252 日最低价幅度刻画离长底的位置'),
    'avwap_gap_distance_adr': ('原话直译', '④ 大跳空日锚定 VWAP。自最近一次向上跳空至少 10% 日锚定，距 AVWAP 用 ADR 标准化'),
    'ibd_rs_percentile': ('原话代理', '② leader 强股扫描，③ 名单领涨。用 63／126／189／252 日收益的加权横截面分位度量'),
    'from_high20_pct': ('原话代理', '④ EP 靠近前高和第一回调。用收盘距 20 日最高价刻画离前高的幅度'),
    'days_since_10pct_gap': ('原话直译', '④ EP 的 10% 向上跳空。统计距最近这类跳空的日数，上限 120，首次出现前也为 120'),
    'rs5_vs_qqq_pct': ('原话代理', '② 短期 potent 扫描，⑦ 对照 QQQ 市况。用个股相对 QQQ 的 5 日超额度量短期强度'),
    'perf21_pct': ('原话直译', '② 周末的过去一月 leader 扫描。用 21 个交易日涨幅'),
    'perf63_pct': ('原话代理', '② leader 扫描，③ 观察周线趋势。用 63 日涨幅刻画延续性'),
}


def load_round():
    fits, gates, runs, groups, pairs = {}, {}, {}, defaultdict(list), {}
    for fold in FOLDS:
        fits[fold] = read_json(OUT / f'fit-{fold}.json')
        gates[fold] = read_json(OUT / f'preflight-{fold}.json')
        run = runs[fold] = read_json(OUT / f'replay-{fold}.json')
        assert all(sha(OUT / name) == expected for name, expected in run['outputs'].items())
        assert all(sha(Path(path)) == expected for path, expected in run['hashes'].items())
        rows = {(r['model'], r['leverage'], r['seed']): r
                for r in ea.read_rows(OUT / f'accounts-{fold}.jsonl')}
        seen = set()
        for tape in ea.read_rows(OUT / f'ledgers-{fold}.jsonl.gz'):
            key = tape['model'], tape['leverage'], tape['seed']
            assert key not in seen
            seen.add(key)
            row = rows[key]
            assert_selection(row, tape)
            dates = tape['curve']['days']
            assert [dates[0], dates[-1]] == run['period']
            if fold == 'pooled':
                attribution = row['attribution']
                net = row['summary']['annual']['2025']['return_']
                assert isclose(attribution['inside'] + attribution['outside'] - attribution['finance'],
                               net, abs_tol=1e-9)
                recalculated = likeness.measure(tape, row)
                assert set(recalculated) == set(row['likeness'])
                for field, value in recalculated.items():
                    archived = row['likeness'][field]
                    assert value == archived or isclose(value, archived, rel_tol=1e-12, abs_tol=1e-12), (key, field)
            groups[fold, *key[:2]].append(row)
        assert seen == rows.keys() and len(seen) == run['accounts'] and not run['timing_unknown']

        matched = pairs[fold] = defaultdict(list)
        for pair in ea.read_rows(OUT / f'pairs-{fold}.jsonl'):
            model, ref, level, seed = (pair[k] for k in ('model', 'reference', 'leverage', 'seed'))
            assert ref == (POOL_REF[level] if fold == 'pooled' else BASE)
            assert pair == pairing(fold, rows[model, level, seed], rows[ref, level, seed])
            matched[model, level].append(pair)
        assert sum(map(len, matched.values())) == run['pairs']
        for level in LEVELS:
            seeds = FAST if fold == 'pooled' else (0,)
            active = (BASE, SA, *gates[fold]['passed'][level]) if fold == 'pooled' else models(fold)
            assert set(k[0] for k in rows if k[1] == level) == set(active)
            for model in active:
                assert sorted(r['seed'] for r in groups[fold, model, level]) == list(seeds)
                expected = model in CANDIDATES if fold == 'pooled' else model != BASE
                if expected:
                    assert sorted(p['seed'] for p in matched[model, level]) == list(seeds)
    return fits, gates, runs, groups, pairs


def feature_table(fits):
    values = defaultdict(list)
    with (OUT / 'coefficients.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(('fold', 'model', 'feature', 'state', 'basis', 'coefficient'))
        for fold, fit in fits.items():
            for row in coefficients(fit['arms']):
                writer.writerow((fold, *row))
                model, name, state, _, value = row
                if fold == 'pooled' and (not state or name in STAGES):
                    values[state or name, model].append(value)
    columns = models('pooled')
    return table(['合并拟合列', *columns], (
        [name, *('／'.join(f'{v:+.4f}' for v in values[name, a]) or '—' for a in columns)]
        for name in dict.fromkeys(n for n, _ in values)))


def source_table(technical):
    source = {**SOURCE, **MOMENTUM_SOURCES}
    rows = [[name, *(part.replace('；', '，') for part in source[name])] for name in (*technical, *STAGES)]
    rows.extend((
        ['50M 资格', 'Martin 原话', '2025-11-25 直播 56ECvN_79n0 00:20:57。沿 SL2 取完整 20 日均成交额'],
        ['M-c2 移除 ADR／NR7', '本轮消融', '① 波幅和④窄幅原话保留在出处里，检验这两列是否影响赢家入选'],
        ['秩、二次秩、缺失编码和三级截距', 'SL2 模型编码', '用来拟合偏好，成交额二次项固定为零'],
        ['K-pre、C-50、R-idx、前夜资金截单', 'QO1／SL2', '沿用账户执行底座'],
    ))
    return table(['列或机制', '出处类型', '日 K 含义'], rows)


def annual_rows(groups):
    for (model, level), rows in groups.items():
        annual = [[r['summary']['annual'][y]['return_'] for r in rows] for y in ea.YEARS]
        losses = [sum(value <= 0 for value in year) for year in annual]
        yield [model, level, *('／'.join(f'{v:+.2%}' for v in year) for year in annual),
               *losses, sum(all(r['hard'].values()) for r in rows),
               f'{max(r["realized"]["max_active"] for r in rows):.2%}',
               f'{max(r["likeness"]["single_peak"] for r in rows):.2%}']


def winner_rows(groups):
    for (model, level), rows in groups.items():
        winners = [w for r in rows for w in r['taste']]
        yield [model, level, f'{sum(w["known_leg"] for w in winners)}/{len(winners)}',
               f'${median(w["turnover"] for w in winners) / 1e6:.1f}M',
               f'{median(w["adr"] for w in winners):.2%}',
               f'{fmean(r["top3_share"] for r in rows):.2%}']


def each_winner(groups):
    for (model, level), rows in groups.items():
        for r in rows:
            yield [model, level, r['seed'], *(
                f'{w["code"]} {w["entry"]} {w["pnl"]:+.2%}' + ('*' if w['known_leg'] else '')
                for w in r['taste'])]


def cross_rows(groups, gates, pairs):
    for fold, (label, year) in YEAR_TITLES.items():
        for model, level in product(models(fold), LEVELS):
            row, = groups[fold, model, level]
            info = gates[fold]['arms'][model]
            scope = row['year_scope']
            v4 = f'{row["summary"]["v4"]:.2f}'
            if model != BASE:
                pair, = pairs[fold][model, level]
                score = pair['metrics']['v4']
                v4 += f' ({score["candidate"] - score["reference"]:+.2f})'
            yield [label, model, level, info['n'], *(info[k] for k in STATS),
                   sum(r['timely'] for r in scope['cases'].values()), f'{scope["share"]:.2%}', v4,
                   f'{row["summary"]["annual"][year]["return_"]:+.2%}', f'{row["summary"]["drawdown"]:.2%}']


def focus_rows(gate, pooled):
    focus = [leg for leg in gate['segments'] if leg['code'] in ('US.TSLA', 'US.AMPX')]
    assert len(focus) == 2
    for leg, model in product(focus, gate['arms']):
        item = gate['arms'][model]['cases'][leg['key']]
        accounts = []
        for level in LEVELS:
            rows = pooled.get((model, level), [])
            opens = [r['segments'][leg['key']] for r in rows]
            accounts.append('／'.join((r['first'] or '—') + ('*' if r['timely'] else '') for r in opens)
                            or '预检止步')
        yield [leg['code'], leg['first_date'], model, f'{item["floor50_days"]}/{item["window"]}',
               *(item[k] or '—' for k in STATS), *accounts]


def report(comparison, decision, rationale):
    fits, gates, runs, groups, pairs = load_round()
    gate, fit = gates['pooled'], fits['pooled']
    pooled = {(a, l): rows for (f, a, l), rows in groups.items() if f == 'pooled'}
    paired = pairs['pooled']
    shown = [a for a in models('pooled') if all((a, level) in pooled for level in LEVELS)]
    leads = []
    for model in CANDIDATES:
        scores = []
        for level in LEVELS:
            rows = paired.get((model, level))
            shown_score = pair_cell(rows, 'v4', '.2f') if rows else '预检止步'
            scores.append(f'{level} {shown_score}')
        leads.append(f'{model} 为 ' + '、'.join(scores))
    rules = ROOT.parents[2] / 'notes/RULES_CN.md'
    body = '\n\n'.join((
        '# SL4 · 低维偏好补回动量',
        '合并拟合三种子配对 v4（L2.8 对 QO1／PF1，L1 对 S-a），' + '，'.join(leads) + '。',
        comparison.rstrip('。') + '。',
        decision.rstrip('。') + '。',
        '## LK1 · 像不像他与神似标尺',
        table(['取值', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
              likeness_lines(pooled, shown)),
        '两档合并账户都取种子 0、1、2 的均值。赢家仓位是已平盈利多头的收盘峰值仓位中位。'
        + likeness.sources(),
        '## 跑前预检',
        table(['取值', '日均名单', '及时名单／28', '及时可挂／28', '及时前四／28', '前四触价／28', '合并回放'],
              ([a, f'{item["width"]:.2f}', *(item[k] for k in STATS),
                '底座' if a in (BASE, SA) else '／'.join(l for l in LEVELS if a in gate['passed'][l]) or '止步']
               for a, item in gate['arms'].items())),
        f'静态预检耗时 {gate["seconds"]:.2f} 秒，及时窗至段中点。两档底座都是 18/28，低于 9 段才止步。'
        f'50M 资格从原始挂单供给中剔除 {gate["floor_removed_tickets"]:,} 个股票日。星号标记及时实买。 [完整 28 段](preflight-pooled.json)',
        table(['代码', '段首', '取值', '≥50M 日／及时窗', '首次名单', '首次可挂', '首次前四',
               '首次前四触价', 'L2.8 实买 0／1／2', 'L1 实买 0／1／2'], focus_rows(gate, pooled)),
        '## 合并拟合配对',
        table(['取值', '底座', '档位', '各种子 v4 差 0／1／2', *(label for _, label, _ in PAIR_FIELDS)], (
            [a, POOL_REF[level], level, '／'.join(f'{p["metrics"]["v4"]["candidate"] - p["metrics"]["v4"]["reference"]:+.2f}'
                                                for p in rows),
             *(pair_cell(rows, name, fmt) for name, _, fmt in PAIR_FIELDS)]
            for (a, level), rows in paired.items())),
        '2025 段外是按 2025 年初权益计的逐日盯市贡献，含成交费，融资分列。'
        '冻结股票池名单含事后成分，合同比对为选择期诊断。 [种子配对](pairs-pooled.jsonl)',
        table(['取值', '档位', '2024 种子 0／1／2', '2025 种子 0／1／2', '2024 非盈利数', '2025 非盈利数',
               '既有硬线全过／3', '主动部署峰值', '收盘单票峰值'], annual_rows(pooled)),
        table(['取值', '档位', '前三赢家重叠公开段', '前夜 20 日成交额中位数', '前夜 ADR 中位数', '前三占正利润'],
              winner_rows(pooled)),
        '重合按已平前三盈利多头的持有区间是否与同标的公开段相交计。星号标记重合，百分比为单笔净交易盈亏占账户初始权益的比例。',
        table(['取值', '档位', '种子', '赢家 1', '赢家 2', '赢家 3'], each_winner(pooled)),
        '## 普通跨年参考',
        table(['训练→评估', '取值', '档位', '公开段数', '及时名单', '可挂', '前四', '前四触价', '及时实买',
               '段内资金', 'v4（比同折底座）', '评估年收益', '回撤'], cross_rows(groups, gates, pairs)),
        '两折用各自训练年的标签、参考秩和定宽，评估年空仓起跑。保留全部股票代码，沿 SL2 常规暖机。'
        '反向互考用晚年拟合，属于选择期内的跨年诊断。 [2024→2025](accounts-forward.jsonl) · [2025→2024](accounts-reverse-warm.jsonl)',
        '## 判读',
        rationale.rstrip('。') + '。',
        '## 系数',
        '技术列依次为秩、二次秩、缺失项。三个候选输入数为 37、37、35，保留三级阶段截距。'
        'PF1、S-a 的全量阶段交互和各折系数见 CSV。 [三折全系数](coefficients.csv)',
        feature_table(fits),
        '## 出处',
        source_table(tuple(n for n in fit['arms'][CANDIDATES[0]]['columns'] if n not in STAGES)),
        f'数字窗长和量化口径属于日 K 翻译。 [Martin 访谈整理]({rules}) · '
        '[SL2 出处和参考表](../sl2/REPORT_CN.md)',
        '## 入场日风险',
        table(['取值／档位', '口径', '首开数', 'P95', 'P99', '最差'], (
            [key, '收盘损失' if stat == 'close' else '全日 Low 暴露', r['n'],
             *(f'{r[p]:.2%}' for p in ('p95', 'p99', 'max'))]
            for key, risk in runs['pooled']['tails'].items() for stat, r in risk.items())),
        '全日 Low 暴露含成交前可能已出现的低点。 [预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · '
        '[合并账户](accounts-pooled.jsonl) · [逐笔账本](ledgers-pooled.jsonl.gz)',
    )) + '\n'

    cache = validate(checksum=True)
    manifest = CACHE / 'MANIFEST.json'
    manifest_sha = sha(manifest)
    assert cache['max_date'] == STOP and not WORK.exists()
    assert all(data['cache_manifest_sha256'] == manifest_sha and data['cache_sha256'] == cache['sha256']
               for data in fits.values())
    assert tuple(MOMENTUM) == tuple(MOMENTUM_SOURCES)
    liquidity = {a: v for a, n, state, kind, v in coefficients(fit['arms'])
                 if n == LIQUIDITY and not state and kind == 'rank'}
    review = '\n\n'.join((
        '# SL4 自审',
        '## 共享缓存',
        f'缓存由提交 `{cache["build_commit"]}` 构建。最大日期 {cache["max_date"]}，最后一组特征截至 '
        f'{cache["last_feature_asof"]}，暖机从 {cache["warmup_from"]} 开始。'
        f'共 {cache["stocks"]:,} 个代码，全矩阵 {cache["shape"][0]} × {cache["shape"][1]:,}，'
        f'日×代码索引 {cache["lookup_shape"][0]} × {cache["lookup_shape"][1]:,}。'
        '按 SL2 的 PF1 基础资格存储有效股票日，索引保留全池代码。'
        f'自审重新计算三个文件的 SHA-256，并核对三折引用的是同一份只读清单。 [MANIFEST]({manifest})',
        table(['文件', 'SHA-256'], cache['sha256'].items()),
        f'清单 SHA-256 为 `{manifest_sha}`。',
        '## 生效核验',
        table(['取值', '原始输入数', '成交额主秩系数', '补回列至少一个有效系数'], (
            [a, len(fit['arms'][a]['columns']), f'{liquidity[a]:+.6f}', f'{len(MOMENTUM)}/{len(MOMENTUM)}']
            for a in CANDIDATES)),
        '全部入模列及非零系数在账户回放前逐折输出。PF1／S-a 的合并账户和四个普通跨年对照复现原账本摘要。'
        ' [合并核验](fit-pooled.log) · [正向](fit-forward.log) · [反向](fit-reverse-warm.log)',
        '## 时点与选择期',
        '名单、特征、周线、资格、挂单排序、触发价、初始风险锚和资金预留用 d−1 或更早。'
        '当日开高只用于已挂订单的价格路径，C-50 使用当日已收盘的日 K 决定次开退出。'
        '合并拟合用整段选择期标签。跨年互考只用训练年标签、秩参考和定宽。',
        table(['代码', '决策日', '日 K 截点', '完成周截点', '独立前缀重算列'],
              ([row[k] for k in ('code', 'decision', 'cutoff', 'week', 'columns')] for row in fit['prefixes'])),
        f'自审核对 {sum(r["accounts"] for r in runs.values())} 个账本的曲线日期、事件、摘要及逐种子配对，时点未知为零。'
        '缓存用截至 2025-12-31 的选择期面板，指数 CSV 无缓冲读到末日即停。测试启用选择期守卫，覆盖截点及混期台账拦截。',
        '人工查出处时有一次搜索目录范围过宽，打开混期台账并显示了一条 2026 记录。'
        '预登记已在此之前锁定，后续检索收窄到具体文件。该记录未进入构建、拟合、预检、回放或结论。'
        '研究输入均截至 2025-12-31。',
        '## 资源与回归',
        f'重任务绑定 CPU 1，CPU 配额 80%，单进程、单线程，850 MiB cgroup 上限且禁交换。'
        f'构建峰值 RSS {fit["feature_rss_mib"]:.1f} MiB，拟合峰值 {max(r["rss_mib"] for r in fits.values()):.1f} MiB，'
        f'回放峰值 {max(r["rss_mib"] for r in runs.values()):.1f} MiB。轮次临时数组已清理，保留共享缓存。'
        ' [阶段与回归日志](stage-status.log)',
        '首次构建在落盘时触发写入守卫，迁入受守卫保护的轮次暂存目录后重新构建并发布。'
        ' [构建日志](build.log)',
    )) + '\n'
    (OUT / 'REPORT_CN.md').write_text(body, encoding='utf-8')
    (OUT / 'SELF_REVIEW_CN.md').write_text(review, encoding='utf-8')


if __name__ == '__main__':
    require_limits()
    parser = argparse.ArgumentParser()
    parser.add_argument('--comparison', required=True)
    parser.add_argument('--decision', required=True)
    parser.add_argument('--rationale', required=True)
    args = parser.parse_args()
    report(args.comparison, args.decision, args.rationale)
