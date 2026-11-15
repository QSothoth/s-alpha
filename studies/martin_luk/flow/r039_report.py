"""Render R039 registered research artifacts without rerunning accounts."""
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


if __name__ == '__main__':
    stage_a()
