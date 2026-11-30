"""Verify replay artifacts and render the KN4 decision report."""
from collections import Counter, defaultdict
import json
from statistics import fmean

from studies.martin_luk.flow.rounds.KN3.report import aggregate, pair_summary, pp, show, table, VIEWS
from studies.trader_replication.contract import Manifest, compare

from .diagnose import ARMS, OUT, Q, ROOT, ex1, key, kn1, kn3
from .groups import tagged, tally
from .run import CANDIDATE

SOURCE = {'both': '两边都有', 'dk2_only': '仅 DK2-a', 'preference_only': '仅偏好'}
STAGE = {'0': '空头', '1': '中性', '2': '多头', 'missing': '缺失'}
DIMENSIONS = {'source': '名单来源', 'stock': '个股阶段', 'market': '大盘阶段', 'ema50_atr': '距 50EMA／ATR',
              'range20_position': '近 20 日区间位置', 'setup': '入场类型', 'reason': '退出原因', 'entry_year': '首开年'}


def cohort_label(cell):
    source, stock, market = cell.split('/')
    return ' × '.join((SOURCE[source], STAGE[stock], STAGE[market]))


def selected(entry, rule):
    return (entry['source'], entry['stock'], entry['market']) == (
        rule['source'], str(rule['stock']), str(rule['market']))


def blocking(entries, blocked, rule):
    static, intersect = Counter(), Counter()
    for entry in entries:
        if selected(entry, rule):
            values = tally(entry)
            static.update(values)
            if (entry['entry'], entry['code']) in blocked:
                intersect.update(values)
        else:
            assert (entry['entry'], entry['code']) not in blocked
    return static, intersect


def comparison(candidate, historical):
    paired = kn3.comparison(candidate, historical)
    records = [(Manifest.from_dict(row['manifest']), row) for row in (candidate, historical)]
    paired['half'] = compare(*records, lambda row: row['summary']['half'])
    paired['outside'] = compare(*records, lambda row: row['measures']['attribution']['long_outside'])
    return paired


def collect_fold(fold, rule, diagnosis):
    seal = ex1.read(OUT / f'manifest-{fold}.json')
    assert all(Q.sha(p) == digest for k in ('inputs', 'sources') for p, digest in seal[k].items())
    assert Q.digest(dict(inputs=seal['inputs'], sources=seal['sources'])) == seal['fingerprint']
    path = OUT / f'entries-{fold}.csv'
    assert Q.sha(path) == diagnosis['entries_sha256']
    candidates = {key(row): row for row in kn1.jsonl(OUT / f'accounts-{fold}.jsonl')}
    history = {key(row): row for row in kn1.jsonl(kn3.OUT / f'accounts-{fold}.jsonl') if row['arm'] in ARMS}
    segments = defaultdict(list)
    for segment in ex1.read(OUT.parent / 'orc1/results.json')['prices']:
        segments[segment['code']].append((segment['start'], segment['peak']))
    originals = defaultdict(list)
    for entry in tagged(path):
        if entry['arm'] == 'U1':
            assert entry['in_segment'] == any(
                lo <= entry['entry'] <= hi for lo, hi in segments[entry['code']])
            originals[entry['leverage'], entry['seed']].append(entry)
    seen = set()
    for ledger in kn1.jsonl(OUT / f'ledgers-{fold}.jsonl.gz', compressed=True):
        item = key(ledger)
        assert item not in seen
        seen.add(item)
        row = candidates[item]
        assert row['manifest']['code'] == seal['fingerprint']
        assert row['mask_sha256'] == seal['masks'][str(row['seed'])]
        assert row['manifest']['period'] == seal['period']
        assert Q.digest([ledger['trades'], ledger['curve']]) == ledger['sha256'] == row['ledger_sha256']
        assert kn3.dn.period_results(ledger['curve']) == row['periods']
        assert Q.digest(ledger['blocked']) == row['blocked_sha256']
        blocked = {(x['day'], x['code']) for x in ledger['blocked']}
        assert len(ledger['blocked']) == row['blocked_intents']
        assert all(x['cutoff'] < x['day'] for x in ledger['blocked'])
        assert not blocked.intersection((t['entry'], t['code']) for t in ledger['trades'] if t['side'] > 0)
        original = originals[item[1:]]
        static, actual = blocking(original, blocked, rule)
        row['blocking'] = dict(static=dict(static), actual=dict(actual), unique_intents=len(blocked))
        old_keys = {(e['entry'], e['code']) for e in original}
        new_keys = {(t['entry'], t['code']) for t in ledger['trades'] if t['side'] > 0}
        added = new_keys - old_keys
        new_inside = sum(any(lo <= day <= hi for lo, hi in segments[code]) for day, code in added)
        row['path_counts'] = dict(same=len(old_keys & new_keys),
                                  lost_other=len(old_keys - new_keys - blocked),
                                  new_inside=new_inside, new_outside=len(added) - new_inside)
    assert seen == candidates.keys() and len(seen) == seal['count'] == 22
    comparisons, groups = {}, {}
    for lev in kn1.LEVELS:
        for arm in (*ARMS, CANDIDATE):
            records = candidates if arm == CANDIDATE else history
            rows = [records[arm, lev, s] for s in kn3.dn.SEEDS]
            groups[f'{lev}/{arm}'] = aggregate(rows)
        rows = [candidates[CANDIDATE, lev, s] for s in kn3.dn.SEEDS]
        result = groups[f'{lev}/{CANDIDATE}']
        measures = [row['measures'] for row in rows]
        for name in ('timely', 'timely_weight', 'timely_sizing'):
            result[name] = fmean(m[name] for m in measures)
        result['cash_error'] = max(m['cash_error'] for m in measures)
        result['attribution'] = {name: fmean(m['attribution'][name] for m in measures)
                                 for name in ('long_in_segment', 'long_outside')}
        result['concentration'] = {year: fmean(m['concentration'][year] for m in measures)
                                   for year in result['annual']}
        result['blocking'] = {}
        for block in ('static', 'actual'):
            totals = Counter()
            for row in rows:
                totals.update(row['blocking'][block])
            result['blocking'][block] = {k: v / len(rows) for k, v in totals.items()}
            result['blocking'][block + '_counts'] = {k: totals[k] for k in ('inside_n', 'outside_n')}
        result['blocking']['intents'] = fmean(r['blocked_intents'] for r in rows)
        result['blocking']['unique_intents'] = fmean(r['blocking']['unique_intents'] for r in rows)
        result['path_counts'] = {k: fmean(r['path_counts'][k] for r in rows) for k in rows[0]['path_counts']}
        for arm in ARMS:
            pairs = [comparison(row, history[arm, lev, row['seed']]) for row in rows]
            assert all(all(pair[k] == item for k, item in row['pairs'][arm].items())
                       for row, pair in zip(rows, pairs, strict=True))
            comparisons[f'{lev}/{arm}'] = pair_summary(pairs)
    return dict(groups=groups, comparisons=comparisons, seal=seal)


def diagnosis_report(diagnosis, cell):
    pooled = diagnosis['pooled']['groups']
    lines = ['## 现有台账归因', '',
             '金额以各账户期初权益为分母，下表为 11 个种子等权。'
             '段内入场以该票首笔成交落在任一公开段首至峰日为准。'
             '段外持有损益用实际成交、费用和逐日盯市分解，期末保留收盘估值。'
             '整笔净盈亏沿账本口径，包含期末模拟退出费。'
             'T15n 的“两边都有”表示该笔恰好也在 K10 名单内。', '']
    rows = []
    for group, items in pooled.items():
        t = items['total']['all']
        rows.append((group, f"{t['inside_n']:.2f}/{t['outside_n']:.2f}",
                     pp(t['outside_mark']), pp(t['outside_mark_from_inside_entry']),
                     pp(t['outside_mark_from_outside_entry']), pp(t['pnl_from_outside_entry'])))
    lines += table(('杠杆／方案', '段内／段外入场', '段外持有净额', '来自段内入场',
                    '来自段外入场', '段外入场整笔盈亏'), rows)
    lines += ['', '### 名单来源 × 个股阶段 × 大盘阶段', '',
              'U1 L2.8 列按持有日计亏损最大的五格。方差来自同一段市场历史中的 11 组供单掩码。', '']
    items = pooled['L2.8/U1']['cell']
    worst = sorted(items, key=lambda k: items[k]['outside_mark'])[:5]
    rows = []
    for k in worst:
        t = items[k]
        rows.append((cohort_label(k), f"{t['inside_n']:.2f}/{t['outside_n']:.2f}",
                     f"{t['inside_share']:.2%}", pp(t['outside_mark']),
                     pp(t['pnl_from_outside_entry']), pp(t['pnl']), f"{t['negative_seeds']}/11"))
    lines += table(('格', '段内／段外入场', '段内入场占比', '段外持有', '段外入场整笔',
                    '全部整笔', '段外净负种子'), rows)
    lines += ['', '预登记将第一格整笔盈亏误记为 +15.74pp，逐笔复算值为 +15.67pp。']
    split = defaultdict(Counter)
    target = dict(zip(('source', 'stock', 'market'), cell.split('/'), strict=True))
    for entry in tagged(OUT / 'entries-pooled.csv'):
        if entry['leverage'] == 'L2.8' and entry['arm'] == 'U1' and all(entry[k] == v for k, v in target.items()):
            for tag, value in (('首开年', entry['entry'][:4]), ('入场类型', entry['setup']), ('退出原因', entry['reason'])):
                split[tag, value].update(n=1, pnl=entry['outside'])
    lines += ['', '### 目标格的亏损构成（合并 L2.8 U1）', '']
    lines += table(('维度', '取值', '11 种子总笔数', '段外持有均值'),
                   ((tag, value, r['n'], pp(r['pnl'] / 11)) for (tag, value), r in sorted(split.items())))
    rows = []
    for fold in kn3.FOLDS:
        for lev in kn1.LEVELS:
            for arm in ARMS:
                t = diagnosis[fold]['groups'][f'{lev}/{arm}']['cell'][cell]
                rows.append((VIEWS[fold], lev, arm, f"{t['inside_n']:.2f}/{t['outside_n']:.2f}",
                             f"{t['inside_share']:.2%}", pp(t['pnl_from_inside_entry']),
                             pp(t['pnl_from_outside_entry']), pp(t['outside_mark']), f"{t['negative_seeds']}/11"))
    lines += ['', '### 预登记格在两档与跨年名单上的原账', '']
    lines += table(('名单', '杠杆', '方案', '段内／段外入场', '段内入场占比', '段内入场整笔',
                    '段外入场整笔', '段外持有', '段外净负种子'), rows)
    lines += ['', '### 单因素拆分', '',
              '个股和大盘阶段取入场前一交易日。距离为收盘减 EMA50，除以 Wilder ATR14。'
              '20 日位置为前夜收盘在含前夜的 20 日最高／最低区间中的比例。'
              '入场类型沿 MS1 识别，退出原因用账本字段。', '']
    rows = []
    for name, label in DIMENSIONS.items():
        tags = sorted({k for g in pooled.values() for k in g[name]})
        for tag in tags:
            value = SOURCE.get(tag, tag) if name == 'source' else STAGE.get(tag, tag) if name in ('stock', 'market') else tag
            items = [pooled[g][name].get(tag, {}) for g in ('L2.8/U1', 'L2.8/T15n', 'L1/U1', 'L1/T15n')]
            rows.append((label, value, *(f"{pp(x['outside_mark'])} ／ {x['n']:.1f}" if x else '—' for x in items)))
    lines += table(('维度', '格', 'L2.8 U1 段外／笔数', 'L2.8 T15n', 'L1 U1', 'L1 T15n'), rows)
    return lines


def replay_report(folds):
    rows, pairs, annual, win, blocks, replacements, timing = [], [], [], [], [], [], []
    for fold, result in folds.items():
        for lev in kn1.LEVELS:
            group = result['groups']
            for arm in (*ARMS, CANDIDATE):
                s = group[f'{lev}/{arm}']
                common = (VIEWS[fold], lev, arm)
                rows.append((*common, f"{s['v4']:.2f}", f"{s['compound']:+.2%}", f"{s['drawdown']:.2%}",
                             f"{len(s['loss_seeds'])}/11", f"{s['lowest_return']:+.2%}", f"{s['money_share']:.2%}",
                             f"{s['half']:.2f}/{s['segments']}", pp(s['attribution']['long_outside'])))
                for year, a in s['annual'].items():
                    p = a['parts']
                    annual.append((*common, year, f"{a['v4']:.2f}", f"{a['return_']:+.2%}",
                                   *(show(p[k]) for k in ('return', 'coverage', 'payoff', 'short'))))
                    win.append((*common, year, f"{a['entries']:.1f}", f"{a['win']:.2%}", show(p['win']),
                                a['peak'], a['win_breaches'], a['entry_breaches']))
                if fold == 'pooled':
                    timing.append((lev, arm, f"{s['timely_sizing']:.2f}", f"{s['timely']:.2f}",
                                   f"{s['timely_weight']:.2f}", f"{s['half']:.2f}", pp(s['attribution']['long_in_segment']),
                                   pp(s['attribution']['long_outside']),
                                   '/'.join(f'{x:.2%}' for x in s['concentration'].values()), s['max_daily']))
            for arm in ARMS:
                c = result['comparisons'][f'{lev}/{arm}']
                v = c['v4']
                delta = v['delta']
                diff = f"{delta:+.2f}" + ('（噪声内）' if abs(delta) < 3 else '')
                pairs.append((VIEWS[fold], lev, arm, diff, f"{v['se']:.2f}", f"{v['positive']}/11",
                              pp(c['compound']['delta']), pp(c['drawdown']['delta']),
                              pp(c['money_share']['delta']), f"{c['half']['delta']:+.2f}", pp(c['outside']['delta'])))
            b = group[f'{lev}/{CANDIDATE}']['blocking']
            for variant, label in (('static', 'U1 成交符合规则'), ('actual', 'G1 拦截且 U1 曾成交')):
                data, counts = b[variant], b[variant + '_counts']
                blocks.append((VIEWS[fold], lev, label, f"{counts['inside_n']}/{counts['outside_n']}",
                               f"{counts['inside_n']/11:.2f}/{counts['outside_n']/11:.2f}",
                               pp(data.get('pnl_from_inside_entry', 0.)), pp(data.get('pnl_from_outside_entry', 0.)),
                               pp(data.get('outside_mark', 0.)), f"{b['unique_intents']:.1f}" if variant == 'actual' else '—'))
            path = group[f'{lev}/{CANDIDATE}']['path_counts']
            replacements.append((VIEWS[fold], lev, *(f'{v:.2f}' for v in path.values())))
    sections = [
        ('账户结果', ('名单', '杠杆', '方案', 'v4', '区间净收益', '最大回撤', '亏损种子', '最差种子收益',
                      '钱在他段上', '半段', '段外多头'), rows),
        ('G1 同种子配对', ('名单', '杠杆', '对照', 'v4 差', 'SE', '正差种子', '净收益差', '回撤差',
                          '段内资金比例差', '半段差', '段外贡献差'), pairs),
        ('年度 v4 分项', ('名单', '杠杆', '方案', '年', 'v4', '净收益', '收益分', '覆盖分', '盈亏比分', '多空分'), annual),
        ('胜率项与账户行为', ('名单', '杠杆', '方案', '年', '首开笔数', '实际胜率', '胜率分', '同持峰值',
                              '胜率超 35% 种子', '首开少于 52 笔种子'), win),
        ('拦截成交', ('名单', '杠杆', '核对口径', '段内／段外总笔数', '每种子平均笔数', '段内入场整笔',
                      '段外入场整笔', '对应段外持有', '每种子被拦股日'), blocks),
        ('多头成交股日变化', ('名单', '杠杆', '两边均成交', 'U1 其余消失', 'G1 新增段内', 'G1 新增段外'), replacements),
        ('合并拟合时点与利润集中', ('杠杆', '方案', '及时到定仓', '及时成交', '及时且到 10%', '半段',
                                  '段内多头', '段外多头', '头三笔占正利润 2024／2025', '单日首开峰值'), timing),
    ]
    lines = []
    for heading, columns, values in sections:
        lines += ['', f'## {heading}', '']
        if heading == 'G1 同种子配对':
            lines += ['差值由比较契约逐种子计算。回撤差为正表示回撤变浅。'
                      'SE 为同种子差的标准误，种子共享市场历史。', '']
        if heading == '拦截成交':
            lines += ['第一行计 U1 原成交满足规则的全部股日。第二行要求 G1 同股日记录了拦截。'
                      '账户路径变化会使两行存在差异。损益来自 U1 原账。', '']
        if heading == '多头成交股日变化':
            lines += ['同种子以股日匹配，列每账户平均笔数。'
                      'U1 其余消失指 G1 既未成交也未记录拦截的原股日。新增包含后续资金路径变化。', '']
        if heading.startswith('合并拟合时点'):
            lines += ['日 K 最早收盘的及时上限为 26/28。及时成交指从成交价到段峰尚余至少一半对数涨幅。', '']
        lines += table(columns, values)
    return lines


def render(folds, diagnosis, rule):
    cell = '/'.join(str(rule[k]) for k in ('source', 'stock', 'market'))
    observed = diagnosis['pooled']['groups']['L2.8/U1']
    total, target = observed['total']['all'], observed['cell'][cell]
    assert target['inside_n'] == 0 and target['pnl_from_outside_entry'] == min(
        row['pnl_from_outside_entry'] for row in observed['cell'].values())
    assert target['negative_seeds'] == 11
    pooled = folds['pooled']
    judgments = []
    for lev in kn1.LEVELS:
        g1 = pooled['groups'][f'{lev}/{CANDIDATE}']
        diffs = pooled['comparisons'][f'{lev}/U1']
        recovered = diffs['outside']['delta'] > 0
        kept = diffs['money_share']['delta'] >= 0 and diffs['half']['delta'] >= 0
        losses = g1['loss_seeds']
        hardlines = not any(a['win_breaches'] or a['entry_breaches'] for a in g1['annual'].values())
        status = '两项均达到' if recovered and kept else '两项未同时达到'
        if losses or not hardlines:
            status += '，该档不可用'
        judgments.append((lev, status))
    primary = pooled['groups']['L2.8/G1']
    alternate = pooled['groups']['L1/G1']
    primary_gap = pooled['comparisons']['L2.8/U1']
    block = primary['blocking']['actual_counts']
    lines = ['# KN4 · U1 的段外亏损与前夜阶段门禁', '',
             f"U1 合并名单 L2.8 的段外持有净损益为 **{pp(total['outside_mark'])}**，"
             f"其中段内入场贡献 {pp(total['outside_mark_from_inside_entry'])}，"
             f"段外入场贡献 {pp(total['outside_mark_from_outside_entry'])}。",
             f"可从入场端下手的最亏一格是「{cohort_label(cell)}」，"
             f"U1 平均 {target['outside_n']:.1f} 笔段外入场合计 {pp(target['pnl_from_outside_entry'])}，段内入场为零。",
             f"只挡这一格后，L2.8 段外净拖累收窄至 **{pp(primary['attribution']['long_outside'])}**，"
             f"两年收益 {primary['compound']:+.2%}（对 U1 {pp(primary_gap['compound']['delta'])}），"
             + '，'.join(f'{lev} {status}' for lev, status in judgments) + '。', '',
             '## 判定', '',
             '唯一候选 G1 沿预登记在 U1 的已解析多头供单上加门禁，仍由 T15n 执行。'
             '符合两份名单只代表前夜股票特征通过了两套选股区间。'
             '大盘趋势仍强、个股处于中性时暂缓这一类试单。', '']
    for lev, status in judgments:
        diff = pooled['comparisons'][f'{lev}/U1']
        g1 = pooled['groups'][f'{lev}/G1']
        v = diff['v4']['delta']
        noise = '（噪声内）' if abs(v) < 3 else ''
        lines.append(f"- {lev} 对 U1 的配对 v4 差 {v:+.2f}{noise}，"
                     f"段外多头 {pp(diff['outside']['delta'])}，段内资金 {pp(diff['money_share']['delta'])}，"
                     f"半段 {diff['half']['delta']:+.2f}，两年亏损 {len(g1['loss_seeds'])}/11。{status}。")
    gross = sum(-min(r['outside_mark'], 0.) for r in observed['cell'].values())
    top_drags = sum(pnl for _, pnl in target['largest_drags'])
    t15n_gap = pooled['comparisons']['L2.8/T15n']
    u1 = pooled['groups']['L2.8/U1']
    lines += ['', f"L2.8 对 T15n 的配对 v4 差 {t15n_gap['v4']['delta']:+.2f} 分，"
                  f"两年收益差 {pp(t15n_gap['compound']['delta'])}，"
                  f"最大回撤加深 {-100 * t15n_gap['drawdown']['delta']:.2f} 个百分点。"
                  f"及时成交段从 U1 的 {u1['timely']:.2f} 到 G1 的 {primary['timely']:.2f}。"
                  f"L1 两年收益 {alternate['compound']:+.2%}，最大回撤 {alternate['drawdown']:.2%}。"]
    lines += ['', f"目标格占所有负净额格亏损的 {-target['outside_mark']/gross:.2%}。"
               f"该格 11 个种子均亏，涉及 {target['unique_codes']} 只票。"
               f"按票合计，净拖累最大的三只占该格净拖累的 {top_drags/target['outside_mark']:.2%}。"
               f"G1 拦到 U1 的原成交共 {block['outside_n']} 笔段外和 {block['inside_n']} 笔段内。"
               '放行条件在个股与大盘的前夜读数上统一计算。', '',
              '合并尺使用 2024–25 同段拟合，跨年名单作为逐年空仓起跑的迁移参考。'
              '两折沿用 KN3 已冻结名单与 DK2-a 两年结构区间。'
              '跨年名册仍有 KN1 已记录的标签跨年影响。'
              '全池为 3,433 只冻结正股，可能遗漏期间退市标的。', '',
              '[预登记](PREREG_CN.md) · [完整交叉格与逐笔诊断](/root/replication-jobs/kn4/diagnosis.json)'
              ' · [账户及比较凭据](/root/replication-jobs/kn4/results.json)', '']
    lines += diagnosis_report(diagnosis, cell)
    lines += replay_report(folds)
    peak = max(f['seal']['rss_mib'] for f in folds.values())
    error = max(f['groups'][f'{lev}/{CANDIDATE}']['cash_error'] for f in folds.values() for lev in kn1.LEVELS)
    lines += ['', '## 复算与核验', '',
              f"解析核对 132 份既有账本并重建 66 个 G1 账户。逐日权益复算最大误差 {error:.2e}，"
              f"回放 Python 峰值 RSS {peak:.1f} MiB。运行仅使用截止 2025-12-31 的行情与交易标签。"
              '旧 CAP1／CAP2 构建工作树已清理，复用 DK2 记录的两份缓存 SHA256，'
              '并保留所有现存输入检查。各账户继续核对与 KN3 相同的股日掩码。'
              ' [测试状态](/root/replication-jobs/kn4/check-status.log)', '',
              '从仓库根目录运行，复算前先另存已有产物。使用 CPU1、80% 配额、850 MiB 内存硬限，'
              '逐个进程执行。', '', '```bash',
              'set -e',
              'kn4() {',
              '  systemd-run --wait --pipe --collect -p AllowedCPUs=1 -p CPUQuota=80% \\',
              '    -p MemoryMax=850M -p MemorySwapMax=0 --working-directory="$PWD" \\',
              '    -E RFLOW_SELECTION_ONLY=1 -E PYTHONUTF8=1 -E OPENBLAS_NUM_THREADS=1 \\',
              '    -E OMP_NUM_THREADS=1 -E MKL_NUM_THREADS=1 "$PWD/.venv/bin/python" -B -m "$@"',
              '}',
              'round=studies.martin_luk.flow.rounds.KN4',
              'kn4 "$round.diagnose"',
              'kn4 "$round.groups"',
              'for fold in pooled 2024 2025; do kn4 "$round.run" "$fold"; done',
              'kn4 "$round.report"',
              '```', '']
    return '\n'.join(lines)


def main():
    rule = ex1.read(ROOT / 'rule.json')
    assert Q.sha(OUT / 'diagnosis.json') == rule['diagnosis_sha256']
    diagnosis = ex1.read(OUT / 'diagnosis.json')
    folds = {fold: collect_fold(fold, rule, diagnosis[fold]) for fold in kn3.FOLDS}
    report = render(folds, diagnosis, rule)
    with (OUT / 'results.json').open('x', encoding='utf-8') as stream:
        json.dump(folds, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write('\n')
    for directory in (OUT, ROOT):
        (directory / 'REPORT_CN.md').write_text(report, encoding='utf-8')


if __name__ == '__main__':
    main()
