"""R029-format R032 account evidence, loss distributions and paired big winners."""
import argparse
from copy import deepcopy
from dataclasses import asdict
import os
from pathlib import Path
import resource

from studies.martin_luk.flow import r029_report as J, r031_report as K, r032_loss as Q

R, OUT = Q.R, Q.D.FLOW / 'rounds/R032'
LEVS = ('L1', 'L2', 'L2.8')


def evidence():
    for lev in LEVS:
        source = Q.D.FLOW / f'rounds/R029/work/diagnostic-v5-{lev}.json'
        target = OUT / f'work/diagnostic-v5-{lev}.json'
        if not target.exists():
            os.link(source, target)
        assert target.samefile(source)
    J.OUT = OUT
    J.evidence()
    e = R.P.read(OUT / 'evidence.json')
    e['H4'] = deepcopy(R.P.read(Q.D.FLOW / 'rounds/R029/evidence.json')['H4'])
    plan = R.P.read(OUT / 'plan.json')
    expanded = R.P.read(OUT / 'work/plan-expanded.json')
    snap = R.P.read(Path(expanded['_rflow']['inputs']) / 'selection-inputs.json')
    A = R.E.market(snap)
    cfg = R.profile.load(Q.D.FLOW, selection_only=True)
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    outside, winners = {}, {}
    for name in ('v5', 'H4', *plan['candidates']):
        outside[name] = {}
        for lev in LEVS:
            row = e[name] if lev == 'L2.8' else e[name]['profiles'][lev]
            if name in ('v5', 'H4'):
                saved = Q.S.load(name, lev)
                account, rules = saved['account'], saved['rules']
            else:
                path = OUT / (f'work/selection-account-{name}.json' if lev == 'L2.8'
                              else f'work/report-account-{name}-{lev}.json')
                saved = R.P.read(path)
                account = saved['candidate' if lev == 'L2.8' else 'account']
                rules = asdict(R.capital.candidate_rules(R.E.configured_rules(base, plan['candidates'][name]), cfg['capital'], lev))
            row['layers'] = R.layers.measure(A, account, snap['legs'])
            losses = [t for t in account['trades'] if t['side'] > 0 and t['r'] < 0]
            di = {str(d): i for i, d in enumerate(A['days'])}
            row['losses'] = {year: Q.distribution([t['r'] for t in losses if year == 'all' or t['entry'].startswith(year)]) for year in ('2024', '2025', 'all')}
            row['outside_losses'] = {year: Q.distribution([t['r'] for t in losses if (year == 'all' or t['entry'].startswith(year))
                and not any(g['code'] == t['code'] and g['first'] <= di[t['entry']] <= g['peak'] for g in snap['legs'])]) for year in ('2024', '2025', 'all')}
            outside[name][lev] = K.outside(A, account, rules, snap['legs'])
            assert {s['key'] for s in row['layers']['segments']} == {s['key'] for s in e['v5']['layers']['segments']}
            if name in plan['candidates']:
                old = {(t['code'], t['entry']): t for t in Q.S.load('H4', lev)['account']['trades'] if t['side'] > 0}
                new = {(t['code'], t['entry']): t for t in account['trades'] if t['side'] > 0}
                keys = sorted(k for k in old.keys() | new.keys() if old.get(k, {}).get('r', 0) >= 10 or new.get(k, {}).get('r', 0) >= 10)
                paired = []
                for key in keys:
                    before, after = old.get(key), new.get(key)
                    paired.append(dict(code=key[0], entry=key[1],
                        old_r=before['r'] if before else None, new_r=after['r'] if after else None,
                        old_exit=before['exit'] if before else None, new_exit=after['exit'] if after else None,
                        old_why=before['why'] if before else None, new_why=after['why'] if after else None,
                        earlier_exit=bool(before and after and after['exit'] < before['exit']),
                        old_pnl=before['pnl'] if before else None, new_pnl=after['pnl'] if after else None))
                winners[name, lev] = paired
        print('Loss distributions and winner pairs', name, flush=True)
    R.write(OUT / 'evidence.json', e)
    R.write(OUT / 'outside.json', outside)
    R.write(OUT / 'winners.json', {n: {lev: winners[n, lev] for lev in LEVS} for n in plan['candidates']})
    R.write(OUT / 'report_checks.json', dict(selection_end=snap['end'], same_28_segments=True,
        holdout_used=False, annual_inputs_recomputed=True, losses_include_open_marks=True,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024))


def render():
    e, plan, result, outside, winners = [R.P.read(OUT / n) for n in ('evidence.json', 'plan.json', 'result.json', 'outside.json', 'winners.json')]
    names = ['v5', 'H4', *plan['candidates']]
    def p(n, lev='L2.8'):
        return e[n] if lev == 'L2.8' else e[n]['profiles'][lev]
    def pct(x):
        return '缺失' if x is None else f'{x:+.2%}'
    def num(x):
        return '缺失' if x is None else f'{x:.2f}'
    lines = ['# R032：修正亏损超初始1R的执行路径', '',
        '第1段诊断已先提交3e5c15d。原H4/v5完整重放不变，随后按[固定三候选计划](../R032_LOSS/PLAN_CN.md)只改确认仓盘中保护、加仓整体1R保护及联动；选股、其余执行和计分v4固定。逐笔归因见[第1段](../R032_LOSS/DIAGNOSIS_CN.md)，新开关默认关闭。', '',
        '只使用现有2023暖机至2025-12-31冻结面板。2024用2025拟合只是迁移诊断，2025用2024拟合，两年已反复研究，均非独立样本外；静态名单幸存偏差、公开样本偏赢家和chart日期误差保留。2026未读，不拉数据。', '',
        'I将已确认仓q.stop用于开盘/盘中保护；B每次成功加仓后用实际首仓R、累计净现金流、剩余股数及卖出费抬高管理线和有效硬线，原2×请求风险的加仓股数限制保留；IB联动。新线从完成收盘后生效，不能倒用当天最低价。开盘穿过有效线按真实开盘，盘中触及按线，跳空仍可超1R。', '',
        '## 三档匹配度、收益与逐层时点', '',
        '| 系统/档 | v4分 | 相对v5 | 相对H4 | 收益2024/2025 | 日K/信号/成交/仓位/吃到（各/28） |', '|---|---:|---:|---:|---|---|']
    for n in names:
        for lev in LEVS:
            row = p(n, lev)
            a, counts = row['measured']['annual'], row['layers']['annual']['all']['counts']
            lines.append(f"| {n}/{lev} | {row['score']['score']:.2f} | {row['score']['score']-p('v5',lev)['score']['score']:+.2f} | {row['score']['score']-p('H4',lev)['score']['score']:+.2f} | {pct(a['2024']['return'])}/{pct(a['2025']['return'])} | "+'/'.join(str(counts[k]) for k in ('daily','signal','fill','weight','capture'))+' |')
    for n in names:
        lines += ['', f'### {n}', '', *R.layers.render(p(n)['layers'], None if n == 'v5' else p('v5')['layers'])]
    lines += ['', '上述分母共同28段，2025待定3段另报；执行修正没有扩大H4的及时点名上限。逐层行独立计数，相对v5按同段重算，不以吃到更多段抵消收益退步。', '',
        '## 全部亏损多头的R分布', '',
        '| 系统/档 | 入场年 | 笔数 | 平均R | 中位R | P10 | P1 | 超出−1R合计 |', '|---|---|---:|---:|---:|---:|---:|---:|']
    for n in names:
        for lev in LEVS:
            for y, a in p(n, lev)['losses'].items():
                lines.append(f"| {n}/{lev} | {y} | {a['n']} | {a['mean']:.3f} | {a['median']:.3f} | {a['p10']:.3f} | {a['p1']:.3f} | {a['excess_r']:.3f} |")
    lines += ['', '含期末标记亏损的未平仓，R除以各笔实际首仓风险，分位为线性插值。超额合计为sum(min(R+1,0))，是描述账，不是按相同金额下注的收益。段外亏损同口径分年/三档完整保存于evidence.json的outside_losses。', '',
        '| 系统/档 | 段外亏损笔数 | 平均R | 中位 | P10 | P1 | 超额R | 逐日段内/段外R |', '|---|---:|---:|---:|---:|---:|---:|---|']
    for n in names:
        for lev in LEVS:
            a = p(n, lev)['outside_losses']['all']
            d = outside[n][lev]['daily']
            lines.append(f"| {n}/{lev} | {a['n']} | {a['mean']:.3f} | {a['median']:.3f} | {a['p10']:.3f} | {a['p1']:.3f} | {a['excess_r']:.3f} | {d['inside_r']:+.2f}/{d['outside_r']:+.2f} |")
    lines += ['', '## 段内利润变化、集中度及L1收益', '',
        '| 系统/档 | 发生年 | 段内 | 相对H4段内百分点 | 段外 | 融资/期末残差 | 前3笔/净利润 | 去最大单笔收益 | 来源 |', '|---|---|---:|---:|---:|---:|---:|---:|---|']
    for n in names:
        for lev in LEVS:
            for y, a in p(n, lev)['attribution'].items():
                positive = a['inside']+a['outside'] > 0
                tag = '另一种策略' if positive and a['outside_share'] > .5 else '段内为主' if positive else '交易净利润为负'
                lines.append(f"| {n}/{lev} | {y} | {pct(a['inside_return'])} | {(a['inside_return']-p('H4',lev)['attribution'][y]['inside_return'])*100:+.2f} | {pct(a['outside_return'])} | {pct(a['residual_return'])} | {pct(a['top3_share'])} | {pct(a['without_top1_return'])} | {tag} |")
    lines += ['', '段内外按损益发生日分配，再除各自年初权益；空头归段外、融资单列。R用初始风险归一，金额收益有连续本金、仓位及成交路径变化，二者不能互代。前3笔超100%表示其余拖累，负利润时集中度不宜解释为稳定性。去最大单笔是账面敏感度，没有删单再跑。', '',
        '## 原H4至少10R大赢家逐笔变化', '',
        '完整逐笔表在[大赢家对照](WINNERS_CN.md)，包含所有三档原≥10R及新增≥10R身份；缺席没有从分母删除。同票同入场日配对，表中收益差受首仓风险金额及整条账户路径影响，不是只换退出规则的单笔反事实。', '',
        '| 候选/档 | 原≥10R数 | 未成交 | 更早退出 | 变为<10R | 新增≥10R身份 | 原赢家配对净R变化 |', '|---|---:|---:|---:|---:|---:|---:|']
    winlines = ['# R032 大赢家逐笔对照', '', '所有原H4≥10R赢家与各候选新增≥10R赢家的并集。身份=代码+入场日，均为多头；R各除自身实际首仓风险。缺席列“未成交”，不以零收益交易冒称已执行。相对原H4，提前退出不等于整笔R必然较差，完整现金流和金额在winners.json。', '']
    for n in plan['candidates']:
        for lev in LEVS:
            pairs = winners[n][lev]
            old = [r for r in pairs if r['old_r'] is not None and r['old_r'] >= 10]
            lines.append(f"| {n}/{lev} | {len(old)} | {sum(r['new_r'] is None for r in old)} | {sum(r['earlier_exit'] for r in old)} | {sum(r['new_r'] is not None and r['new_r'] < 10 for r in old)} | {sum(r['new_r'] is not None and r['new_r'] >= 10 and (r['old_r'] is None or r['old_r'] < 10) for r in pairs)} | {sum((r['new_r'] or 0)-r['old_r'] for r in old):+.2f} |")
            winlines += [f'## {n}/{lev}', '', '| 代码 | 入场 | H4净R | 新净R | H4退出/原因 | 新退出/原因 | 更早退出 |', '|---|---|---:|---:|---|---|---|']
            for r in pairs:
                winlines.append(f"| {r['code']} | {r['entry']} | {num(r['old_r'])} | {num(r['new_r']) if r['new_r'] is not None else '未成交'} | {r['old_exit'] or '未成交'}/{r['old_why'] or ''} | {r['new_exit'] or '未成交'}/{r['new_why'] or ''} | {'是' if r['earlier_exit'] else '否'} |")
            winlines.append('')
    (OUT / 'WINNERS_CN.md').write_text('\n'.join(winlines).rstrip()+'\n')
    lines += ['', '## 冻结v4分项、硬线和可信检查', '',
        '| 候选 | 原生判定 | 硬线失败 | L1/L2/L2.8相对v5分差 | 去最大增量后净利润增量 | 独立G1 |', '|---|---|---|---|---:|---|']
    for n in plan['candidates']:
        c = result['candidates'][n]
        failures = [f"{x['rule']}:{x.get('year') or '全部'}" for x in c['decision']['checks'] if not x['ok']]
        lines.append(f"| {n} | {c['decision']['status']} | {','.join(failures) or '无'} | "+'/'.join(f"{p(n,lev)['score']['score']-p('v5',lev)['score']['score']:+.2f}" for lev in LEVS)+f" | {p(n)['increment_without_top1']:+.5f} | {'已运行' if n in result['g1'] else '未启动'} |")
    lines += ['', 'credibility_checks固定为positive_all_profiles及positive_without_top1，原生入口在评分与硬线可能达标后才运行；未达标不运行独立G1。实际判定以result.json为准，不改历史v4标准。', '',
        '| 系统 | 年 | 笔数/已平 | 胜率 | 投入盈亏比 | 有效覆盖 | 年分 | 收益/覆盖/盈亏比/胜率/多空分 |', '|---|---|---|---:|---:|---:|---:|---|']
    for n in names:
        for y, a in p(n)['measured']['annual'].items():
            s = p(n)['score']['annual'][y]
            parts = '/'.join(num(s['parts'][k]['score']) for k in ('return','coverage','payoff','win','short'))
            lines.append(f"| {n} | {y} | {a['trades']}/{a['closed']} | {pct(a['win'])} | {num(a['payoff_invested'])} | {pct(a['effective_coverage'])} | {s['score']:.2f} | {parts} |")
    lines += ['', '胜率≤30%即计分满分，收益与盈亏比达到本人也封顶，这些满分不代表行为保真；2024多空样本不足不计。', '',
        '## 认票、机制、月度与消融', '', '| 系统 | 本人名单/成交（各/33） | 首买名单/成交（各/28） | 前五联合偏好/全部多头 |', '|---|---|---|---|']
    for n in names:
        rec, pref = p(n)['recognition'], p(n)['preference']['joint']
        lines.append(f"| {n} | {rec['buys']['available']}/{rec['buys']['same_day_fill']} | {rec['legs']['available']}/{rec['legs']['same_day_fill']} | {pref['inside']}/{pref['total']} |")
    lines += ['', '全部偏好维度的分子/有效数、逐笔认票身份及三档发生率均在evidence.json。偏好沿用PREF_BANDS中央区间，不再拟合。', '',
        '| 机制 | '+' | '.join(names)+' |', '|---|'+'---|'*len(names)]
    for key in p('v5')['diagnostics']:
        cells = []
        for n in names:
            d = p(n)['diagnostics'][key]
            cells.append(d['missing'] if d.get('missing') else f"{d['n']}/{d['denominator']}（{d['rate']:.1%}）")
        lines.append('| '+key+' | '+' | '.join(cells)+' |')
    lines += ['', '| 月 | '+' | '.join(names)+' |', '|---|'+'---:|'*len(names)]
    for month in p('v5')['monthly_returns']:
        lines.append('| '+month+' | '+' | '.join(pct(p(n)['monthly_returns'][month]) for n in names)+' |')
    lines += ['', '| 消融 | 去掉叶 | 来源 | v4分 | 收益24/25 |', '|---|---|---|---:|---|']
    for n, a in result['ablations'].items():
        record = a['result']['record']
        lines.append(f"| {n} | {'.'.join(a['without'])} | {a.get('reused_from') or '原生评测'} | {num(R.scoring.match_score(record,R.profile.load(Q.D.FLOW,selection_only=True))['score'])} | {pct(record['annual']['2024']['return'])}/{pct(record['annual']['2025']['return'])} |")
    lines += ['', '## 情境因素', '', '| 因素 | v5 | H4 | I | B | IB |', '|---|---|---|---|---|']
    for factor, a in plan['context_factors'].items():
        lines.append('| '+factor+' | 冻结原画像 | 第1段全账诊断 | '+' | '.join([a['basis']]*3)+' |')
    lines += ['', '## 执行修正的收益代价', '',
        '三个候选都减少了单笔亏损均值和超出−1R的总量，但全部低于现行v5的验收分。B在H4验收档上增3.58分、收益15.63%/81.28%升至21.01%/93.25%，吃到仍7/28；它的L1收益却从84.73%/24.48%降至37.27%/2.14%，吃到6→4。不能称为三档都更好的版本。I把2025段内贡献180.61%降至54.69%，IB降至136.35%；B也降至171.14%，少9.46个百分点。', '',
        '验收档亏损交易数从987增加为I的1104、B的1137、IB的1172。平均亏损从−1.903R变为−1.464/−1.309/−1.308R，超额−917.05R变为−566.12/−370.86/−423.15R；止损变早后，账户又产生新的入场和亏损，不能把旧超额直接加回权益。', '',
        '大赢家确实受损。原H4验收档51笔≥10R交易中，I/B/IB分别有17/10/21笔提前退出、1/3/2笔未成交，另有19/10/23笔已成交却跌为<10R；原赢家配对R总量分别少309.36/122.80/387.39R。B的APP 2025-11-21从+38.47R变−1R，ASTS 2024-08-05从+24.43R变−1R，CLOV 2024-09-06从+21.08R变−1R，均提前退出。逐笔并集也列新增赢家，不把它们忽略。', '',
        '这些是完整账户路径下的账面比较，R的分母会随实际首仓风险变化，不是固定本金的因果收益。结论限于冻结H4前端与I/B/IB这三套日K执行组合；保护线和预算修正有出处且能减少超额亏损，但本轮没有得到整体转正结果，不否定本人窄止损方法。']
    lines += ['', '## 核验与停止', '',
        '新开关默认关闭的v5/H4完整重放逐字段一致；所有候选逐日名单与原H4相同，21项冻结输入摘要未变；真实2024-09-30和2025-09-30执行前缀及加仓1R实际保护核对见任务目录independent_checks.json。前缀核对不是独立原始数据G1，不改变2024迁移诊断性质。测试、资源与执行勘误见[验证记录](../R032_LOSS/TESTS_CN.md)。', '',
        f"选中：{result['selected'] or '无'}；独立G1：{list(result['g1']) or '未启动'}；没有2026或新数据，不改冻结IE47、v4或已记账历史；没有删除既有文件。无候选转正后按任务停检查点，不自动续轮。", '',
        '## 收尾日志', '',
        'H4全部亏损的加仓管理线贡献−397.13R、确认仓管理延迟−663.72R、跳空−278.06R，五项恒等分解包含利润抵消，不能直接当修复收益。']
    for n in plan['candidates']:
        oldwin = [r for r in winners[n]['L2.8'] if r['old_r'] is not None and r['old_r'] >= 10]
        lines.append(f"{n}的L1/L2.8匹配度{p(n,'L1')['score']['score']:.2f}/{p(n)['score']['score']:.2f}，吃到{p(n,'L1')['layers']['annual']['all']['counts']['capture']}/{p(n)['layers']['annual']['all']['counts']['capture']}段（各/28），验收档亏损均值−1.903→{p(n)['losses']['all']['mean']:.3f}R，原≥10R赢家{sum(r['earlier_exit'] for r in oldwin)}/{len(oldwin)}更早退出、{sum(r['new_r'] is None for r in oldwin)}未成交。")
    lines.append('三候选均未转正，v5保持，按任务停检查点；无独立G1或2026账户，未按结果调参或增加候选。')
    (OUT / 'REPORT_CN.md').write_text('\n'.join(lines)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('evidence', 'render'))
    args = parser.parse_args()
    (evidence if args.action == 'evidence' else render)()
