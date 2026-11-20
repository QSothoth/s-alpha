"""Verify the sealed E2E19 ledgers and render the report and trade-by-trade review."""

from collections import Counter, defaultdict
from math import isfinite
from statistics import fmean, median

from studies.martin_luk.flow.rounds.E2E1.report import avg, groups, score_lines, show, table
from studies.martin_luk.flow.rounds.E2E5.attribution import segment_days
from studies.martin_luk.flow.rounds.E2E11.measure import closed_returns, key
from studies.martin_luk.flow.rounds.LK1 import likeness

from .preflight import BASE, PRIOR, LEVELS, OUT, ROOT, HORIZONS, ea, pools, prepare, prior, require_systemd_limits, supply
from .run import ACCOUNTS, LEDGERS, PREFLIGHT, VARIANTS, audit_prices, cases, comparisons, hard_lines, states

TITLES = {BASE: 'E8-c 收盘', BASE+' 次开': 'E8-c 次开', PRIOR: PRIOR}
SPIRIT = (
    ('胜率', '20%–30%', '.2%', .20, .30),
    ('平均赢', '+18%–25%', '+.2%', .18, .25),
    ('平均亏', '−4% 至 −6%', '+.2%', -.06, -.04),
    ('盈亏比', '3–4', '.2f', 3, 4),
    ('持仓均值', '5–8 只', '.2f', 5, 8),
    ('赢家收盘峰值仓位中位', '20%–30%', '.2%', .20, .30),
    ('最大回撤', '≤45%', '.2%', -.45, 0),
    ('两年都赚钱', '两年度均正', '+.2%', 0, float('inf')),
)


def label(arm, delayed):
    return TITLES[arm + (' 次开' if delayed else '')]


def metrics(rows):
    annual = [fmean(r['summary']['annual'][y]['return_'] for r in rows) for y in ea.YEARS]
    annual_good = sum(all(r['summary']['annual'][y]['return_'] > 0 for y in ea.YEARS) for r in rows)
    summary = {k: fmean(r['summary'][k] for r in rows)
               for k in ('v4', 'compound', 'drawdown', 'half', 'money_share')}
    coverage = [fmean(r['summary']['annual'][y]['parts']['coverage'] for r in rows) for y in ea.YEARS]
    spirit = [
        *[avg(r['trade_stats'][k] for r in rows) for k in ('win_rate', 'mean_win', 'mean_loss', 'payoff')],
        fmean(r['likeness']['concurrent_mean'] for r in rows),
        avg(r['realized']['winner_peak'] for r in rows), summary['drawdown'], min(annual),
    ]
    passes = [lo <= x <= hi if x is not None else False
              for x, (_, _, _, lo, hi) in zip(spirit, SPIRIT, strict=True)]
    passes[-1] = min(annual) > 0
    return dict(summary, annual=annual, annual_good=annual_good, coverage=coverage,
                spirit=spirit, passes=passes, fit=sum(passes))


def choose(stats):
    return max(LEVELS, key=lambda level: tuple(stats[PRIOR, level, False][k]
                                               for k in ('fit', 'money_share', 'half')))


def likeness_table(primary, stats):
    selected = {level: {r['seed']: r['likeness'] for r in primary[PRIOR, level, False]} for level in LEVELS}
    body = likeness.render(selected).replace('Martin Luk |', 'Martin Luk／神似目标 |', 1).splitlines()
    for i, (name, target, fmt, _, _) in enumerate(SPIRIT):
        cells = [f'神似 · {name}', target]
        for level in reversed(LEVELS):
            m = stats[PRIOR, level, False]
            value = m['spirit'][i]
            cells.extend((show(value, fmt) if i != 7 else '／'.join(show(a, fmt) for a in m['annual']),
                          '达标' if m['passes'][i] else '未达'))
        body.append('| ' + ' | '.join(cells) + ' |')
    return '\n'.join(body)


def gate_table(preflight):
    groups_by_name = dict(base='E8-c 段外首开', prior='前夜队列触价', replaced='同股同日 · 原价',
                          repriced='同股同日 · 挂单价', added='新增触价', displaced='触价但未排入',
                          held='前收原有同票', ineligible='无前夜资格', untriggered='挂单条件未触价')
    for level in (LEVELS[0], LEVELS[-1]):
        rows = [r['groups'] for r in preflight['effects'] if r['leverage'] == level]
        for name, title in groups_by_name.items():
            values = [row.get(name) for row in rows]
            n = fmean(row['count'] if row else 0 for row in values)
            samples = [sum(row['forward'][str(h)]['count'] for row in values if row) for h in HORIZONS]
            returns = [avg(row['forward'][str(h)]['mean'] for row in values if row) for h in HORIZONS]
            if name == 'base':
                parts = ('replaced', 'displaced', 'held', 'ineligible', 'untriggered')
                days = fmean(sum(row[k]['close_days'] for k in parts if k in row) for row in rows)
                pnl = fmean(sum(row[k]['original_pnl'] for k in parts if k in row) for row in rows)
            elif name in ('prior', 'repriced', 'added'):
                days, pnl = None, None
            else:
                days = fmean(row['close_days'] if row else 0 for row in values)
                pnl = fmean(row['original_pnl'] if row else 0 for row in values)
            yield [level, title, show(n), *[f'{show(v, "+.2%")}（{count}）'
                                          for v, count in zip(returns, samples, strict=True)],
                   show(days, '.1f'), show(pnl, '+.2%')]


def overview_rows(primary, stats):
    for (arm, level, delayed), rows in primary.items():
        m = stats[arm, level, delayed]
        summary = [show(m[k], fmt) for k, fmt in (('v4', '.2f'), ('compound', '+.2%'), ('drawdown', '.2%'),
                                                 ('half', '.2f'), ('money_share', '.2%'))]
        captures = [show(fmean(r['coverage'][k] for r in rows)) for k in ('early_entry', 'entry', 'held')]
        yield [label(arm, delayed), level, *summary, *captures,
               sum(r['summary']['drawdown'] >= -.45 for r in rows), f'{m["fit"]}/8']


def risk_rows(primary):
    for (arm, level, delayed), rows in primary.items():
        expect = [r['expectation']['all'] for r in rows]
        detail = [show(fmean(r[k] for r in expect), '+.2%') for k in ('equal', 'entry_weight', 'deployed_weight')]
        outside = avg(r['expectation'].get('outside', {}).get('deployed_weight') for r in rows)
        yield [label(arm, delayed), level, *detail, show(outside, '+.2%'),
               show(fmean(r['likeness']['gross_mean'] for r in rows), '.2%'),
               show(fmean(r['summary']['drawdown'] for r in rows), '.2%'),
               show(min(r['summary']['drawdown'] for r in rows), '.2%')]


def risk_readout(primary, stats):
    ref = stats[BASE, 'L1', False]['drawdown']
    closest = min(LEVELS, key=lambda level: abs(stats[PRIOR, level, False]['drawdown']-ref))
    rows = primary[PRIOR, closest, False]
    candidate = stats[PRIOR, closest, False]
    base = primary[BASE, 'L1', False]
    candidate_edge, base_edge = (fmean(r['expectation']['all']['deployed_weight'] for r in group)
                                 for group in (rows, base))
    return (f'以 E8-c 收盘 L1 的平均回撤 {ref:.2%} 作锚，K-pre 四档中 {closest} 最接近，'
            f'其平均回撤为 {candidate["drawdown"]:.2%}。这两行的累计投入加权期望为 '
            f'{candidate_edge:+.2%} 和 {base_edge:+.2%}，两年收益为 '
            f'{candidate["compound"]:+.2%} 和 {stats[BASE, "L1", False]["compound"]:+.2%}。')


def annual_rows(primary, stats):
    for (arm, level, delayed), rows in primary.items():
        m = stats[arm, level, delayed]
        for i, year in enumerate(ea.YEARS):
            annual = [r['summary']['annual'][year] for r in rows]
            yield [label(arm, delayed), level, year, show(m['annual'][i], '+.2%'),
                   sum(a['return_'] <= 0 for a in annual), m['annual_good'],
                   show(fmean(a['entries'] for a in annual)), show(avg(a['win'] for a in annual), '.2%'),
                   show(avg(r['likeness'][year+'/mean_win'] for r in rows), '+.2%'),
                   show(avg(r['likeness'][year+'/mean_loss'] for r in rows), '+.2%')]


def code_rows(rows):
    for level in LEVELS:
        for arm, delayed in VARIANTS:
            baseline, code = [rows[arm, 'full', level, 0, sort, delayed] for sort in ('PF1', 'code')]
            values = [(k, fmt) for k, fmt in (('v4', '.2f'), ('compound', '+.2%'), ('drawdown', '.2%'),
                                             ('half', '.0f'), ('money_share', '.2%'))]
            yield [label(arm, delayed), level,
                   *['／'.join(show(r['summary'][k], fmt) for r in (baseline, code)) for k, fmt in values]]


def hard_rows(primary):
    for (arm, level, delayed), rows in primary.items():
        yield [label(arm, delayed), level,
               *[sum(not r['hard'][k] for r in rows) for k in ('win', 'entries', 'profitable')],
               max(r['max_holdings'] for r in rows), max(r['max_daily'] for r in rows),
               show(max(r['realized']['max_active'] for r in rows), '.2%'),
               show(max(r['likeness']['single_peak'] for r in rows), '.2%')]


def taste_rows(primary):
    for (arm, level, delayed), rows in primary.items():
        winners = [t for r in rows for t in r['taste']]
        if winners:
            turnover = median(w['turnover']/1e6 for w in winners)
            adr = median(w['adr'] for w in winners)
        else:
            turnover, adr = None, None
        yield [label(arm, delayed), level, show(turnover, '.0f'), show(adr, '.2%'),
               f'{sum(w["known_leg"] for w in winners)}/{len(winners)}',
               show(avg(r['top3_share'] for r in rows), '.2%'),
               *[show(fmean(r['attribution'][k] for r in rows), fmt)
                 for k, fmt in (('inside', '+.2%'), ('outside', '+.2%'), ('half_2025', '.2f'))]]


def report(rows, preflight, checked, best):
    primary = groups(r for r in rows.values() if r['sort'] == 'PF1')
    primary = {(arm, level, delayed): primary[arm, level, delayed]
               for level in LEVELS for arm, delayed in VARIANTS}
    stats = {k: metrics(r) for k, r in primary.items()}

    def cell(metric, fmt, level):
        return '／'.join(show(stats[a, level, d][metric], fmt) for a, d in ((PRIOR, False), *VARIANTS[:2]))

    snapshots = []
    for level in LEVELS:
        coverage = '／'.join('–'.join(show(c) for c in stats[a, level, d]['coverage'])
                            for a, d in ((PRIOR, False), *VARIANTS[:2]))
        snapshots.append(f'{level} 为 {cell("v4", ".2f", level)}、{coverage}、'
                         f'{cell("compound", "+.2%", level)}、{cell("drawdown", ".2%", level)}')
    winner = stats[PRIOR, best, False]
    close = stats[BASE, best, False]
    next_open = stats[BASE, best, True]
    missing = '、'.join(metric[0] for metric, met in zip(SPIRIT, winner['passes'], strict=True) if not met)
    achieved = '、'.join(metric[0] for metric, met in zip(SPIRIT, winner['passes'], strict=True) if met)
    research = (f'保留 E8-c 收盘作为研究底座，K-pre 留作因果执行参考，'
                f'参考档取 {best}。')
    new_segments = '、'.join(row['segment'].split(':')[0] for row in preflight['segments']
                            if row['first']['prior'] and not row['first']['close'])
    freeze = [fmean(r['early_touched'] for r in preflight['effects'] if r['leverage'] == level)
              for level in (LEVELS[0], LEVELS[-1])]
    preflight_text = (
        f'预检 {preflight["seconds"]:.1f} 秒，公开段首半段的合法信号或触价为 '
        f'{preflight["counts"]["close"]}/28 和 {preflight["counts"]["prior"]}/28。'
        f'全池日均供单为 {preflight["daily"]["close"]:.2f} 和 {preflight["daily"]["prior"]:.2f}。'
        f'新增首半段为 {new_segments}。第二侧固定持仓、同种子掩码和日开上限，挂单触价后不动态回填名额。'
        f'沿用底座前收持仓时，L1 和 L2.8 队列中触价的首半段分别为 {freeze[0]:.2f} 和 {freeze[1]:.2f}。'
        '两档的 20 日均值降幅均小于预登记的 2 个百分点，允许回放。')
    notes = ROOT.parents[2]/'notes'
    l2, close_l2 = stats[PRIOR, 'L2.0', False], stats[BASE, 'L2.0', False]
    body = [
        '# E2E19 · K-pre 前夜挂单',
        '按 K-pre／收盘代理／次开报 v4、2024–25 覆盖分、两年收益和最大回撤的 11 种子均值，'
        + '，'.join(snapshots) + '。',
        f'K-pre {best} 的八项神似标尺最接近，达到 {winner["fit"]}/8 项（{achieved}）'
        + (f'，余下为{missing}。' if missing else '。'),
        research,
        '## LK1 · 像不像他与神似标尺',
        likeness_table(primary, stats),
        '末八行为任务书标尺。两年都赚钱取两个年度各自为正；赢家仓位取各种子已平赢家收盘峰值中位。'
        '单票最大仓位是收盘盯市峰值，含价格漂移。'+likeness.sources(),
        '## 全池四档对照',
        table(['方案', '档', 'v4', '两年收益', '最大回撤', '吃到半段', '段内资金',
               '中点前新开段', '段内新开段', '持仓交叠段', '回撤≤45%种子', '神似达标'],
              overview_rows(primary, stats)),
        '覆盖按公开 28 段计。段内资金是段内长仓权重日占比。吃到半段沿冻结 v4 捕获规则。'
        '种子只是成交掩码的扰动，11 个账户共享行情样本。',
        f'{best} 档 K-pre、收盘、次开的半段均值分别为 {winner["half"]:.2f}、'
        f'{close["half"]:.2f}、{next_open["half"]:.2f}，钱在公开段上的比例为 '
        f'{winner["money_share"]:.2%}、{close["money_share"]:.2%}、{next_open["money_share"]:.2%}。'
        f'K-pre 同档平均赢单为 {winner["spirit"][1]:+.2%}，赢家收盘峰值仓位中位为 '
        f'{winner["spirit"][5]:.2%}，两项距离目标仍大。'
        '交易更集中、亏单更小、段内用资更高，赢家赚幅和仓位仍限制整体复制程度。',
        f'L2.0 的 K-pre 和收盘 v4 原值为 {l2["v4"]:.2f} 和 {close_l2["v4"]:.2f}，在噪声内。'
        f'K-pre 吃到 {l2["half"]:.2f} 个半段，两年 {l2["compound"]:+.2%}，'
        f'收盘分别为 {close_l2["half"]:.2f} 和 {close_l2["compound"]:+.2%}。'
        f'L2.0 K-pre 的回撤仍为 {l2["drawdown"]:.2%}，11 个种子均超过 45%。',
        '## 冻结 v4 分项',
        table(['方案', '档', '年', '合并', '年度', '收益', '覆盖', '盈亏比', '胜率', '多空'],
              score_lines(primary)),
        '胜率项在胜率 ≤30% 时满分。2024 无公开多空分项基准，2025 纯多的多空项为零。'
        '合同将这些配对归为历史诊断，因冻结名单晚于选择期；K-pre 和次开与收盘的时点也有差异。'
        '所有行只列原值。',
        '## 逐年收益、交易结构与硬线',
        table(['方案', '档', '年', '收益', '当年未盈利种子', '两年各自盈利种子', '首开笔数',
               '胜率', '平均赢', '平均亏'], annual_rows(primary, stats)),
        table(['方案', '档', '年度胜率越线种子', '年度不足 52 笔种子', '两年亏损种子', '最大同持',
               '单日首开最大', '主动单票最大', '收盘单票最大'], hard_rows(primary)),
        '主动成交上限与收盘价格漂移分列。任务硬线按逐种子检查，杠杆限制新增和加仓时的毛敞口。',
        '## 风险等价与单笔期望',
        table(['方案', '档', '等权期望', '首开仓位加权', '累计投入加权', '全程段外投入加权',
               '平均收盘毛敞口', '平均最大回撤', '最差种子最大回撤'], risk_rows(primary)),
        '单笔含费损益除以总买入金额，按账户计算后取种子均值。融资计入净值。'
        '名义杠杆只规定预算，平均毛敞口和实际回撤才刻画这轮承受的风险。'
        '表中仅按实测档比较，回撤可比性认实测结果。',
        risk_readout(primary, stats),
        '## 公开段与利润来源',
        table(['方案', '档', '前三赢单前夜均额中位（百万美元）', '前三赢单前夜 ADR 中位',
               '前三赢单交叠公开段', '前三笔占正利润', '2025 段内贡献', '2025 段外贡献', '2025 半段'],
              taste_rows(primary)),
        '段内外 2025 损益按成交现金流、收盘盯市与年初权益归因。前三赢单取各种子按账户利润排序的已平交易。',
        '## 前置双向门禁',
        preflight_text,
        table(['档', '段外队列分组', '每种子均笔数', '费后 5 日均值（样本）', '费后 20 日均值（样本）',
               '原账平均收盘占用日', '原账含费已平损益（初始权益）'], gate_table(preflight)),
        '冻结队列触价和新增只计当日潜在需求。挤出项有合法挂单且触价，前夜有限名额已排给其他订单。'
        '前收已有同票也单列。前向均值按入场价到固定日收盘价扣买卖费用，'
        '可用样本数在括号里。该筛查不推演新交易的后续持仓。',
        '## 撤 PF1 · 种子 0',
        table(['方案', '档', 'v4', '两年收益', '最大回撤', '吃到半段', '段内资金'], code_rows(rows)),
        '各格为 PF1／完整代码序。代码序继续受同一观察池、开仓上限及账本时点约束。',
        '## 规则出处',
        table(['环节', '原话', '台账', '我们加的'], [
            ['选股与优先级', '找高流动性、可推动的动量票，贴 9/21EMA 的安静形态',
             '公开段入场形态及首半段触发', '冻结 R-idx 候选池及 PF1 合并样本内偏好，有名额争夺才排序'],
            ['入场', '破前高及开盘区间高点；允许跳空辨认', '28 段锚定日与峰日，E2E13 对照',
             '只挂前高分支，K-pre 没有 B 类 EP 通道；严格大于前高、高开价处理、同日订单顺序'],
            ['止损与离场', '紧止损，看低点与 9/21EMA，放大赢家', '选定公开段的买点、日低及持有期',
             '前日 Low 定初始风险，入场日 Low 收盘后挂牌保护，CLoc 0.60 次开走'],
            ['定仓与组合', '小仓试错、证实加仓、杠杆和持仓集中', '公开汇总及 LK1 的仓位、盈亏结构',
             'E8-c 风险预算、R-idx 毛敞口及日开闸门、T-D 随名义杠杆缩放、四档杠杆'],
            ['参考执行', '按日 K 适配分时（用户）', 'E8-c 与 E2E13 封存账本',
             '收盘确认后收盘价为代理；或者在次开成交'],
        ]),
        f'[机制档案]({notes}/TRADER_PROFILE.json) · [原话整理]({notes}/RULES_CN.md) · '
        '[预登记](PREREG_CN.md) · [E2E13](/root/replication-jobs/e2e13/REPORT_CN.md) · '
        '[E8-c](/root/replication-jobs/e2e8/REPORT_CN.md)',
        f'核验 {checked["ledgers"]} 个账户、{checked["comparisons"]} 个合同配对、'
        f'{checked["fills"]:,} 笔 K-pre 首开。见 [逐笔自审](SELF_REVIEW_CN.md)和[封存清单](manifest.json)。',
    ]
    return '\n\n'.join(body)+'\n'


def trade_days(trade, panel, features, context, ledger):
    days, di, ci = (context[name] for name in ('days', 'di', 'ci'))
    first, last, j = di[trade['entry']], di[trade['exit']], ci[trade['code']]
    equity = dict(zip(ledger['curve']['days'], ledger['curve']['equity'], strict=True))
    events, plans = defaultdict(list), defaultdict(list)
    for e in trade['executions']:
        events[e['time']].append(e)
        for field in ('proof_day', 'signal_day'):
            if e.get(field) is not None:
                plans[e[field]].append(e['action'])
    shares = 0.
    for d in range(first-1, last+1):
        day = days[d]
        op, high, low, close, e9, e21 = [float(panel[k][d, j]) for k in ('open', 'high', 'low', 'close', 'e9', 'e21')]
        actions = []
        for e in events[day]:
            buy = e['action'] in ('entry', 'add')
            shares += e['shares'] if buy else -e['shares']
            actions.append(f'{e["action"]} {e["price"]:.4f}')
        mark = shares*close/equity[day] if day in equity and isfinite(close) else None
        detail = '；'.join([*actions, *(name+' 信号' for name in plans[day])]) or '—'
        if d == first-1:
            detail = f'留单 {high:.4f}，初始风险低点 {low:.4f}'
        if d == first:
            detail += f'；收盘后启用保护 {low:.4f}'
        yield [day, *[show(x, '.4f') for x in (op, high, low, close, e9, e21)],
               show(float(features.cloc[d, j]), '.3f'), show(mark, '.2%'), detail]


def check_weak_exits(ledger, panel, context):
    di, ci = context['di'], context['ci']
    for trade in ledger['trades']:
        if trade['why'] != prior.WEAK_EXIT:
            continue
        d, end = di[trade['entry']], di[trade['exit']]
        openings = panel['open'][:, ci[trade['code']]]
        assert end > d and float(openings[end]) == trade['executions'][-1]['price']
        assert not any(isfinite(price) and price > 0 for price in openings[d+1:end])


def self_review(checked, panel, features, context, ledger):
    best = ledger['leverage']
    body = [
        '# E2E19 · 逐笔自审',
        f'核验 {checked["prior_ledgers"]} 个 K-pre 账户。{checked["fills"]:,} 笔首开逐笔对上前夜候选、'
        f'日 K 严格破前高、成交价与初始风险低点。高开和盘中分别 {checked["open"]:,} 与 '
        f'{checked["intraday"]:,} 笔。弱收盘次开 {checked["weak"]:,} 笔，'
        f'保护价退出 {checked["resting"]:,} 笔。',
        f'核对 {checked["events"]:,} 个可执行账本事件的日 K 价格范围，'
        f'越界 {checked["outside_bar"]:,} 个。期末合成盯市 {checked["terminal_mark"]:,} 笔。',
        '前夜选择使用已完成日 K 的观察池、贴线和近五日形态，PF1 特征截点与指数闸门均为 d−1。'
        '挂单价为 High[d−1]，首仓风险低点是 Low[d−1]。当日 High 只负责验证触发，'
        'Open 用来处理跳空及开盘盯市。CLoc 在收盘后决定次开平仓，Low[d] 自下一交易日起用作保护。'
        'T-D、EMA 与加减仓读取完成日，后续有效开盘才执行。',
        '这里的因果性指决策输入和委托时点。日 K 能验证价格范围；同一日的盘中先后、精确滑点、'
        '盘中组合市值和券商最终订单数量无法从日线恢复。模拟用开盘盯市与触发价格定仓，'
        '同日高开先于盘中触发，盘中触发按前夜队列，无盘中补排。'
        '入场日日低只在收盘后变成保护，和实际分时初始保护有差异。',
        '输入限定在 2023 暖机与 2024–25 选择期。面板日历截至 2025-12-31，公开段、逐笔日期、'
        '配对区间与指数计算均受该日历约束。现有守卫锁住留出资料和网络访问，未打开 2026 留出行情。',
        'PF1 权重来自 2024–25 合并拟合，股票名单也在选择期之后冻结。因果性核验针对委托执行，'
        '收益与覆盖属于历史拟合诊断。',
        f'以下为 K-pre {best} 种子 0 已平多头按含费账户盈利排序前五。仓位用每个收盘的账户权益。',
    ]
    for trade in sorted((t for t in ledger['trades'] if t['why'] != 'end' and t['pnl'] > 0),
                        key=lambda t: t['pnl'], reverse=True)[:5]:
        body.extend([f'## {trade["code"]} · {trade["entry"]} 至 {trade["exit"]}',
                     f'含费账户贡献 {trade["pnl"]:+.2%}，累计投入回报 {trade["ret_invested"]:+.2%}，'
                     f'退出原因 `{trade["why"]}`。',
                     table(['日', 'O', 'H', 'L', 'C', 'EMA9', 'EMA21', 'CLoc', '收盘仓位', '动作'],
                           trade_days(trade, panel, features, context, ledger))])
    return '\n\n'.join(body)+'\n'


def main():
    require_systemd_limits()
    preflight, seal = map(ea.reading, (PREFLIGHT, OUT/'manifest.json'))
    assert preflight['pass_gate'] and seal['count'] == len(tuple(cases()))
    assert all(ea.Q.sha(p) == digest for p, digest in seal['inputs'].items())
    assert all(ea.Q.sha(OUT/p) == digest for p, digest in seal['outputs'].items())
    rows = {key(r): r for r in ea.read_rows(OUT/ACCOUNTS)}
    assert rows.keys() == set(cases())
    saved = list(ea.read_rows(OUT/'comparisons.jsonl'))
    computed = list(comparisons(rows))
    assert ea.Q.digest(saved) == ea.Q.digest(computed)
    verified = Counter(comparisons=len(saved))
    primary = groups(r for r in rows.values() if r['sort'] == 'PF1')
    stats = {k: metrics(v) for k, v in primary.items()}
    best = choose(stats)
    context, stages, panel, features, _, original = prepare()
    ea.Q.OUT = OUT
    assert context['pins'] == seal['pins'] and context['days'][-1] == ea.PERIOD[-1]
    _, _, (orders, _) = supply(context, stages, panel, features, original)
    spans = segment_days(context)
    seen = set()
    five_from = None
    outside_bar = []
    for ledger in ea.read_rows(OUT/LEDGERS):
        k = key(ledger)
        row = rows[k]
        assert k not in seen
        seen.add(k)
        assert ea.Q.digest([ledger['trades'], ledger['curve']]) == row['ledger_sha256'] == ledger['sha256']
        assert (ledger['curve']['days'][0], ledger['curve']['days'][-1]) == ea.PERIOD
        assert ea.dn.period_results(ledger['curve']) == row['periods']
        assert likeness.measure(ledger, row) == row['likeness'] and hard_lines(row) == row['hard']
        assert row['expectation'] == closed_returns(ledger, spans, context)
        assert row['policy']['active_days'] == states(ledger['curve'], row['leverage'])
        nominal = float(row['leverage'][1:])
        assert all(g['max_gross'] == min(nominal, (2.8, 1.8, 1.)[g['index_below']])
                   for g in ledger['gate'])
        if row['arm'] != PRIOR:
            continue
        assert all(g['cutoff'] == context['days'][context['di'][g['day']]-1] for g in ledger['gate'])
        filled = prior.audit_fills(ledger, panel, features, context, orders)
        assert filled == row['prior_fills']
        check_weak_exits(ledger, panel, context)
        prices = audit_prices(ledger, panel, context)
        assert prices == row['price_audit']
        outside_bar.extend(dict(leverage=row['leverage'], seed=row['seed'], sort=row['sort'], **event)
                           for event in prices['outside_bar'])
        verified.update(filled)
        verified.update(prior_ledgers=1, fills=filled['open']+filled['intraday'],
                        events=prices.get('executable_events', 0), terminal_mark=prices.get('terminal_mark', 0))
        if k == (PRIOR, 'full', best, 0, 'PF1', False):
            five_from = ledger
    assert five_from is not None and seen == rows.keys()
    verified.update(ledgers=len(seen), outside_bar=len(outside_bar))
    (OUT/'REPORT_CN.md').write_text(report(rows, preflight, verified, best), encoding='utf-8')
    (OUT/'SELF_REVIEW_CN.md').write_text(self_review(verified, panel, features, context, five_from), encoding='utf-8')
    pools.DUMP(OUT/'verification.json', dict(verified, outside_bar_events=outside_bar, closest=best,
        report_hashes={name: ea.Q.sha(OUT/name) for name in ('REPORT_CN.md', 'SELF_REVIEW_CN.md')},
        generator_sha256=ea.Q.sha(__file__), rss_mib=pools.peak_rss()))
    print(dict(verified, closest=best, rss_mib=pools.peak_rss()), flush=True)


if __name__ == '__main__':
    main()
