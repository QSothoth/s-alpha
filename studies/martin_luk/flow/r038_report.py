"""Render R038 from saved, verified selection-period artifacts."""
import argparse

from studies.martin_luk.flow import r038_ladder as D

P, R, OUT = D.P, D.R, D.OUT
PARTS = ('return', 'coverage', 'payoff', 'win', 'short')


def parts(row, year):
    return '/'.join('缺失' if row['score']['annual'][year]['parts'][k]['score'] is None else
                    f"{row['score']['annual'][year]['parts'][k]['score']:.4f}" for k in PARTS)


def contribution(row):
    return {k: sum(a['parts'][k]['score'] * a['parts'][k]['weight'] / a['included_weight'] / 2
                   for a in row['score']['annual'].values() if a['parts'][k]['score'] is not None) for k in PARTS}


def diagnostic():
    data = R.P.read(OUT / 'diagnosis.json')
    cases = data['cases']
    lines = ['# R038 第1段：持有阶梯与再买资格', '',
        '28段实际首次成交日均等于段首，0→0′掉分为零；D25分年86.228331/64.614610分，缺口确实集中在2025收益与覆盖。',
        '无再买阶梯最大掉分是首仓E6c止损12.010618分，其次首次收盘破EMA9为11.017259分；3R/5R再掉3.897564分。',
        '这不是所有日K执行的上限：1r仍含事后峰后终点，86.65不能当作可交易候选；真正D25为75.42。', '',
        '沿用R036完整池、37条有日期/54条公开记录及全部28段，非本人423/940笔完整账户。计划见[DIAGNOSTIC_PLAN_CN.md](DIAGNOSTIC_PLAN_CN.md)。', '',
        '## 阶梯（L2.8连续账户）', '',
        '0与0′保持R036首个扣费净浮盈收盘一次加至30%；1–3只加入表述中的固定原始止损、EMA与分批。4直接引用D25，确认/后续加仓及其预算抬止损、排名再买等一并作为残差；不能将3→4说成单一规则效应。', '',
        '1–3的r列允许退出次日后同段内日K买点再试，不受H4资格/排名；仍用事后段窗及峰后终点。非段多头和空头单位管理、费用/借券/融资与0相同。', '']
    order = ('0', '0p', '1', '2', '3', '4')
    previous = None
    rows = []
    for key in order:
        row = cases[key]
        score = row['score']['score']
        retry = cases.get(key + 'r')
        rows.append([key.replace('0p', '0′'), f'{score:.6f}', '—' if previous is None else f'{score-previous:+.6f}',
            row['layers']['annual']['all']['counts']['capture'],
            '—' if retry is None else f"{retry['score']['score']:.6f}/{retry['layers']['annual']['all']['counts']['capture']}",
            '—' if retry is None else f"{retry['score']['score']-score:+.6f}"])
        previous = score
    P.table(lines, ['层', 'v4', '比前级分差', '吃到/28', '池内再买分/段', '再买补回'], rows)
    lines += ['', '分项依次为收益/覆盖/投入盈亏比/胜率/空头，均为各项原始0–100分，不能直接相加；年度权重2024为90、2025为100。', '']
    P.table(lines, ['层/年', '年度v4', '收益', '有效覆盖', '吃到', '笔/已平', '分项'],
        [[key + '/' + y, f"{row['score']['annual'][y]['score']:.6f}", f"{a['return']:+.2%}", f"{a['effective_coverage']:.2%}",
          row['layers']['annual'][y]['counts']['capture'], f"{a['trades']}/{a['closed']}", parts(row, y)]
         for key, row in cases.items() for y, a in row['measured']['annual'].items()])
    lines += ['', '## 逐段金额与capture差（上限(ii)减D25）', '',
        '金额单位为初始权益1，按损益发生日含真实成交费；跨年的SOFI拆年。按两年段内金额差降序，连续复利使后段金额还包含此前本金路径差，不能把绝对金额排序全解释成该段自己的规则损失；capture差不受这种本金放大直接影响。', '']
    P.table(lines, ['段', '上限24/25金额', 'D25 24/25金额', '差额24/25', '上限/D25 capture', 'capture差'],
        [[g['key'], '/'.join(f"{g['upper_amount'][y]:+.6f}" for y in P.YEARS),
          '/'.join(f"{g['d25_amount'][y]:+.6f}" for y in P.YEARS),
          '/'.join(f"{g['amount_gap'][y]:+.6f}" for y in P.YEARS),
          f"{g['upper_capture']:.6f}/{g['d25_capture']:.6f}", f"{g['capture_gap']:+.6f}"] for g in data['segment_gaps']])
    total = sum(sum(g['amount_gap'].values()) for g in data['segment_gaps'])
    top = data['segment_gaps'][:5]
    lines += ['', f"前五段为{'、'.join(g['key'] for g in top)}，合计金额差{sum(sum(g['amount_gap'].values()) for g in top):.6f}，占净段内差{total:.6f}的{sum(sum(g['amount_gap'].values()) for g in top)/total:.2%}。",
        'RGTI、QBTS、AMD等capture已满但金额仍差很大，说明金额还受分批、加仓和前序复利影响；不能只凭金额差说未吃到这些段。TEM/CRCL/PL则是首仓洗出后没有后续入场。', '',
        '## 再买是否混入认票损失', '',
        '代码链为r036_benchmark.full_book → r034_diagnose.oracle_book(a)：只在段首注入本人首次入场，之后保留H4原订单；H4是basic资格后按似然取全市场前5，故第0级后续并没有完整注入“已认识这只票”。', '',
        'raw买点为收盘越前日高，或日内触EMA9/21而收盘收复；它们是原话的简化日K代理，未还原盘中越前K、均线斜率/阻力/支撑重合及3%不追。表中空仓指当日收盘新单前；退出日已退出、当天成交前视为空，同收卖买的统计和阶梯次日重试须区分。', '']
    counts = data['retries']['counts']
    lines += [f"D25段内提前退出{counts['exits']}次；退出以后共{counts['signals']}个买点股票日，其中空仓{counts['flat_signals']}、实际成交{counts['flat_filled']}；未前5共{counts['flat_not_top5']}，细分basic合格但排名外{counts['flat_eligible_ranked_out']}、basic不合格{counts['flat_ineligible']}。不能把资格缺失全称为纯排名。", '']
    P.table(lines, ['段', '提前退出次数', '全部/空仓买点', '空仓前5/订单/成交', '空仓合格排名外/不合格'],
        [[g['key'], sum(x['key'] == g['key'] for x in data['retries']['exits']),
          f"{len(all_rows)}/{len(flat)}", f"{sum(x['h4_top5'] for x in flat)}/{sum(x['offered'] for x in flat)}/{sum(x['filled'] for x in flat)}",
          f"{sum(x['h4_basic'] and not x['h4_top5'] for x in flat)}/{sum(not x['h4_basic'] for x in flat)}"]
         for g in data['entries'] for all_rows in [[x for x in data['retries']['signals'] if x['key'] == g['key']]]
         for flat in [[x for x in all_rows if not x['holding']]]])
    lines += ['', '逐日完整明细（所有段，不仅三只）：', '']
    P.table(lines, ['段', '日', '买点', '当收新单前持仓', 'H4 basic/前5/订单/成交', '前次退出'],
        [[x['key'], x['day'], '/'.join(x['points']), x['holding'],
          '/'.join(str(x[k]) for k in ('h4_basic', 'h4_top5', 'offered', 'filled')), x['last_exit']] for x in data['retries']['signals']])
    lines += ['', '## 结论与下一段', '',
        '只修最大的首仓止损损失，但保留窄止损，修复“错了快砍后无法再试”的衔接；不放宽止损，不再做强势先卖变体。再买主线须按买点及资格分别测，不删掉完整池的亏笔和空单。',
        '收益/覆盖为主要判断：新增小亏会提升冻结胜率项、降低固定三笔空头的占比项，不能只看总分。D25的空头缺口约3.81总分点，本轮不新增空单拿不回，更多多头可能继续恶化。',
        '当前无候选结果；本诊断提交后才预登记。首个systemd --user scope因无用户bus未启动计算，改系统scope后正常；不是指纹中止或重选。', '']
    (OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('diagnostic',))
    globals()[parser.parse_args().action]()
