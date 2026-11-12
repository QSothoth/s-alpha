"""Render a round's required context comparisons from selection-only summaries."""
import argparse
import json
from pathlib import Path

from studies.trader_replication.rflow import context

FLOW = Path(__file__).resolve().parent/'flow'


def value(row, name, scale=1):
    item = row[name]
    median = item['median']
    return '缺失' if median is None else f"{median*scale:.2f}（{item['available']}/{item['n']}）"


def years(summary, render, half='year'):
    return '；'.join(f'{year} '+render(summary['groups'][f'{year}/{half}/long']['v4'])
                    for year in ('2024','2025'))


def factor(summary, name):
    if name == 'F0':
        return f"公开台账 {summary['sample']['trader']} 条，模拟成交 {summary['sample']['v4']} 笔；公开样本偏赢单"
    if name == 'F1':
        return years(summary, lambda r: f"个股距 EMA21 {value(r['stock'], 'ext_ema21_adr')}，"
                     f"上升 {r['stock']['stages']['上升']}/{r['stock']['available']}，"
                     f"同伴上升 {r['peer']['stages']['上升']}/{r['peer']['available']}，"
                     f"QQQ 下跌 {r['market']['stages']['下跌']}/{r['market']['available']}，"
                     f"个股扰动稳定 {r['stock']['stable']}/{r['stock']['stability_n']}")
    if name == 'F2':
        parts=[]
        for year in ('2024','2025'):
            for half in ('H1','H2'):
                r=summary['groups'][f'{year}/{half}/long']['v4']
                parts.append(f"{year}{half} {value(r['stock'],'ext_ema21_adr')}")
        return '；'.join(parts)
    if name == 'F3':
        return years(summary, lambda r: f"成交额分位 {value(r,'turnover_pct',100)}，ADR 分位 {value(r,'adr_pct',100)}")
    if name == 'F4':
        return years(summary, lambda r: f"止损宽度/ADR {value(r,'stop_adr')}，日线触及 {r['stop_touched']['yes']}/{r['stop_touched']['n']}，重入 {r['reentered_10']['yes']}/{r['reentered_10']['n']}")
    if name == 'F5':
        return years(summary, lambda r: f"多头 {r['n']} 笔，入场后持仓数中位 {value(r,'held')}")
    if name == 'F6':
        return years(summary, lambda r: f"冻结名单 {r['in_snapshot']['yes']}/{r['in_snapshot']['n']}，暖机 {r['warmed']['yes']}/{r['warmed']['n']}")
    if name == 'F7':
        return years(summary, lambda r: f"入场日跳空/ADR {value(r,'gap_today_adr')}，"
                     f"前日跳空/ADR {value(r,'gap_previous_adr')}，相对量 {value(r,'relative_volume')}")
    if name == 'F8':
        returns=summary['monthly']['v4_equity_return']
        return f"月收益见下表（{len(returns)} 月）；本人无有出处的月收益"
    return '证据不足：新增因素尚无可核实画像'


def main(round_id):
    if not round_id.startswith('R') or not round_id[1:].isdigit():
        raise ValueError('expected a numbered round')
    folder=FLOW/'rounds'/round_id
    plan=json.loads((folder/'plan.json').read_text(encoding='utf-8'))
    result=json.loads((folder/'result.json').read_text(encoding='utf-8'))
    candidates=list(plan['candidates'])
    base=json.loads((FLOW/'stage-profile-selection.json').read_text(encoding='utf-8'))
    summaries={name:json.loads((folder/f'context-{name}.json').read_text(encoding='utf-8')) for name in candidates}
    lines=[f'# {round_id}：选择期结果与情境对照','',
           '本人公开交易偏向赢单且不完整；下表只比较 2024–25 已知数据。'
           '每笔已知日交易各配一只同池同日股票，样本量和缺失随因素分列。'
           '数值括号是有效数 / 总数；本表不改变五项匹配度。','',
           '| 版本 | 两年平均匹配度 | 相对 v4 | 2024 匹配度 | 2025 匹配度 | 独立 G1 |',
           '|---|---:|---:|---:|---:|---|']
    first=result['candidates'][candidates[0]]['decision']['reference']
    lines.append(f"| v4 | {first['score']:.2f} | — | {first['annual']['2024']['score']:.2f} | "
                 f"{first['annual']['2025']['score']:.2f} | 既有版本通过 |")
    for name in candidates:
        decision=result['candidates'][name]['decision']; score=decision['candidate']; g1=result.get('g1',{}).get(name,{})
        qualified = (decision.get('gain') is not None and decision['gain'] >= decision['min_gain'] - 1e-12
                     and all(check['ok'] for check in decision['checks']))
        missing_g1 = ('未核验（诊断候选）' if name in plan.get('diagnostic_candidates', []) else
                      '未核验（未被选中）' if qualified else '未核验（未达转正门槛）')
        lines.append(f"| {name} | {score['score']:.2f} | {decision['gain']:+.2f} | "
                     f"{score['annual']['2024']['score']:.2f} | {score['annual']['2025']['score']:.2f} | "
                     f"{'通过' if g1.get('passed') else '未通过' if g1 else missing_g1} |")
    lines += ['', '| 消融 | 去掉的组件 | 两年平均匹配度 | 相对 v4 |', '|---|---|---:|---:|']
    for name, row in result.get('ablations', {}).items():
        decision=row['decision']
        note = '（等同当前版本，未重跑）' if row.get('equivalent_to_reference') else ''
        lines.append(f"| {name} | {'.'.join(row['without'])}{note} | "
                     f"{decision['candidate']['score']:.2f} | {decision['gain']:+.2f} |")
    diagnostics = plan.get('diagnostic_candidates', [])
    diagnostic_note = (f"诊断候选 {'、'.join(diagnostics)} 不自动转正；诊断结果不代表否定相应方向。"
                       if diagnostics else '')
    lines += ['', f"流程选中：{result.get('selected') or '无'}。" + diagnostic_note, '',
              '| 因素 | 当前 v4 | '+' | '.join(candidates)+' |',
              '|---|'+'---|'*(len(candidates)+1)]
    for name in context.factor_ids():
        cells=[name, factor(base,name), *(factor(summaries[c],name) for c in candidates)]
        lines.append('| '+' | '.join(cells)+' |')
    lines += ['', '日线触及止损价不表示在成交后触发；特别是收盘入场，多数日内最低价发生在入场前。'
              '本人无可核实的完整止损、持仓和月收益，不能补值。F1 同伴为相关走势近似，'
              '不是行业分类；市场对象同日配对无法识别偏好。', '',
              '下表每格为笔数 / 同票月内重复数 / 同票相邻入场间隔中位（交易日） / 月收益。', '',
              '| 月份 | v4 | '+' | '.join(candidates)+' |',
              '|---|'+'---:|'*(len(candidates)+1)]
    base_months=base['monthly']['v4_equity_return']
    for month in base_months:
        values=[]
        for summary in (base, *(summaries[c] for c in candidates)):
            metrics=summary['monthly']['v4'].get(month, {})
            ret=summary['monthly']['v4_equity_return'].get(month)
            interval=metrics.get('median_interval')
            values.append(f"{metrics.get('trades',0)} / {metrics.get('repeat_entries',0)} / "
                          f"{interval if interval is not None else '缺失'} / "
                          f"{f'{ret:+.1%}' if ret is not None else '缺失'}")
        lines.append('| '+month+' | '+' | '.join(values)+' |')
    diagnosis=json.loads((FLOW/'rounds/R004/diagnostic-evidence.json').read_text(encoding='utf-8'))
    leg_maps={c:{row['key']:row for row in result['candidates'][c]['record']['per_leg_diagnostic']}
              for c in candidates}
    lines += ['', '| R004 段 | v4 首要原因 | '+' | '.join(candidates)+' |',
              '|---|'+'---|'*(len(candidates)+1)]
    for row in diagnosis['missing_segments']:
        cells=[row['key'], row['reason']]
        for name in candidates:
            item=leg_maps[name].get(row['key'])
            cells.append((f"{item['layer']}：{item['reason']}；峰前持有 {item['peak_held']}" if item else '缺失'))
        lines.append('| '+' | '.join(cells)+' |')
    lines += ['', 'R004 的名额挡单、早买被洗和买晚按原日期的状态见 '
              '[选择期画像](../../STAGE_PROFILE_CN.md)。逐候选分年、半年及多空细目见同目录 '
              '`context-<候选>.json`；已无效日期窗口仍记缺失。',
              '每项候选与其组件消融使用同一个冻结选择期和当前版本；详细分数、硬线与 G1 凭据见 `result.json`。', '']
    report=folder/'REPORT_CN.md'
    with report.open('x',encoding='utf-8') as stream:
        stream.write('\n'.join(lines))
    context.validate_report(report,plan)
    print('wrote',report)


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('round')
    args=parser.parse_args()
    main(args.round)
