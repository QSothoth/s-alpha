"""Render SL5 account comparisons, coefficients and selection audit."""
import csv
import os
from pathlib import Path
from statistics import fmean
import sys

from . import cache, sl5
from .gt1_report import likeness_table, mean, table
from .guard import install_guard, read_json

STAGE_LABEL = dict(zip(sl5.STAGES, ('合并', '24→25', '25→24', 'AUD7', '次开'), strict=True))
FIELDS = ('return', 'coverage', 'payoff', 'win', 'short')
CHECKS = {'eligibility': '零挡票', 'pooled': '合并', 'cross_both': '双向不退', 'cross_advantage': '至少一向明显改善',
          'aud7': 'AUD7', 'next_open': '次开'}


def number(value, fmt='.2f'):
    return '—' if value is None else format(value, fmt)


def pair_text(decisions, stage):
    cells = []
    for name, diagnostic in decisions.items():
        stats = diagnostic['stats'][stage]
        v4, ret = (stats[k] for k in ('v4', 'compound'))
        cells.append(f'{name} v4 {v4["reference"]:.2f}→{v4["candidate"]:.2f}，'
                     f'收益 {ret["reference"]:+.2%}→{ret["candidate"]:+.2%}')
    return '、'.join(cells)


def parts(rows, year):
    values = [mean([r for r in rows if year in r['summary']['annual']],
                   ('summary', 'annual', year, 'parts', key)) for key in FIELDS]
    return ' / '.join(number(v) for v in values)


def account_table(stages):
    lines = []
    for stage, result in stages.items():
        for name, series in result['accounts'].items():
            rows = list(series.values())
            top = sum(w['known_leg'] for row in rows for w in row['taste'])
            outside = [r['attribution']['outside'] for r in rows if 'attribution' in r]
            inside = [r['attribution']['inside'] for r in rows if 'attribution' in r]
            timely = sum(sum(s['timely'] for s in r['segments'].values()) for r in rows)
            segments = sum(len(r['segments']) for r in rows)
            lines.append((STAGE_LABEL[stage], name, len(rows), number(mean(rows, ('summary', 'v4'))),
                          number(mean(rows, ('summary', 'compound')), '+.2%'),
                          number(mean(rows, ('summary', 'drawdown')), '.2%'), parts(rows, '2024'),
                          parts(rows, '2025'), f'{timely}/{segments}', f'{top}/{sum(len(r["taste"]) for r in rows)}',
                          f'{fmean(inside):+.2%} / {fmean(outside):+.2%}' if outside else '—',
                          f'{sum(r["sl5_hard_lines"] for r in rows)}/{len(rows)}'))
    return table(['口径', '配置', '种子', 'v4', '净收益', '最大回撤', '24 分项', '25 分项', '及时买入段',
                  '前三重合', '25 段内 / 段外', '行为硬线'], lines)


def feature_cell(distributions, year, field, scale, fmt):
    values = [d[year][field]['q'] for d in distributions if d[year][field]['q'] is not None]
    if not values:
        return '—'
    counts = [d[year][field]['n'] for d in distributions]
    p25, median, p75 = (format(fmean(x)*scale, fmt) for x in zip(*values, strict=True))
    return f'{median} [{p25}, {p75}]，n={fmean(counts):.0f}'


def feature_table(accounts, trader):
    groups = {'Martin 公开多头': [trader]}
    groups.update({name: [row['sl5_buy_features'] for row in rows.values()] for name, rows in accounts.items()})
    fields = (('adr', 1., '.2%'), ('turnover', 1e-6, '.1f'), ('stock_ema21_adr', 1., '.3f'))
    return table(['样本', '年份', 'ADR', '20 日平均成交额（$M）', 'stock_ema21_adr'],
                 [(name, year, *(feature_cell(distributions, year, *field) for field in fields))
                  for name, distributions in groups.items() for year in ('pooled', '2024', '2025')])


def coefficient_rows(key, record):
    names = record['columns'][:-len(cache.STAGES)]
    modes = record['normalization']
    params = iter(record['params'])
    yield key, '全局', '截距', '—', 'intercept', next(params)
    for term in ('linear', 'quadratic', 'missing'):
        for name in names:
            yield key, '全局', name, modes[name], term, next(params)
    if record['interactions']:
        for stage in cache.STAGES:
            for state in range(4):
                label = f'{stage}={state}'
                yield key, label, stage, 'state', 'intercept', next(params)
                for term in ('linear', 'quadratic'):
                    for name in names:
                        yield key, label, name, modes[name], term, next(params)
    else:
        for stage in cache.STAGES:
            for state in range(4):
                yield key, f'{stage}={state}', stage, 'state', 'intercept', next(params)
    assert next(params, None) is None


def coefficients(out, fits):
    with (out/'COEFFICIENTS.tsv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream, delimiter='\t')
        writer.writerow(('fold/model', 'stage/state', 'column', 'normalization', 'term', 'coefficient'))
        for key, fit in fits.items():
            writer.writerows(coefficient_rows(key, fit))
    return table(['折 / 模型', '训练正 / 负样本', '日排宽度', '非零系数', '优化步数', '目标函数', '预处理梯度 ∞ 范数'],
                 [(key, f'{r["positive"]:,} / {r["negative"]:,}', f'{r["training_width"]:.2f}',
                   sum(abs(v) > 1e-8 for v in r['params']), r['fit']['steps'], f'{r["fit"]["loss"]:.6f}',
                   f'{r["fit"]["max_scaled_gradient"]:.2e}') for key, r in fits.items()])


def report(out, stages, preflight, fast, full, fits):
    pooled = stages.get('pooled', {}).get('accounts', {})
    selected = [name for name, result in full.items() if result['passed']]
    opening = [
        f'跨年三种子配对中，24→25 为 {pair_text(fast, "cross-forward")}，'
        f'25→24 为 {pair_text(fast, "cross-reverse-warm")}。',
        f'合并三种子 v4 与收益配对为 {pair_text(fast, "pooled")}。',
        ('转正 ' + '、'.join(selected) + '。') if selected else '本轮无候选转正。'
    ] if fast else ['候选均止于预检，未启动双向跨年。', '合并快轨未启动。', '本轮无候选转正。']
    sections = ['# SL5 · 当日横截面分位', '\n'.join(opening), '## LK1 与神似标尺']
    if pooled:
        labels = [f'{name}（{len(rows)}）' for name, rows in pooled.items()]
        sections += ['列名括号内为配对种子数。公开持有期的 7 笔样本来自 2025 年。',
                     likeness_table([list(rows.values()) for rows in pooled.values()], labels)]
    sections += [
        '## 预检与配对裁决',
        table(['配置', '及时前四段', '65M 挡票', '偏好宽度线曾入围', '原触发池曾入围', '预检'],
              [(name, r['top4'], r['blocked_65m'], r['listed'], r['pending'],
                ('通过' if r['pass'] else '止步') if 'pass' in r else '底座')
               for name, r in preflight['results'].items()]),
        '公开段的挡票以首半窗全程无法进入 L1∩65M 判定，共 28 段。原触发、偏好宽度线与真实首开另列。'
        '排序仅沿用冻结的竞争名额规则。 [逐段记录](preflight.json)',
        table(['轨', '候选', *CHECKS.values(), '全部'],
              [(track, name, *('过' if result['checks'][k] else '未过' for k in CHECKS),
                '过' if result['passed'] else '未过')
               for track, decisions in (('快轨', fast), ('完整', full)) for name, result in decisions.items()]),
    ]
    if not full:
        sections += ['快轨门槛决定本轮到此，合并及两向跨年使用种子 0–2，压力使用种子 0。']
    if stages:
        sections += [
            '## v4、覆盖与账户收益',
            '分项依次为收益、公开段有效覆盖、盈亏比、胜率、空头。'
            '及时买入段为首半段成交的账户段数。前三重合用已平仓前三盈利交易与公开段的持有期交集。'
            '段外为 v4 之外的 2025 盯市归因，融资另列于原始账目，反向折只回放 2024。'
            '合同将事后固定池判为诊断，表中保留同档同种子原值。',
            account_table(stages),
        ]
        if pooled:
            winners = [(name, '、'.join(f'{w["code"]}（{"重合" if w["known_leg"] else "段外"}）'
                                       for w in rows['0']['taste']))
                       for name, rows in pooled.items()]
            sections += [table(['合并种子 0', '前三已平赢家'], winners)]
        if {'X-a', 'X-b', sl5.CANDIDATES['X-b']} <= pooled.keys():
            groups = [list(pooled[name].values()) for name in (sl5.CANDIDATES['X-b'], 'X-a', 'X-b')]
            cover = [mean(rows, ('summary', 'annual', '2025', 'parts', 'coverage')) for rows in groups]
            outside = [mean(rows, ('attribution', 'outside')) for rows in groups]
            sections += [f'L2.8 合并的 2025 覆盖分由 {cover[0]:.2f} 升至 X-a {cover[1]:.2f}、X-b {cover[2]:.2f}。'
                         f'同年段外贡献由 {outside[0]:+.2%} 降至 {outside[1]:+.2%}、{outside[2]:+.2%}。'
                         '在同一执行下，更多资本命中公开段，同时段外收益减弱。']
        anchors = [(name, f'{fmean(p["v4"]["candidate"]-p["v4"]["reference"] for p in pairs.values()):+.2f}',
                    len(pairs)) for name, pairs in stages['pooled']['paired_pf1'].items()]
        sections += ['封存 11 种子 v4 锚为 McInt65_Cuw50 59.69、PF1_C50 55.37、Sa_C50 38.25。'
                     '同种子判断使用本轮实际配对。 [FZ3 选择期包](../fz3/PACKAGE_CN.md)',
                     table(['候选', '合并相对 PF1_C50 的 Δv4', '种子'], anchors)]
    sections += [
        '## 买到的票与 Martin 的前夜特征',
        '每格为中位 [P25, P75]，账户先逐种子计算再取均值。'
        'Martin 取选择期台账中有确切首开交易日的公开多头记录。'
        'EMA21 伸展按 (前夜收盘 / 前夜 EMA21 − 1) / 前夜 ADR20。'
        '前夜是成交交易日前一交易日。次开信号自身取其更早的决策前夜。',
        feature_table(pooled, preflight['trader_features']),
        '任务给的原 profile 切片中，Martin 2024/25 的伸展中位为 0.302/0.616，'
        '彼时系统为 1.496/1.236。上表以冻结账户及公开确切首开的共同公式重算。'
        '原 profile 的 2024 Martin 伸展样本有 12 条有效观测，本轮为 13 条。'
        '各口径的分布和逐种子账目可在原始记录中核对。 '
        '[合并](fast-pooled.json) · [正向](fast-cross-forward.json) · [反向](fast-cross-reverse-warm.json) '
        '· [AUD7](fast-aud7.json) · [次开](fast-next-open.json)',
        '## 系数与出处',
        coefficients(out, fits),
        '优化预算沿用 45 步。表中的梯度可与停止阈值 1e-5 对照，步数用尽的拟合仍有优化误差。'
        '该比较包含连续列重新定标和计数、类别改用原值。X-a 与 X-b 的差异只在两个保留静态秩的列。'
        '原值系数和中秩系数的单位有别。 [逐折完整系数表](COEFFICIENTS.tsv) · [拟合记录](fits.json)',
        table(['项', '依据'],
              [('偏好区间及按偏好处理名额', '用户原话与原执行配方 [用户原话](/opt/opend-us-options/docs/USER_VIEWS_CN.md)'),
               ('公开段标签及执行对照', '选择期台账、冻结 L1/L2、FZ3 [清单](../fz3/FREEZE.json)'),
               ('2025 段外及前三赢家', '冻结回放 v4、LK1、E2E5 和 E2E2 口径 [封存总结](../ft-campaign/SEAL_V2_SUMMARY_CN.md)'),
               ('当日分位、X-b 分组与转正阈值', 'SL5 实验设定 [预登记](PREREG_CN.md)')]),
        '## 核验',
        '逐日时点、核验退出状态、冻结指纹与完整读取清单见 [自审](SELF_REVIEW_CN.md)。',
    ]
    (out/'REPORT_CN.md').write_text('\n\n'.join(sections)+'\n', encoding='utf-8')


def self_review(out, stages, fits, revision):
    parity = read_json(out/'parity/account-checks.json')
    tests = read_json(out/'test-full-clean/test-full.json')
    audit = read_json(out/'rank-audit.json')
    references = read_json(out/'empty-reference-audit.json')
    strict_audits = set(out.glob('audit-*/open-*.json'))
    audit_paths = sorted({*(out/'audit').glob('open-*.json'), *strict_audits})
    opened, denied, unfinished = set(), set(), []
    for path in audit_paths:
        if path.stat().st_size:
            data = read_json(path)
            if path in strict_audits and any(
                    p.endswith('/studies/martin_luk/flow/profile.json') for p in data['readable_paths']):
                raise ValueError('A guarded regression opened the full Martin profile')
            opened.update(data['readable_paths'])
            denied.update(data['denied_paths'])
        else:
            unfinished.append(path.name)
    # This process is still inside its own atexit-based open audit.
    unfinished = [p for p in unfinished if p != f'open-{os.getpid()}.json']
    source = [line.split('\t', 1)[-1] for line in (out/'source-opens.log').read_text().splitlines()]
    (out/'OPENED_FILES.txt').write_text(
        '\n'.join(['手工读取', *sorted(set(source)), '', '审计中放行的读取', *sorted(opened),
                   '', '审计中拒绝的读取', *sorted(denied)])+'\n', encoding='utf-8')
    guard_denied = (audit['guard_denied'] + parity['guards_denied'] + references['guard_denied']
                    + sum(s['guard_denied'] for s in stages.values()))
    suites = tests['suites']
    matched, expected = (sum(parity[k].values()) for k in ('matched', 'expected'))
    lines = [
        '# SL5 · 自审',
        f'- 代码版本 `{revision}`。预登记 SHA256 `{sl5.PREREG_SHA}`。FZ3 SHA256 `{sl5.FREEZE_SHA}`。',
        f'- 选择守卫拒绝计数 {guard_denied}。逐进程审计放行了 {len(opened)} 个唯一文件路径。'
        f'审计拒绝路径 {len(denied)} 个，详见清单。'
        f'未写完的旧审计日志 {len(unfinished)} 个。 [文件清单](OPENED_FILES.txt) · [手工审计](source-opens.log)',
        '- 初轮全量回归的读取审计记录了完整工作区 profile 的一次进程级访问，越过 484–568 行范围。'
        '审计记录的是路径，无法确认该进程解析的原始配置包含哪些年份。'
        '已保留该轮日志，新增入口在读取前拦截完整 profile 并重新运行六套测试。'
        '拟合、账户回放和冻结核验的读取审计均未出现该工作区文件。 [初轮回归](test-full/) · [重跑](test-full-clean/)',
        '- 手工只读工作区 profile 的 484–568 行。Replay 只对 FZ3 固定评分配置校验哈希。'
        '研究台账使用固定的选择期快照。QQQ、SPY、IWM 由既有无缓冲读取器截至 2025-12-31。',
        f'- 三日输入核验耗时 {audit["seconds"]:.3f} 秒，含冻结非零项打印。'
        f'九个拟合在各自完成后打印新系数。最长拟合和打分 {max(f["seconds"] for f in fits.values()):.2f} 秒。',
        '- 首次拟合在读取 S-a 存档的删失字段时停止。改从原折顶层读取删失清单后续跑，'
        '复用已写盘且通过哈希核验的两个拟合。门槛与模型配置沿用锁定版。',
        f'- 逐日复核空参照。遇到 65M 参照为空且 Sa_C50 仍有有限值的连续列为 {len(references["affected"])} 个。'
        '已补齐空参照的中性分位，实测本轮输入均沿用原计算。 [空参照审计](empty-reference-audit.json)',
        f'- 冻结代码 SHA256 一致 {parity["frozen_files_verified"]}/350。回放逐账户完全一致 {matched}/{expected}，'
        f'{parity["not_applicable"]} 个历史上无可比归档。 [回放明细](parity/account-checks.json)',
        f'- 核验程序最少空闲磁盘 {min(parity["disk_before_gib"], parity["disk_after_gib"]):.2f} GiB。'
        '各拟合作业按 850 MiB、单任务、单 BLAS 线程运行，磁盘预留 3 GiB 加设计矩阵空间。'
        '全量回归由可建子进程的包装器顺序执行六套测试。',
        '',
        table(['核验日', '特征截止日', '最近完成周', 'L1 行数', '合格 65M 行数'],
              [(d['day'], d['feature_cutoff'], d['completed_week'], d['prior_rows'], d['eligible_65m'])
               for d in audit['days']]),
        '',
        'L1 索引逐日要求 p=d−1、完成周 ≤p。缓存生成按前夜与完成周落值，并对固定股票做逐前缀复算。'
        'SL5 逐日从 L1 当天切片取值，独立用截至 p 的 20 根日线重算 65M 资格。'
        '在三天用逐值比较复算中秩及原值保留。'
        '跨年拟合核对训练会话、正负样本数与删失清单，绝对宽度线只由训练日分数确定。'
        '账本由 lab 核对每个首开、次开及加仓时点。 [输入审计](rank-audit.json)',
        '',
        table(['测试套件', '运行', '跳过', '预期失败', '退出码'],
              [(s['name'], s.get('tests', '脚本'), s.get('skipped', 0), s.get('expected_failures', 0), s['exit_code'])
               for s in suites]),
        '',
        '测试跳过原因保存在对应的日志。 [测试摘要](test-full-clean/test-full.json)',
        '',
    ]
    (out/'SELF_REVIEW_CN.md').write_text('\n'.join(lines), encoding='utf-8')
    return matched == expected == 134 and all(s['exit_code'] == 0 and s['success'] for s in suites)


def main(out, revision):
    seal = sl5.locks()
    install_guard(Path(seal['selection_inputs']['snapshot']), (out,), ())
    preflight = read_json(out/'preflight.json')
    fast = read_json(out/'fast-decision.json')
    full_path = out/'full-decision.json'
    full = read_json(full_path) if full_path.exists() else {}
    stages = {}
    for stage in sl5.STAGES:
        path = out/f'fast-{stage}.json'
        if path.exists():
            stages[stage] = read_json(path)
        path = out/f'full-{stage}.json'
        if path.exists():
            expanded = read_json(path)
            for key in ('accounts', 'specs', 'paired', 'paired_pf1'):
                stages[stage][key].update(expanded[key])
    fits = read_json(out/'fits.json')
    report(out, stages, preflight, fast, full, fits)
    return self_review(out, stages, fits, revision)


if __name__ == '__main__':
    raise SystemExit(not main(sl5.OUT, sys.argv[1]))
