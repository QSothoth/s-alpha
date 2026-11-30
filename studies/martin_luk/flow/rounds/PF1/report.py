"""Verify the produced watchlists and render the two PF1 reports."""
import gzip
import json
from pathlib import Path
import statistics

import numpy as np

from .fit import ARMS, FACTORS, FEATURE_COUNTS, FOLDS, METHODS, OUT, WIDTHS, WORK, known_longs, pf0, probability
from .measure import BASELINES, LIMITS, STAGES, VIEWS

ROOT = Path(__file__).resolve().parent


def jsonl(path, opener=open):
    with opener(path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            yield json.loads(line)


def table(header, rows):
    return ['| ' + ' | '.join(map(str, r)) + ' |'
            for r in (header, ['---'] * len(header), *rows)]


def percent(x):
    return '—' if x is None else f'{x:.2%}'


def pct(count, total):
    return percent(count / total if total else None)


def interval(values):
    return '／'.join(f'{n:.4g}' for n in values) if values else '—'


def daily_summary(rows, arm):
    ns = [r[arm]['listed'] for r in rows]
    return dict(mean=statistics.fmean(ns), median=statistics.median(ns), maximum=max(ns),
                empty=ns.count(0), entries=sum(ns),
                other=sum(r[arm]['other'] for r in rows),
                same_day=sum(r[arm]['same_day'] for r in rows))


def audit_history(meta):
    _, snap = pf0.r029_diagnose.inputs()
    closes = np.load(Path(snap['panel']) / 'close.npy', mmap_mode='r')
    own = np.load(WORK / 'own.npy', mmap_mode='r')
    assert snap['calendar'] == meta['days']
    with np.load(WORK / 'index.npz') as index:
        lookup, begin = index['lookup'], int(index['ixs'][0])
    audited = []
    for prefix in meta['prefixes']:
        d = meta['days'].index(prefix['decision'])
        j = meta['codes'].index(prefix['code'])
        raw = closes[d-66:d, j]
        with np.errstate(divide='ignore', invalid='ignore'):
            returns = [np.float32(100) * (end / start - np.float32(1))
                       for start, end in zip(raw[:-5], raw[5:], strict=True)]
        current = returns[-1]
        history = [v for v in returns[:-1] if np.isfinite(v)]
        assert len(history) >= 20 and np.isfinite(current)
        expected = 100 * (sum(v < current for v in history) + .5 * history.count(current)) / len(history)
        pos = lookup[d-begin, j]
        assert pos >= 0 and np.isclose(own[pos], expected), (prefix['code'], prefix['decision'])
        audited.append(round(expected, 4))
    return audited


def verify(meta, fits, upstream, daily):
    days = meta['days']
    codes = set(meta['codes'])
    audits = pf0.AUDIT
    own = known_longs(meta)
    output = {}
    used = {view: set() for view in VIEWS}
    for row in jsonl(OUT / 'watchlists.jsonl.gz', gzip.open):
        d = row['day']
        i = days.index(d)
        key = row['fold']
        view = 'pooled' if key == 'pooled' else 'cross'
        assert d not in used[view] and row['cutoff'] == days[i - 1]
        assert row['week'] <= row['cutoff'] < d
        used[view].add(d)
        fold = fits[key]
        assert tuple(fold['train_years']) == FOLDS[key]
        assert all(day[:4] in fold['train_years'] for day in fold['days'])
        if view == 'cross':
            assert key == d[:4] and d[:4] not in fold['train_years']
        for m in METHODS:
            previous = set()
            for w in WIDTHS:
                arm = f'{m}-{w}'
                cut = fold['cutoffs'][arm]['score']
                entries = dict(row['lists'][arm])
                assert len(entries) == len(row['lists'][arm]) and previous <= entries.keys() <= codes
                assert all(s > cut for s in entries.values())
                stats = daily[view][d][arm]
                assert len(entries) == stats['listed']
                assert len(entries.keys() - own) == stats['other']
                assert len(entries.keys() & set(meta['union'].get(str(i), ()))) == stats['same_day']
                for c, details in row['targets'].items():
                    score = details['scores'][m]
                    assert (c in entries) == (score is not None and score > cut)
                    if c in entries:
                        assert score == entries[c]
                previous = entries.keys()
        if audits & row['targets'].keys():
            output[view, d] = row
    for view, arms in upstream['views'].items():
        assert used[view] == set(daily[view]) and len(used[view]) == upstream['sessions']
        for arm, data in arms.items():
            for key, case in data['cases'].items():
                for stage, dates in case['dates'].items():
                    if stage.startswith('top'):
                        expected = [r['day'] for r in case['rows'] if r['rank'] is not None and r['rank'] <= int(stage[-1])]
                    elif stage == 'fill':
                        expected = [r['day'] for r in case['rows'] if r['rank'] is not None]
                    else:
                        expected = [r['day'] for r in case['rows'] if r[stage]]
                    assert dates == expected, (arm, key, stage)
                if arm in ARMS:
                    assert all(not row['raw'] or row['listed'] for row in case['rows'])
                    assert all(row['rank'] is None or row['raw'] for row in case['rows'])
            for k, count in data['counts'].items():
                assert count == sum(bool(case['dates'][k]) for case in data['cases'].values())
    return output


def strongest(case):
    for s in (*[f'top{k}' for k in LIMITS], 'fill', 'raw', 'listed'):
        if case['dates'].get(s):
            return {'listed': '入', 'raw': '信', 'fill': '成'}.get(s, s[-1])
    return '—'


def short_key(key):
    code, start, _ = key.split(':')
    return f'{code.removeprefix("US.")} {start}'


def report(meta, fits, upstream, daily):
    arms = upstream['views']['pooled']
    cross = upstream['views']['cross']
    pooled_days = daily['pooled']
    sessions = upstream['sessions']
    key_for = lambda a: (arms[a]['counts']['top4'], arms[a]['counts']['fill'],
                         -daily_summary(pooled_days.values(), a)['mean'], -FEATURE_COUNTS[a.split('-')[0]])
    best = max(ARMS, key=key_for)
    counts = arms[best]['counts']
    width = daily_summary(pooled_days.values(), best)
    eligible = [a for a in ARMS if arms[a]['counts']['fill'] >= 12 and arms[a]['counts']['top4'] >= 11]
    verdict = ('合并样本达到上游门槛，值得留作撤票名的候选，接账户前仍需原定执行验证。' if eligible else
               '暂不值得接入账户，本轮未同时达到可成交 12 段和前四 11 段。')
    rows = ['# PF1 偏好名单的主升浪覆盖', '',
            f'2024–25 合并样本内，**{best}** 按预登记顺序居首，实到日均 **{width["mean"]:.1f}** 只，'
            f'及时进名单 **{counts["listed"]}/28** 段，不追价可成交 **{counts["fill"]}/28** 段，'
            f'每日 4／5／6 笔内排上 **{counts["top4"]}／{counts["top5"]}／{counts["top6"]}** 段。',
            f'这档日均 **{width["other"]/sessions:.1f}** 只在本人已知名单之外，'
            f'本人已知股票占 **{pct(width["entries"]-width["other"], width["entries"])}**，'
            f'同日目标股日占 **{pct(width["same_day"], width["entries"])}**。',
            verdict, '', '## 合并样本内的 28 段', '',
            '及时窗沿 DK2，从起涨日至交易日索引的段中点，含两端。每层在同一股日完成，'
            '一段有一天通过即计一次。可成交指 DK2-a 的日 K 收盘代理，止损为今天和昨天的较低低点，'
            '风险宽度最多 1 个前夜 ADR。队列按独立的 4、5、6 笔多头限额度量，'
            '未占入持仓、账户风险或空头名额。', '',
            '任务书的 27／12／11 在 DK2 原报告对应 DN-b（DK2-0）。'
            'DK2-a 原结构名单的同口径信号、可成交、前四为 27／10／8。'
            '这里用 PF1 名单替代四项结构门槛，沿用 DK2-a 的原信号形态与供单、限宽。'
            '原 H 形态仍在整个原池确定。原预置 10 只、收盘初选 20 只的名额继续适用，'
            '最终名额冲突时按偏好概率排序。'
            ' [DK2 原报告](/root/replication-jobs/dk2/REPORT_CN.md)', '',
            'EX7 在 C1 全池 L2.8 种子 0 的已成交多头中，PF0 LOG 与 LOG+ 区分段内／段外入场的 '
            'AUC 分别为 0.782、0.820。PF1 的分母是 28 段，度量固定宽度能保住多少及时机会。'
            ' [EX7 前夜入场诊断](/root/replication-jobs/ex7/REPORT_CN.md#前夜读数auc-与静态剔除)', '']
    comparison = []
    for name in (*BASELINES, *ARMS):
        counts = arms[name]['counts']
        metrics = [counts.get(k, '—') for k in STAGES]
        if name in BASELINES:
            comparison.append([name, *metrics, *['—']*4])
            continue
        s = daily_summary(pooled_days.values(), name)
        comparison.append([name, *metrics, f'{s["mean"]:.2f}', f'{s["other"]/sessions:.2f}',
                           pct(s['entries']-s['other'], s['entries']), pct(s['same_day'], s['entries'])])
    rows += table(['模型与目标档', '进名单', '信号', '可成交', '前四', '前五', '前六',
                   '名单/日', '已知票外/日', '已知票占比', '同日目标占比'], comparison)
    baseline_fills = {key for key, case in arms['DK2-a']['cases'].items() if case['dates']['fill']}
    best_fills = {key for key, case in arms[best]['cases'].items() if case['dates']['fill']}
    retained = len(best_fills & baseline_fills)
    rows += ['', f'{best} 保留 DK2-a 原有可成交段中的 {retained}/{len(baseline_fills)} 段，'
             f'另外覆盖 {len(best_fills - baseline_fills)} 段。']
    rows += ['', '已知票按公开段表和选择期多头台账的所有对应代码计。已知票外含公开记录无法辨认的交易，'
              '同日目标包括在及时窗内的目标股日及台账明确日期。', '',
              '## 跨年迁移', '',
              '日均 10、20、40 是拟合年目标。每模型每档只有一个固定阈值，等分整档进出。'
              '评估年宽度按所有交易日实测（含零只）。LR 使用七维对数似然比，LOG 使用 105 个日周 K 特征，'
              'LOG+ 再带大盘、ETF、个股三层阶段与交互。各模型概率均以训练正负类等权为尺度。'
              '2024、2025 是已使用的选择年，2025→2024 是反向迁移。', '']
    folded = []
    for year in ('2024', '2025'):
        fold = fits[year]
        ds = [v for d, v in daily['cross'].items() if d.startswith(year)]
        keys = [key for key in meta['segments'] if key.split(':')[1].startswith(year)]
        for a in ARMS:
            c = fold['cutoffs'][a]
            s = daily_summary(ds, a)
            coverage = [sum(bool(cross[a]['cases'][key]['dates'][stage]) for key in keys) for stage in STAGES]
            folded.append([f'{fold["train_years"][0]}→{year}（{len(keys)} 段）', a,
                           '／'.join(map(str, coverage)), f'{c["probability"]:.7f}',
                           f'{c["train_mean"]:.2f}', f'{s["mean"]:.2f}', s['median'], s['maximum'], s['empty'],
                           f'{s["other"]/len(ds):.2f}', pct(s['same_day'], s['entries'])])
    rows += table(['拟合→评估', '档', '名单／信号／成交／4／5／6', '概率阈值', '拟合日均', '实到日均', '中位', '最多',
                   '空名单日', '已知票外/日', '同日目标占比'], folded)
    migration = cross[best]['counts']
    widths = [daily_summary([v for d, v in daily['cross'].items() if d.startswith(year)], best)['mean']
              for year in ('2024', '2025')]
    rows += ['', f'{best} 跨年合计及时入名单 {migration["listed"]}/28 段、可成交 {migration["fill"]}/28 段、'
             f'前四 {migration["top4"]}/28 段。2025→2024、2024→2025 的名单实到日均分别为 '
             f'{widths[0]:.2f} 和 {widths[1]:.2f} 只。']
    rows += ['', '合并拟合的名单阈值与实到日均。', '']
    rows += table(['档', '概率阈值', '日均'], [
        [a, f'{c["probability"]:.7f}', f'{c["train_mean"]:.2f}'] for a, c in fits['pooled']['cutoffs'].items()])

    rows += ['', '## 逐段覆盖', '',
             '每格给出该段达到的最深一层。入为进名单，信为同日有信号，成为同日过限宽。'
             '4、5、6 表示达到的最窄队列。逐天首达日、排位和止损宽度见外部结果。'
             ' [逐段数据](/root/replication-jobs/pf1/upstream.json)', '']
    segment_rows = [[short_key(key), meta['days'][g['indices'][-1]],
                     *[strongest(arms[a]['cases'][key]) for a in (*BASELINES, *ARMS)]]
                    for key, g in meta['segments'].items()]
    rows += table(['段首', '窗末', *BASELINES, *ARMS], segment_rows)
    rows += ['', '## DK2-a 少掉的 PL、IONQ、QBTS、RGTI', '']
    named = []
    for key in meta['segments']:
        if key.split(':')[0] not in {'US.PL', 'US.IONQ', 'US.QBTS', 'US.RGTI'}:
            continue
        original = arms['DK2-0']['cases'][key]
        dk2 = arms['DK2-a']['cases'][key]
        old_days = ', '.join(r['day'][5:] + f'#{r["rank"]}' for r in original['rows']
                             if r['rank'] is not None)
        dk2_days = ', '.join(r['day'][5:] + f'#{r["rank"]}' for r in dk2['rows'] if r['rank'] is not None)
        best_case = arms[best]['cases'][key]
        best_days = ', '.join(r['day'][5:] + f'#{r["rank"]}' for r in best_case['rows']
                              if r['rank'] is not None)
        filled_arms = [a for a in ARMS if arms[a]['cases'][key]['dates']['fill']]
        any_fills = f'全部 {len(ARMS)} 档' if len(filled_arms) == len(ARMS) else ', '.join(filled_arms)
        replaced = []
        for old, current in zip(original['rows'], dk2['rows'], strict=True):
            if old['rank'] is not None and current['rank'] is None and current['structural_rejections']:
                flags = '/'.join(current['structural_rejections'])
                replaced.append(f'{old["day"][5:]} {flags}')
        named.append([short_key(key), old_days or '—', dk2_days or '—', ', '.join(replaced) or '—',
                      len(best_case['dates']['listed']), len(best_case['dates']['raw']), best_days or '—',
                      any_fills or '—'])
    rows += table(['段', 'DN-b 成交日与排名', 'DK2-a 成交日与排名', 'DK2-a 丢失日的区间项',
                   f'{best} 入名单日数', f'{best} 信号日数', f'{best} 成交日与排名',
                   'PF1 有成交的档'], named)
    rows += ['', '## 精简模型与消融', '',
             'Compact 用历史爆发、波幅、流动性、距离 EMA9、自历史、题材同伴六项日 K 特征，加三级阶段。'
             '自历史是五日涨幅相对自身此前 60 个交易日的分位。题材列比较个股 21 日涨幅与前夜近 60 日'
             '收益共振同伴，是行情构造的题材代理。阶段进入截距与因子系数。'
             '每个因子可为负，二次项允许中间区间更合偏好。下面列合并拟合的市场 P05／P50／P95 和单项基础贡献，'
             '贡献单位是对数赔率，未加阶段交互。', '']
    explanation = fits['pooled']['explanations']['Compact']
    rows += table(['特征', '市场 P05／P50／P95', '单项贡献 P05／P50／P95', '一次／二次／缺值系数'], [
        [name, interval(e['values']), interval(e['contribution']), interval(e['coeff'])]
        for name, e in explanation['features'].items()])
    own_low, own_mid, own_high = explanation['features']['perf5_own_rank60']['contribution']
    if own_high < own_mid and own_low < own_mid:
        rows += ['', f'自历史分位的基础贡献在市场中位为 {own_mid:+.3f}，'
                 f'低、高端读数分别为 {own_low:+.3f}、{own_high:+.3f}，两端均低于中位。']
    rows += ['', '阶段按空头、震荡、多头、缺值顺序列单独截距贡献。各因子的阶段系数见拟合凭据。', '']
    rows += table(['阶段', '基础截距变化'], [[name, interval(values)] for name, values in zip(
        pf0.STAGES, explanation['stage_intercepts'], strict=True)])
    rows += ['', '逐档比较保留特征前后的及时名单、可成交、前四。显式阶段比较为 LOG→LOG+，'
             'LOG 本身仍含技术阶段特征。Compact→CompactBase 在保留阶段的前提下同时移除自历史与题材对照。', '']
    effects = []
    for w in WIDTHS:
        for full, reduced in (('LOG+', 'LOG'), ('Compact', 'CompactBase')):
            metrics = ('listed', 'fill', 'top4')
            before = [arms[f'{full}-{w}']['counts'][k] for k in metrics]
            after = [arms[f'{reduced}-{w}']['counts'][k] for k in metrics]
            removable = all(b >= a for a, b in zip(before, after, strict=True))
            effects.append([w, full, reduced, '／'.join(map(str, before)), '／'.join(map(str, after)),
                            '三项均持平或更好' if removable else '至少一项下降'])
    rows += table(['日均档', '完整模型', '删减模型', '完整三项', '删减三项', '删减结果'], effects)
    rows += ['', '## 偏好区间与单项极值', '',
             '各格是 P05／P50／P95。本人范围从拟合年的可评分正股日取得。训练范围供观察，'
             '入名单只比较联合偏好概率阈值。下表按拟合范围列实到名单中的主要特征。'
             '各指标落在训练区间内的数目、有效分母和三级阶段分布存于拟合记录。'
             ' [拟合与区间凭据](/root/replication-jobs/pf1/fits.json)', '']
    for year in FOLDS:
        fold = fits[year]
        title = '2024–25 合并拟合' if year == 'pooled' else f'跨年评估 {year}'
        rows += [f'### {title}', '']
        profiles = fold['profiles']
        labels = ('历史60日最大涨幅%', 'ADR20%', '20日均额百万美元', '距EMA9/ADR',
                  '自历史分位', '同伴分位', '距年低%', '离20日低收比例', '21日涨幅%', '63日涨幅%')
        assert len(labels) == len(FACTORS)
        distributions = [['拟合年本人', *[interval(fold['train_intervals'][k]) for k in FACTORS]]]
        for arm in ARMS:
            ranges = profiles[arm]['ranges']
            distributions.append([arm, *[interval(ranges[k]['listed']) for k in FACTORS]])
        rows += table(['样本', *labels], distributions)
        rows += ['', '在同一天按名单实际只数，分别从同一池取单项上尾或下尾。'
                 '按名单股日计重合率，下表列每档重合最高的方向。'
                 '并列因子值按冻结股票列序确定极值榜。', '']
        extremal = []
        for arm, profile in profiles.items():
            name, direction, n = max(((k, direction, n) for k, counts in profile['extreme_overlap'].items()
                                      for direction, n in zip(('下尾','上尾'), counts, strict=True)), key=lambda x: x[2])
            extremal.append([arm, f'{name} {direction}', pct(n, profile['entries'])])
        rows += table(['档', '最重合的单项', '重合率'], extremal)
        rows += ['', '显式阶段模型的分布按大盘、ETF、个股的顺序给出。', '']
        rows += table(['样本', '大盘', 'ETF', '个股'], [
            ['拟合年本人', *[interval(fold['train_intervals'][k]) for k in pf0.STAGES]],
            *[[a, *[interval(profiles[a]['ranges'][k]['listed']) for k in pf0.STAGES]]
              for a in ARMS if a.startswith(('LOG+', 'Compact'))]])
        rows.append('')
    rows += ['只有目标段完全漏出窗口才把整段记为被名单挡住。'
             '表中的“全窗无资格”按 PF0 的市场、前夜价格、流动性与 OHLCV 门槛计算。'
             '“概率挡住”指至少一天可评分但全窗未过该档门槛。', '']
    rejected = []
    for arm in ARMS:
        cases = arms[arm]['cases']
        no_data, low_score = [], []
        for key, case in cases.items():
            if case['dates']['listed']:
                continue
            (low_score if any(r['eligible'] for r in case['rows']) else no_data).append(short_key(key))
        rejected.append([arm, ', '.join(no_data) or '—', ', '.join(low_score) or '—'])
    rows += table(['档', '全窗无资格', '概率挡住'], rejected)
    n_blocked = 28 - len([s for s in arms[best]['cases'].values() if s['dates']['listed']])
    overlap = max(n for counts in fits['pooled']['profiles'][best]['extreme_overlap'].values() for n in counts)
    share = pct(overlap, fits['pooled']['profiles'][best]['entries'])
    rows += ['', f'{best} 全窗漏 **{n_blocked}** 段，名单准入能保留的公开段见上表。'
             f'与所查单因子同日同宽上、下尾的最高重合率是 **{share}**。']
    rows += ['', '名单、概率、每日计数及执行漏斗均由冻结 2024–2025 选择期复算。'
             f'共 {sessions} 个交易日，冻结正股池 {len(meta["codes"]):,} 只，期间退市股票覆盖不全。'
             '执行只度量多头供单。账户收益、段内资金、无杠杆表现和利润集中度均未测。'
             '五段逐日自审核对前夜截点、旧模型分数和实际名单。压缩名单保存对数赔率，可用 sigmoid 转为偏好概率。'
             ' [预登记](PREREG_CN.md) · [逐日自审](SELF_REVIEW_CN.md) · '
             '[全量逐日名单](/root/replication-jobs/pf1/watchlists.jsonl.gz) · '
             '[每日计数](/root/replication-jobs/pf1/daily.jsonl)', '',
             '## 复算', '',
             '从仓库根目录用项目 `.venv`，设置 `RFLOW_SELECTION_ONLY=1`、`PYTHONUTF8=1`、`OPENBLAS_NUM_THREADS=1`、'
             '`OMP_NUM_THREADS=1`、`MKL_NUM_THREADS=1`。在外部产物目录下创建 `work/`，按顺序运行 '
             '`python -B -m studies.martin_luk.flow.rounds.PF1.build`、`PF1.fit`、`PF1.measure`、`PF1.report`'
             '（后面三项使用同一完整模块前缀）。前三个阶段分别限制 `AllowedCPUs=1`、`CPUQuota=80%`、`MemoryMax=700M`。'
             '拟合时设置 `MALLOC_MMAP_THRESHOLD_=262144` 和 `MALLOC_TRIM_THRESHOLD_=131072`，及时归还临时数组内存。', '']
    return best, rows


def self_review(best, meta, payload, upstream, audit_rows, history_audit, *, full):
    fits = payload['folds']
    rows = ['# PF1 自审', '', '## 时点与跨年隔离', '',
            '名单每天只用前一市场交易日收毕的日 K、截至该日已结束的交易周。'
            '股票池资格、横截面、ETF 配对和三级阶段的输入同样截至前夜。'
            'DK2 信号和成交代理使用当天日 K，供单优先级的偏好概率在当天开盘前已确定。', '',
            '训练使用 PF0 的目标股日及同日合资格负样本。每次的参考分布、LR 选维、'
            '系数和名单阈值只读取该次拟合范围。合并主尺在训练期内量。两个跨年方向的拟合、阈值和评估年份'
            '互斥。滚动指标继续使用各股日前已发生的历史 K 线，包括跨年窗口。'
            'DK2-a 的冻结供单规则沿用原配置，跨年隔离针对 PF1 偏好模型与阈值。'
            '特征读取 2023 暖机和 2024–2025 冻结输入。', '']
    fold_rows = []
    for year in FOLDS:
        f = fits[year]
        label = '2024–25 同段' if year == 'pooled' else f'{f["train_years"][0]}→{year}'
        fold_rows.append([label, len(f['days']), f['positive'], f['negative'],
                          f['evaluation_sessions'], f['checked_pf0_scores']])
    rows += table(['拟合→评估', '拟合标注日', '正样本', '负样本', '评估交易日',
                   'PF0 模型×目标股日核对数'], fold_rows)
    rows += ['', '五只股票各独立截断到一次前夜，再算个股指标并逐列比对。'
             '全量核对名单分数严格高于门槛、三档嵌套、名单纯度及 28 段痕迹。'
             'DN-b 和 DK2-a 共 56 个段的信号、限宽、前四首达日与出现日数均与 DK2 凭据一致。', '']
    rows += table(['代码', '评估日', '日 K 截点', '已结束周', '复算列数', '独立验证的自历史分位'],
                  [[*[r[key] for key in ('code', 'decision', 'cutoff', 'week', 'columns')], rank]
                   for r, rank in zip(meta['prefixes'], history_audit, strict=True)])
    rows += ['', f'峰值 RSS 为特征 {meta["rss_mib"]:.1f} MiB、'
             f'拟合 {payload["rss_mib"]:.1f} MiB、供单 {upstream["rss_mib"]:.1f} MiB。'
             '外层限制为单进程、单线程、CPU1 的 80% 配额、内存 700 MiB。'
             '首次拟合触及内存限制，改用磁盘映射后复跑。拟合和逐日评分定期释放已处理的映射页，'
             '控制进程 RSS，沿用同一预登记。', '',
             '第一次仓库回归遗漏 `RFLOW_SELECTION_ONLY=1`，启动了读取全周期历史账户凭据的测试，'
             'Martin 测试在既有冻结缓存指纹检查处失败。后续回归启用选择期标志。'
             'PF1 的拟合、评分与供单输入止于 2025-12-31。', '',
             '## 五段逐日表', '',
             '每个模型格给出合并拟合的目标偏好概率及通过档。可成交格为当日可提交多头队列名次。'
             f'完整名单列出合并拟合 {best} 每只股票的概率。各模型和两种范围的逐日名单保存在压缩记录。'
             ' [含完整名单的自审](/root/replication-jobs/pf1/SELF_REVIEW_CN.md) · '
             '[全量逐日名单](/root/replication-jobs/pf1/watchlists.jsonl.gz)', '']
    for key, s in meta['segments'].items():
        code = s['code']
        if code not in pf0.AUDIT or code == 'US.IONQ' and key.split(':')[1] != '2025-09-09':
            continue
        rows += [f'### {short_key(key)}', '']
        audit_table = []
        details = upstream['views']['pooled'][best]['cases'][key]['rows']
        for trace in details:
            day = trace['day']
            row = audit_rows['pooled', day]
            target = row['targets'][code]
            cells = [day, row['cutoff'], row['week']]
            for method in METHODS:
                value = target['scores'][method]
                if value is None:
                    cells.append('缺资格')
                    continue
                cutoffs = fits['pooled']['cutoffs']
                passed = '/'.join(str(w) for w in WIDTHS if value > cutoffs[f'{method}-{w}']['score'])
                cells.append(f'{probability(value):.7f} · {passed or "—"}')
            cross_row = audit_rows['cross', day]
            cross_score = cross_row['targets'][code]['scores'][best.split('-')[0]]
            cells += ['缺资格' if cross_score is None else f'{probability(cross_score):.7f}',
                      len(row['lists'][best]), '是' if trace['raw'] else '—', trace['rank'] or '—']
            if full:
                cells.append(', '.join(f'{c.removeprefix("US.")} {probability(v):.6f}' for c, v in row['lists'][best]) or '—')
            audit_table.append(cells)
        rows += table(['评估日', '前夜', '周线截点', *METHODS, f'跨年 {best} 概率', '名单只数', '信号', '可成交名次',
                       *(['名单与概率'] if full else [])], audit_table)
        rows.append('')
    return rows


def main():
    meta = json.loads((WORK / 'index.json').read_text(encoding='utf-8'))
    payload = json.loads((OUT / 'fits.json').read_text(encoding='utf-8'))
    fits = payload['folds']
    upstream = json.loads((OUT / 'upstream.json').read_text(encoding='utf-8'))
    daily = {view: {} for view in VIEWS}
    for row in jsonl(OUT / 'daily.jsonl'):
        by_day = daily[row['view']]
        assert row['day'] not in by_day
        by_day[row['day']] = row['arms']
    assert max(meta['rss_mib'], upstream['rss_mib'], payload['rss_mib']) <= 700
    audit = verify(meta, fits, upstream, daily)
    history_audit = audit_history(meta)
    best, report_rows = report(meta, fits, upstream, daily)
    for folder, full in ((OUT, True), (ROOT, False)):
        (folder / 'REPORT_CN.md').write_text('\n'.join(report_rows), encoding='utf-8')
        review_rows = self_review(best, meta, payload, upstream, audit, history_audit, full=full)
        (folder / 'SELF_REVIEW_CN.md').write_text('\n'.join(review_rows), encoding='utf-8')


if __name__ == '__main__':
    main()
