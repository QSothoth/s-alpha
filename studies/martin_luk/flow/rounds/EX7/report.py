"""Render the raw readouts into the EX7 report and ten-trade audit."""
from collections import defaultdict
import math

from .accounts import ex3, ex5
from .diagnose import CATEGORIES, SCORES, YEARS, passed, population
from .preference import json_file
from .run import ROOT
from .signals import OUT

FEATURES = dict(zip(SCORES, (
    'QQQ 三态', 'SPY 三态', 'QQQ/SPY 合成三态', '板块 ETF 三态', '个股 JS1 三态',
    '距 EMA50 / ATR14', '距 EMA200 / ATR14', '距最近 20 日新高天数',
    '前夜收盘突破前 20 日最高', '前夜收盘突破前 50 日最高', 'PF0 LOG', 'PF0 LOG+'), strict=True))
SOURCES = dict(zip(CATEGORIES, ('原提示单', '再试单', '其他'), strict=True))


def number(value, precision=2):
    return '—' if value is None else f'{value:.{precision}f}'


def pct(value):
    return '—' if value is None else f'{value:+.2%}'


def pp(value):
    return f'{value * 100:+.2f}'


def pair(a, b):
    return f'{a} ／ {b}'


def line(*fields):
    return '| ' + ' | '.join(map(str, fields)) + ' |'


def table(*headings):
    return ['', line(*headings), line(*('---' for _ in headings))]


def gap(row):
    c = row['comparison']
    return c['candidate'] - c['reference']


def difference(row):
    value = gap(row)
    return f'{value:+.2f}' + ('（噪声内）' if abs(value) < 3 and row['arm'] != 'C1' else '')


def account_tables(rows, arms, levels):
    lines = table('杠杆', '方案', 'v4（诊断差）', '年度收益（2024；2025）',
                  '半段数／28', '段内权重日', '段内资金比', '最大回撤', '拦截意图')
    for lev in levels:
        for arm in arms:
            accounts = [rows[arm, pool, lev] for pool in ('L0', 'full')]
            lines.append(line(lev, arm, pair(*(number(r['comparison']['candidate']) +
                ('（' + difference(r) + '）' if arm != 'C1' else '') for r in accounts)),
                pair(*('；'.join(pct(r['annual'][y]['return']) for y in YEARS) for r in accounts)),
                pair(*(r['capture_count'] for r in accounts)),
                pair(*(number(r['capital']['segment_weight_days']) for r in accounts)),
                pair(*(pct(r['capital']['money_share']) for r in accounts)),
                pair(*(pct(r['periods']['drawdown']) for r in accounts)),
                pair(*(str(r.get('stage_blocks', '—')) for r in accounts))))
    lines += table('杠杆', '方案', '年', '年度 v4', '收益分', '覆盖分', '盈亏比分',
                   '**胜率分**', '**实际胜率**', '空头分')
    for lev in levels:
        for arm in arms:
            for year in YEARS:
                items = [rows[arm, pool, lev]['score']['annual'][year] for pool in ('L0', 'full')]
                score = lambda key: pair(*(number(item['parts'][key]['score']) for item in items))
                lines.append(line(lev, arm, year, pair(*(number(item['score']) for item in items)),
                    *(score(k) for k in ('return', 'coverage', 'payoff', 'win')),
                    pair(*(pct(item['parts']['win']['actual']) for item in items)), score('short')))
    return lines


def attribution(diagnosis):
    lines = table('杠杆', '年', '入场来源', '涉及段外的交易数', '段外正贡献', '段外负贡献', '段外净贡献')
    for lev in ('L2.8', 'L1'):
        for year in YEARS:
            for source, label in SOURCES.items():
                records = [diagnosis['accounts'][pool][lev]['outside'][year][source]
                           for pool in ('L0', 'full')]
                lines.append(line(lev, year, label, pair(*(r['trades'] for r in records)),
                                 *(pair(*(pp(r[k]) for r in records)) for k in ('gain', 'loss', 'net'))))
    return lines


def risk_summary(diagnosis):
    lines = table('杠杆', '订单尝试', '不同交易日', '段内／段外订单',
                  '段内未证实', '段内已证实转亏', '段外未证实', '段外已证实转亏')
    for lev in ('L2.8', 'L1'):
        orders = [o for o in diagnosis['risk_orders'] if o['leverage'] == lev]
        holdings = [h for h in diagnosis['risk_holdings'] if h['leverage'] == lev and h['risk'] > 0.]
        total = math.fsum(h['risk_pct'] for h in holdings)
        totals = [math.fsum(h['risk_pct'] for h in holdings
                              if (h['in_leg'], h['confirmed']) == key) / total
                  for key in ((True, False), (True, True), (False, False), (False, True))]
        inside = sum(o['in_leg'] for o in orders)
        lines.append(line(lev, len(orders), len({o['day'] for o in orders}), pair(inside, len(orders)-inside),
                          *(f'{v:.2%}' for v in totals)))
    positions = defaultdict(list)
    for h in diagnosis['risk_holdings']:
        if h['leverage'] == 'L2.8' and h['risk'] > 0.:
            positions[h['id']].append(h)
    lines += table('交易日', '尝试标的／时点', '当时占用', '持仓（段、证实、占权益风险）')
    for o in diagnosis['risk_orders']:
        if o['leverage'] != 'L2.8':
            continue
        items = sorted(positions[o['id']], key=lambda h: (-h['risk_pct'], h['code']))
        shown = [f"{h['code']}（{'内' if h['in_leg'] else '外'}、"
                 f"{'已证实' if h['confirmed'] else '未证实'}、{h['risk_pct']:.3%}）" for h in items]
        lines.append(line(o['day'], f"{o['code']}／{o['phase']}", f"{o['used']:.3%}", '，'.join(shown)))
    return lines


def distribution(item):
    values = item.get('counts') or item['quantiles']
    text = '/'.join(str(v) for v in values.values()) if isinstance(values, dict) else '/'.join(
        number(v) for v in values)
    return f"{text}（缺 {item['missing']}）"


def rejected(record):
    return f"{record['n']} 笔，{pp(record['pnl'])}pp"


def features(diagnosis):
    lines = []
    for lev in ('L2.8', 'L1'):
        for year in (*YEARS, 'all'):
            sets = [diagnosis['accounts'][pool][lev]['separability'][year] for pool in ('L0', 'full')]
            lines += ['', f'### {lev} · {year}', '', '段内入场／段外入场为 ' +
                      pair(*(f"{s['groups']['inside']['n']}／{s['groups']['outside']['n']}" for s in sets)) + '。']
            lines += table('前夜读数', 'AUC', '段内分布', '段外分布', '放行条件', '段内剔除', '段外剔除')
            for name, label in FEATURES.items():
                a, b = (s['features'][name] for s in sets)
                for i, (left, right) in enumerate(zip(a['filters'], b['filters'], strict=True)):
                    condition = f"{left['direction']} {left['cut']:.6g}"
                    metrics = [pair(number(a['auc'], 3), number(b['auc'], 3)),
                               *(pair(distribution(a[k]), distribution(b[k])) for k in ('inside', 'outside'))]
                    lines.append(line(label if not i else '', *(metrics if not i else ['']*3),
                                      condition, *(pair(rejected(left[k]), rejected(right[k]))
                                                   for k in ('inside', 'outside'))))
    return lines


def self_review(diagnosis, rule):
    lines = ['# EX7 · 十笔段外亏损自审', '',
             '取 C1 种子 0、L2.8 每年入场在段外且整笔净亏最大的五笔。金额是该笔入场年年初权益的百分点。'
             '读数截至上一交易日完整收盘。0／1／2 分别为空头／震荡／多头，— 表示缺值。'
             'PF0 两列是等权训练的逻辑概率。2024 的概率来自 2025 反向拟合，仅用于诊断。']
    lines += table('前夜 → 入场', '标的', '来源', '退出', '整笔净损益', 'QQQ／SPY／合成',
                   '板块 ETF／态', '个股态', '距 EMA50／200（ATR）', '20 日新高距今',
                   '20／50 日突破', 'PF0 LOG／LOG+', '过滤读数')
    for year in YEARS:
        rows = diagnosis['accounts']['L0']['L2.8']['entries']
        cases = sorted((e for e in rows if not e['in_leg'] and e['day'].startswith(year) and e['pnl'] < 0.),
                       key=lambda e: (e['pnl'], e['day'], e['code']))[:5]
        assert len(cases) == 5
        for item in cases:
            display = lambda *keys, precision=0: '/'.join(number(item[k], precision) for k in keys)
            decision = passed(item[rule['feature']], rule['direction'], rule['cut'])
            lines.append(line(item['cutoff'] + ' → ' + item['day'], item['code'], SOURCES[item['source']],
                item['exit'], pp(item['pnl']), display('qqq_stage', 'spy_stage', 'market_stage'),
                (item['etf'] or '—') + '／' + display('etf_stage'), display('stock_stage'),
                display('ema50_atr', 'ema200_atr', precision=2), display('high20_age'),
                display('new_high20', 'new_high50'), display('LOG', 'LOG+', precision=4),
                display(rule['feature'], precision=3) + (' 放行' if decision else ' 剔除')))
    lines += ['', f"字段 {rule['feature']} 的放行条件为 {rule['direction']} {rule['cut']}。"
              '实跑期间每次拦截记录均保存前夜日期。'
              ' [逐笔数据](/root/replication-jobs/ex7/diagnosis.json) · [各臂账本](/root/replication-jobs/ex7/ledgers.jsonl.gz)', '']
    return '\n'.join(lines)


def candidate_benefit(rows, arms):
    lines = table('杠杆', '方案', '年', '开仓总数', '段内／段外多头入场',
                  '按持有日段外贡献', '当年及时成交段', '两年前三笔占正利润')
    for lev in ('L2.8', 'L1'):
        for arm in arms:
            items = [rows[arm, pool, lev] for pool in ('L0', 'full')]
            for year in YEARS:
                def count(r):
                    cs = r['long_entries'][year]
                    return f"{cs.get('inside', 0)}/{cs.get('outside', 0)}"
                lines.append(line(lev, arm, year,
                    pair(*(r['daily_behavior']['all']['years'][year]['entries'] for r in items)),
                    pair(*(count(r) for r in items)),
                    pair(*(pp(sum(e['net'] for e in r['outside'][year].values())) for r in items)),
                    pair(*(str(r['timely_fills'][year]) for r in items)),
                    pair(*(pct(r['concentration']['trade_profit']['top_share']['3']) for r in items))))
    return lines


def chosen_static(diagnosis, rule):
    result = table('杠杆', '年', '范围', '段内剔除', '段外剔除')
    for lev in ('L2.8', 'L1'):
        for year in YEARS:
            for arm, scope in rule['arms'].items():
                groups = []
                for pool in ('L0', 'full'):
                    rows = diagnosis['accounts'][pool][lev]['entries']
                    removed = [e for e in rows if e['day'].startswith(year)
                        and (scope == 'all' or e['source'] == 'retry')
                        and not passed(e[rule['feature']], rule['direction'], rule['cut'])]
                    groups.append(tuple(rejected(population([e for e in removed if e['in_leg'] == i]))
                                        for i in (True, False)))
                result.append(line(lev, year, arm, *(pair(*values) for values in zip(*groups, strict=True))))
    return result


def make_report(diagnosis, results, rows, memo):
    rule = results['rule']
    leaders = results['choices']
    choice = leaders['L2.8']['arm']
    best, best_full = (rows[choice, p, 'L2.8'] for p in ('L0', 'full'))
    l0 = diagnosis['accounts']['L0']['L2.8']
    attr = l0['outside']['2025']
    full_attr = diagnosis['accounts']['full']['L2.8']['outside']['2025']
    component = '、'.join(f'{SOURCES[key]} {pp(attr[key]["net"])}' for key in CATEGORIES)
    full_noise = '（噪声内）' if abs(gap(best_full)) < 3 else ''
    text = ['# EX7 · 段外入场与前夜阶段诊断', '',
        f"2025 年 C1 的 L0 段外多头净拖累 {pp(sum(a['net'] for a in attr.values()))} 个百分点，"
        f"来自{component} 个百分点，同口径全池种子 0 的段外净贡献为 {pp(sum(a['net'] for a in full_attr.values()))} 个百分点。",
        memo['finding'],
        f"过滤后，L2.8 种子 0 的 {choice} 对 C1 的 v4 原值算术差为 "
        f"L0 {gap(best):+.2f} 分、全池 {gap(best_full):+.2f} 分{full_noise}。",
        '', '除风险池逐次核对和单笔自审外，表内每格按 **L0 不可比诊断／全池种子 0** 并列。'
        '年度损益使用年初权益为分母，明确写分的格子采用冻结 v4。所有账户对照均调用比较契约，正文的差为诊断原值之差。',
        '全池为 3,433 只冻结正股，缺区间退市股。',
        '', '## 段外损益来源',
        '', '按持有日归属。段首至峰值日均计入段内，逐笔累计段外的账户权益贡献，'
        '包括成交费与实际收盘估值。原提示单以冻结股日和原入场路由为准，再试按路由识别。'
        '每年有段外持有或成交的交易可跨年出现，融资和空头单独对账。']
    text += attribution(diagnosis)
    text += ['', memo['attribution']]
    text += ['', '## 去掉再试',
        '', '在原入场准入边界拦掉再试路由，保留 R1 的观察窗、原提示、离场及已证实加仓。'
        '因此表中是连同资金路径和后续成交一并重算的账户差。实际胜率及计分项单列。']
    ablation = dict(rows)
    for pool in ('L0', 'full'):
        for lev in ('L2.8', 'L1'):
            ablation['NoRetry', pool, lev] = diagnosis['accounts'][pool][lev]['no_retry']
    text += account_tables(ablation, ('C1', 'NoRetry'), ('L2.8', 'L1'))
    text += ['', memo['ablation'], '', '## 试仓总风险池',
        '', '按每条被拒单当时的真实仓位、成交股数、初始止损和引擎估价逐项复算。'
        '未证实或按当时估价含费清算净损益 ≤0 的已证实多头占用额度。'
        '占用金额是剩余股数乘初始风险距离，段内外按拒单当日判。开盘单用当时开盘估价，收盘单用当时收盘估价。'
        '下表按尝试加权，同日不同尝试保留各自状态。CSV 另保存持仓入场日的段内外标签及零占用仓位。'
        ' [订单](/root/replication-jobs/ex7/risk-orders.csv) · [仓位](/root/replication-jobs/ex7/risk-holdings.csv)',
        '', '2% 是 JS1 研究默认和搜索旋钮。JS1 在 d8da3d2 引入该额度，搜索空间含 0.5%、1%、2%、4%。'
        '更早的 S44/H3 也把 2% 作为探索参数。'
        'Martin ⑦提到观察新仓反馈，用户说的 1–2% 是单笔试仓市值。当前已知原话和台账均没有定出这项账户合计初始止损风险额度。'
        'EX6 按冻结路径的单项静态增量选择测试首次证实后的仓位目标，其估计上限为 83.34pp，风险池为 71.97pp。'
        'EX6 的三臂只动加仓目标，故没有遇到同一时期的试仓池反事实。'
        f" [JS1 参数]({ROOT.parents[1]/'js1_system.py'}) · "
        f"[搜索空间]({ROOT.parents[1]/'js1_search.py'}) · "
        f"[Martin 原话]({ROOT.parents[2]/'notes/RULES_CN.md'}) · "
        f"[EX6 预登记]({ROOT.parent/'EX6/PREREG_CN.md'})"]
    text += risk_summary(diagnosis)
    text += ['', '## 前夜读数、AUC 与静态剔除',
        '', '段内入场按成交日是否落在该票段首至峰值日定义。分布记为三态或二值频数，连续值记 P10／P50／P90。'
        '有值样本的 AUC 以段内为正类、较高读数为正向，同分计半。越远离 0.5 区分越大，低于 0.5 表示较低读数偏段内。'
        'QQQ/SPY 三态取各自 JS1 结构分和两者均值，阈值 ±0.5。板块跟踪 PF0 的近 60 日收益匹配，'
        '从 SMH、XLF、XLE、XLU、GDX、JETS、IBIT 中取至少 40 对且相关 ≥0.30 的最高正相关。'
        '个股采用 PF0 的 JS1 EMA 与结构突破分。距离使用 Wilder ATR14，EMA50 与 EMA200 要求相应历史长度。'
        '突破取前夜收盘比较此前 N 日最高；高点年龄按日内高点刷新前 20 日高位开始计数。',
        '', 'PF0 的 LOG／LOG+ 为原等权正负样本训练，概率读数仅表示模型相对偏好。'
        '每年预测用另一个选择年模型，2025 拟合后回看 2024 属反向诊断。'
        '每折重算全部可评分正标注并逐项与 PF0 原分核对。缺值保留，AUC 排除缺值。'
        '静态剔除金额为它原有整笔损益除以入场年年初权益，按成交日标签归类。'
        '它与前节的持有日切分采用不同归属，不能相加。 [PF0 读数](/root/replication-jobs/ex7/preference.json)']
    text += features(diagnosis)
    text += ['', '## 预登记候选实跑', '', memo['design'],
             ' [预登记](PREREG_CN.md) · [原始结果](/root/replication-jobs/ex7/runs.jsonl)']
    text += chosen_static(diagnosis, rule)
    text += account_tables(rows, ('C1', *rule['arms']), ('L2.8', 'L1'))
    text += candidate_benefit(rows, ('C1', *rule['arms']))
    text += ['', memo['result'], '']
    for lev, v in leaders.items():
        cutoff = v['comparison']['reference'] + 3
        reference = rows[v['arm'], 'full', lev]
        text.append(f"- {lev} 的 L0 冻结扩跑线为 {cutoff:.2f}。"
                    f"{v['arm']} 原值 {v['comparison']['candidate']:.2f}，"
                    f"同臂全池种子 0 为 {reference['score']['score']:.2f}。")
        if v['expanded']:
            for arm in v['expanded']:
                paired = results['pairs'][lev][arm]
                full = rows[arm, 'full', lev]
                text.append(f"  L0 {arm} 完成 11 对种子，诊断差均值 {paired['mean']:+.2f}，"
                            f"标准误 {paired['se']:.2f}。全池同臂只用种子 0，对照诊断差 {difference(full)}。")
        else:
            text.append('  种子 0 未触发扩跑。')
    text += ['', '## 核验与复算', '',
        f"PF0 峰值 RSS {json_file(OUT/'preference.json')['rss_mib']:.1f} MiB，"
        f"诊断回放峰值 {diagnosis['rss_mib']:.1f} MiB，"
        f"候选回放峰值 {results['rss_mib']:.1f} MiB。运行使用 CPU1、外层 80% 配额，"
        '单进程、数值库单线程、850 MiB 地址空间上限。选择期止于 2025-12-31。',
        '', memo['tests'],
        '', '[十笔自审](SELF_REVIEW_CN.md) · [完整诊断](/root/replication-jobs/ex7/diagnosis.json) · '
        '[比较契约与源码指纹](/root/replication-jobs/ex7/results.json) · '
        '[逐笔及净值](/root/replication-jobs/ex7/ledgers.jsonl.gz)', '',
        '从仓库根目录运行。第一步用空的 EX7 产物目录依次运行 preference 和 diagnose。'
        '候选复算使用预登记已封存的 diagnosis.json，其摘要包含运行时 RSS。'
        '保留该文件，把 results.json、runs.jsonl 和 ledgers.jsonl.gz 移到他处后运行候选。', '',
        '    export RFLOW_SELECTION_ONLY=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1',
        '    prlimit --as=891289600 -- .venv/bin/python -B -m unittest studies.martin_luk.flow.rounds.EX7.test_timing',
        '    prlimit --as=891289600 -- .venv/bin/python -B -m studies.martin_luk.flow.rounds.EX7.run', '']
    return '\n'.join(text)


def main():
    import json

    diagnosis, results = (json_file(OUT/name) for name in ('diagnosis.json', 'results.json'))
    memo = json_file(OUT/'report-notes.json')
    with (OUT/'runs.jsonl').open() as stream:
        rows = {(r['arm'], r['pool'], r['leverage']): r for r in map(json.loads, stream) if r['seed'] == 0}
    reports = {'REPORT_CN.md': make_report(diagnosis, results, rows, memo),
               'SELF_REVIEW_CN.md': self_review(diagnosis, results['rule'])}
    for directory in (ROOT, OUT):
        for name, content in reports.items():
            with (directory/name).open('x') as dst:
                dst.write(content)


if __name__ == '__main__':
    main()
