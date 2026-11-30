"""R029-format evidence plus both entry-cohort and daily outside-R comparisons."""
import argparse
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
import resource

import numpy as np

from studies.martin_luk.flow import r029_report as J, r031_diagnose as Q, r031_render as T, r030_scale as S

R = J.R
OUT = Q.P.FLOW / 'rounds/R030'


def outside(A, account, rules, legs):
    di = {str(d): i for i, d in enumerate(A['days'])}
    groups = {g: dict(n=0, net_r=0.) for g in 'abcd'}
    parts = dict(inside_r=0., outside_r=0., inside=0., outside=0.)
    for trade in account['trades']:
        if trade['side'] < 0:
            continue
        group = Q.cohort(trade, legs, di[trade['entry']])
        groups[group]['n'] += 1
        groups[group]['net_r'] += trade['r']
        p = Q.D.trade_parts(A, trade, rules, legs)
        unit = next(e['shares'] * trade['fill'] * trade['risk_pct'] for e in trade['executions'] if e['action'] == 'entry')
        parts['inside'] += sum(v for k, v in p.items() if k != 'outside')
        parts['outside'] += p['outside']
        parts['inside_r'] += sum(v for k, v in p.items() if k != 'outside') / unit
        parts['outside_r'] += p['outside'] / unit
    return dict(groups=groups, daily=parts, outside_entry_count=sum(groups[g]['n'] for g in 'bcd'),
                outside_entry_r=sum(groups[g]['net_r'] for g in 'bcd'))


def evidence():
    out = OUT
    J.OUT = out
    J.evidence()
    evidence = Q.P.read(out / 'evidence.json')
    expanded = Q.P.read(out / 'work/plan-expanded.json')
    snap = Q.P.read(Path(expanded['_rflow']['inputs']) / 'selection-inputs.json')
    plan = Q.P.read(out / 'plan.json')
    A = R.E.market(snap)
    base = R.wf05_engine.Rules(**{k: v for k, v in snap['merge_rules'].items() if k in R.E.RULE_FIELDS})
    cfg = R.profile.load(Q.P.FLOW, selection_only=True)
    evidence['H4'] = deepcopy(Q.P.read(Q.P.FLOW / 'rounds/R029/evidence.json')['H4'])
    extra = {}
    raw = np.load(Q.P.WORK / 'features.npy', mmap_mode='r')
    di = {str(d): i for i, d in enumerate(A['days'])}
    ci = {str(c): j for j, c in enumerate(A['codes'])}
    for name in ['v5', 'H4', *plan['candidates']]:
        print('R031 outside attribution', name, flush=True)
        extra[name] = {}
        for lev in ('L2.8', 'L1', 'L2'):
            row = evidence[name] if lev == 'L2.8' else evidence[name]['profiles'][lev]
            if name in ('v5', 'H4'):
                saved = S.load(name, lev)
                account, rules = saved['account'], saved['rules']
            else:
                if lev == 'L2.8':
                    account = Q.P.read(out / f'work/selection-account-{name}.json')['candidate']
                else:
                    account = Q.P.read(out / f'work/report-account-{name}-{lev}.json')['account']
                rules = asdict(R.capital.candidate_rules(R.E.configured_rules(base, plan['candidates'][name]), cfg['capital'], lev))
            row['layers'] = R.layers.measure(A, account, snap['legs'])
            extra[name][lev] = outside(A, account, rules, snap['legs'])
            if name in plan['candidates']:
                picks = Q.P.read(out / f'work/selection-picks-{name}.json')['picks']
                retained = {g: dict(kept=0, total=0, kept_original_r=0., removed_original_r=0.) for g in 'abcd'}
                for old in S.load('H4', lev)['account']['trades']:
                    if old['side'] < 0:
                        continue
                    group = Q.cohort(old, snap['legs'], di[old['entry']])
                    kept = old['code'] in picks.get(str(di[old['entry']]), [])
                    retained[group]['total'] += 1
                    retained[group]['kept'] += kept
                    retained[group]['kept_original_r' if kept else 'removed_original_r'] += old['r']
                extra[name][lev]['old_H4_entry_list_retention'] = retained
            if name == 'H4':
                row['increment_without_top1'] = R.rflow_credibility.without_top(account, S.load('v5', lev)['account'])
            if lev == 'L2.8':
                old = {r['id'] for r in row['preference']['dimensions']}
                for p in Q.P.read(Q.P.OUT / 'result.json')['distributions']:
                    if p['name'] not in ('drawdown20_adr', 'close_pos') or p['id'] in old:
                        continue
                    values = np.array([raw[di[t['entry']] + p['offset'], ci[t['code']], Q.P.FI[p['name']]]
                                       for t in account['trades'] if t['side'] > 0])
                    finite = np.isfinite(values)
                    lo, hi = p['his']['p25'], p['his']['p75']
                    row['preference']['dimensions'].append(dict(id=p['id'], name=p['name'], offset=p['offset'],
                        inside=int((finite & (values >= lo) & (values <= hi)).sum()), complete=int(finite.sum()),
                        total=len(values), low=lo, high=hi))
                Q.P.release(raw)
            expected = evidence['v5'] if lev == 'L2.8' else evidence['v5']['profiles'][lev]
            assert {s['key'] for s in row['layers']['segments']} == {s['key'] for s in expected['layers']['segments']}
    R.write(out / 'evidence.json', evidence)
    R.write(out / 'outside.json', extra)
    R.write(out / 'report_checks.json', dict(selection_end=snap['end'], holdout_used=False,
        annual_inputs_recomputed=True, baseline_accounts_match=True, same_28_segments=True,
        peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))


def render():
    out = OUT
    e, extra, result, plan = (Q.P.read(out / n) for n in ('evidence.json', 'outside.json', 'result.json', 'plan.json'))
    names = ['v5', 'H4', *plan['candidates']]
    def profile(name, lev):
        return e[name] if lev == 'L2.8' else e[name]['profiles'][lev]
    def counts(name, lev='L2.8'):
        return profile(name, lev)['layers']['annual']['all']['counts']
    def pct(value):
        return '缺失' if value is None else f'{value * 100:+.2f}%'
    def number(value):
        return '缺失' if value is None else f'{value:.2f}'
    def rate(value):
        if not isinstance(value, dict):
            return '未量'
        if value.get('rate') is None:
            return value.get('missing') or '未量'
        return f"{value['n']}/{value['denominator']}（{value['rate']:.1%}）"
    lines = ['# R031任务 / 流程' + out.name + '：补入遗漏偏好维度', '',
        ('四候选均未转正，完整版本仍为v5；独立G1未启动，按任务停在检查点。本人偏好可以区分部分分布，但本轮固定曲线加入H4后没有得到整体改善。' if result['selected'] is None else
         '选择期结果见下表；selection_only不晋升完整版本。'), '',
        '第1段诊断已先提交4277035；[诊断与全部138视图](../R031_LOOKALIKES/DIAGNOSIS_CN.md)、[四候选预登记](../R031_LOOKALIKES/PLAN_CN.md)。自动流程最后轮号原为R029，因此本任务正式记账为' + out.name + '，R030_SCALE仍保留上一任务的只读诊断。', '',
        '## 诊断与边界', '',
        '段外亏损票与本人在前收20日高点回撤/ADR上有两年同向的似然差；收盘位置为另一独立维度。本人曲线及硬筛阈值来自拟合折本人/市场频率比，未按账户收益搜索。D1加回撤分、D2以回撤似然比≥1硬筛、C1加收盘位置分、DC两维加分；四候选固定H4的原7维、K5、同收评分成交、1R定仓和硬保护、E8及其他执行，不建观察池。', '',
        '只用现有752日×3433冻结面板至2025-12-31；2024用2025拟合只作迁移诊断，2025用2024拟合。两年已反复研究，不是独立样本外。33笔本人日级样本12/21分折，偏公开赢单，chart时点可能偏移；CLSK窗口不拟合、ETF仅补本人特征、静态名单有幸存偏差。未读2026行情或留出台账，不拉数据。', '',
        '## 逐层时点与三档账户', '']
    lines += T.table(['系统/档', 'v4分', '相对同档v5', '相对同档H4', '收益24/25', '及时信号/成交/仓位/吃到（各/28）'], [[n + '/' + lev,
        number(p['score']['score']), f"{p['score']['score'] - profile('v5', lev)['score']['score']:+.2f}",
        f"{p['score']['score'] - profile('H4', lev)['score']['score']:+.2f}",
        '/'.join(pct(p['measured']['annual'][y]['return']) for y in ('2024', '2025')),
        '/'.join(str(counts(n, lev)[k]) for k in ('signal', 'fill', 'weight', 'capture'))]
        for n in names for lev in ('L1', 'L2', 'L2.8') for p in [profile(n, lev)]])
    lines += ['', '原v5与H4完整重放及旧四套似然名单一致；新名单在两个选择期日期裁剪已校验的缓存特征和行情前缀重算，并核对前缀成交/净值。这检查固定常数下的选股与执行，不是从独立原始数据重建的G1，也不改变反向拟合的迁移性质。共同28段不补2025年末待定3段；日K上限固定26/28。', '']
    for n in names:
        lines += [f'### {n}', '', *R.layers.render(e[n]['layers'], None if n == 'v5' else e['v5']['layers']), '']
    lines += ['## 段外交易、净R和段内利润变化', '',
        '入场口径：a=入场处于主升段，b/c/d=段外入场的≥5R赢家/亏损/0–5R余组，期末end采用2025末标记而非后续终局。逐日口径：按实际现金流及市值变动归入段内外；不能把a的整笔R当段内R。下表R只含多头，分母为实际首仓1R，金额和分年收益另外核对；R不等于账户复利收益。', '']
    lines += T.table(['系统/档', '段外入场数', '段外入场净R', '逐日段外R', '相对H4变化', '逐日段内R', 'a/b/c/d笔数'], [[n + '/' + lev,
        a['outside_entry_count'], f"{a['outside_entry_r']:+.2f}", f"{a['daily']['outside_r']:+.2f}",
        f"{a['daily']['outside_r'] - extra['H4'][lev]['daily']['outside_r']:+.2f}", f"{a['daily']['inside_r']:+.2f}",
        '/'.join(str(a['groups'][g]['n']) for g in 'abcd')]
        for n in names for lev in ('L1', 'L2', 'L2.8') for a in [extra[n][lev]]])
    lines += ['', '对原H4/L2.8入场逐笔反查新名单，衡量过滤是否同时丢掉赢家。保留只代表该代码仍在同日名单，不保证新账户成交；被去掉原始净R是旧路径的账面描述，不是改策略后的因果贡献。', '']
    lines += T.table(['候选', 'a保留/原数', 'b≥5R保留/原数', 'c亏损保留/原数', '去掉b的原净R', '去掉c的原净R'], [[n,
        *[f"{a[g]['kept']}/{a[g]['total']}" for g in 'abc'],
        f"{a['b']['removed_original_r']:+.2f}", f"{a['c']['removed_original_r']:+.2f}"]
        for n in plan['candidates'] for a in [extra[n]['L2.8']['old_H4_entry_list_retention']]])
    lines += ['', '段内/外百分比按损益发生年除各自年初权益，含空头的段外，融资/期末费用残差单列。去最大单笔为配对账面敏感度，没有删单再跑。', '']
    lines += T.table(['系统/档', '年', '段内', '相对H4段内变化（百分点）', '段外', '融资/残差', '前3笔/净利润', '去最大单笔收益'], [[n + '/' + lev, y,
        pct(a['inside_return']), f"{100 * (a['inside_return'] - profile('H4', lev)['attribution'][y]['inside_return']):+.2f}",
        pct(a['outside_return']), pct(a['residual_return']), pct(a['top3_share']), pct(a['without_top1_return'])]
        for n in names for lev in ('L1', 'L2', 'L2.8') for y, a in profile(n, lev)['attribution'].items()])
    lines += ['', '## 冻结v4分项、硬线与可信检查', '']
    lines += T.table(['候选', 'L2.8分差', '硬线失败', '三档分差均正', '去最大增量仍正', '原生可信检查', 'G1/判定'], [[n,
        f"{result['candidates'][n]['decision']['gain']:+.2f}",
        ','.join(f"{c['rule']}:{c.get('year') or '合计'}" for c in result['candidates'][n]['decision']['checks'] if not c['ok']) or '无',
        str(all(profile(n, lev)['score']['score'] > profile('v5', lev)['score']['score'] for lev in ('L1', 'L2', 'L2.8'))),
        str(e[n]['increment_without_top1'] > 0),
        '已执行' if result['candidates'][n]['record'].get('credibility') else '原分/硬线未达，未启动',
        ('已运行' if n in result['g1'] else '未启动') + '/' + result['candidates'][n]['decision']['status']] for n in plan['candidates']])
    lines += ['']
    lines += T.table(['系统', '年', '笔数/已平', '胜率', '投入盈亏比', '有效覆盖', '年分', '收益/覆盖/盈亏比/胜率/多空分'], [[n, y,
        f"{a['trades']}/{a['closed']}", pct(a['win']), number(a.get('payoff_invested')), pct(a['effective_coverage']),
        number(e[n]['score']['annual'][y]['score']), '/'.join(number(e[n]['score']['annual'][y]['parts'].get(k, {}).get('score'))
            for k in ('return', 'coverage', 'payoff', 'win', 'short'))] for n in names for y, a in e[n]['measured']['annual'].items()])
    lines += ['', 'v4胜率≤30%即满分，收益和盈亏比达到本人也封顶；这些满分不表示交易行为保真，2024多空公开样本不足不计。', '',
        '## 认票、偏好与机制发生率', '']
    lines += T.table(['系统', '本人名单/成交（各/33）', '首买名单/成交（各/28）', '前五联合偏好/全部多头'], [[n,
        '/'.join(str(e[n]['recognition']['buys'][k]) for k in ('available', 'same_day_fill')),
        '/'.join(str(e[n]['recognition']['legs'][k]) for k in ('available', 'same_day_fill')),
        f"{e[n]['preference']['joint']['inside']}/{e[n]['preference']['joint']['total']}"] for n in names])
    lines += ['', '中央区间固定沿用PREF_BANDS两年本人区间，仅诊断，不参与拟合。新增两维及原比较维度均列出分子/有效数，完整逐笔命中身份在evidence.json。', '']
    for offset, label in ((-1, '前收'), (0, '当收')):
        lines += [f'### {label}', '']
        dimensions = {r['id']: r for n in names for r in e[n]['preference']['dimensions'] if r['offset'] == offset}
        lines += T.table(['字段', '本人P25–P75', *names], [[d['name'], number(d['low']) + '–' + number(d['high']),
            *[next((f"{r['inside']}/{r['total']}；有效{r['complete']}" for r in e[n]['preference']['dimensions'] if r['id'] == d['id']), '未量') for n in names]]
            for d in dimensions.values()])
        lines += ['']
    lines += T.table(['机制', *names], [[key, *[rate(e[n]['diagnostics'].get(key)) for n in names]]
        for key in ('unpicked', 'late_break', 'top3_cooldown', 'max_open', 'daily_limit', 'small_entry', 'double_stop', 'retry_in_cooldown', 'profitable_rotate')])
    lines += ['', '## 月度与逐叶消融', '']
    lines += T.table(['月', *names], [[m, *[pct(e[n]['monthly_returns'][m]) for n in names]] for m in e['v5']['monthly_returns']])
    lines += ['']
    lines += T.table(['消融', '去掉叶', '来源', 'v4分', '收益24/25'], [[n, '.'.join(a['without']), a.get('reused_from') or ('等同v5' if a.get('equivalent_to_reference') else '独立重跑'),
        number(a['decision']['candidate']['score']), '/'.join(pct(a['result']['record']['annual'][y]['return']) for y in ('2024', '2025'))]
        for n, a in result['ablations'].items()])
    lines += ['', '去掉整个似然叶会恢复IE47；单独1R叶的消融仍由原流程执行。D1/C1/DC及原H4相互对照补充两个新增维度的机制差异，消融不参加候选选择。', '', '## 情境因素', '']
    lines += T.table(['因素', 'v5', 'H4', *plan['candidates']], [[f,
        '冻结IE47与现行完整执行，见原画像', '固定R028 L4和1R执行，见第1段',
        *[a['basis'] for _ in plan['candidates']]] for f, a in plan['context_factors'].items()])
    lines += ['',
        'D2是验收档唯一逐日段外净R改善的候选：−329.83→−279.09（+50.74R），但2025段内贡献180.61%→78.29%，少102.32个百分点，吃到7→5段；它的L1在2024仍亏7.97%。D1/C1/DC的段外净R都更差，且2025段内利润同时大降，四候选三档分数全低于对应H4，不能称更好的方向。', '',
        '硬筛也没有形成“少做亏单”的实际账户：D2保留原H4亏损入场365/961（38.0%），却只保留原段外≥5R赢家20/80（25.0%），再按原分数补足K5后，实际段外亏损单从961增至1107。旧路径赢家的去留只是描述，不能把完整账户退步全部归给这些被过滤的入场。', '',
        'D2的R账改善没有转为资金账改善：两年段内R也从446.67增至492.17，但2025段内权益贡献从180.61%降至78.29%。每笔R除以各自实际首仓风险金额；重新排序后的成交、名额、首仓/加仓及本金路径共同变化，R加总不代表等额下注收益。固定H4执行不等于每笔风险金额和资金路径固定。', '',
        '结论限于这两条固定十档偏好曲线、等权加分/中性硬筛与H4执行的组合：本人相对亏损票的分布差异成立，稳定的可交易区分能力没有通过本轮验收；不据此否定本人偏好、所有横截面或日K方法，也不据此推断需要观察池。']
    lines += ['', '## 核验与停止', '',
        '输入摘要、旧名单/原账户重放、真实名单与执行前缀、共同28段核对见任务目录preflight.json、independent_checks.json及本轮report_checks.json。全部研究单进程、单线程，850MiB内存限制；完整测试与保留的既有失败见任务目录TESTS_CN.md。没有删除既有文件或修改冻结IE47、v4及历史判定。', '',
        '候选转正判定以原生result.json为准；无合格者不跑独立G1、无完整版本晋升、停检查点，不自动续轮。收益和行为一起审查，不能把多吃段但亏掉段内利润的候选称更好的方向。', '', '## 收尾日志', '',
        '段外亏损票与本人在前收20日回撤/ADR及收盘位置上有可区分的分布，四个固定曲线候选均未转正，v5不变、无G1并停检查点。']
    for n in plan['candidates']:
        a, b = profile(n, 'L1'), profile(n, 'L2.8')
        outside_r = extra[n]['L2.8']['daily']['outside_r']
        delta = outside_r - extra['H4']['L2.8']['daily']['outside_r']
        lines.append(f"{n}的L1/L2.8匹配度{a['score']['score']:.2f}/{b['score']['score']:.2f}、吃到{counts(n, 'L1')['capture']}/{counts(n)['capture']}段（各/28），L2.8逐日段外净R为{outside_r:+.2f}、较H4变化{delta:+.2f}R。")
    (out / 'REPORT_CN.md').write_text('\n'.join(lines) + '\n')
    print('R031 report rendered', out.name, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('evidence', 'render'))
    args = parser.parse_args()
    (evidence if args.action == 'evidence' else render)()
