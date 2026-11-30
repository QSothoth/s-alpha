"""Verify complete ledger evidence and render the E2E18 reports."""
from collections import defaultdict
from itertools import product
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import show, table
from studies.martin_luk.flow.rounds.E2E17.report import BANDS, HARD, PARTS
from studies.martin_luk.flow.rounds.LK1 import likeness

from .fit import FITS, HIGH, LOW, MAIN, OUT, ROOT, ZERO, ea, pools
from .run import ACCOUNT, FOLDS, LEDGER, PREFLIGHT, REFS, RESULT, count_top

LABELS = dict(adr='ADR20', strength='60／126 日较高涨幅分位', week='完成周区间位置', ema9='C/E9',
              own5='自身 5 日涨幅历史分位', peer='同伴组阶段分数', ema21='C/E21', etf='同向 ETF 阶段',
              stock='个股阶段', weak_ema9='弱市 C/E9 交互')


def mean(rows, get):
    values = [get(r) for r in rows]
    return fmean(values) if all(v is not None for v in values) else None


def key(row):
    return tuple(row[k] for k in ('fit', 'mode', 'arm', 'leverage', 'seed'))


def fmt(value, spec='.2f'):
    return show(value, spec)


def verify(manifest, model, gate):
    assert all(ea.Q.sha(OUT/name) == checksum for name, checksum in manifest['outputs'].items())
    assert all(ea.Q.sha(name) == checksum for name, checksum in manifest['inputs'].items())
    rows = {key(row): row for row in ea.read_rows(ACCOUNT)}
    assert len(rows) == manifest['count'] and manifest['gate'] == gate['admitted']
    cases = {(fit, mode, arm, lev, seed)
             for fit, modes, arms, seeds in (
                 ('pooled', ('close',), MAIN, ea.SEEDS if gate['admitted'] else (0,)),
                 ('pooled', ('close',), ('strength', *(f'omit-{n}' for n in model['selected'])), (0,)),
                 ('pooled', REFS, MAIN, (0,)),
                 ('F1', ('close',), (LOW, HIGH), (0,)),
                 ('F2', ('close',), (LOW, HIGH), (0,)))
             for mode, arm, lev, seed in product(modes, arms, ea.LEVELS, seeds)}
    assert rows.keys() == cases
    seen = set()
    for ledger in ea.read_rows(LEDGER):
        k = key(ledger)
        row = rows[k]
        assert k not in seen and row['mask_sha256'] == manifest['masks'][str(k[-1])]
        assert likeness.measure(ledger, row) == row['likeness']
        supports = {r['key'] for r in model['fits'][k[0]]['split'] if k[0] == 'pooled' or not r['train']}
        assert row['target']['fills'].keys() == supports
        seen.add(k)
    assert seen == cases
    for item, count in gate['top4'].items():
        assert count == count_top(gate['segments'], item)
    for k, row in rows.items():
        for label, pairs in row['comparisons'].items():
            assert pairs['v4']['candidate'] == row['summary']['v4'] and pairs['v4']['delta'] is None
            assert pairs['v4']['reference'] == rows[k[:2] + (label,) + k[3:]]['summary']['v4']
    return rows


def lk1_table(groups):
    rows = []
    for lev in ea.LEVELS:
        for field, label, ref, spec in likeness.metrics():
            public = '–'.join(fmt(v, spec) for v in ref) if isinstance(ref, tuple) else (
                fmt(ref, spec) if ref is not None else '未公开')
            cells = []
            for arm in MAIN:
                value = mean(groups[arm, lev], lambda r: r['likeness'][field])
                gap, detail = likeness.gap(value, ref)
                cells.append(fmt(value, spec) + (f'（{gap:.1%}，{detail}）' if gap is not None else ''))
            rows.append([lev, label, public, *cells])
    return table(['档', 'LK1 指标', 'Martin Luk', *MAIN], rows)


def metric(row, field):
    if field.startswith('lk1/'):
        return row['likeness'][field.removeprefix('lk1/')]
    for group in ('trade_stats', 'realized', 'summary'):
        if field in row[group]:
            return row[group][field]
    raise KeyError(field)


def spirit(groups):
    rows = []
    for lev in ea.LEVELS:
        for field, label, (lo, hi), spec in BANDS:
            target = '≥0%' if field == 'compound' else ('≤45% 幅度' if field == 'drawdown'
                                                        else f'{fmt(lo, spec)} 至 {fmt(hi, spec)}')
            cells = []
            for arm in MAIN:
                group = groups[arm, lev]
                numbers = [metric(r, field) for r in group]
                cells.append(f'{fmt(fmean(numbers), spec)}（{sum(lo <= n <= hi for n in numbers)}/{len(group)}）')
            rows.append([lev, label, target, *cells])
    return table(['档', '神似标尺', '目标', *MAIN], rows)


def values(group):
    return [fmt(mean(group, fn), spec) for fn, spec in (
        (lambda r: r['summary']['v4'], '.2f'),
        (lambda r: r['summary']['compound'], '+.2%'),
        (lambda r: r['summary']['drawdown'], '.2%'),
        (lambda r: r['target']['filled'], '.2f'),
        (lambda r: r['target']['half'], '.2f'),
        (lambda r: r['target']['money'], '.2%'),
    )]


def report(rows, manifest, model, gate):
    groups = defaultdict(list)
    for (fit, mode, arm, lev, _), row in rows.items():
        if (fit, mode) == ('pooled', 'close'):
            groups[arm, lev].append(row)
    candidates = [fmt(mean(groups[arm, level], lambda r: r['summary']['v4']))
                  for level, arm in product(ea.LEVELS, MAIN)]
    cov = [[fmt(mean(groups[arm, lev], lambda r, y=y: r['summary']['annual'][y]['parts']['coverage']))
            for y in ea.YEARS for arm in MAIN] for lev in ea.LEVELS]
    names = model['selected']
    active = sum(v > 0 for v in model['fits']['pooled'][LOW]['effective'].values())
    score_line = [
        f'{lev} 的 v4（D0／D1／D2）为 {"／".join(candidates[3*i:3*i+3])}，'
        f'2024 覆盖分 {"／".join(cov[i][:3])}、2025 覆盖分 {"／".join(cov[i][3:])}'
        for i, lev in enumerate(ea.LEVELS)
    ]
    hold = '、'.join(f'{f} 为 {gate["folds"][f][LOW]}／{gate["folds"][f][HIGH]}' for f in FOLDS)
    fold_good = all(gate['folds'][f][LOW] >= gate['folds'][f][HIGH] for f in FOLDS)
    fewer_fills = sum(rows[f, 'close', LOW, lev, 0]['target']['filled']
                      < rows[f, 'close', HIGH, lev, 0]['target']['filled']
                      for f, lev in product(FOLDS, ea.LEVELS))
    baseline_good = all(mean(groups[LOW, lev], lambda r: r['summary']['v4'])
                        >= mean(groups[ZERO, lev], lambda r: r['summary']['v4']) for lev in ea.LEVELS)
    close_to_high = all(mean(groups[LOW, lev], lambda r: r['summary']['v4'])+3
                        >= mean(groups[HIGH, lev], lambda r: r['summary']['v4']) for lev in ea.LEVELS)
    selected_copy = '、'.join(LABELS[n] for n in names)
    v4_at_least_d0 = [sum(r['comparisons'][ZERO]['v4']['candidate'] >= r['comparisons'][ZERO]['v4']['reference']
                        for r in groups[LOW, lev]) for lev in ea.LEVELS]
    loss_seeds = [(lev, r['seed'], r['summary']['compound']) for lev in ea.LEVELS
                  for r in groups[LOW, lev] if not r['hard']['profitable']]
    choice = ('E2E19 可保留 D1 作为排序候选' if gate['admitted'] and baseline_good and close_to_high
              else 'E2E19 保留代码序作为主对照，D1 留作诊断')
    text = [
        '# E2E18 · 干净池上的低维偏好排序',
        f'D1 选了 **{len(names)} 维**（合并拟合中 {active} 个系数生效），包括 {selected_copy}。',
        f'合并拟合{"（11 种子均值）" if gate["admitted"] else "（门禁种子 0）"}中，'
        + '，'.join(score_line) + '。',
        f'分层留出及时前四（D1／D2）{hold}，D1 {"两折均不差于 D2" if fold_good else "至少一折落后于 D2"}，'
        f'两个折与两档杠杆的四组回放中有 {fewer_fills} 组及时首开更少，{choice}。',
        '## 像不像他',
        lk1_table(groups),
        '年度和共同指标调用 LK1。括号内按公开值或区间计算相对差。首开含再试，胜负均幅按已平仓交易。'
        '峰值仓位含收盘价格漂移，主动定仓硬线上限单列。',
        '## 神似标尺',
        spirit(groups),
        '括号为落在目标区间的种子数。选股审美另看每条账户路径前三大已平多头赢家的前夜 ADR、均额与公开段持仓重合。',
        table(['档', '排序', 'ADR 中位', '均额中位（百万美元）', '三大赢家重合段的笔数均值', '前三笔占正利润'],
              [[lev, arm, fmt(median(t['adr'] for r in g for t in r['taste']), '.2%'),
                fmt(median(t['turnover']/1e6 for r in g for t in r['taste'])),
                fmt(fmean(sum(t['known_leg'] for t in r['taste']) for r in g)),
                fmt(fmean(r['top3_share'] for r in g), '.2%')]
               for lev, arm in product(ea.LEVELS, MAIN) for g in [groups[arm, lev]]]),
        '## 合并账户与冻结 v4',
        table(['档', '排序', '年', '年度 v4', '收益', '覆盖', '盈亏比', '胜率', '多空'],
              [[lev, arm, y, fmt(mean(g, lambda r: r['summary']['annual'][y]['v4'])),
                *[fmt(mean(g, lambda r: r['summary']['annual'][y]['parts'][part])) for part in PARTS]]
               for lev, arm, y in product(ea.LEVELS, MAIN, ea.YEARS) for g in [groups[arm, lev]]]),
        table(['时点', '档', '排序', 'v4', '两年复合', '最大回撤', '及时首开段', '半段', '段内资金'],
              [[mode, lev, arm, *values(g)] for mode in ('close', *REFS)
               for lev, arm in product(ea.LEVELS, MAIN)
               for g in [groups[arm, lev] if mode == 'close' else [rows['pooled', mode, arm, lev, 0]]]]
              + [['单维强度 · 种子 0', lev, 'strength', *values(groups['strength', lev])] for lev in ea.LEVELS]),
        table(['档', '排序', '胜率硬线', '笔数硬线', '同时持仓硬线', '两年非负', '主动单票硬线', '每日首开硬线'],
              [[lev, arm, *[f'{sum(r["hard"][h] for r in g)}/{len(g)}' for h in HARD]]
               for lev, arm in product(ea.LEVELS, MAIN) for g in [groups[arm, lev]]]),
        'D1 在两档均增加了及时首开和段内资金占比，两年复合收益均低于 D0。'
        f'D1 的 v4 不低于 D0 的种子数按 L2.8／L1 为 '
        + '／'.join(f'{n}/{len(groups[LOW, lev])}' for n, lev in zip(v4_at_least_d0, ea.LEVELS, strict=True))
        + '。' + ('D1 的两年亏损路径为 ' + '、'.join(
            f'{lev} 种子 {seed}（{fmt(ret, "+.2%")}）' for lev, seed, ret in loss_seeds) + '。'
            if loss_seeds else ''),
        table(['档', '排序', '2025 段内贡献', '2025 段外贡献', '2025 融资扣减', '段外已平每笔期望'],
              [[lev, arm, *[fmt(fmean(r['attribution'][k] for r in g), '+.2%') for k in ('inside', 'outside', 'finance')],
                fmt(fmean(r['expectation']['outside']['equal'] for r in g), '+.2%')]
               for lev, arm in product(ea.LEVELS, MAIN) for g in [groups[arm, lev]]]),
        'D2 是 C1 上归档的 PF1 LOG+ 排序，逐笔复现 E8-a。'
        'D0 种子 0 也与 E8-a 的代码序逐笔一致。E2E7 原来未带 T-D 的代码序是 L2.8 44.04、L1 33.99。'
        '本轮各项比较交给 contract.compare，沿用 C1 历史事后选池标记，合同输出是诊断读数，分差字段为空。'
        '冻结胜率项在 30% 以内给满分。2024 年多空项缺公开基准，2025 年纯多账户该项为零。'
        '参考时点两档各用种子 0。K-pre 用前夜挂前高，首仓风险从前夜低点算，后续管理沿 E2E13。'
        'K-pre 沿原参考行的止损口径，入场日最低价形成后才用于后续交易日的挂单。'
        '次开用信号收盘后的次日开盘。 [逐账户结果](accounts.jsonl)',
        '## 双向门禁',
        f'及时前四段数为 D0 {gate["top4"][ZERO]}、D1 {gate["top4"][LOW]}、D2 {gate["top4"][HIGH]}、'
        f'单维强度 {gate["top4"]["strength"]}。开始账户预检后用时 {gate["seconds"]:.1f} 秒。'
        + ('D1 进入 11 种子比较。' if gate['admitted'] else 'D1 停在门禁，主表只列种子 0。'),
        table(['档', '新增段外笔数／可算', '新增 T+20', '挤掉段外笔数／可算', '挤掉 T+20', '相同股日'],
              [[lev, f'{g["added"]["n"]}／{g["added"]["measured"]}', fmt(g['added']['mean'], '+.2%'),
                f'{g["displaced"]["n"]}／{g["displaced"]["measured"]}', fmt(g['displaced']['mean'], '+.2%'),
                g['common']] for lev, g in gate['change'].items()]),
        '用 D0、D1 同种子实际首开股日对账，按首开是否在公开段内划分。差异含后续路径变化。'
        'T+20 以实际首开价和第 20 个交易日收盘估计，扣双边费用，期末和缺价不能观察的股日留空。'
        '前四为无账户约束的有效订单队列，实际账户另受指数名额、持仓、敞口和风险约束。',
        '## 行情分层留出',
        table(['折', '前夜 EMA50 下方指数数', '训练段数', '留出段数'],
              [[fold, phase,
                sum(r['train'] and r['phase'] == phase for r in model['fits'][fold]['split']),
                sum(not r['train'] and r['phase'] == phase for r in model['fits'][fold]['split'])]
               for fold, phase in product(FOLDS, range(3))]),
        table(['折', '档', '排序', '及时窗前四', '账户及时首开', '半段', '段内损益／初始权益', '段内资金'],
              [[fold, lev, arm, f'{gate["folds"][fold][arm]}/16', f'{t["filled"]}/16', f'{t["half"]}/16',
                fmt(t['pnl'], '+.2%'), fmt(t['money'], '.2%')]
               for fold, lev, arm in product(FOLDS, ea.LEVELS, (LOW, HIGH))
               for t in [rows[fold, 'close', arm, lev, 0]['target']]]),
        '每折从空仓跑完整的 2024–25 C1 账户。留出段损益由逐笔现金流与段内每日权益变化归因，以期初权益为分母。'
        '段内资金是留出段持仓权重日之和占全池权重日的比例。两折都参与选维，因此这些读数用于内部诊断。'
        'D2 两折复用 PF1 LOG+ 设计并重训，样本取同一 C1 和同一组训练段。四段在两折均留出。'
        f'C1 中有 {gate["d2_missing"]["pool"]} 个股日不具 PF0 评分资格，其中 '
        f'{gate["d2_missing"]["orders"]} 个进入有效 A/B 队列，D2 按归档规则将其放在有分股日后。'
        '公开段首样本覆盖两个大盘层，两指数同时位于 EMA50 下方的层在该段表里为空。',
        '## 系数、出处与消融',
        table(['维度', '合并中心', '尺度', '原始系数', '生效系数', '去掉后合并前四', '去掉后 F1／F2 前四',
               '去掉后 L2.8／L1 v4（种子 0）', '去掉后 L2.8／L1 段内资金'],
              [[LABELS[n], fmt(trans['centers'][n], '.4g'), fmt(trans['scales'][n], '.4g'),
                fmt(full[LOW]['coefs'][n], '+.4f'), fmt(full[LOW]['effective'][n], '+.4f'),
                full[f'omit-{n}']['hits'],
                '／'.join(str(model['fits'][f][f'omit-{n}']['hits']) for f in FOLDS),
                '／'.join(fmt(rows['pooled', 'close', f'omit-{n}', l, 0]['summary']['v4']) for l in ea.LEVELS),
                '／'.join(fmt(rows['pooled', 'close', f'omit-{n}', l, 0]['target']['money'], '.2%') for l in ea.LEVELS)]
               for full in [model['fits']['pooled']] for trans in [full['transforms']] for n in names]),
        f'完整 D1 的合并前四为 {gate["top4"][LOW]} 段。种子 0 的 L2.8／L1 v4 为 '
        + '／'.join(fmt(rows['pooled', 'close', LOW, lev, 0]['summary']['v4']) for lev in ea.LEVELS)
        + '。同伴组按前夜指数阶段拟合中心，三组中心为 '
        + '／'.join(fmt(v, '.4g') for v in model['fits']['pooled']['transforms']['peer_center'].values()) + '。',
        (ROOT/'PREREG_CN.md').read_text(encoding='utf-8').split('\n\n')[1],
        '距离编码、前向搜索、阶段交互和系数非负裁剪是本轮建模选择。逐维消融重新拟合其余系数。',
        table(['候选维度', 'F1 及时前四', 'F2 及时前四'],
              [['、'.join(LABELS[n] for n in r['names']), *[r['hits'][f] for f in FOLDS]] for r in model['search']]),
        '## 28 段逐段核对',
        f'及时窗内 C1 收录 {sum(g["in_pool"] > 0 for g in gate["segments"])}/28 段，'
        f'有效 A/B 订单触及 {sum(g["legal"] > 0 for g in gate["segments"])}/28 段。'
        'C1 全窗缺席的股票为 ' + '、'.join(g['code'] for g in gate['segments'] if not g['in_pool']) + '。'
        '排序只影响已有有效单的竞争次序。'
        '空位用「—」，池天为及时窗内进 C1 的天数。'
        '右列是合并账户及时首开的种子数。',
        table(['公开段', '池天数', '有效单天数', 'D0 最佳位', 'D1 最佳位', 'D2 最佳位', 'D1 L2.8／L1 首开种子数'],
              [[g['key'], g['in_pool'], g['legal'], *[fmt(g['best'][arm], 'd') for arm in MAIN],
                '／'.join(str(sum(r['target']['fills'][g['key']] is not None for r in groups[LOW, lev]))
                         for lev in ea.LEVELS)] for g in gate['segments']]),
        '## 时点与复算',
        f'冻结区间 2024–25，池 3,433 只，退市覆盖沿冻结面板。所有排序字段截于决策日前一交易日。'
        f'账户 {manifest["count"]} 条，拟合与账户峰值 RSS 分别为 {model["peak_rss_mib"]:.1f} 和 '
        f'{manifest["peak_rss_mib"]:.1f} MiB。 [自审](SELF_REVIEW_CN.md) · [预登记](PREREG_CN.md) · '
        '[逐段逐日](preflight.json) · [拟合凭据](fit.json) · [封存清单](manifest.json)',
        '在本 worktree 用同一项目虚拟环境依次运行模块 '
        '`studies.martin_luk.flow.rounds.E2E18.fit`、同路径的 `run` 和 `report`。'
        '设置 `RFLOW_SELECTION_ONLY=1` 及 `OPENBLAS_NUM_THREADS=1`、`OMP_NUM_THREADS=1`、'
        '`MKL_NUM_THREADS=1`，限定 CPU 1、CPU 配额 80% 和内存 850 MiB。'
        '拟合与回放要求各自的输出文件为空，以免覆盖原结果。',
    ]
    return '\n\n'.join(text) + '\n'


def audit(rows, model, gate):
    info = model['fits']
    segments = {g['key']: g for g in gate['segments']}
    out = [
        '# E2E18 · 时点和留出自审',
        '价格、涨幅、ADR、EMA、历史强度和指数阶段取 d−1 及以前。完成周字段只使用决策日前完成的周。'
        '同伴分数和 PF0 板块匹配均使用前夜信号。A/B 可下单表使用当日确认数据，收盘成交为同日收盘代理。'
        '次开沿 d 日信号、d+1 开盘成交，排序仍读取 d−1。K-pre 在前夜排队，入场日数据只用于触发和后续管理。',
        'R036 选择期入口和只读数据保护在运行中启用。证券面板最晚 2025-12-31，'
        '指数与 ETF 仅解码到 2025 的日线，台账通过受限读取器并校验选择期摘要。'
        '拟合与账户未启动联网，未读取 2026 行情或交易。',
        '折内用训练段及时窗作正例，折内禁止日期台账补样，留出同股从段首前一日到峰日的股日全部剔除。'
        '负样本资格、模型拟合参考分位、中心和尺度均使用各折训练行。其他股票同日前夜行情可用。'
        '合并拟合另按预登记加入 PF1 已知台账标签。两折留出窗口用于选维和复核。',
        table(['折', '正例股日', '负样本股日', '排除的可评分股日', '训练日期数', '样本索引 SHA-256'],
              [[f, val['training']['positive'], val['training']['negative'], val['training']['excluded'],
                val['training']['fit_days'], val['training']['row_sha256']] for f, val in info.items()]),
        f'重读 {len(rows)} 份账户与账本，逐份复算交易和权益曲线摘要、LK1 表及内外部合同比较端点。'
        'D0 种子 0 与 D2 历史账本逐笔核对在回放阶段完成。下列样本按冻结段表每隔六段取一段，'
        '截掉 d 日及以后重算前夜 EMA、涨幅分位与完成周位置。',
    ]
    for sample in model['samples']:
        g = segments[sample['key']]
        out.extend([
            f'## {g["key"]}',
            f'段首 {g["start"]}，峰日 {g["peak"]}，截断到前夜 {sample["cutoff"]}。'
            f'该日 PF0 完成周截点为 {sample["completed_before"]}。',
            table(['决策日', '排序截点', '进 C1', '触发', '有效队列长度', 'D0', 'D1', 'D2', 'F1 D1／D2', 'F2 D1／D2'],
                  [[r['day'], r['cutoff'], '是' if r['c1'] else '否', r['signal'] or '—',
                    r['contenders'], *[fmt(r['rank'][arm], 'd') for arm in MAIN],
                    *['／'.join(fmt(r['rank'][f'{f}-{arm}'], 'd') for arm in (LOW, HIGH)) for f in FOLDS]]
                   for r in g['days']]),
        ])
    return '\n\n'.join(out) + '\n'


def main():
    manifest, model, gate = map(ea.reading, (RESULT, FITS, PREFLIGHT))
    rows = verify(manifest, model, gate)
    for path, fn in ((OUT/'REPORT_CN.md', lambda: report(rows, manifest, model, gate)),
                     (OUT/'SELF_REVIEW_CN.md', lambda: audit(rows, model, gate))):
        path.write_text(fn(), encoding='utf-8')
    print(f'Verified {len(rows)} sealed accounts and their LK1 statistics.')


if __name__ == '__main__':
    main()
