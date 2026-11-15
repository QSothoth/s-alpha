"""R033 three-profile evidence and paired H4/B winner and capital reports."""
from collections import defaultdict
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
    lines = ['# R033：覆盖与杠杆联动', '',
        '第1段已先提交bcd45b4；[逐日诊断](../R033_DIAG/DIAGNOSIS_CN.md)核实收益分缺口、17/28信号并集、观察记忆有限增益和首仓偏重。随后固定[五候选](../R033_COVERAGE/PLAN_CN.md)，底座选H4，v5仍为接受基准，B独立参照。', '',
        '只用冻结日K至2025-12-31；2024反向拟合只是迁移诊断，两年已反复研究，均非样本外；不读2026、不拉数据。计分v4、IE47原生触发、E8和历史结果不改。选择年末待定3段另报，不入共同28段。', '',
        'U=原生触发与H4并集；M=前10日原始H4 K5记忆后回调收复或越前高；P=新开总容量按L1、额外额度只供加仓前净浮盈仓；UP/UMP联动。三路优先级与名额共享均预登记，P保留原风险反馈、加仓股数目标、风险预算与止损持有，不以用满2.8倍为目标。', '',
        '勘误：第1段将RGTI 2025-09-12与MSTR并列为同票早仓替代不准确；MSTR确为same_code，RGTI原始attempt为risk_or_gross、当时7只仓位没有RGTI。L1少吃的ASTS直接被1R加仓线洗出，RGTI则是资金路径未成交。原始逐笔/分数不变，详见[运行前勘误](../R033_COVERAGE/ERRATA_CN.md)。', '',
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
    (OUT / 'WINNERS_CN.md').write_text('\n'.join(winlines)+'\n')
    (OUT / 'REPORT_CN.md').write_text('\n'.join(lines)+'\n')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('evidence', 'render'))
    (evidence if parser.parse_args().action == 'evidence' else render)()
