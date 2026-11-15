"""Render R039 registered research artifacts without rerunning accounts."""
import argparse

from studies.martin_luk.flow import r039_execute as X
from studies.martin_luk.flow.r038_report import contribution, parts

P, R, OUT = X.P, X.R, X.OUT


def score(row):
    return row['score']['score']


def captured(row):
    return row['layers']['annual']['all']['counts']['capture']


def stage_a():
    data = R.P.read(OUT / 'stage_a.json')
    base, candidate = data['PE']['L2.8'], data['A1']['L2.8']
    delta = {k: contribution(candidate)[k] - contribution(base)[k] for k in P.PARTS}
    lines = ['# R039 A段结果与B段诊断依据', '',
        f"修正后的A1验收{score(candidate):.6f}、吃到{captured(candidate)}/28；PE {score(base):.6f}、{captured(base)}/28。固定回退PE，不再加候选或调缓冲。第0级约80但没有在L2.8越80，继续B段是本轮用户明确授权。", '',
        '首次实现受试仓硬止损优先级阻挡，旧产物及纠正经过见[ERRATA_CN.md](ERRATA_CN.md)；以下仅列纠正后的同一A1。', '']
    P.table(lines, ['执行/档', 'v4', '吃到/28', '收益24/25', '再买笔数'],
        [[n + '/' + lev, f'{score(r):.6f}', captured(r), '/'.join(f"{r['measured']['annual'][y]['return']:+.2%}" for y in P.YEARS), r['retry_entries']]
         for n, profiles in data.items() for lev, r in profiles.items()])
    P.table(lines, ['相对PE加权分项', *P.PARTS, '收益+覆盖', '固定胜率项后v4'],
        [['A1', *[f'{delta[k]:+.6f}' for k in P.PARTS], f"{delta['return'] + delta['coverage']:+.6f}", f"{score(candidate) - delta['win']:.6f}"]])
    P.table(lines, ['执行/档/年', '年度分', '分项：收益/覆盖/盈亏比/胜率/空头'],
        [[n + '/' + lev + '/' + y, f"{r['score']['annual'][y]['score']:.6f}", parts(r, y)]
         for n, profiles in data.items() for lev, r in profiles.items() for y in P.YEARS])
    lines += ['', 'A2未登记，理由见PLAN。A1盘中止损与收盘路径/分批/预算线相互影响，失败仅限本1%代理及PE组合；不否定原话或日K全部执行。约70笔且同段择优，不对0.2分提供稳定性或显著性承诺。', '']
    (OUT / 'A_REPORT_CN.md').write_text('\n'.join(lines))


def diagnosis():
    data = R.P.read(OUT / 'diagnosis.json')
    zero = R.P.read(OUT / 'stage_a.json')['PE']
    checks = R.P.read(OUT / 'diagnosis_checks.json')
    lines = ['# R039 B段：入场阶梯诊断（候选前）', '',
        '执行固定PE；第1级仅使用完整本人票池的固定票名，全年因果触发，不注入本人日期，不用段窗；退出次日起P/E池内再买不重新排名、无期限。第2级在本诊断中移除票名限制但尚未增加再买名单。',
        f"池共{len(checks['pool_names'])}只，含无日期记录；ETF TQQQ是池成员，但冻结原生/H4触发不产生该ETF订单。全部28段、54条/37有日期记录均保留在第0级；第1级改变入场同时也改变小亏/空单日期与样本数，分差是相邻系统差，不冒称单一长单入场净因果效应。", '',
        '三列执行rules完整相同：都用H4底座D25执行；生成原生信号时仍使用原生规则。H4 K5仍是全市场冻结排名后过滤本人池，不在子池重新选K5。', '']
    P.table(lines, ['入场/档', '0级分/段', '1级分/段', '1−0', '2级无名单分/段', '2−1'],
        [[name + '/' + lev, f"{score(zero[lev]):.6f}/{captured(zero[lev])}",
          f"{score(v['1']):.6f}/{captured(v['1'])}", f"{score(v['1'])-score(zero[lev]):+.6f}",
          f"{score(v['2']):.6f}/{captured(v['2'])}", f"{score(v['2'])-score(v['1']):+.6f}"]
         for name, profiles in data.items() for lev, v in profiles.items()])
    P.table(lines, ['入场/档/级/年', '年度分', '收益', '笔/已平', '分项：收益/覆盖/盈亏比/胜率/空头'],
        [[name + '/' + lev + '/' + level + '/' + y, f"{row['score']['annual'][y]['score']:.6f}",
          f"{a['return']:+.2%}", f"{a['trades']}/{a['closed']}", parts(row, y)]
         for name, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()
         for y, a in row['measured']['annual'].items()])
    lines += ['', '逐段capture相邻差在验收档列出；金额受前序本金复利影响，不把金额差混作该段自身的纯掉分。', '']
    P.table(lines, ['段', '0 capture', *[f'{n} 1/capture差(1−0)/2/差(2−1)' for n in data]],
        [[g['key'], f"{g['capture']:.6f}", *[
            '/'.join(f'{v:.6f}' for v in (a['capture'], a['capture']-g['capture'], b['capture'], b['capture']-a['capture']))
            for name in data for a, b in [(data[name]['L2.8']['1']['layers']['segments'][i], data[name]['L2.8']['2']['layers']['segments'][i])]]]
         for i, g in enumerate(zero['L2.8']['layers']['segments'])])
    lines += ['', '诊断证明第0级改善没有自动翻译到因果选票：即使限定本人票名，触发时点与持有仍会掉段；移到全市场还叠加资金竞争和段外损失。下一段只把真实已买且被洗出的票转成因果再买名单，不能从未买过的TEM/CRCL等自动进入名单；上游漏认仍是上限。', '']
    (OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines))


def final():
    data = R.P.read(OUT / 'execution.json')
    diag = R.P.read(OUT / 'diagnosis.json')
    component = R.P.read(OUT / 'components.json')
    baselines = R.P.read(OUT / 'baseline_checks.json')['cases']
    rotations = R.P.read(OUT / 'replay_checks.json')['retry_rotations']
    ownbase = {'R': {l: r['2'] for l, r in diag['H4'].items()},
               'RS': component, 'RU': {l: r['2'] for l, r in diag['U'].items()}}
    lines = ['# R039：约80的第0级与再买名单的因果翻译', '',
        '第0级验收仍未过80：PE 79.804320、22/28；A1 77.533042、20/28，按预登记回退PE。A1修复两次工程作用域问题，候选与1%参数均未变，旧产物保留；细节见[A段](A_REPORT_CN.md)及[勘误](ERRATA_CN.md)。',
        '第2级最高RU 52.930803、7/28，低于v5 57.566639；R/RS为44.295765/45.213903、7/5段，2025均亏。三个固定候选全部完成，无合格晋升、无独立G1或2026回放。', '',
        '诊断先行见[DIAGNOSIS_CN.md](DIAGNOSIS_CN.md)，先提交后[B段预登记](B_PLAN_CN.md)。完整池仍是54公开/37有日期、全部28段，不是本人423/940笔账户；选择年反复使用、跨年似然迁移均非样本外。', '',
        '## 三级总表及相邻掉分', '',
        '第0级各候选共用PE喂票锚点；第1级固定本人票名、全年自己的触发、无限期池内PE再买；第2级全市场、真实洗出后20交易日且EMA9>EMA21的因果名单。第0级仍有未来段窗，第1级仅票名事后，均不能晋升。相邻差还含小亏/空头样本、日期及资金竞争变化，不冒称单一规则净因果效应。', '']
    P.table(lines, ['候选/档', '0级分/段', '1级分/段', '1−0', '2级分/段', '2−1'],
        [[name + '/' + lev, f"{score(v['0']):.6f}/{captured(v['0'])}",
          f"{score(v['1']):.6f}/{captured(v['1'])}", f"{score(v['1'])-score(v['0']):+.6f}",
          f"{score(v['2']):.6f}/{captured(v['2'])}", f"{score(v['2'])-score(v['1']):+.6f}"]
         for name, profiles in data.items() for lev, v in profiles.items()])
    lines += ['', '## 第2级相对原基线与组件', '',
        'R对照H4同执行无名单；RS对照S同执行无名单；RU对照并集同执行无名单。S只排序原生信号，名单是新的执行衔接；用两者联动的总代价判断，不能用池内分数替代全市场结果。', '']
    P.table(lines, ['候选/档', 'v5分/段', 'H4分/段', '自身无名单分/段', '名单增分/增段', '完整相对v5', '年度收益24/25', 'accept'],
        [[n + '/' + lev, f"{score(baselines['v5-' + lev]):.6f}/{captured(baselines['v5-' + lev])}",
          f"{score(baselines['H4-' + lev]):.6f}/{captured(baselines['H4-' + lev])}",
          f"{score(ownbase[n][lev]):.6f}/{captured(ownbase[n][lev])}",
          f"{score(v['2'])-score(ownbase[n][lev]):+.6f}/{captured(v['2'])-captured(ownbase[n][lev]):+d}",
          f"{score(v['2'])-score(baselines['v5-' + lev]):+.6f}",
          '/'.join(f"{v['2']['measured']['annual'][y]['return']:+.2%}" for y in P.YEARS), v['2']['decision']['status']]
         for n, profiles in data.items() for lev, v in profiles.items()])
    lines += ['', 'RU验收较自身无名单增4.192705分但吃到仍7段；RS较S无名单掉8.640365分且6→5段；R掉1.321023分且8→7段。原生+似然排序本身的S/L2.8为53.854268、6段，依然低于v5；不另升为第四候选。', '',
        '## 分年五项与加权相邻贡献', '', '分项依次为收益/覆盖/按投入盈亏比/胜率/空头，原始0–100分，不能直接相加；2024有效权重90、2025为100。第0级三候选完全相同仍各列，避免以L2过80替代L2.8验收。', '']
    P.table(lines, ['候选/档/级/年', '年度v4', '笔/已平', '收益', '胜率', '投入盈亏比', '分项'],
        [[n + '/' + lev + '/' + level + '/' + y, f"{row['score']['annual'][y]['score']:.6f}", f"{a['trades']}/{a['closed']}",
          f"{a['return']:+.2%}", f"{a['win']:.2%}", f"{a['payoff_invested']:.4f}", parts(row, y)]
         for n, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()
         for y, a in row['measured']['annual'].items()])
    P.table(lines, ['候选/档/相邻', *P.PARTS, '贡献合计'],
        [[n + '/' + lev + '/' + lo + '→' + hi, *[f'{delta[k]:+.6f}' for k in P.PARTS], f'{sum(delta.values()):+.6f}']
         for n, profiles in data.items() for lev, levels in profiles.items() for lo, hi in (('0', '1'), ('1', '2'))
         for delta in [{k: contribution(levels[hi])[k]-contribution(levels[lo])[k] for k in P.PARTS}]])
    lines += ['', '## 全市场再买实际代价', '',
        '额外成交专指r039_retry；原单与名单同日重合优先保留原单，另列自然重合成交。金额单位初始权益1，按损益发生年含成交费；额外单融资不单独分摊。slot-days为每日收盘实际占位，equity-days为每日收盘市值/权益之和，capital-days为市值之和；不把这些存量占用等同因果机会成本。', '']
    P.table(lines, ['候选/档/年', '额外/自然重合笔', '额外段内/段外净额', 'slot-days', 'capital-days', 'equity-days'],
        [[n + '/' + lev + '/' + y, f"{a['entries']}/{a['overlap_entries']}", f"{a['inside']:+.6f}/{a['outside']:+.6f}",
          a['slot_days'], f"{a['capital_days']:.6f}", f"{a['equity_days']:.6f}"]
         for n, profiles in data.items() for lev, levels in profiles.items() for y, a in levels['2']['retry']['annual'].items()])
    P.table(lines, ['候选/档', '额外成交', '机会/原单重合信号', '拒单原因', '名单峰值', '额外单触发旋仓/退出整笔损益'],
        [[n + '/' + lev, row['retry']['extra_entries'], f"{row['retry']['opportunities']}/{row['retry']['native_overlap_signals']}",
          '、'.join(k + ':' + str(v) for k, v in row['retry']['rejection_counts'].items() if k != 'filled'), row['retry']['max_list'],
          f"{len(rotations[n+'-'+lev])}/{sum(t['pnl'] for t in rotations[n+'-'+lev]):+.6f}"]
         for n, profiles in data.items() for lev, levels in profiles.items() for row in [levels['2']]])
    lines += ['', 'R/RU验收额外单段内贡献为0、额外入场也都在段窗外；RS有12笔额外入场在段窗内，额外段内净额2024 +0.116902、2025 +0.367068，两年+0.483970。R/RS/RU验收额外单自身段外净额+0.083075/−0.411473/−0.019836；这既不等于完整账户段外增量，也不包括原单被替代、资金路径及融资的因果损失。中途沟通误将R/RU的0泛化到RS，实际统计一直正确，本报告按逐项独立复核值纠正。',
        'B_PLAN“不挤出原持仓”的文字承诺错误，见ERRATA：冻结旋仓仍生效。验收24/75/15次额外单触发rotate，被旋交易退出时整笔损益+0.274600/+0.633817/+0.158588；不是仅当日收益，也不是“少赚了多少”。只保留顺序优先和原名额，未按结果添加禁旋仓。', '',
        '## 段内外、集中度与不加杠杆', '']
    P.table(lines, ['候选/档/级/年', '段内贡献', '段外贡献', '融资/余项', '前3笔/净利', '去最大单笔收益', '全期峰敞口'],
        [[n + '/' + lev + '/' + level + '/' + y, f"{a['inside_return']:+.2%}", f"{a['outside_return']:+.2%}",
          f"{a['residual_return']:+.2%}", f"{a['top3_share']:.2%}", f"{a['without_top1_return']:+.2%}", f"{row['peak_gross']:.4f}"]
         for n, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()
         for y, a in row['attribution'].items()])
    lines += ['', '低净利或亏损时集中度比例可大于100%或为负，保留有符号分母；RU验收2025段内+144.40%、段外−129.62%、融资−8.38%，去最大单笔后为−34.76%。L1三个候选均无年度收益优势，不能以高杠杆单档分数掩盖。', '',
        '## 逐层时点与逐段相邻差', '']
    P.table(lines, ['候选/档/级', '日K上限', '及时信号', '及时成交', '≥10%仓位', '实际吃到'],
        [[n + '/' + lev + '/' + level, *[row['layers']['annual']['all']['counts'][k] for k in ('daily', 'signal', 'fill', 'weight', 'capture')]]
         for n, profiles in data.items() for lev, levels in profiles.items() for level, row in levels.items()])
    first = data['R']['L2.8']['0']['layers']['segments']
    P.table(lines, ['段', '0 capture', *[n + ' 1/capture差(1−0)/2/差(2−1)' for n in data]],
        [[g['key'], f"{g['capture']:.6f}", *[
          '/'.join(f'{v:.6f}' for v in (a['capture'], a['capture']-g['capture'], b['capture'], b['capture']-a['capture']))
          for n in data for a, b in [(data[n]['L2.8']['1']['layers']['segments'][i], data[n]['L2.8']['2']['layers']['segments'][i])]]]
         for i, g in enumerate(first)])
    lines += ['', '以下是每段对总v4覆盖项的加权分点相邻变化，正为加分、负为掉分，可逐列加总到对应覆盖分项；收益/盈亏比/胜率/空头由整份账户决定，没有唯一的逐段可加分摊。', '']
    def leg_points(row, index):
        g = row['layers']['segments'][index]
        y = g['key'].split(':')[1][:4]
        a = row['score']['annual'][y]
        n = sum(q['key'].split(':')[1].startswith(y) for q in first)
        return min(1., max(0., g['capture'])/.5)*100 * a['parts']['coverage']['weight']/a['included_weight']/2/n
    P.table(lines, ['段', *[n + ' 覆盖分点1−0/2−1' for n in data]],
        [[g['key'], *[f"{leg_points(data[n]['L2.8']['1'],i)-leg_points(data[n]['L2.8']['0'],i):+.6f}/"
                       f"{leg_points(data[n]['L2.8']['2'],i)-leg_points(data[n]['L2.8']['1'],i):+.6f}" for n in data]]
         for i, g in enumerate(first)])
    lines += ['', '## 冻结门槛、验证和结论边界', '',
        'credibility_checks: ["positive_all_profiles", "positive_without_top1"]。positive_without_top1是相对v5按交易身份配对、去最大金额增量，和上表去最大单笔年度收益不同。', '']
    P.table(lines, ['候选', '相对v5三档增分', '三档同正', '验收去最大增量后金额', '去最大仍正', 'G1'],
        [[n, '/'.join(f"{score(levels['2'])-score(baselines['v5-'+lev]):+.6f}" for lev, levels in profiles.items()),
          all(score(levels['2']) > score(baselines['v5-'+lev]) for lev, levels in profiles.items()),
          f"{profiles['L2.8']['2']['increment_without_top1']:+.6f}", profiles['L2.8']['2']['increment_without_top1'] > 0, '未启动']
         for n, profiles in data.items()])
    lines += ['', '均未超过v5/L2.8，更未达到80；即使某L2在原生accept_by_score显示eligible，验收档和可信条件不成立，仍不跑独立G1、不晋升。原始第0级目标没有完成为“过80”，本轮只证明PE在本样本约80、该A1代理更差；不等于所有日K执行的封顶。',
        'R038证明确有“已认识的池票再买被前5挡住”的执行缺口；本轮把它翻译成“自己买过且洗出”的因果名单后，首仓来源与资金竞争仍限制可达性。这个20日+趋势+P/E版本在完整账户未成功，不能据池内结果宣称观察池已经有效，也不否定原话的强势票持续观察。',
        '台账只由R036受限reader提取选择期，21项输入与原摘要一致；只用日K、无新数据、未改IE47/v4/已记账历史。两次源码指纹重开及旧产物、最终测试/独立算术/9账户重放/真实截断和独立Codex凭据见[SELF_REVIEW_CN.md](SELF_REVIEW_CN.md)。', '',
        '## 收尾日志（五句）', '',
        '第0级PE验收79.80、22/28，A1 77.53、20/28，未过80，按授权继续B。',
        '第1级H4/原生/并集57.86/68.44/68.74、10/9/11段，较第0级掉21.95/11.36/11.06；第2级无名单45.62/44.87/48.74、8/4/7段，再掉12.24/23.57/20.00。',
        '因果名单验收R/RS/RU额外168/646/71笔，额外段外净额+0.0831/−0.4115/−0.0198初始权益、额外旋仓24/75/15次，资金和名额代价未换来一致改善。',
        '三级验收R为79.80→57.86→44.30、吃到22→10→7；RS为79.80→68.65→45.21、22→10→5；RU为79.80→68.74→52.93、22→11→7，三档全表见上。',
        '没有候选在第2级超过v5/L2.8 57.57，停本任务，不独立G1、不晋升、不push/PR。', '']
    (OUT / 'REPORT_CN.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('stage_a', 'diagnosis', 'final'))
    globals()[parser.parse_args().action]()
