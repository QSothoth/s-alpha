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


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('stage_a', 'diagnosis'))
    globals()[parser.parse_args().action]()
