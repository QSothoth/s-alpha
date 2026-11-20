"""Render the PFH1 diagnostic from the saved upstream rows and seed-zero ledgers."""
from itertools import product
from pathlib import Path

from studies.martin_luk.flow.rounds.CP1.run import guard_dates

from .build import OUT, PREREG, WORK, q, require_limits
from .families import FAMILIES
from .fit import ARMS, CROSS
from .prepare import ea
from .replay import LEVELS

NAMES = dict(momentum='强度动量', trend='均线趋势', volatility='波动压缩', liquidity='流动性',
             volume='价量形态', structure='日线结构', weekly='周线结构', peers='同伴组', regime='三级行情')
FIELDS = dict(momentum='历史最大60日涨幅（%）', trend='距9EMA（ADR）', volatility='ADR20（%）',
              liquidity='20日均成交额（百万美元）', volume='3日/20日量比',
              structure='距近252日最高点（交易日）', weekly='周枢轴位置', peers='同伴强度分位（0–100）',
              regime='个股阶段（0偏空、1中性、2偏多）')
FOLDS = {'forward': '2024→2025', 'reverse': '2025→2024 隔离行情', 'reverse-warm': '2025→2024 常规暖机'}
MODES = {'all': '全部', 'novel': '未见', 'seen': '重复'}


def table(headers, rows):
    return '\n'.join('| ' + ' | '.join(map(str, row)) + ' |' for row in (
        headers, ('---',) * len(headers), *rows))


def fmt(x, digits=4):
    if x is None:
        return '—'
    return f'{x:,.0f}' if abs(x) >= 1000 else f'{x:.{digits}g}'


def num(x):
    return '—' if x is None else f'{x:.2f}'


def pct(x):
    return '—' if x is None else f'{x:.2%}'


def spread(values):
    return '／'.join(fmt(x) for x in values) if values else '—'


def coverage(stats, group):
    members = stats['upstream']['cases']
    keys = stats['levels']['L2.8'][group]['cases']
    assert keys.keys() <= members.keys()
    counts = [sum(members[key][k] is not None for key in keys)
              for k in ('listed', 'pending', 'top4', 'touch4')]
    return len(keys), counts


def model_name(arm):
    if arm == 'full':
        return '完整 PF1'
    mode, group = arm.split('-', 1)
    return ('去掉' if mode == 'omit' else '仅留') + NAMES[group]


def cash_cell(stats, level, group):
    row = stats['levels'][level][group]
    actual = sum(g['timely'] for g in row['cases'].values())
    return f'{actual}／{pct(row["share"])}（{row["segment_weight_days"]:.2f}）'


def enrichment(record):
    if 'states' in record:
        states = [record['states'][str(i)] for i in range(3)]
        own, market = map(sum, zip(*states, strict=True))
        return '偏空／中性／偏多 ' + '／'.join(f'{n}/{own}' for n, _ in states) + (
            f'，市场偏多 {states[2][1]/market:.1%}')
    c = record['curve']
    if not c:
        return '—'
    ratios = c['ratio']
    peak = max(range(len(ratios)), key=ratios.__getitem__)
    edges = c['edges']
    lo = fmt(edges[peak-1]) if peak else '−∞'
    hi = fmt(edges[peak]) if peak < len(edges) else '+∞'
    if lo == '−∞' and hi == '+∞':
        return '市场只有一档'
    return f'{c["preference"]} {lo} 至 {hi}（{ratios[peak]:.2f}×，{c["his"][peak]} 个正股日）'


def intro(arms, fits, screen):
    snippets = []
    for name in CROSS:
        stats = arms[name]
        n, (listed, _, top, _) = coverage(stats, 'novel')
        a, (all_listed, _, all_top, _) = coverage(stats, 'all')
        kept = stats['levels']['L2.8']['novel']['share']
        total = stats['levels']['L2.8']['all']['share']
        if n == a:
            side = '该年起始的公开段没有重复票'
        else:
            side = (f'含重复票 {all_listed}/{a}、{all_top}/{a}、{pct(total)}，'
                    f'保留原段内资金的 {pct(kept/total if total else None)}')
        snippets.append(f'{FOLDS[name]} 保住名单 {listed}/{n}、前四 {top}/{n}、L2.8 段内资金 {pct(kept)}（{side}）')
    features = fits['pooled']['profiles']
    groups = screen['selected']
    props = []
    for g in groups:
        record = features[FAMILIES[g][0]]
        detail = ''
        if 'states' in record:
            detail = f'，偏多 {record["states"]["2"][0]}/{fits["pooled"]["positive"]}'
        elif record['curve'] and record['curve']['preference'] == '中段':
            detail = '，' + enrichment(record)
        props.append(f'{NAMES[g]}（{FIELDS[g]} {spread(record["own"])}{detail}）')
    joint = '+'.join(groups)
    central, wide = (screen['estimates'][f'{joint}/{width}'] for width in ('central', 'observed'))
    outcomes = []
    for row, label in ((central, '中央区间'), (wide, '本人全域')):
        n = len(row['segments']['retained'])
        lost = '会挡住他的段' if n < 28 else '28 段都有通过日'
        pnl = '／'.join(f'{-row["levels"][level]["removed_pnl"]:+.1%}' for level in LEVELS)
        outcomes.append(f'{label}保住 {n}/28，{lost}，L2.8／L1 段外盈亏估算变化 {pnl}')
    choices = [key for key, row in screen['estimates'].items()
               if len(row['segments']['retained']) == 28
               and len(row['segments']['pf1_list']) == coverage(arms['full'], 'all')[1][0]
               and all(row['levels'][level]['removed_pnl'] < 0
                       and len(row['levels'][level]['timely']) == sum(
                           g['timely'] for g in arms['full']['levels'][level]['all']['cases'].values())
                       for level in LEVELS)]
    if choices:
        supported = '、'.join('＋'.join(NAMES[g] for g in key.split('/')[0].split('+')) for key in choices)
        blocked = [screen['estimates'][key]['levels'][level]['removed_n'] for key in choices for level in LEVELS]
        verdict = f'{supported}的宽过滤各保住 28 段，两档各少 {min(blocked)}–{max(blocked)} 笔段外首开'
    else:
        verdict = '账本估算未找到两档都保段减亏的过滤'
    return '\n'.join((
        '剔除重复票后，' + '，'.join(snippets) + '。',
        '按前四段数和段内资金判别，影响最大的四族是' + '、'.join(props) + '，括号为本人 P05／中位／P95。',
        verdict + '，四族联合的' + '，联合'.join(outcomes) + '。',
    ))


def cross_text(arms, accounts, fits, rosters):
    shared = set(rosters['2024']) & set(rosters['2025'])
    forward_money = [accounts['forward', level]['summary']['money_share'] for level in LEVELS]
    novel_money = [arms['forward']['levels'][level]['all']['share'] for level in LEVELS]
    carry = '，'.join(f'{level} {pct(max(0., a - b))}' for level, a, b in zip(
        LEVELS, forward_money, novel_money, strict=True))
    lines = [
        '## 跨年去重',
        '未见以拟合年本人公开段和台账中的完整代码为准，台账含空头及未给确切日期的窗口。'
        '股票可以出现在训练年的市场负例。同一折的全部、未见、重复三行共用名单、挂单队列和账户。'
        f'两年本人名册交集为 {"、".join(sorted(shared))}。SOFI 段起于 2024 年并延续到 2025 年，'
        f'其 2025 年持仓对正向折资金占比的贡献为 {carry}。'
        '及时窗含段首和中点。资金分子按段首至峰值的同票收盘仓位权重日去重，分母为同折整个账户的多头权重日。',
        table(('拟合→评估', '段集合', '段数', '及时名单', '可挂', '前四', '前四且触发',
               'L2.8 及时成交／资金（权重日）', 'L1 及时成交／资金（权重日）'),
              [(FOLDS[name], MODES[group], n, *counts, *[cash_cell(arms[name], level, group) for level in LEVELS])
               for name, group in product(FOLDS, MODES) for n, counts in [coverage(arms[name], group)]]),
        table(('拟合→评估', '实际名单／日', '剔除的公开段'),
              [(FOLDS[name], num(arms[name]['upstream']['width']), '、'.join(arms[name]['repeated_keys']) or '—')
               for name in FOLDS]),
        table(('拟合→评估', '杠杆', 'v4', '覆盖分', '半段', '收益', '回撤'),
              [(FOLDS[name], level, num(a['v4']), num(a['annual'][fold]['parts']['coverage']),
                a['half'], pct(a['compound']), pct(a['drawdown']))
               for name in FOLDS for fold in [arms[name]['fold']] for level in LEVELS
               for a in [accounts[name, level]['summary']]]),
        '单年账户在评估年初空仓起跑。v4 的年度覆盖只认当年完成段。上方 28 段诊断按段首归年，'
        '资金在评估年末截断。反向主折重新从 2025 年起暖机，61 根之后开始拟合和定宽。'
        '年度交易日不足 253 根时，部分长窗特征全缺。反向补充行沿用 CY1 常规滚动 K 线，'
        '其训练特征可用 2024 的市场历史，且两种暖机的训练样本数量不同。'
        '  [CY1](/root/replication-jobs/cy1/REPORT_CN.md)',
        table(('折', '训练期', '暖机起点', '标注日', '正／负股日', '定宽日', '训练名单／日'),
              [(FOLDS[name], '、'.join(r['season']), r['warmup'], len(r['fit_sessions']),
                f'{r["positive"]:,}／{r["negative"]:,}', len(r['cutoff_sessions']),
                num(r['scores']['full']['training_width'])) for name in CROSS for r in [fits[name]]]),
    ]
    return '\n\n'.join(lines)


def pooled_text(arms, accounts, fits):
    header = ('配置', '名单／日', '及时名单／可挂／前四／前四触价',
              'L2.8 v4', 'L2.8 覆盖 24／25', 'L2.8 及时／半段／资金',
              'L1 v4', 'L1 覆盖 24／25', 'L1 及时／半段／资金')
    rows = []
    secondary = []
    for name in ARMS:
        stats = arms[name]
        _, counts = coverage(stats, 'all')
        line = [model_name(name), num(stats['upstream']['width']), '／'.join(map(str, counts))]
        for level in LEVELS:
            row = accounts[name, level]
            a = row['summary']
            annual = a['annual']
            coverage_parts = [num(y['parts']['coverage']) for y in annual.values()]
            cash = stats['levels'][level]['all']
            actual = sum(g['timely'] for g in cash['cases'].values())
            line.extend((num(a['v4']), '／'.join(coverage_parts),
                         f'{actual}／{a["half"]}／{pct(cash["share"])}'))
            secondary.append((model_name(name), level, *[pct(y['return_']) for y in annual.values()],
                              pct(a['compound']), pct(a['drawdown']), pct(row['top3_share']),
                              pct(row['attribution']['inside']), pct(row['attribution']['outside']),
                              pct(row['attribution']['finance']), '全达' if all(row['hard'].values()) else
                              '、'.join(k for k, v in row['hard'].items() if not v)))
        rows.append(line)
    selected = fits['pooled']
    return '\n\n'.join((
        '## 合并拟合与消融',
        f'完整 PF1 用选择期 {len(selected["fit_sessions"])} 个标注日的 {selected["positive"]} 个正股日、'
        f'{selected["negative"]:,} 个负股日。固定全池 K-pre 观察与挂单资格。名单按各拟合自己的日均 10 只阈值测量，'
        '分数并列整档进出。前四是在无持仓、无资金约束的 K-pre 预挂全队列中按前夜偏好取前四，'
        '当日触价另计。账户继续使用 QO1 的完整候选队列、R-idx、种子 0、C-50 和前夜资金截单。',
        table(header, rows),
        '28 段都进入合并漏斗分母。半段沿冻结 v4 的实际吃到口径。单种子结果用于定位家族作用。'
        'QO1 历史 L1 采用 CLoc 0.60，本轮按任务要求两档均改用 C-50 的 0.50。'
        '本轮完整 L2.8 逐笔复现 QO1 同种子。冻结池带有历史回看成分，比较合同保留原始账户值和诊断凭据。'
        ' [QO1](/root/replication-jobs/qo1/REPORT_CN.md)',
        table(('配置', '杠杆', '2024', '2025', '两年', '回撤', '前三笔占正利润',
               '2025 段内贡献', '2025 段外贡献', '2025 融资', '行为硬线'), secondary),
        '资金归因按每日现金和持仓盯市，使用每笔交易的段内外日期以及 2025 年初净值。'
        '胜率 ≤30% 时 v4 胜率项给满分，行为硬线为 ≤35%。2024 无公开多空基准，2025 本轮纯多。'
        '主动仓位硬线以成交后定仓为准，收盘价格漂移单列在账户凭据。',
        '去掉显式三级行情时，同时移除阶段截距和全部交互。周线家族仍保留 Weinstein 阶段。'
        '仅留三级行情的模型只使用阶段截距。',
        table(('家族', '列数', '实际列'), [(NAMES[g], len(fields), '、'.join(fields)) for g, fields in FAMILIES.items()]),
        '[账户分项](accounts.jsonl) · [逐段及时性及合同](upstream.json) · [拟合凭据](fits.json)',
    ))


def screen_text(arms, fits, screen):
    features = fits['pooled']['profiles']
    rows = []
    for group in screen['selected']:
        field = FAMILIES[group][0]
        record = features[field]
        drop, only, money = screen['importance'][group]
        rows.append((NAMES[group], FIELDS[group], spread(record['own']), spread(record['market']),
                     enrichment(record), f'{drop:+d}', only, f'{money:+.2%}'))
    estimates = []
    baseline = arms['full']['levels']
    full_top = coverage(arms['full'], 'all')[1][2]
    no_regime = coverage(arms['omit-regime'], 'all')[1][2]
    no_liquidity = coverage(arms['omit-liquidity'], 'all')[1][2]
    joint = screen['estimates']['+'.join(screen['selected']) + '/central']
    before = arms['full']['upstream']['cases']
    blocked = sorted(before.keys() - set(joint['segments']['retained']))
    lost_list = sorted({k for k, row in before.items() if row['listed']} - set(joint['segments']['pf1_list']))
    show_codes = lambda keys: '、'.join(key.split(':')[0] for key in keys) or '无'
    for key, row in screen['estimates'].items():
        name, width = key.split('/')
        groups = '＋'.join(NAMES[g] for g in name.split('+'))
        scope = row['segments']
        for level in LEVELS:
            stats = row['levels'][level]
            filled = sum(v['timely'] for v in baseline[level]['all']['cases'].values())
            estimates.append((groups, '中央' if width == 'central' else '全域', level,
                              f'{len(scope["retained"])}/28（{len(scope["all_values_observed"])}）',
                              len(scope['pf1_list']), f'{len(stats["timely"])}/{filled}',
                              f'{stats["n"]} → {stats["kept_n"]}',
                              f'{stats["pnl"]:+.2%} → {stats["kept_pnl"]:+.2%}',
                              f'{(0. - stats["removed_pnl"]):+.2%}',
                              f'{stats["removed_wins"]:+.2%}／{stats["removed_losses"]:+.2%}',
                              f'{stats["removed_inside_n"]}／{stats["removed_inside_pnl"]:+.2%}'))
    return '\n\n'.join((
        '## 偏好区间与观察池过滤',
        '四族先按去掉后少掉的前四段数排，再看仅留该族的前四段数，最后看两档累计段内资金差。'
        '每族选用预登记的一列作解释。本人区间来自合并拟合的可评分正股日，富集档按市场十分位的相对频率比。'
        '富集最高在市场中段时同时给出该档的边界。离散阶段直接报各状态股日。全族联合模型仍包含同族其他指标和阶段交互。',
        table(('家族', '代表列', '本人 P05／P50／P95', '市场 P05／P50／P95', '本人最富集档',
               '去掉后少的前四段', '仅留前四段', '去掉后段内资金少掉的占比，两档相加'), rows),
        f'完整模型的前四为 {full_top} 段，去掉三级行情后 {no_regime} 段，去掉流动性后 {no_liquidity} 段。'
        '单独按个股阶段过滤时，本人全域覆盖 0 至 2，三个状态都通过。'
        f'四族中央区间整段挡住 {show_codes(blocked)}，让 {show_codes(lost_list)} 失去原 PF1 名单中的及时位置。',
        '静态过滤在每个及时窗和原已成交股日查前夜值，缺值放行。括号为至少一天所有筛选值都有观测的段。'
        '原名单留存要求同一及时股日同时过原门槛和新筛选，首开留存要求原来实际买到的及时单至少保留一笔。',
        table(('代表列组合', '区间', '档位', '保段（全有值）', '原 PF1 名单保段',
               '原及时开仓保段', '2025 段外首开', '2025 段外净盈亏', '盈亏变化',
               '拦下段外赢／亏', '拦下段内笔数／盈亏'), estimates),
        '段外首开按交易代码与入场日判定。每笔以账本净盈亏计，占 2025 年初权益的比例，含期末标记。'
        '替补、后续账户资金、融资变化与新的交易路径没有进入估算。区间的具体端点、失去的段和账本核算见凭据。'
        ' [过滤凭据](screen.json)',
    ))


def review(fits, results, labels, accounts):
    dates, code_count = labels['days'], len(labels['codes'])
    rows = []
    for name, (train, test) in CROSS.items():
        fold = fits[name]
        train_dates = fold['fit_sessions'] + fold['cutoff_sessions']
        assert all(day[:4] == train for day in train_dates)
        assert all(day[:4] == train for day in [g['known_on'] for g in fold['clean_legs']])
        eval_dates = {d for d in dates if d.startswith(test)}
        assert set(train_dates).isdisjoint(eval_dates)
        first, last = min(fold['cutoff_sessions']), max(fold['cutoff_sessions'])
        rows.append((FOLDS[name], fold['warmup'], f'{first} 至 {last}',
                     len(fold['fit_sessions']), len(fold['censored_anchors'])))
    full = q.read(WORK/'full/index.json')
    cold = q.read(WORK/'cold/index.json')
    assert max(full['rss_mib'], cold['rss_mib'], fits['rss_mib'], results['rss_mib']) <= 700
    assert dates[-1] == '2025-12-31'
    assert len(accounts) == 2 * (len(ARMS) + len(FOLDS)) == 44
    checked = set()
    for tape in ea.read_rows(OUT/'ledgers.jsonl.gz'):
        key = tape['model'], tape['leverage']
        assert key not in checked
        checked.add(key)
        days = tape['curve']['days']
        guard_dates(days)
        assert tuple(accounts[key]['manifest']['period']) == (days[0], days[-1])
        assert all(g['cutoff'] == dates[dates.index(g['day']) - 1] for g in tape['gate'])
        assert q.digest([tape['trades'], tape['curve']]) == tape['sha256'] == accounts[key]['ledger_sha256']
        for trade in tape['trades']:
            guard_dates([trade['entry'], trade['exit']])
    assert checked == accounts.keys()
    with (OUT/'SELF_REVIEW_CN.md').open('w', encoding='utf-8') as stream:
        stream.write('\n\n'.join((
            '# PFH1 自审',
            f'## 时点\n\n{len(dates)} 个缓存交易日、{code_count:,} 只正股。名单和挂单优先级使用 d−1，'
            '周线用当时已完成周。K-pre 的挂单资格、触发价、风险锚、名额和预留资金都设在交易日之前。'
            '当天开高用于触价判定，C-50 当日收盘判断安排下次开盘离场。每个账户检查现金流、日 K 成交价区间和逐单预留上限。',
            table(('代码', '决策日', '日 K 截点', '完成周截点', '独立前缀重算列数'),
                  [(r['code'], r['decision'], r['cutoff'], r['week'], r['columns']) for r in full['prefixes']]),
            '## 跨年隔离',
            table(('折', '最早行情', '定宽日期', '拟合日', '未成熟锚点'), rows),
            '训练标签的峰窗只在训练年内确定。前向只用 2023 暖机及 2024 训练信息。'
            '反向主折的全部输入行情和标签均取自 2025，常规暖机补充行明确允许早前市场数据。'
            '对年重复代码用于事后分母和段内资金标签。账户没有按该集合删票。'
            '两折冻结 R-idx、K-pre 和 C-50 的历史执行参数，跨年隔离针对 PF1 特征、标签、系数和阈值。'
            '合并主尺在两年同段上量，完整模型及前向折所有股日分数逐日对上 AD1。',
            '## 选择期边界与资源',
            '计算和验证输入只取选择期。冻结股票数组由日期全等和形状核对后读取，输入指纹来自选择期副本。'
            '原始指数 CSV 用无读前缓存的流在最后一条选择期记录处停止，指纹根据所取数组生成。'
            '重放使用冻结的 DK2 缓存台账和 VR1 前缀读取器。原始混期文件没有整档读取或哈希，'
            '未打开留出行情或账户。测试的选择期守卫、人工构造的越界行和时间截点见测试记录。',
            f'各研究阶段单进程、CPU 0、40% 配额、700 MiB、无交换。'
            f'全量特征／隔离特征／拟合／回放峰值 RSS 为 {full["rss_mib"]:.1f}／'
            f'{cold["rss_mib"]:.1f}／{fits["rss_mib"]:.1f}／{results["rss_mib"]:.1f} MiB。'
            f'共 {len(accounts)} 个账户，包含 19 组合并模型和 3 组跨年诊断各两档，均使用种子 0。',
            '回放凭据保留生成账本时的源码指纹。最终报告与渲染器指纹单独登记。'
            ' [预登记](PREREG_CN.md) · [逐笔账本](ledgers.jsonl.gz) · [输入和比较凭据](upstream.json)'
            ' · [渲染指纹](render-manifest.json) · [回归日志](stage-status.log)',
        )) + '\n')


def main():
    require_limits()
    assert PREREG.read_bytes() == (OUT / PREREG.name).read_bytes()
    fits = q.read(OUT/'fits.json')
    results = q.read(OUT/'upstream.json')
    labels = q.read(WORK/'labels.json')
    screen = q.read(OUT/'screen.json')
    arms = results['arms']
    accounts = {(r['model'], r['leverage']): r for r in ea.read_rows(OUT/'accounts.jsonl')}
    assert accounts.keys() == set(product((*ARMS, *FOLDS), LEVELS))
    for r in accounts.values():
        assert r['seed'] == 0 and r['execution'] == 'C-50'
    old = results['q1_l1_reference']
    new = accounts['full', 'L1']['summary']
    text = '\n\n'.join((
        '# PFH1 · PF1 选择期体检',
        intro(arms, fits, screen),
        cross_text(arms, accounts, fits, results['rosters']),
        pooled_text(arms, accounts, fits),
        f'同是种子 0，L1 的 QO1 原规则 v4 为 {num(old["v4"])}，'
        f'本轮 C-50 原值为 {num(new["v4"])}。两年收益分别为 {pct(old["compound"])} 和 {pct(new["compound"])}。',
        screen_text(arms, fits, screen),
        '## 复算\n\n用项目虚拟环境和 RFLOW_SELECTION_ONLY=1。脚本阶段依次为 '
        '`build full`、`build cold`、`prepare`、`fit`、`replay`、`screen` 和 `report`。'
        '计算输入以预登记、冻结缓存和逐文件凭据为准。'
        ' [预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md)',
    )) + '\n'
    (OUT/'REPORT_CN.md').write_text(text, encoding='utf-8')
    review(fits, results, labels, accounts)
    source = Path(__file__).resolve()
    artifacts = ('fits.json', 'accounts.jsonl', 'ledgers.jsonl.gz', 'screen.json', 'upstream.json',
                 'REPORT_CN.md', 'SELF_REVIEW_CN.md')
    receipt = dict(renderer_at_replay=results['inputs'][str(source)], renderer=q.sha(source),
                   files={name: q.sha(OUT/name) for name in artifacts})
    with (OUT/'render-manifest.json').open('w', encoding='utf-8') as stream:
        ea.dn.write_row(stream, receipt)


if __name__ == '__main__':
    main()
