"""Reconcile the sealed KF1 accounts and write the research reports."""
from collections import Counter, defaultdict
from itertools import product
from math import sqrt
from statistics import fmean, stdev

from studies.martin_luk.flow.rounds.E2E1.report import show, table
from studies.martin_luk.flow.rounds.E2E19.report import SPIRIT, metrics
from studies.martin_luk.flow.rounds.RG1.report import likeness_lines
from studies.martin_luk.flow.rounds.RG1.run import archive
from studies.martin_luk.flow.rounds.LK1 import likeness

from .engine import ARMS, BASE
from .run import ACCOUNTS, LEDGERS, LEVELS, METRICS, OUT, PAIRS, PERIOD, ROOT, SEEDS, compare, ea, qo, vr
from .screen import EFFECTS, HORIZONS

FORMATS = dict(v4='.2f', coverage_2024='.2f', coverage_2025='.2f', half='.2f', money_share='.2%',
               compound='.2%', drawdown='.2%', mean_win='.2%', payoff='.2f', winner_peak='.2%',
               holding='.2f', inside='.2%', outside='.2%', **{'2024': '.2%', '2025': '.2%'})
LABELS = ('v4', '覆盖 2024', '覆盖 2025', '半段', '段内资金', '2024 收益', '2025 收益',
          '两年累计', '回撤', '平均赢', '盈亏比', '赢家仓位', '持仓数', '2025 段内贡献', '2025 段外贡献')
EFFECT_NAMES = ('浮盈或平手续持', '新增 EP 触价', '高开挡掉原成交', '与原触价重叠的 EP', '原成交被队列替换')


def delta(rows, metric):
    values = [p['metrics'][metric] for p in rows]
    diffs = [p['candidate'] - p['reference'] for p in values]
    assert len(diffs) == len(SEEDS)
    fmt = FORMATS[metric]
    return f'{fmean(diffs):+{fmt}} ± {stdev(diffs)/sqrt(len(diffs)):{fmt}}（{sum(d > 0 for d in diffs)}/11）'


def identity(row):
    return tuple(row[k] for k in ('variant', 'leverage', 'seed', 'sort', 'path'))


def gate_lines(result):
    n = len(result['segments'])
    for arm in (BASE, *ARMS):
        hits = result['raw'][arm]
        lost = set(result['raw'][BASE]) - set(hits)
        added = set(hits) - set(result['raw'][BASE])
        fmt = lambda keys: '、'.join(result['segments'][k]['code'] + ' ' + result['segments'][k]['first']
                                    for k in sorted(keys)) or '—'
        yield [arm, f'{len(hits)}/{n}', fmt(added), fmt(lost),
               '基准' if arm == BASE else '通过' if arm in result['chosen'] else '停跑']


def effect_lines(result):
    for level, year, (label, name) in product(LEVELS, ea.YEARS, zip(EFFECTS, EFFECT_NAMES, strict=True)):
        stat = result['effects'][level][year][label]

        def read(suffix):
            n = stat.get(f'n{suffix}', 0)
            return f'{stat[f"sum{suffix}"]/n:+.2%}（{n:,}）' if n else '—'

        yield [level, year, name, f'{stat.get("n", 0):,}', *(read(n) for n in HORIZONS), read('_stop20')]


def describe_group(arm, level, stat, pairs):
    cov = '／'.join(f'{v:.2f}' for v in stat['coverage'])
    return (f'{arm} {level} v4 {stat["v4"]:.2f}，配对 {delta(pairs, "v4")}，覆盖分 {cov}，'
            f'两年 {stat["compound"]:+.2%}，回撤 {stat["drawdown"]:.2%}')


def report(groups, candidates, pairs, extras, gate, tails):
    stats = {k: metrics(v) for k, v in groups.items()}
    bases = '，'.join(f'{level} {stats[BASE, level]["v4"]:.2f}' for level in LEVELS)
    details, likeness_changes = [], []
    for arm in ARMS:
        if arm not in candidates:
            details.append(f"{arm} 首半段 {len(gate['raw'][BASE])}/28→{len(gate['raw'][arm])}/28，门禁停跑")
            continue
        for level in LEVELS:
            ref, alt = stats[BASE, level], stats[arm, level]
            details.append(describe_group(arm, level, alt, pairs[arm, level]))
            change = '／'.join(f'{ref["spirit"][i]:{fmt}}→{alt["spirit"][i]:{fmt}}'
                              for i, fmt in ((1, '+.2%'), (3, '.2f'), (5, '.2%'), (4, '.2f')))
            attained = '、'.join(s[0] for s, ok in zip(SPIRIT, alt['passes'], strict=True) if ok) or '无'
            likeness_changes.append(f'{arm} {level} {change}，{ref["fit"]}/8→{alt["fit"]}/8（{attained}）')
    losing = sum(r['summary']['compound'] < 0 for r in groups.get(('F-a', 'L1'), ()))
    directions = []
    for arm, level in product(candidates, LEVELS):
        alt, ref = stats[arm, level], stats[BASE, level]
        changes = ['平均赢／盈亏比／赢家仓位' + '／'.join(
            '升' if alt['spirit'][i] > ref['spirit'][i] else '降' if alt['spirit'][i] < ref['spirit'][i] else '持平'
            for i in (1, 3, 5)),
            f'首半段 {ref["half"]:.2f}→{alt["half"]:.2f}',
            f'2025 段外贡献 {fmean(r["attribution"]["outside"] for r in groups[BASE, level]):+.2%}→'
            f'{fmean(r["attribution"]["outside"] for r in groups[arm, level]):+.2%}']
        directions.append(f'{arm} {level} ' + '，'.join(changes) + '。')
    body = [
        '# KF1 · K-pre 入场与赢家管理',
        '相对 QO1（v4 ' + bases + '），' + '，'.join(details) + '。',
        ('平均赢、盈亏比、赢家峰值仓位中位与持仓均值依次为 ' + '，'.join(likeness_changes) + '。'
         if likeness_changes else '候选止于预检，赢家结构未回放。'),
        (f'保留 QO1 底座，F-a 两档的收益和回撤均走弱，L1 有 {losing}/11 个种子两年亏损。'
         if 'F-a' in candidates else '保留 QO1 底座，候选止于预检。'),
        '## LK1 · 像不像他与神似标尺',
        table(['方案', '指标', 'Martin Luk／神似目标', 'L2.8', '相对差／达标', 'L1', '相对差／达标'],
              likeness_lines(groups, (BASE, *candidates))),
        '冻结 R-idx 名单含事后成分，合同将本轮配对判为选择期诊断。各主行是 11 种子均值。赢家仓位取每粒种子中已平盈利多头的收盘峰值仓位中位，再跨种子平均。'
        '单票硬线量主动部署仓位，LK1 峰值计入价格上涨后的持仓漂移。 ' + likeness.sources(),
        '## 双向门禁',
        table(['方案', '公开段首半段合法信号', '新增段', '失去的段', '判定'], gate_lines(gate)),
        f'冻结读了 {len(gate["proofs"])} 个 QO1 账户。账本筛查 {gate["seconds"]:.2f} 秒。'
        '下表以同一段在不同种子分别计数，F-a 的资金后信号与 QO1 相同，F-c 与 F-b 相同。',
        table(['档位', '年份', 'QO1 已挂触价段×种子', 'F-b／F-c 已挂触价段×种子', 'QO1 实际首开段×种子'],
              ([level, year, *(gate['funded'][level][k].get(year, 0) for k in (BASE, 'F-b', 'original_fills'))]
               for level, year in product(LEVELS, ea.YEARS))),
        table(['档位', '年份', '段外影响', '笔数', '5 日均值（样本）', '20 日均值（样本）', '保护后续持 20 日增量'],
              effect_lines(gate)),
        '段外按原入场日与公开段锚定至峰日判断。续持窗口从原次开退出日计，其他从触价日计。'
        '保护后增量以原次开退出价为分母，遇入场日 Low 则按开盘或保护价退出，两种卖出承担相同卖费。'
        'EP 新增只看固定账本上已预留并触价的订单。两档、两年被高开上限挡掉的原成交，5 日均值全部为正。'
        'F-b／F-c 同时失去 2025 年 ASTS 的首半段合法信号。 [逐段与分项](preflight.json)',
        '## 十一种子主行与合同配对',
        table(['方案', '档位', 'v4', '覆盖 24／25', '半段', '段内资金', '2024', '2025', '两年', '回撤',
               '两年亏损', '硬线全部通过', '前三笔占正利润', '2025 段内／段外'],
              ([arm, level, f'{m["v4"]:.2f}', '／'.join(f'{x:.2f}' for x in m['coverage']), f'{m["half"]:.2f}',
                f'{m["money_share"]:.2%}', *(f'{x:+.2%}' for x in m['annual']), f'{m["compound"]:+.2%}',
                f'{m["drawdown"]:.2%}', sum(r['summary']['compound'] < 0 for r in rows),
                sum(all(r['hard'].values()) for r in rows), f'{fmean(r["top3_share"] for r in rows):.2%}',
                '／'.join(f'{fmean(r["attribution"][k] for r in rows):+.2%}' for k in ('inside', 'outside'))]
               for (arm, level), rows in groups.items() for m in (stats[arm, level],))),
        table(['方案', '档位', *LABELS],
              ([arm, level, *(delta(rows, name) for name in METRICS)] for (arm, level), rows in pairs.items())),
        '配对值用合同核对的两侧原值相减，列均值 ± 样本标准误，括号为严格正差种子数。'
        '回撤正差代表回撤收窄，收益和占比差值用百分点。种子共享历史行情。'
        '冻结胜率项允许低胜率满分，纯多的 2025 多空项为零。'
        'F-a 在 L2.8 沿 E2E20 原版 C-uw 将 CLoc 门槛从 0.50 换到 0.60，同时限定水下才退出。'
        '本轮观察的是该退出规则与首日证实的组合效果。 [逐种子合同结果](comparisons.jsonl)',
        *directions,
        '## 成交日保护与撤掉 PF1 · 种子 0',
        table(['方案', '档位', '原文 PF1 v4', '成交日保护 v4', '成交日保护两年／回撤', '代码序 v4',
               '代码序两年／回撤'],
              ([arm, level, f'{groups[arm, level][0]["summary"]["v4"]:.2f}', f'{stress["v4"]:.2f}',
                f'{stress["compound"]:+.2%}／{stress["drawdown"]:.2%}', f'{code["v4"]:.2f}',
                f'{code["compound"]:+.2%}／{code["drawdown"]:.2%}']
               for arm, level in product((BASE, *candidates), LEVELS)
               for stress, code in [(extras[arm, level, 0, 'PF1', vr.STRESS]['summary'],
                                      extras[arm, level, 0, 'code', vr.MAIN]['summary'])])),
        'AUD7 的历史 K-pre 参考为 L2.8 43.59、两年 +138.20%、回撤 −61.77%，'
        'L1 34.81、两年 +30.78%、回撤 −49.52%。E2E19 历史 K-pre 代码序 L2.8 为 27.73、L1 为 27.58。'
        '上表参考行以 QO1 的前夜资金截单重新回放。保护口径假设当日日低触及风险锚即可止损，'
        '盘中触发先后不可由日 K 确认。 [AUD7](../aud7/AUDIT_CN.md) · [E2E19](../e2e19/REPORT_CN.md)',
        '## 入场日单笔尾部亏损',
        table(['方案和档位', '观测值', '笔数', 'P95', 'P99', '最差'],
              ([key, {'close': '收盘损失', 'low': '全日 Low 暴露'}[name], f'{values["n"]:,}',
                *(f'{values[k]:.2%}' for k in ('p95', 'p99', 'max'))]
               for key, rows in tails.items() for name, values in rows.items())),
        '每笔以首开成交价为基准计入买卖费，盈利记为零亏损。盘中成交前可能已出现全日 Low，'
        '该列反映完整日 K 的风险暴露。 [分位原值](tails.json)',
        '## 规则出处',
        table(['环节', '原话或账本', '实现'], [
            ['弱收盘退出', '失败仓尽早退出，E2E20 弱收盘账本', '沿 E2E20 C-uw 的 0.60 与收盘低于成本条件'],
            ['证实加仓', '试仓后加大赢家', '原 +1R 和 EMA9 证实，首日晚生效，次开执行并用首日 Low 保护'],
            ['高开上限', '不追扩展，E2E19 的新增触价', '前高加 1 ADR，越限撤销该笔'],
            ['EP', '跳空靠近前高并看开盘区间', '沿原 1.5 ATR14、1.5 倍量及 CLoc，完整日 K 确认后次开'],
            ['前夜资金', 'QO1 资金队列', '原 R-idx、PF1、前夜资金与上限，EP 与 A 共用资金前缀'],
        ]),
        '[预登记](PREREG_CN.md) · [自审](SELF_REVIEW_CN.md) · [运行封存](manifest.json) · '
        '[QO1](../qo1/REPORT_CN.md) · [E2E20](../e2e20/REPORT_CN.md) · [VR1](../vr1/REPORT_CN.md)',
    ]
    return '\n\n'.join(body) + '\n'


def review(seal, gate, sample, verified, accounts):
    audits = Counter()
    for row in accounts.values():
        if row['path'] == vr.MAIN and row['sort'] == 'PF1':
            audits.update(row['kf1_audit'])
    lines = [
        '# KF1 · 自审与五笔逐日记录',
        table(['决策', '最晚可用输入', '核对'], [
            ['前夜 A／EP 与排序', 'd−1 完整日 K', '仅 A 的盘中触发检查当日 High。EP 取上一完成日的量价与 CLoc'],
            ['资金、挂单与上限', 'd−1 权益、敞口、前高、ADR', '固定账本逐日对上 QO1。每日保留有资金的队列前缀，越限不补单'],
            ['弱收盘与证实', 'd 收盘、EMA9、T-D', 'C-uw 仅水下退出。首日达到 +1R、站上 EMA9 且未触发限制才进入次开加仓'],
            ['保护与加仓执行', '首开日 Low 已完成，次日 Open', '证实的保护价、执行价与开仓／加仓名义额逐笔验证'],
            ['公开段及 5／20 日收益', '回放后的诊断', '段日期与前向行情只用于预检归因、覆盖和评分'],
        ]),
        f'QO1 两档种子 0 主行逐笔与逐日净值摘要完全相同，另核验 {verified} 个输出账户的账本摘要及 '
        f'{len(gate["proofs"])} 个已封存账户。候选主行 {audits["trades"]:,} 笔首开，'
        f'其中 EP {audits["B"]:,} 笔、首日收盘证实且次开实加 {audits["entry_proof_add"]:,} 笔。'
        '逐笔检查触价、开盘上限、成交区间、保护价、现金核对和活动仓位上限。'
        '成交时仍沿原开盘盯市、分数股与日 K 成交假设。组内先后只按前夜队列回放。',
        '回放区间 2024-01-02 至 2025-12-31，2023 仅暖机。选择期守卫阻止完整期行情、台账和留出输入。'
        'QQQ、IWM、SPY 以无预读方式停在选择期末，哈希只覆盖所选前缀行的解析值。'
        '未读取 2026 行情或交易台账，未整文件哈希含 2026 行情的来源。'
        f'正式筛查 {gate["seconds"]:.2f} 秒，整轮回放 {seal["seconds"]:.2f} 秒，'
        f'峰值 RSS {seal["peak_rss_mib"]:.1f} MiB。配额 CPU 1／80%，单进程，内存硬限 850 MiB，无交换。'
        ' [封存与读取偏移](manifest.json)',
        f'以下为 {sample["variant"]} {sample["leverage"]} 种子 {sample["seed"]} 的含费账户贡献前五笔已平交易。'
        '开盘与盘中次序沿日 K 口径，收盘仓位按同日账户权益。动作栏列了首仓、证实、加仓及退出执行日。',
    ]
    for item in sample['trades']:
        t = item['trade']
        lines.extend([
            f'## {t["code"]} · {t["entry"]} 至 {t["exit"]}',
            f'账户贡献 {t["pnl"]:+.2%}，投入回报 {t["ret_invested"]:+.2%}，退出 `{t["why"]}`。',
            table(['日期', 'O', 'H', 'L', 'C', 'EMA9', 'EMA21', 'CLoc', '收盘仓位', '动作'], item['days']),
        ])
    lines.extend(verification())
    return '\n\n'.join(lines) + '\n'


def verification():
    suites = [('定向', 'focused'), ('custody', 'custody'), ('watch', 'watch'), ('watch 扩展', 'watch-all'),
              ('martin_luk', 'martin-luk'), ('trader_replication', 'trader-replication')]
    rows = []
    for label, name in suites:
        file = f'test-{name}.log'
        if not (OUT/file).exists():
            return []
        lines = (OUT/file).read_text(encoding='utf-8').splitlines()
        results = [line for line in lines if line == 'OK' or line.startswith('OK (') or line.endswith(' passed')]
        if not results:
            return []
        counts = [line.split()[1] for line in lines if line.startswith('Ran ')]
        counts.extend(line.split()[0] for line in results if line.endswith(' passed'))
        rows.append([label, ' + '.join(counts), ' / '.join(results), f'[日志]({file})'])
    return ['## 守卫下的验证', table(['测试', '用例数', '结果', '证据'], rows),
            '测试启用选择期守卫。需子进程或多线程、依赖完整期或缺失历史产物的用例按原守卫跳过。']


def main():
    seal = ea.reading(OUT/'manifest.json')
    assert tuple(seal['period']) == PERIOD
    assert all(ea.Q.sha(OUT/name) == h for name, h in seal['outputs'].items())
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    refs, _ = archive(ea.reading(qo.OUT/'manifest.json'))
    gate = ea.reading(OUT/'preflight.json')
    assert gate['chosen'] == seal['chosen']
    candidates = seal['chosen']
    accounts = {identity(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    expected = {(arm, level, seed, 'PF1', vr.MAIN) for arm, level, seed in product(candidates, LEVELS, SEEDS)}
    expected.update((arm, level, 0, sort, path) for arm, level, (sort, path) in product(
        (BASE, *candidates), LEVELS, [('PF1', vr.STRESS), ('code', vr.MAIN)]))
    assert accounts.keys() == expected
    checked = set()
    for ledger in ea.read_rows(OUT/LEDGERS):
        key = identity(ledger)
        assert key not in checked
        row = accounts[key]
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
        curve = ledger['curve']
        assert (curve['days'][0], curve['days'][-1]) == PERIOD
        assert abs(curve['equity'][-1] - 1 - row['summary']['compound']) < 1e-10
        checked.add(key)
    assert checked == expected
    groups = {(arm, level): [refs[level, seed] if arm == BASE else accounts[arm, level, seed, 'PF1', vr.MAIN]
                              for seed in SEEDS] for arm, level in product((BASE, *candidates), LEVELS)}
    pairs = defaultdict(list)
    for item in ea.read_rows(OUT/PAIRS):
        key = identity(item)
        assert item == compare(accounts[key], refs[key[1:3]])
        pairs[key[:2]].append(item)
    assert set(pairs) == set(product(candidates, LEVELS))
    assert all(sorted(p['seed'] for p in rows) == list(SEEDS) for rows in pairs.values())
    files = {'REPORT_CN.md': report(groups, candidates, pairs, accounts, gate, ea.reading(OUT/'tails.json')),
             'SELF_REVIEW_CN.md': review(seal, gate, ea.reading(OUT/'top_trades.json'), len(checked), accounts)}
    for name, content in files.items():
        (OUT/name).write_text(content, encoding='utf-8')
    print(f'{len(checked)} replayed ledgers and {sum(map(len, pairs.values()))} contract pairs verified.')


if __name__ == '__main__':
    main()
