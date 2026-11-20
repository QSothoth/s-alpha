"""Render the recorded gates, accounts, year folds, and model provenance."""
from collections import defaultdict
import csv
from itertools import product
from statistics import fmean

from studies.martin_luk.flow.rounds.CP1.run import guard_dates
from studies.martin_luk.flow.rounds.E2E1.report import table
from studies.martin_luk.flow.rounds.LK1 import likeness
from studies.martin_luk.flow.rounds.PFH1.families import FAMILIES
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines

from .build import OUT, ROOT, disk, require_limits
from .fit import ARMS, BASE, LEVELS, STAGES, TECHNICAL
from .replay import FAST, SEEDS, ea, quick_pass

FOLDS = {'forward': '2024→2025', 'reverse': '2025→2024 隔离暖机', 'reverse-warm': '2025→2024 常规暖机'}
ACTORS = (BASE, *ARMS)
MAIN = ('rank', 'rank_squared', 'missing')
STATES = tuple(product(STAGES, enumerate(('偏空', '中性', '偏多', '缺值'))))
SOURCE = {
    'dollar_vol20_M': ('原话', 'RULES ①成交额及分层；精确下限用完整 20 日均值'),
    'price': ('我们加的', 'PF1 价格项及 2 美元观察资格'),
    'stock_stage': ('用户原话', '三级行情；个股趋势阶段代理'),
    'etf_stage': ('用户原话', '三级行情；此前 60 日最高相关 ETF 的阶段代理'),
    'market_stage': ('原话／用户原话', 'RULES ⑦指数均线；QQQ／SPY 阶段代理'),
    'ext_ema9_adr': ('原话', 'RULES ④回调至少到 9 EMA'),
    'ext_ema50_adr': ('原话', 'RULES ④远离均线会放弃；50 EMA 距离代理'),
    'ema_stack': ('原话', 'RULES ③ 9 > 21 > 50 的领涨排列'),
    'ema21_slope10_pct': ('原话', 'RULES ④ 21 EMA 下行会放弃；10 日斜率代理'),
    'avwap_base_low_adr': ('原话', 'RULES ④底部低点锚定 VWAP'),
    'avwap_base_high_adr': ('原话', 'RULES ④底部高点锚定 VWAP'),
    'avwap_big_gap_adr': ('原话', 'RULES ④大跳空日锚定 VWAP'),
    'base_length': ('原话', 'RULES ④底部；日 K 底部长度代理'),
    'from_high252_pct': ('台账', '28 段观察二；年高距离为深回调的代理'),
    'over_prior_high_adr': ('原话', 'RULES ④⑤越过前高；ADR 归一'),
    'rising_swing_lows': ('原话', 'RULES ④更高的低点；日线摆动代理'),
    'unfilled_gap_above_distance_adr': ('原话', 'RULES ④未补缺口；距离为支撑／阻力代理'),
    'theme_strength_percentile': ('原话', 'RULES ②③题材领涨；相关同伴的 21 日强度代理'),
    'theme_peers_scope': ('原话／台账', 'RULES ②③、28 段观察五；相关同伴数代理'),
    'theme_peers_moving': ('原话／台账', 'RULES ②③、28 段观察五；同伴近 5 日上涨达 10% 的数量代理'),
    'theme_peer_ret5': ('原话／台账', 'RULES ②③、28 段观察五；同伴 5 日涨幅代理'),
    'theme_peer_ret1': ('原话／台账', 'RULES ②③、28 段观察五；同伴 1 日涨幅代理'),
    'inside_day': ('原话', 'RULES ④内包日'),
    'nr7': ('原话', 'RULES ④窄幅日；近 7 日最窄为代理'),
    'contract3_adr': ('原话', 'RULES ④收窄；3 日平均振幅相对 ADR 为代理'),
    'adr20_pct': ('原话', 'RULES ①偏好有波幅的票；20 日 ADR 代理'),
    'best_prior60_gain_pct': ('台账', '28 段观察一；历史上涨段'),
    'perf1_pct': ('原话', 'RULES ②前一日涨幅扫描'),
    'perf21_pct': ('原话', 'RULES ②过去约一月涨幅扫描'),
    'inside_week': ('原话', 'RULES ④内包周'),
    'weekly_pin_bar': ('原话', 'RULES ④周线 pin bar'),
    'gap_today_adr': ('原话', 'RULES ④跳空；ADR 归一'),
    'days_since_10pct_gap': ('原话', 'RULES ④ 10% 跳空；距该事件天数代理'),
    'close_pos': ('原话', 'RULES ④开盘在 K 线上部；已完成日收盘位置代理'),
    'lod_stop_pct': ('原话', 'RULES ⑤⑥日低止损；前夜日 K 代理'),
    'range_today_adr': ('原话', 'RULES ①④波幅与窄幅；已完成日振幅代理'),
}


def load():
    fits = {k: ea.reading(OUT/f'fit-{k}.json') for k in ('pooled', *FOLDS)}
    gates, pooled, cross = (ea.reading(OUT/name) for name in (
        'preflight.json', 'replay-pooled.json', 'replay-cross.json'))
    groups, pairs = defaultdict(list), defaultdict(list)
    for phase in ('pooled', 'cross'):
        for row in ea.read_rows(OUT/f'accounts-{phase}.jsonl'):
            groups[row['experiment'], row['model'], row['leverage']].append(row)
    for row in ea.read_rows(OUT/'pairs-pooled.jsonl'):
        pairs[row['model'], row['leverage']].append(row)
    assert sum(map(len, groups.values())) == pooled['accounts'] + cross['accounts']
    assert sum(map(len, pairs.values())) == pooled['pairs']
    return gates, pooled, cross, fits, groups, pairs


def pairs_text(rows, fields):
    assert tuple(sorted(r['seed'] for r in rows)) in (FAST, SEEDS)
    for name, fmt in fields:
        record = [r['metrics'][name] for r in rows]
        values = [fmean(r[k] for r in record) for k in ('reference', 'candidate')]
        yield ' → '.join(format(v, fmt) for v in values)


def coefficients(record):
    for model in ACTORS:
        params = iter(record['arms'][model]['params'])
        yield model, 'intercept', '', 'constant', next(params)
        technical = TECHNICAL[model]
        for kind, name in product(MAIN, technical):
            yield model, name, '', kind, next(params)
        for name, (state, zh) in STATES:
            label = f'{name}/{state}/{zh}'
            yield model, name, label, 'stage_intercept', next(params)
            if model in (BASE, 'S-a'):
                for kind, feature in product(MAIN[:2], technical):
                    yield model, feature, label, kind, next(params)
        assert next(params, None) is None


def coefficient_tables(fits):
    with (OUT/'coefficients.csv').open('w', newline='', encoding='utf-8') as stream:
        writer = csv.writer(stream)
        writer.writerow(('fit', 'model', 'feature', 'state', 'basis', 'coefficient'))
        for fold, record in fits.items():
            writer.writerows((fold, *row) for row in coefficients(record))
    main = defaultdict(list)
    for arm, feature, state, _, coef in coefficients(fits['pooled']):
        if not state or feature in STAGES:
            main[arm, state or feature].append(coef)
    keys = ['intercept', *TECHNICAL[BASE], *(f'{name}/{state}/{zh}' for name, (state, zh) in STATES)]
    return table(['合并拟合列', *ACTORS],
                 ([k, *('／'.join(f'{v:+.4f}' for v in main[a, k]) or '—' for a in ACTORS)] for k in keys))


def provenance():
    family = {name: fam for fam, names in FAMILIES.items() for name in names}
    titles = dict(momentum='强度动量', trend='均线', volatility='波动压缩', liquidity='流动性',
                  volume='价量', structure='日线结构', weekly='周线', peers='同伴', regime='行情')
    return table(['列', '家族', '来源类型', '口径及出处'],
                 ([n, titles[family[n]], *SOURCE.get(n, ('我们加的', 'PF1 既有量化列'))]
                  for n in (*TECHNICAL[BASE], *STAGES)))


def gate_tables(gate):
    rows, pnl, detail = [], [], []
    arms = gate['arms']
    for arm in ACTORS:
        r = arms[arm]
        rows.append([arm, f'{r["width"]:.2f}', r['listed'], r['pending'], r['top4'],
                     '底座' if arm == BASE else '通过' if r['pass'] else '止步'])
        pnl.extend([arm, lev, v['n'], *(f'{v[k]:+.2%}' for k in ('gains', 'losses', 'net'))]
                   for lev, v in r['displaced'].items() if arm != BASE)
    fields = ('listed', 'pending', 'top4')
    for seg in gate['segments']:
        key = seg['key']
        values = [arms[a]['cases'][key] for a in ACTORS]
        disqualified = [zh for k, zh in zip(fields, ('名单', '可挂', '前四'), strict=True)
                        if values[-2][k] and not values[-1][k]]
        detail.append([seg['code'], seg['first_date'], f'{values[0]["floor50_days"]}/{values[0]["window"]}',
                       *('／'.join(v[k] or '—' for k in fields) for v in values), '／'.join(disqualified) or '—'])
    return (
        table(['取值', '名单／日', '及时名单／28', '及时可挂／28', '及时前四／28', '门禁'], rows),
        table(['取值', '档位', '原段外首开移出', '原赢家', '原亏单', '原净盈亏'], pnl),
        table(['代码', '段首', '过 50M 日数／及时窗', 'PF1 名单／可挂／前四', 'S-a', 'S-b', 'S-c',
               'S-b 到 S-c 丢失环节'], detail),
    )


def cross_report(cross, groups):
    rows, strict = [], {}
    for fold, label in FOLDS.items():
        for arm, record in cross['outcomes'][fold].items():
            inputs = record['upstream']
            for subset, zh in (('all', '全部'), ('novel', '未见'), ('seen', '重复')):
                keys = record['levels']['L2.8'][subset]['cases']
                counts = [sum(bool(inputs['cases'][k][m]) for k in keys)
                          for m in ('listed', 'pending', 'top4', 'touch4')]
                cells, shares = [], []
                for level in LEVELS:
                    result = record['levels'][level][subset]
                    timely = sum(v['timely'] for v in result['cases'].values())
                    shares.append(result['share'])
                    cells.append(f'{timely}／{result["share"]:.2%}（{result["segment_weight_days"]:.2f}）')
                if subset == 'novel' and fold != 'reverse-warm':
                    strict[fold, arm] = (counts[2], *shares)
                v4 = '／'.join(f'{groups[fold, arm, lev][0]["summary"]["v4"]:.2f}' for lev in LEVELS)
                rows.append([label, arm, zh, len(keys), *counts, *cells, v4 if subset == 'all' else '—',
                             f'{inputs["width"]:.2f}'])
    return table(['折', '取值', '段集合', '分母', '名单', '可挂', '前四', '前四触价',
                  'L2.8 及时／资金（权重日）', 'L1 及时／资金（权重日）', 'L2.8／L1 v4', '名单／日'], rows), strict


def pooled_results(groups):
    rows, winners = [], []
    for arm, level in product(ACTORS, LEVELS):
        accounts = groups.get(('pooled', arm, level), [])
        if not accounts:
            continue
        annual = [fmean(r['summary']['annual'][y]['return_'] for r in accounts) for y in ea.YEARS]
        summary = [fmean(r['summary'][k] for r in accounts) for k in ('compound', 'drawdown')]
        rows.append([arm, level, len(accounts), *[f'{v:+.2%}' for v in (*annual, *summary)],
                     sum(r['summary']['compound'] < 0 for r in accounts),
                     sum(all(r['hard'].values()) for r in accounts),
                     f'{fmean(r["top3_share"] for r in accounts):.2%}',
                     f'{fmean(r["attribution"]["finance"] for r in accounts):.2%}'])
        seed0, = [r for r in accounts if r['seed'] == 0]
        winners.extend([arm, level, w['code'], w['entry'], f'{w["turnover"]/1e6:.1f}',
                        f'{w["adr"]:.2%}', '有' if w['known_leg'] else '无'] for w in seed0['taste'])
    return (table(['取值', '档位', '种子', '2024', '2025', '两年', '回撤', '两年亏损种子', '硬线全达种子',
                   '前三笔占正利润', '2025 融资'], rows),
            table(['取值', '档位', '种子 0 前三赢家', '入场', '前夜成交额（百万美元）', '前夜 ADR',
                   '与公开段重叠'], winners))


def render(gate, pooled, cross, fits, groups, pairs):
    first, pnl, by_segment = gate_tables(gate)
    cross_table, strict = cross_report(cross, groups)
    folds = ('forward', 'reverse')
    directions = []
    improved = []
    for arm in ARMS:
        comparisons = []
        for fold in folds:
            original, updated = strict[fold, BASE], strict[fold, arm]
            comparisons.extend(zip(original, updated, strict=True))
            directions.append(f'- {arm} {FOLDS[fold]} 前四 {original[0]}→{updated[0]}，'
                              f'L2.8／L1 段内资金 {original[1]:.2%}／{original[2]:.2%}'
                              f'→{updated[1]:.2%}／{updated[2]:.2%}。')
        if all(b >= a for a, b in comparisons) and any(b > a for a, b in comparisons):
            improved.append(arm)

    fields = [('v4', '.2f'), ('coverage_2024', '.2f'), ('coverage_2025', '.2f'), ('half', '.2f'),
              ('half_2025', '.2f'), ('money_share', '.2%'), ('inside', '+.2%'), ('outside', '+.2%')]
    openings, outcomes, reasons, status = [], [], set(), []
    for arm in ARMS:
        if not gate['arms'][arm]['pass']:
            openings.append(f'{arm} 门禁止步')
            status.append([arm, '门禁止步', '—', '—'])
            continue
        fast = pooled['outcomes']['pooled']['fast'][arm]
        expanded = arm in pooled['outcomes']['pooled']['extended']
        status.append([arm, '补齐 11 种子' if expanded else '快轨止步',
                       *('通过' if fast[lev]['pass_'] else '止步' for lev in LEVELS)])
        for lev in LEVELS:
            rows = pairs[arm, lev]
            value = list(pairs_text(rows, fields))
            kind = {r['metrics']['v4']['kind'] for r in rows}
            assert len(kind) == 1
            for r in rows:
                reasons.update(r['metrics']['v4']['reasons'])
            outcomes.append([arm, lev, len(rows), *value, '诊断' if kind == {'diagnostic'} else '可晋升'])
            openings.append(f'{arm} {lev}（{len(rows)} 种子）v4 {value[0]}、覆盖 2024／2025 '
                            f'{value[1]}／{value[2]}、2025 段外 {value[-1]}')

    eligible = [arm for arm in pooled['outcomes']['pooled']['extended']
                if all(r['metrics']['v4']['kind'] == 'promotable' for lev in LEVELS for r in pairs[arm, lev])
                and all(quick_pass(groups['pooled', arm, lev], groups['pooled', BASE, lev])['pass_'] for lev in LEVELS)
                and all(all(r['hard'].values()) for lev in LEVELS for r in groups['pooled', arm, lev])]
    assert not eligible, eligible
    shown = tuple(a for a in ACTORS if ('pooled', a, 'L2.8') in groups)
    lk_inputs = {(a, lev): groups['pooled', a, lev] for a, lev in product(shown, LEVELS)}
    annual, winners = pooled_results(groups)
    if not any(pairs.values()):
        baseline = [groups['pooled', BASE, lev] for lev in LEVELS]
        openings.append('底座 L2.8／L1 三种子 v4 ' +
                        '／'.join(f'{fmean(r["summary"]["v4"] for r in rows):.2f}' for rows in baseline))
    return '\n\n'.join([
        '# SL1 · PF1 选股瘦身',
        'S-a 共 94 维（91 个技术输入和 3 个阶段），S-b／S-c 各 24 维（21 个技术输入和 3 个阶段）并各有一个成交额下限，'
        + '合并拟合配对结果为 ' + '，'.join(openings) + '。',
        ('严格剔除重复票后，' + '、'.join(improved) + '两折的及时前四和两档段内资金均保住且有改善。'
         if improved else '严格剔除重复票后，三个取值均未在两折同时保住及时前四和两档段内资金。'),
        '保留 PF1 底座，冻结股票池的事后成分限制了合同晋升资格。',
        '## LK1 · 像不像他与神似标尺',
        table(['取值', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
              likeness_lines(lk_inputs, shown)),
        '各行使用实际完成的合并种子。2025 持有期公开参照有 7 笔。赢家仓位以已平盈利多头'
        '的收盘峰值仓位中位按种子平均，账本硬线按主动部署仓位核查。 ' + likeness.sources(),
        '## 双向门禁',
        first,
        f'及时窗为段首至交易日中点。训练名单阈值固定在日均 10 只。前四取当夜全部 K-pre 可挂队列，'
        f'持仓和资金约束在账户回放中应用。名单和底座账本静态核对耗时 {gate["seconds"]:.2f} 秒。',
        pnl,
        '原段外首开在无约束前四中被换掉、或被资格挡掉时，按 2025 年初净值计原整笔盈亏。'
        '本表用 PFH1 种子 0 的 C-50 原账本。段外按首开日定，合并账户的段外贡献按每日盯市。'
        ' [逐段及被换掉的原账本](preflight.json)',
        by_segment,
        '## 合并拟合与合同配对',
        table(['取值', '进度', 'L2.8 快轨双条件', 'L1 快轨双条件'], status),
        table(['取值', '档位', '种子数', 'v4', '覆盖 2024', '覆盖 2025', '半段合计', '2025 半段',
               '两年段内资金', '2025 段内贡献', '2025 段外贡献', '合同'], outcomes) if outcomes
        else '合并主行完成底座复跑。',
        '训练和评估均用 2024–2025 选择段。底座 L1 使用 C-50 重算，历史 QO1 L1 用 C-60。'
        '合同诊断列同种子两侧原值。段外贡献含股价盯市及成交费，融资单列。',
        *[f'- 合同原因 {r}' for r in sorted(reasons)],
        annual,
        winners,
        '## 跨年严格去重',
        '按训练年本人公开段和台账的完整代码剔除重复票，空头与仅有日期窗的记录也计入。'
        '全池账户照原组合运行。资金为同票段内收盘权重日占全账户多头权重日的比例。'
        '反向隔离折从 2025 年首日暖机训练，常规折允许训练特征使用 2024 市场历史。'
        '评估账户均以种子 0 空仓起跑。两条严格折的重合代码是 '
        + '、'.join(sorted(set(cross['rosters']['2024']) & set(cross['rosters']['2025']))) + '。',
        cross_table,
        *directions,
        '## 系数',
        '技术列依次为市场秩、秩的二次项、缺失项。各阶段有偏空、中性、偏多和缺值的截距。'
        'PF1／S-a 分别有 105／91 个技术列，另有阶段与技术项交互。S-b／S-c 的 76 个参数含总截距。'
        ' [各折完整系数](coefficients.csv)',
        coefficient_tables(fits),
        '## 逐列出处',
        '原话所对应的数字化窗口、比率和阶段标签沿 PF1。S-b／S-c 的成交额只作为下限，'
        '价格保留既有准入。 [原话整理](/opt/opend-us-options/docs/USER_VIEWS_CN.md)'
        f' · [交易员原话整理]({ROOT.parents[2] / "notes/RULES_CN.md"})'
        f' · [28 段观察]({ROOT.parents[1] / "OBSERVE_20261113_CN.md"})',
        provenance(),
        '## 复算凭据',
        '[预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · [PFH1 对照](../pfh1/REPORT_CN.md) · '
        '[合并账户](accounts-pooled.jsonl) · [合同](pairs-pooled.jsonl) · [快轨](replay-pooled.json) · '
        '[跨年账户](accounts-cross.jsonl) · [跨年逐段诊断](replay-cross.json) · [运行阶段](stage-status.log)',
        '复算沿用本工作树的冻结输入和既有 MS1 依赖。回放凭据记录其源码摘要。',
    ]) + '\n'


def self_review(gate, pooled, cross, fits, groups):
    verified = 0
    for phase, expected in (('pooled', pooled['accounts']), ('cross', cross['accounts'])):
        count = 0
        for tape in ea.read_rows(OUT/f'ledgers-{phase}.jsonl.gz'):
            rows = groups[tape['experiment'], tape['model'], tape['leverage']]
            row, = [r for r in rows if r['seed'] == tape['seed']]
            days = tape['curve']['days']
            guard_dates(days)
            assert (days[0], days[-1]) == tuple(row['manifest']['period'])
            for trade in tape['trades']:
                guard_dates((trade['signal_day'], trade['entry'], trade['exit']))
                for e in trade['executions']:
                    guard_dates(e[k] for k in ('time', 'signal_day', 'proof_day') if e.get(k))
            assert ea.Q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == row['ledger_sha256']
            count += 1
        assert count == expected
        verified += count
    return '\n\n'.join([
        '# SL1 自审',
        '## 时点',
        '观察资格、名单、排序、三级行情和资金预留截止 d−1。50M 检查结束于 d−1 的完整 20 根成交额，'
        '有缺值的窗口无法通过。K-pre 用前夜高低点作触发价和风险锚，当天开高只判触价。'
        'C-50 收盘确认后安排次开退出。周线使用完成周。前述时点约束适用于输入和下单。'
        '合并模型参数用完整选择段估计，跨年诊断参数在各自训练年冻结。',
        table(['代码', '决策日', '日 K 截点', '完成周截点', '独立前缀重算列'],
              ([i['code'], i['decision'], i['cutoff'], i['week'], i['columns']] for i in fits['pooled']['prefixes'])),
        f'复核 {verified} 个账本的曲线、成交和证实日期，以及交易与曲线摘要。回放校验逐单首仓和资金预留上限、'
        '每日日 K 成交价、现金流和前夜截点。合并种子 0 两档底座和 S-a 的已回放账户逐笔与 PFH1 核对。',
        '## 选择期边界',
        '行情止于 2025-12-31。选定副本先核对日历和数组形状再校验指纹。混期指数 CSV 用无读前缓存的'
        '前缀读取器，选择期末行读完即停。台账使用封存的 DK2 选择期副本。未读 2026 的行情、留出账本'
        '或台账记录，也未完整哈希混期文件。测试入口启用选择期守卫，遇依赖混期输入的用例跳过。',
        table(['拟合', '暖机起点', '定宽起止', 'PF1 正／负数', 'S-c 正／负数', '删失锚点'],
              ([fold, r['warmup'], ' 至 '.join(r['arms'][BASE]['cutoff_period']),
                *(f'{r["arms"][a]["positive"]}／{r["arms"][a]["negative"]}' for a in (BASE, 'S-c')),
                len(r['censored'])] for fold, r in fits.items())),
        '## 资源与核对',
        f'静态门禁 {gate["seconds"]:.2f} 秒。各计算阶段单进程单线程，CPU 1、配额 80%、'
        f'内存 850 MiB 且无交换。重建全量／隔离特征峰值 RSS '
        f'{fits["pooled"]["feature_rss_mib"]:.1f}／{fits["reverse"]["feature_rss_mib"]:.1f} MiB，'
        f'拟合峰值 {max(f["rss_mib"] for f in fits.values()):.1f} MiB，'
        f'合并／跨年回放为 {pooled["rss_mib"]:.1f}／{cross["rss_mib"]:.1f} MiB。'
        '按阶段检查至少 3 GiB 磁盘余量，完毕清理特征和分数数组。',
        '[测试及阶段日志](stage-status.log) · [合并拟合](fit-pooled.json) · [前向拟合](fit-forward.json) · '
        '[反向隔离拟合](fit-reverse.json) · [反向常规拟合](fit-reverse-warm.json) · '
        '[合并账本](ledgers-pooled.jsonl.gz) · [跨年账本](ledgers-cross.jsonl.gz)',
    ]) + '\n'


if __name__ == '__main__':
    require_limits()
    gate, pooled, cross, fits, groups, pairs = load()
    report = render(gate, pooled, cross, fits, groups, pairs)
    review = self_review(gate, pooled, cross, fits, groups)
    disk()
    (OUT/'REPORT_CN.md').write_text(report, encoding='utf-8')
    (OUT/'SELF_REVIEW_CN.md').write_text(review, encoding='utf-8')
