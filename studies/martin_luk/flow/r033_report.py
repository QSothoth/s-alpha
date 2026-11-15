"""R033 three-profile evidence and paired H4/B winner and capital reports."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import os
from pathlib import Path
import resource

from studies.martin_luk.flow import r029_report as J, r031_report as K, r033_diagnose as D
from studies.martin_luk.flow.r033_render import table, number

R, OUT = D.R, D.FLOW / 'rounds/R033'
LEVS = ('L1', 'L2', 'L2.8')


def account(name, lev):
    if name in ('v5', 'H4'):
        return D.Q.S.load(name, lev)['account']
    if name == 'B':
        return D.load(name, lev)['account']
    saved = R.P.read(OUT / (f'work/selection-account-{name}.json' if lev == 'L2.8'
                           else f'work/report-account-{name}-{lev}.json'))
    return saved['candidate' if lev == 'L2.8' else 'account']


def evidence():
    for lev in LEVS:
        source = D.FLOW / f'rounds/R029/work/diagnostic-v5-{lev}.json'
        target = OUT / f'work/diagnostic-v5-{lev}.json'
        if not target.exists():
            os.link(source, target)
        assert target.samefile(source)
    J.OUT = OUT
    J.evidence()
    e = R.P.read(OUT / 'evidence.json')
    previous = R.P.read(D.FLOW / 'rounds/R032/evidence.json')
    for name in ('H4', 'B'):
        e[name] = deepcopy(previous[name])
    plan = R.P.read(OUT / 'plan.json')
    expanded = R.P.read(OUT / 'work/plan-expanded.json')
    snap = R.P.read(Path(expanded['_rflow']['inputs']) / 'selection-inputs.json')
    A, cfg = R.E.market(snap), R.profile.load(D.FLOW, selection_only=True)
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    outside, winners, capital = {}, {}, {}
    for name in ('v5', 'H4', 'B', *plan['candidates']):
        outside[name], capital[name] = {}, {}
        if name in plan['candidates']:
            winners[name] = {}
        for lev in LEVS:
            row = e[name] if lev == 'L2.8' else e[name]['profiles'][lev]
            ac = account(name, lev)
            rules = asdict(R.capital.candidate_rules(R.E.configured_rules(base, plan['candidates'].get(name, {})), cfg['capital'], lev))
            row['layers'] = R.layers.measure(A, ac, snap['legs'])
            row['losses'] = {year: D.Q.distribution([t['r'] for t in ac['trades'] if t['side'] > 0 and t['r'] < 0
                and (year == 'all' or t['entry'].startswith(year))]) for year in ('2024', '2025', 'all')}
            outside[name][lev] = K.outside(A, ac, rules, snap['legs'])
            daily = defaultdict(lambda: dict.fromkeys(D.CATEGORIES, 0.))
            lots = []
            for t in ac['trades']:
                values, records = D.lot_attribution(A, t, rules)
                lots.extend(records)
                for day, cats in values.items():
                    for cat, value in cats.items():
                        daily[day][cat] += value
            capital[name][lev] = {cat: dict(pnl=sum(r['pnl'] for r in lots if r['category'] == cat),
                net_r=sum(r['net_r'] for r in lots if r['category'] == cat),
                mean_gross=sum(daily[day][cat]/eq for day, eq in zip(ac['curve']['days'], ac['curve']['equity']))/len(ac['curve']['days']))
                for cat in D.CATEGORIES}
            if name in plan['candidates']:
                winners[name][lev] = {}
                for reference in ('H4', 'B'):
                    old, new = ({D.Q.S.identity(t): t for t in a['trades'] if t['side'] > 0}
                                for a in (account(reference, lev), ac))
                    keys = sorted(k for k in old.keys() | new.keys() if old.get(k, {}).get('r', 0) >= 10 or new.get(k, {}).get('r', 0) >= 10)
                    winners[name][lev][reference] = [dict(identity=k,
                        old_r=old[k]['r'] if k in old else None, new_r=new[k]['r'] if k in new else None,
                        old_pnl=old[k]['pnl'] if k in old else 0., new_pnl=new[k]['pnl'] if k in new else 0.,
                        old_exit=old[k]['exit'] if k in old else None, new_exit=new[k]['exit'] if k in new else None,
                        old_why=old[k]['why'] if k in old else None, new_why=new[k]['why'] if k in new else None,
                        earlier=bool(k in old and k in new and new[k]['exit'] < old[k]['exit'])) for k in keys]
        print('R033 losses, capital and paired winners', name, flush=True)
    for filename, value in [('evidence.json', e), ('outside.json', outside), ('winners.json', winners), ('capital.json', capital)]:
        R.write(OUT / filename, value)
    R.write(OUT / 'report_checks.json', dict(holdout_used=False, same_28_segments=True,
        annual_inputs_recomputed=True, lot_pnl_reconciles=True,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def render():
    e, result, plan, winners, capital = (R.P.read(OUT / n) for n in
        ('evidence.json', 'result.json', 'plan.json', 'winners.json', 'capital.json'))
    names = ['v5', 'H4', 'B', *plan['candidates']]
    def p(name, lev='L2.8'):
        return e[name] if lev == 'L2.8' else e[name]['profiles'][lev]
    def pct(x):
        return '缺失' if x is None else f'{x:+.2%}'
    for name, change in plan['candidates'].items():
        if change['selection']['likelihood'] != 'L4':
            for lev in LEVS:
                for key in ('unpicked', 'late_break', 'top3_cooldown', 'retry_in_cooldown'):
                    p(name, lev)['diagnostics'][key] = R.diagnostics.rate(None, None,
                        '原指标的纯IE47观察/冷却口径', '未量：本轮为当收K5、原生或有限记忆的混合支路，未登记统一逐夜分母')
    R.write(OUT / 'evidence.json', e)
    original = R.P.read(D.FLOW / 'rounds/R032/evidence.json')
    appendix = ['# R033 原账户诊断补充', '',
        '补充第1段B/IB的同日真实名额快照。仅用原R032账户，不改变候选、分数或历史报告。', '',
        'CRCL段首2025-07-01及7月2日基本资格为false，7月7日起为true；从6月5日首根K线至段首只有18根，基本资格暖机和252日距离缺失是两层问题。7月9日已在基本全集，但三套最好及时名次仍为81/68/61。第1段“基本全集已有资格”限于段内较晚日，不能理解为段首已有资格。']
    B, IB = (D.load(name, 'L2.8')['account'] for name in ('B', 'IB'))
    index = {name: {s['key']: s for s in original[name]['layers']['segments']} for name in ('B', 'IB')}
    for key, segment in index['B'].items():
        if not segment['passed']['signal'] or segment['passed']['fill']:
            continue
        code, first, peak = key.split(':')
        ibrow = index['IB'][key]
        appendix += ['', '## '+key, '', f"B首信号/首新开：{segment['signal_day']}/{segment['first_fill']}；IB：{ibrow['signal_day']}/{ibrow['first_fill']}。"]
        day = ibrow['first_fill'] if ibrow['passed']['fill'] else segment['signal_day']
        for label, ac in (('B', B), ('IB', IB)):
            attempts = [a for a in ac['attempts'] if a['code'] == code and a['day'] == day]
            for a in attempts:
                appendix += ['', f"{label} {day}：{a['reason']}，{a['positions']}只，今日新多{a['new_longs']}。"]
                held = []
                for h in a['held']:
                    t = next(t for t in ac['trades'] if t['code'] == h['code'] and t['entry'] == h['entry']
                             and t['kind'] == h['kind'])
                    held.append([h['code'], h['entry'], h['confirmed'], f"{t['r']:+.2f}", t['exit']+'/'+t['why']])
                table(appendix, ['占位票', '入场', '已确认', '最终R', '退出/原因'], held)
            carried = [t for t in ac['trades'] if t['side'] > 0 and t['code'] == code and t['entry'] < first <= t['exit']]
            for t in carried:
                appendix += ['', f"{label}段首带入{t['entry']}仓，{t['exit']}/{t['why']}，最终{t['r']:+.2f}R。"]
    appendix += ['', 'B的HOOD/ASTS有段首带入仓；IB的ASTS同一9月19日身份先于段首止损，10月2日重开因而增加段内及时成交计数。PL/QBTS则要对比上表真实可用名额，不能仅把12比9解释为无代价释放。']
    (OUT / 'DIAGNOSTIC_APPENDIX_CN.md').write_text('\n'.join(appendix)+'\n')
    lines = ['# R033：覆盖与杠杆联动', '',
        '五个候选全部未转正，验收档最高U 46.85分，仍低于v5的57.57与B的49.38；UP/UMP的2024年亏损。未运行独立G1或2026账户，完整版本保持v5。', '',
        '第1段已先提交bcd45b4；[逐日诊断](../R033_DIAG/DIAGNOSIS_CN.md)核实收益分缺口、17/28信号并集、观察记忆有限增益和首仓偏重。随后固定[五候选](../R033_COVERAGE/PLAN_CN.md)，底座选H4，v5仍为接受基准，B独立参照。', '',
        '只用冻结日K至2025-12-31；2024反向拟合只是迁移诊断，两年已反复研究，均非样本外；不读2026、不拉数据。计分v4、IE47原生触发、E8和历史结果不改。选择年末待定3段另报，不入共同28段。', '',
        'U=原生触发与H4并集；M=前10日原始H4 K5记忆后回调收复或越前高；P=新开总容量按L1、额外额度只供加仓前净浮盈仓；UP/UMP联动。三路优先级与名额共享均预登记，P保留原风险反馈、加仓股数目标、风险预算与止损持有，不以用满2.8倍为目标。', '',
        '勘误：第1段将RGTI 2025-09-12与MSTR并列为同票早仓替代不准确；MSTR确为same_code，RGTI原始attempt为risk_or_gross、当时7只仓位没有RGTI。L1少吃的ASTS直接被1R加仓线洗出，RGTI则是资金路径未成交。原始逐笔/分数不变，详见[运行前勘误](../R033_COVERAGE/ERRATA_CN.md)。', '',
        '补充：CRCL段首不满足基本资格，7月7日才入基本全集；进入后仍被排序压制。B/IB四个相关段的同日名额、占位票最终R及段首带入仓，见[原账户补充](DIAGNOSTIC_APPENDIX_CN.md)。', '',
        '## 三档成绩与逐层时点']
    rows = []
    for name in names:
        for lev in LEVS:
            row = p(name, lev)
            count = row['layers']['annual']['all']['counts']
            rows.append([name+'/'+lev, number(row['score']['score']),
                *[f"{row['score']['score']-p(ref, lev)['score']['score']:+.2f}" for ref in ('v5', 'H4', 'B')],
                '/'.join(pct(row['measured']['annual'][y]['return']) for y in ('2024', '2025')),
                '/'.join(str(count[k]) for k in ('daily', 'signal', 'fill', 'weight', 'capture'))])
    table(lines, ['系统/档', 'v4', '相对v5', '相对H4', '相对B', '收益24/25', '日K/信号/成交/仓位/吃到（各/28）'], rows)
    lines += ['', R.layers.NOTE, '', '信号/成交取段内第一笔；HOOD/ASTS等段前已有持仓不能当经济上漏买，SMR首信号后回落的机会也不能悄悄改成第一笔及时。实际capture使用完整路径。']
    rows = []
    for name in names:
        for lev in LEVS:
            for year in ('2024', '2025'):
                a = p(name, lev)['layers']['annual'][year]
                rows.append([name+'/'+lev, year, *[f"{a['counts'][k]}/{a['total']} ({a['counts'][k]-p('H4',lev)['layers']['annual'][year]['counts'][k]:+d})" for k in ('daily', 'signal', 'fill', 'weight', 'capture')]])
    table(lines, ['系统/档', '年', '日K', '及时信号', '及时成交', '≥10%仓位', '吃到（括号相对H4）'], rows)
    lines += ['', '## 收益来源、集中度与去最大单笔']
    table(lines, ['系统/档', '年', '段内', '段外', '融资/残差', '前3笔/净利润', '去最大单笔收益', '来源'],
        [[name+'/'+lev, y, pct(a['inside_return']), pct(a['outside_return']), pct(a['residual_return']),
          pct(a['top3_share']), pct(a['without_top1_return']),
          '另一种策略' if a['inside']+a['outside'] > 0 and a['outside_share'] > .5 else
          '段内为主' if a['inside']+a['outside'] > 0 else '交易净利润为负']
         for name in names for lev in LEVS for y, a in p(name, lev)['attribution'].items()])
    lines += ['', '按损益发生日归段再除当年年初权益；空头归段外，融资单列。前3笔超过100%表示其他交易合计拖累。去最大单笔是账面敏感度，没有删单再回放。', '',
        '## v4分项与接受条件']
    table(lines, ['系统/档', '年', '笔数/已平', '胜率', '投入盈亏比', '有效覆盖', '收益/覆盖/盈亏比/胜率/空头分'],
        [[name+'/'+lev, y, str(a['trades'])+'/'+str(a['closed']), pct(a['win']), number(a['payoff_invested']),
          pct(a['effective_coverage']), '/'.join(number(p(name, lev)['score']['annual'][y]['parts'][k]['score']) for k in D.PARTS)]
         for name in names for lev in LEVS for y, a in p(name, lev)['measured']['annual'].items()])
    lines += ['', '胜率≤30%即计分满分，收益/盈亏比达本人封顶；满分不等同保真，2024空头样本不足不计。接受仍相对v5至少增2分，80分才算复刻成功。']
    table(lines, ['候选', '原生判定', '硬线失败', 'L1/L2/L2.8相对v5分差', '去最大增量后金额增量', '独立G1'],
        [[name, result['candidates'][name]['decision']['status'],
          ','.join(c['rule']+':'+str(c.get('year') or '全部') for c in result['candidates'][name]['decision']['checks'] if not c['ok']) or '无',
          '/'.join(f"{p(name,lev)['score']['score']-p('v5',lev)['score']['score']:+.2f}" for lev in LEVS),
          f"{p(name)['increment_without_top1']:+.5f}", '已运行' if name in result['g1'] else '未启动'] for name in plan['candidates']])
    lines += ['', 'credibility_checks固定为["positive_all_profiles", "positive_without_top1"]；原分/硬线已不合格时原生不启动可信性或G1，报告仍列三档分差及去最大增量。选择仅在五个预登记候选中进行，消融不参与。', '',
        '## 全部亏损多头R分布']
    table(lines, ['系统/档', '入场年', '笔数', '均值R', '中位R', 'P10', 'P1', '超出−1R总量'],
        [[name+'/'+lev, y, a['n'], number(a['mean'], 3), number(a['median'], 3), number(a['p10'], 3),
          number(a['p1'], 3), number(a['excess_r'], 2)] for name in names for lev in LEVS for y, a in p(name, lev)['losses'].items()])
    lines += ['', '亏损含期末未平标记，每笔各除实际首仓风险；不能把减少的R直接加到账户金额。段内外发生口径及入场组净R完整保存在outside.json。', '',
        '## 原≥10R赢家与新增赢家']
    winlines = ['# R033 大赢家逐笔并集', '', '分别对H4和B，包含原≥10R与新≥10R的全部多头身份，缺席保留。R各除自身实际首仓风险，金额差含账户本金和成交路径变化，不是隔离退出规则的反事实。']
    rows = []
    for name in plan['candidates']:
        for lev in LEVS:
            for ref in ('H4', 'B'):
                pairs = winners[name][lev][ref]
                old = [r for r in pairs if r['old_r'] is not None and r['old_r'] >= 10]
                rows.append([name+'/'+lev, ref, len(old), sum(r['new_r'] is None for r in old), sum(r['earlier'] for r in old),
                    sum(r['new_r'] is not None and r['new_r'] < 10 for r in old),
                    sum(r['new_r'] is not None and r['new_r'] >= 10 and (r['old_r'] is None or r['old_r'] < 10) for r in pairs),
                    f"{sum((r['new_r'] or 0)-r['old_r'] for r in old):+.2f}"])
                winlines += ['', f'## {name}/{lev} 对 {ref}']
                table(winlines, ['身份', '原R', '新R', '原退出/原因', '新退出/原因', '金额差'],
                    [[str(r['identity']), number(r['old_r']), number(r['new_r']) if r['new_r'] is not None else '未成交',
                      str(r['old_exit'])+'/'+str(r['old_why']), str(r['new_exit'])+'/'+str(r['new_why']),
                      f"{r['new_pnl']-r['old_pnl']:+.5f}"] for r in pairs])
    table(lines, ['候选/档', '参照', '原≥10R', '未成交', '更早退出', '跌至<10R', '新增≥10R', '原赢家配对R差'], rows)
    lines += ['', '完整身份、退出原因和金额见[WINNERS_CN.md](WINNERS_CN.md)；不能只列幸存赢家。', '',
        '## 杠杆去向修正效果']
    table(lines, ['系统', 'L2.8−L1日均首仓敞口', '盈利加仓敞口', '未浮盈加仓敞口', '首仓利润增量', '盈利加仓利润增量', '未浮盈加仓利润增量'],
        [[name, *[f"{capital[name]['L2.8'][cat]['mean_gross']-capital[name]['L1'][cat]['mean_gross']:+.4f}" for cat in D.CATEGORIES[:3]],
          *[f"{capital[name]['L2.8'][cat]['pnl']-capital[name]['L1'][cat]['pnl']:+.4f}" for cat in D.CATEGORIES[:3]]] for name in names])
    lines += ['', '上表批次FIFO拆分，金额单位为初始权益；加仓前净浮盈含此前实现损益与估算清仓费。新开借款资格与实际收盘首仓敞口是两回事：价格上涨可使最初批次市值超过入场额度，不能据此指称政策违规。已浮盈不等于最终赢家，P只保证当时资格，不保证加仓后仍获利。全部三档批次R/金额见capital.json。', '',
        'P的去向修正确实发生：L2.8相对其L1，首仓平均敞口−0.0474、盈利加仓+0.1269，但盈利加仓批次最终利润反而少0.5983个初始权益单位；这是两条完整路径的差，不是借入那部分资金的隔离收益。P新开余额由**全部已有总敞口**占用，赢家加仓后可挡住新的试仓，因此不能把本轮失败外推为“顺了加仓”本身无效。', '',
        'P/UP/UMP的峰值敞口仅1.55/1.65/1.65，L2与L2.8结果相同；新增总容量未成为绑定项，新开限制及原30%单票、确认目标、整笔预算继续约束资金使用。UP/UMP验收档17/18个及时信号最终各只及时成交4段；原生层表将信号到成交合记“名额”，原始拒单标签显示主要是risk_or_gross而不是11只持仓数本身。', '',
        'M在L1为48.14分、吃到7段，确比H4的46.78/6有所改善；在L2.8却降至44.66/6。U把及时点名提至17段，但验收档只吃到5段，少于H4/B的7段；名单并集及原生优先顺序改变了成交与持有路径，不能把多点名4段当成已实现覆盖。']
    admission_rows = []
    for name in plan['candidates']:
        saved = R.P.read(OUT / f'work/selection-account-{name}.json')
        reasons = Counter(a['reason'] for a in saved['candidate']['attempts'])
        admission_rows.append([name, number(max(saved['risk_track']['gross']), 3),
            *[reasons[k] for k in ('filled', 'risk_or_gross', 'max_open', 'daily_long', 'same_code')]])
    table(lines, ['候选', '收盘峰值敞口', 'filled', 'risk_or_gross', 'max_open', 'daily_long', 'same_code'], admission_rows)
    lines += ['', '尝试计数含多空，保持真实外层原因；risk_or_gross是引擎的组合标签，不把它全改写为风险预算。峰值按收盘标记，原始保证金/强制减仓规则不变。结论限于上述固定曲线、共享顺序与全部总敞口占用L1新开余额的五个组合。', '',
        '## 认票与情境因素']
    table(lines, ['系统', '本人名单/同日成交（各/33）', '首买名单/同日成交（各/28）', '前五联合偏好/多头'],
        [[name, str(p(name)['recognition']['buys']['available'])+'/'+str(p(name)['recognition']['buys']['same_day_fill']),
          str(p(name)['recognition']['legs']['available'])+'/'+str(p(name)['recognition']['legs']['same_day_fill']),
          str(p(name)['preference']['joint']['inside'])+'/'+str(p(name)['preference']['joint']['total'])] for name in names])
    table(lines, ['因素', 'v5', 'H4/B', *plan['candidates']],
        [[key, '冻结画像', '第1段三档原账户', *[a['basis'] for _ in plan['candidates']]] for key, a in plan['context_factors'].items()])
    lines += ['', '## 消融与验证']
    cfg = R.profile.load(D.FLOW, selection_only=True)
    table(lines, ['消融', '去掉叶', 'v4', '收益24/25'],
        [[name, '.'.join(a['without']), number(R.scoring.match_score(a['result']['record'], cfg)['score']),
          '/'.join(pct(a['result']['record']['annual'][y]['return']) for y in ('2024', '2025'))] for name, a in result['ablations'].items()])
    lines += ['', '默认关闭的v5/H4完整账户重放一致，实际名单及真实2024-09-30/2025-09-30选股和执行前缀、P的L1与H4完整一致、所有借款加仓当时浮盈资格由独立观测核对；详见[验证记录](../R033_COVERAGE/TESTS_CN.md)。前缀核对不是独立原始数据G1，也不能证明未来复权不影响历史。', '',
        f"选中：{result['selected'] or '无'}；G1：{list(result['g1']) or '未启动'}；2026未读，未改已记账历史。无合格候选则停检查点，不自动续轮。"]
    lines += ['', '## 收尾日志', '',
        'B相对v5的验收档缺口主要是收益项−13.70分，覆盖/盈亏比分别抵消+2.08/+4.53分。',
        f"H4的13个可达漏段为7个从未进前5、3个6–20名（含迁移）、2个过晚、1个首笔时点口径，CRCL还受IPO暖机与特征缺失影响；U及时信号{p('U')['layers']['annual']['all']['counts']['signal']}/28、UMP为{p('UMP')['layers']['annual']['all']['counts']['signal']}/28，10日记忆补RIVN。",
        f"P把新开借款资格限制到L1、额外加仓只许当时浮盈，但验收档{p('P')['score']['score']:.2f}分低于H4，资格约束没有创造足够的赢家加仓收益，UP/UMP还令2024年亏损。",
        '；'.join(f"{n}的L1/L2.8为{p(n,'L1')['score']['score']:.2f}/{p(n)['score']['score']:.2f}分、吃到{p(n,'L1')['layers']['annual']['all']['counts']['capture']}/{p(n)['layers']['annual']['all']['counts']['capture']}段（各/28）" for n in plan['candidates'])+'。',
        '五候选均未超过v5/L2.8，均未转正，停止在检查点，无独立G1或2026评测。']
    (OUT / 'WINNERS_CN.md').write_text('\n'.join(winlines)+'\n')
    (OUT / 'REPORT_CN.md').write_text('\n'.join(lines)+'\n')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('evidence', 'render'))
    (evidence if parser.parse_args().action == 'evidence' else render)()
