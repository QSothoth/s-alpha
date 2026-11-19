"""Render AD1 results from the verified account records."""
from collections import Counter
from math import sqrt
from statistics import fmean, stdev

from studies.martin_luk.flow.rounds.CY1 import report as cy1_report
from studies.trader_replication.contract import Manifest, compare

from .run import ARMS, BASE, LEVELS, OUT, POOLED, Q, SEEDS, YEARS, cy1, ex1, kn1

TOTAL = 'cross-stitched'
PRIMARY = (POOLED, 'L0', 'N1')
REFERENCE = (TOTAL, *YEARS)
VIEWS = (*PRIMARY, *REFERENCE)
LABELS = {POOLED: '全池合并拟合', TOTAL: '跨年两年拼接', '2024': '2025→2024', '2025': '2024→2025',
          'L0': 'L0（不可比）', 'N1': 'N1（不可比）'}
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')
table = cy1_report.table


def percent(value, signed=False):
    return '—' if value is None else format(value, '+.2%' if signed else '.2%')


def score(value):
    return '—' if value is None else f'{value:.2f}'


def index(r):
    return r['year'], r['leverage'], r['arm'], r['seed']


def comparison(a, b):
    assert (a['year'], a['leverage'], a['seed'], a['mask_sha256']) == (
        b['year'], b['leverage'], b['seed'], b['mask_sha256'])
    result = compare((Manifest.from_dict(a['manifest']), a),
                     (Manifest.from_dict(b['manifest']), b), lambda row: row['summary']['v4'])
    assert (result['delta'] is not None) == (a['year'] in (POOLED, '2025'))
    return result


def aggregate(rows):
    a = cy1_report.aggregate(rows)
    adds = sum((Counter(r['adds']) for r in rows), Counter())
    eligible = adds['cleared'] + adds['survived']
    a.update(weight10=fmean(len(r['weights']) for r in rows), adds=dict(adds),
             quick_exit=adds['cleared'] / eligible if eligible else None,
             max_entry=max(r['entry_cap'] for r in rows), max_add=max(r['add_cap'] for r in rows),
             max_close_weight=max(r['summary']['max_close_weight'] for r in rows))
    return a


def read_accounts():
    seal = ex1.read(OUT / 'run_manifest.json')
    assert Q.digest(seal['pins']) == seal['fingerprint']
    for key in ('sources', 'inputs'):
        assert all(Q.sha(name) == digest for name, digest in seal['pins'][key].items())
    for key, file in (('accounts', 'accounts.jsonl'), ('ledgers', 'ledgers.jsonl.gz')):
        assert seal[key] == Q.sha(OUT / file)
    accounts = {}
    for row in kn1.jsonl(OUT / 'accounts.jsonl'):
        k = index(row)
        assert k not in accounts and row['manifest']['code'] == seal['fingerprint']
        assert row['mask_sha256'] == seal['pins']['masks'][str(row['seed'])]
        assert row['entry_cap'] <= .015 + 1e-10 and row['add_cap'] <= .30 + 1e-10
        accounts[k] = row
    expected = {(view, lev, arm, seed) for view in (POOLED, *YEARS) for lev in LEVELS for arm in ARMS for seed in SEEDS}
    expected |= {(view, lev, arm, 0) for view in ('L0', 'N1') for lev in LEVELS for arm in ARMS}
    assert accounts.keys() == expected and len(accounts) == seal['count']
    return accounts, seal


def collect(accounts):
    for lev in LEVELS:
        for arm in ARMS:
            for seed in SEEDS:
                early, late = (accounts[y, lev, arm, seed] for y in YEARS)
                stitched = cy1_report.stitch(early, late)
                stitched['summary']['max_close_weight'] = max(
                    r['summary']['max_close_weight'] for r in (early, late))
                stitched.update(year=TOTAL, weights=sorted(set(early['weights']) | set(late['weights'])),
                                adds=dict(Counter(early['adds']) + Counter(late['adds'])),
                                entry_cap=max(early['entry_cap'], late['entry_cap']),
                                add_cap=max(early['add_cap'], late['add_cap']))
                accounts[index(stitched)] = stitched

    groups, pairs = {}, {}
    for view in VIEWS:
        seeds = SEEDS if view not in ('L0', 'N1') else (0,)
        for lev in LEVELS:
            for arm in ARMS:
                rows = [accounts[view, lev, arm, seed] for seed in seeds]
                groups[view, lev, arm] = aggregate(rows)
                if arm == BASE:
                    continue
                comparisons = [comparison(row, accounts[view, lev, BASE, row['seed']]) for row in rows]
                paired = pairs[view, lev, arm] = dict(by_seed=dict(zip(seeds, comparisons, strict=True)))
                diffs = [r['delta'] for r in comparisons]
                if view in (POOLED, '2025'):
                    paired.update(mean=fmean(diffs), se=stdev(diffs) / sqrt(len(diffs)),
                                  positive=sum(d > 0 for d in diffs))
    return groups, pairs


def hard_line(g):
    return (g['peak'] <= 15 and g['max_daily'] <= 6 and max(g['max_entry'], g['max_add']) <= .30 + 1e-10
            and all(not (a['win_breaches'] or a['entry_breaches']) for a in g['annual'].values())
            and not g['loss_seeds'])


def outcome(groups, pairs, arm):
    if any(groups[POOLED, lev, arm]['loss_seeds'] for lev in LEVELS):
        return '有亏损种子，不可用'
    for lev in LEVELS:
        g, base, pair = groups[POOLED, lev, arm], groups[POOLED, lev, BASE], pairs[POOLED, lev, arm]
        if not hard_line(g) or g['drawdown'] < base['drawdown'] or pair['mean'] < 3 or pair['mean'] <= 2 * pair['se']:
            return '保留 G1'
    return '保留为研究候选'


def name(view, arm):
    return 'T15n' if view in ('L0', 'N1') and arm == BASE else arm


def render(accounts, seal, groups, pairs, prefs):
    decisions = {arm: outcome(groups, pairs, arm) for arm in ARMS[1:]}
    conclusion = ('三种快加仓均未达到预登记条件，保留 G1。' if '保留为研究候选' not in decisions.values()
                  else '达到预登记条件的研究候选为 ' + '、'.join(
                      arm for arm, v in decisions.items() if v == '保留为研究候选') + '。')
    baseline = '／'.join(score(groups[POOLED, lev, BASE]['v4']) for lev in LEVELS)
    delta = '，'.join(f"{arm} {pairs[POOLED, 'L2.8', arm]['mean']:+.2f}／"
                     f"{pairs[POOLED, 'L1', arm]['mean']:+.2f}" for arm in ARMS[1:])
    returns = '，'.join(f"{arm} {groups[POOLED, 'L2.8', arm]['compound']:+.1%}／"
                       f"{groups[POOLED, 'L1', arm]['compound']:+.1%}" for arm in ARMS)
    lines = [
        '# AD1 · 按偏好概率选择快加仓', '',
        conclusion,
        f"合并拟合全池 G1 的 v4 为 {baseline}，L2.8／L1 的配对分差依次为 {delta}。",
        f"两档全池两年平均收益为 {returns}。", '',
        '## 底座与概率', '',
        '主读数按 11 月 19 日更正，以 PF1 合并拟合的 LOG+ 概率和 KN1 K10 为准。'
        'G1 在 DK2-a ∪ K10 的供单上保留 KN4 挡格（两份名单都有 × 前夜个股中性 × 前夜大盘多头）。'
        '所有取值沿 T15n 的 1.5% 试仓、无试仓风险池、X3 离场和费用。'
        '首个盈利收盘检查前夜概率或 K10，放行则次开仅一次尝试加至 30%，仍受 1% 含费风险和毛敞口约束。'
        '缺值或未放行的试仓继续走 A1。 [预登记](PREREG_CN.md) · [KN4](/root/replication-jobs/kn4/REPORT_CN.md)', '',
        '主跑的 P50／P20 阈值取合并期所有可评分股日，跨年参考各用训练年。'
        '概率和名单已逐日重现归档 K10／K20 成员与分数。合并拟合的正例和秩使用整个选择段，分数只说明样本内拟合。'
        '收盘成交沿冻结历史的收盘前近似。单票 30% 按成交后的主动投入核查，收盘权重随价格和权益漂移。', '',
    ]
    def probability_rows():
        for view in (POOLED, *YEARS):
            f = prefs['folds'][view]
            total = f['evaluated']['eligible']
            for arm in ARMS[1:]:
                yield (LABELS[view], arm, f"{f['train_rows']:,}", f"{f['probabilities'][arm]:.6%}",
                       f"{f['evaluated'][arm]:,}/{total:,}", percent(f['evaluated'][arm] / total))
    lines += table(('拟合口径', '取值', '训练股日', '概率切点', '放行／有分股日', '放行比例'), probability_rows())
    lines += ['', '### KN4 L1 被拦的六笔段内入场', '',
              '用 G1 实际拦截股日与同种子 U1 原成交交叉核对。盈亏是该笔 U1 原账净贡献，按两年期初权益计。', '']
    lines += table(('种子', '股票', '入场日', 'U1 整笔净贡献'),
                   ((e['seed'], e['code'], e['day'], percent(e['pnl'], True)) for e in seal['blocked_l1']))
    lines += ['', '## 合并拟合主读数', '',
              '主跑两年连续记账，11 个种子配对同一冻结日 K 和股日掩码。'
              'L0 喂票名和日期，N1 只给事后票名，两者各档都仅种子 0，诊断底座按 KN2 的 T15n 供单。'
              '半段与达 10% 均以 28 段为分母。段内资金是公开段内多头收盘权重日占比。', '']

    def account_rows(views):
        for view in views:
            for lev in LEVELS:
                for arm in ARMS:
                    g = groups[view, lev, arm]
                    n = 1 if view in ('L0', 'N1') else len(SEEDS)
                    seed0 = accounts[POOLED, lev, arm, 0]['summary']['v4']
                    yield (LABELS[view], lev, name(view, arm), score(g['v4']),
                           score(seed0) if view in PRIMARY else '—',
                           percent(g['compound'], True), percent(g['drawdown']),
                           f"{len(g['loss_seeds'])}/{n}", percent(g['money_share']), score(g['half']),
                           score(g['weight10']), percent(g['quick_exit']))
    account_header = ('口径', '杠杆', '取值', 'v4', '主跑全池种子 0 v4', '区间收益', '最大回撤', '亏损种子',
                      '段内资金', '半段', '达 10% 段', '快加后五日清出')
    lines += table(account_header, account_rows(PRIMARY))

    def paired_rows(views):
        for view in views:
            for lev in LEVELS:
                for arm in ARMS[1:]:
                    p = pairs[view, lev, arm]
                    g, base = (groups[view, lev, v] for v in (arm, BASE))
                    reading = '诊断原值'
                    if 'mean' in p:
                        noise = '（噪声内）' if abs(p['mean']) < 3 else ''
                        reading = f"{p['mean']:+.2f} ± {p['se']:.2f}{noise}，{p['positive']}/11 正差"
                    yield (LABELS[view], lev, arm, score(g['v4']), score(base['v4']), reading)
    paired_header = ('口径', '杠杆', '候选', '候选 v4', '底座 v4', '配对')
    lines += ['', '所有分数对照经 `contract.compare`。标准误衡量同一历史区间内的股日扰动。']
    lines += ['', *table(paired_header, paired_rows(PRIMARY)), '']
    lines += [f"- **{arm}** {decision}。" for arm, decision in decisions.items()]
    base, p20, listed = (groups[POOLED, 'L2.8', arm] for arm in (BASE, 'A-p20', 'A-list'))
    lines += ['', f"L2.8 的 A-p20 平均半段数为 {p20['half']:.2f}，G1 为 {base['half']:.2f}。"
              f"同期段内多头收益由 {percent(base['inside'], True)} 降至 {percent(p20['inside'], True)}，"
              f"段外多头由 {percent(base['outside'], True)} 降至 {percent(p20['outside'], True)}。"
              f"A-list 的段内资金占比为 {percent(listed['money_share'])}，G1 为 {percent(base['money_share'])}。"
              '这三个条件下，快加仓增加了部分早期仓位，账户落在公开主升段上的资金和收益仍然减少。']

    lines += ['', '## 硬线与快加仓', '',
              '硬线取全部种子和年度的最差值。五日清出分为实际快加后 0–5 个交易日内全平、存活及观察不足。'
              '比率分母为已知五日结果的实际快加，期末估值不算全平。', '']
    def hard_rows(views):
        for view in views:
            for lev in LEVELS:
                for arm in ARMS:
                    g = groups[view, lev, arm]
                    adds = Counter(g['adds'])
                    years = g['annual'].values()
                    yield (LABELS[view], lev, name(view, arm), adds['allowed'], adds['filled'],
                           adds['filled_in_segment'], adds['at_30'], adds['a1_fills'],
                           f"{adds['cleared']}/{adds['cleared'] + adds['survived']}" if adds['filled'] else '—',
                           adds['censored'], percent(max(y['max_win'] for y in years)),
                           min(y['min_entries'] for y in years), g['peak'], g['max_daily'],
                           percent(max(g['max_entry'], g['max_add'])), percent(g['max_close_weight'] or None),
                           ', '.join(map(str, g['loss_seeds'])) or '—', '守住' if hard_line(g) else '有越线')
    hard_header = ('口径', '杠杆', '取值', '快加获准', '快加成交', '段内快加', '快加到 30%', 'A1 成交',
                   '五日全平／有结果', '观察不足', '最高年胜率', '最低年笔数', '同持峰值', '日首开峰值',
                   '主动单票最高', '收盘单票最高', '亏损种子', '硬线')
    lines += table(hard_header, hard_rows(PRIMARY))
    lines += ['', '## 年度 v4 分项', '',
              '2024 的公开多空样本量低于计分门槛。冻结胜率分在实际胜率 ≤30% 时为 100。'
              '前三赢家占比按入场年和当年正交易利润计算。', '']
    def annual_rows(views):
        for view in views:
            for lev in LEVELS:
                for arm in ARMS:
                    for y, a in groups[view, lev, arm]['annual'].items():
                        yield (LABELS[view], lev, name(view, arm), y, score(a['v4']),
                               *(score(a['parts'].get(k)) for k in PARTS), percent(a['return_'], True),
                               percent(a['win']), score(a['entries']), percent(a['top3']))
    annual_header = ('口径', '杠杆', '取值', '年份', '年度 v4', '收益分', '覆盖分', '盈亏比分',
                     '胜率分', '多空分', '年收益', '实际胜率', '首开', '前三赢家')
    lines += table(annual_header, annual_rows(PRIMARY))
    lines += ['', '## 段内外多头与时点', '',
              '损益按实际持有日归属，含成交费用，以两年期初权益为分母。'
              '及时首开指成交价仍剩至少半段对数涨幅。A1 和 P2 都在已成交试仓上操作，资金路径会改变后续的成交。', '']
    lines += table(('口径', '杠杆', '取值', '段内多头', '段外多头', '及时首开段', '及时首开且达 10%'),
                   ((LABELS[v], lev, name(v, arm), percent(g['inside'], True), percent(g['outside'], True),
                     score(g['timely']), score(g['timely_weight']))
                    for (v, lev, arm), g in groups.items() if v in PRIMARY))
    lines += ['', '## CY1 跨年参考', '',
              '参考沿同一个 KN4 挡格和 DK2-a 区间，概率与 K10 换成 CY1 的训练年拟合。'
              '两折均逐年空仓重启，同种子复合净值，回撤使用连续高水位。'
              '半段计 27 个年内完成段，达 10% 按 28 段取并集。'
              '反向折及拼接列契约原值，前向折给配对差。跨年结果只用于观察对偏好拟合口径的敏感度。'
              ' [CY1](/root/replication-jobs/cy1/REPORT_CN.md)', '']
    lines += table(account_header, account_rows(REFERENCE))
    lines += ['', *table(paired_header, paired_rows(REFERENCE)), '',
              *table(annual_header, annual_rows((TOTAL,))), '',
              *table(hard_header, hard_rows((TOTAL,)))]

    lines += ['', '## 主跑全池逐种子', '']
    lines += table(('杠杆', '种子', '取值', 'v4', '配对差', '两年收益', '最大回撤'),
                   ((lev, seed, arm, score(r['summary']['v4']),
                     '—' if arm == BASE else f"{pairs[POOLED, lev, arm]['by_seed'][seed]['delta']:+.2f}",
                     percent(r['summary']['compound'], True), percent(r['summary']['drawdown']))
                    for (v, lev, arm, seed), r in accounts.items() if v == POOLED))
    lines += ['', '## 复算与核验', '',
              f"逐户核验 {seal['count']} 个账户。{seal['baseline_parity']} 个底座账本、评分及掩码与 KN4／KN2 归档一致。"
              f"现金及净值对账最大误差 {max(g['cash_error'] for g in groups.values()):.2e}。"
              f"回放峰值 RSS 为 {seal['rss_mib']:.1f} MiB。"
              '运行使用 CPU1、80% 外层配额、850 MiB 内存硬上限以及单线程数值库。'
              '日 K 截至 2025 年末，冻结全池为 3,433 只，可能缺少选择期内退市股票。', '',
              '在仓库根目录用项目 .venv 依次运行 AD1 的 `prepare recover`、`run`、`report`、`self_review`。'
              '使用已有的 `ad1/work` 特征，缺失时先执行 `prepare build`。复算前另存现有同名产物。'
              '环境设 `RFLOW_SELECTION_ONLY=1`、`PYTHONUTF8=1`、`OPENBLAS_NUM_THREADS=1`、'
              '`OMP_NUM_THREADS=1` 和 `MKL_NUM_THREADS=1`。', '',
              '[十次快加仓逐日账](SELF_REVIEW_CN.md) · '
              '[核验和比较凭据](/root/replication-jobs/ad1/results.json) · '
              '[逐账户原值](/root/replication-jobs/ad1/accounts.jsonl) · '
              '[回放账本](/root/replication-jobs/ad1/ledgers.jsonl.gz) · '
              '[概率阈值与摘要](/root/replication-jobs/ad1/probabilities.json) · '
              '[测试状态](/root/replication-jobs/ad1/test-status.log)', '']
    return '\n'.join(lines), decisions


def main():
    accounts, seal = read_accounts()
    groups, pairs = collect(accounts)
    prefs = ex1.read(OUT / 'probabilities.json')
    report, decisions = render(accounts, seal, groups, pairs, prefs)
    with (OUT / 'results.json').open('x') as out:
        cy1.write_row(out, dict(groups={'/'.join(k): v for k, v in groups.items()},
                                comparisons={'/'.join(k): v for k, v in pairs.items()},
                                decisions=decisions, fold_probabilities=prefs, run=seal))
    (OUT / 'REPORT_CN.md').write_text(report, encoding='utf-8')


if __name__ == '__main__':
    main()
