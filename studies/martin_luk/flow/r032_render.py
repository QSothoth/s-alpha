"""Render the fixed R032 stop-loss attribution."""
from studies.martin_luk.flow import r032_loss as Q


def main():
    data = Q.R.P.read(Q.OUT / 'diagnosis.json')
    lines = ['# R032 第1段：亏损为什么超过初始1R', '',
        '只读重放H4/L2.8与v5/L2.8，成交及净值与原账户逐字段一致。所有多头先核对现金流，以下只汇总净R<0，包括2025末未平仓标记亏损；分年按入场年。方法先固定于[诊断预登记](DIAGNOSTIC_PLAN_CN.md)，逐笔管理线、硬线、加仓和五项分解见diagnosis.json。', '',
        '## 任务书现象核对', '',
        'H4段外c组961笔，均值−1.90718R、中位−1.04468R、P10−4.24208R、P1−8.34676R、最差−27.91274R；36.84%低于−1.2R，超出−1R合计−897.72699R，总净亏损−1832.79716R。任务书P1约−8.82R与线性插值分位不同，本报告统一numpy默认线性分位；其余现象吻合。', '',
        '## 所有亏损多头的分布', '',
        '| 系统 | 入场年 | 笔数 | 平均R | 中位 | P10 | P1 | 最差 | 总净R | 超出−1R合计 |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for label, system in data['systems'].items():
        for year, row in system['annual'].items():
            a = row['losses']
            lines.append(f"| {label}/L2.8 | {year} | {a['n']} | {a['mean']:.3f} | {a['median']:.3f} | {a['p10']:.3f} | {a['p1']:.3f} | {a['worst']:.3f} | {a['net_r']:.3f} | {a['excess_r']:.3f} |")
    lines += ['', '## 五项恒等分解', '',
        '初始仓及加仓批次按FIFO分配各次卖出。止损成交先按当时管理线估价，再拆管理线至硬线或收盘、硬线至跳空开盘。其余包括分批卖、换仓、均线退出、期末估值及全部买卖费用。每笔五项之和等于原净R，笔数为该项非零的交易数，不能跨项相加。正值是实际路径中的利润抵消，不删去。', '',
        '| 系统/年 | 初始仓管理线n/R | 加仓管理线n/R | 收盘管理延迟n/R | 跳空n/R | 其他n/R |',
        '|---|---|---|---|---|---|']
    for label, system in data['systems'].items():
        for year, row in system['annual'].items():
            lines.append(f'| {label}/{year} | ' + ' | '.join(f"{row['components'][k]['n']}/{row['components'][k]['net_r']:+.3f}" for k in Q.COMPONENTS) + ' |')
    lines += ['', '初始仓在管理线的亏损每笔不超过1R，抬高管理线可产生正数。加仓项量额外股数在管理线上的损益；第3项也包含已确认仓盘中仍使用较低硬线的差，不能只数action=close_stop。第4项只从实际硬线至开盘价，不把管理线至硬线的同一段重复算作跳空。五项是账面恒等分解，不是五个互不影响的策略反事实，也不能把第2至4项直接除以897.73R称超额亏损占比。', '',
        '| 系统/年 | 已确认延迟R | 未确认延迟R | 加仓次数:笔数/净R | 加仓价距管理线中位% | 加仓交易预算/实际首仓R中位 |',
        '|---|---:|---:|---|---:|---:|']
    for label, system in data['systems'].items():
        for year, row in system['annual'].items():
            adds = '；'.join(f"{k}:{v['n']}/{v['net_r']:.2f}" for k, v in row['adds'].items())
            lines.append(f"| {label}/{year} | {row['confirmed_delay_r']:+.3f} | {row['unconfirmed_delay_r']:+.3f} | {adds} | {row['add_distance_pct']['median']:.3f} | {row['actual_budget_r']['median']:.3f} |")
    lines += ['', '| 系统/年 | 最终路径 | 笔数 | 整笔净R | 管理延迟R |', '|---|---|---:|---:|---:|']
    for label, system in data['systems'].items():
        for year in ('2024', '2025', 'all'):
            rows = [r for r in system['rows'] if year == 'all' or r['entry'].startswith(year)]
            for why in sorted({r['why'] for r in rows}):
                group = [r for r in rows if r['why'] == why]
                lines.append(f"| {label}/{year} | {why} | {len(group)} | {sum(r['net_r'] for r in group):+.3f} | {sum(r['components']['close_delay'] for r in group):+.3f} |")
    lines += ['', '下表的加仓至最终止损距离只取最终路径为stop/gap_stop/close_stop的亏损交易，各加仓批次等权。以加仓价为分母，正数表示下跌；包含最终止损前已经分批卖掉部分的批次，因此是路径距离，非逐批剩余风险。', '',
        '| 系统/年 | 批次数 | 加仓至最终管理线中位% | 加仓至实际止损价中位% | 加入股数/首仓股数中位 | 费用合计R |', '|---|---:|---:|---:|---:|---:|']
    for label, system in data['systems'].items():
        for year in ('2024', '2025', 'all'):
            rows = [r for r in system['rows'] if year == 'all' or r['entry'].startswith(year)]
            pairs = [(r, a) for r in rows if r['why'] in Q.STOPS for a in r['adds']]
            line = Q.np.median([(a['price']-r['exits'][-1]['stop'])/a['price']*100 for r, a in pairs])
            actual = Q.np.median([(a['price']-r['exits'][-1]['price'])/a['price']*100 for r, a in pairs])
            size = Q.np.median([r['added_initial_multiple'] for r in rows if r['add_count']])
            lines.append(f"| {label}/{year} | {len(pairs)} | {line:.3f} | {actual:.3f} | {size:.3f} | {-sum(r['fees_r'] for r in rows):+.3f} |")
    lines += ['', '## 日K成交假设，以wf05_engine为准', '',
        '1. 开盘先检查live_stop。开盘穿线按实际开盘价全部退出，action=gap_stop，不假设能在止损价成交。已确认仓如果还在close_window内，live_stop仍是fill−probe_hard_mult×初始每股R，忽略已经抬高的q.stop。H4该倍数1，v5为2。',
        '2. 当日最低价触及live_stop则按该线成交，action=stop；默认stop_slip_r=0，买卖费用另扣。止损与3R/5R分批同日时，只有开盘已越过的分批价可以先成交，否则先止损。收盘新入场在当日日内处理之后，不能被当天更早的最低价止损。',
        '3. confirmed_close_stop=true时，已确认仓收盘低于q.stop按实际收盘价退出，action=close_stop；未确认仓则比较stop0。收盘价若先跌穿更低的硬线，日内stop已先执行，不能再算一次收盘退出。',
        '4. 加仓只在完成收盘后执行，止损线只能从下个交易日保护。try_proof用q.risk_budget限新增股数；初始预算固定为2×请求风险×批次权益，没有随H4的一倍定仓/保护自动改成实际首仓1R。单票或总仓位限额使实际首仓更小时，预算除实际首仓R还可能大于2。',
        '5. 首次确认按proof_stop=fill抬至原入场价；后续加仓以当日低点及已有止损较高者限风险。confirmed_close_stop仍使该管理线只在收盘检查，盘中使用原硬线。proof_trail切到21EMA的收盘退出与climax等路径仍按原实现，未据它们重写历史。', '',
        '## 主要来源和可修边界', '']
    h = data['systems']['H4']['annual']['all']
    lines += [f"H4全部亏损多头中，加仓在管理线的净贡献{h['components']['added_stop']['net_r']:+.2f}R，收盘管理延迟{h['components']['close_delay']['net_r']:+.2f}R，其中已确认仓{h['confirmed_delay_r']:+.2f}R；跳空{h['components']['gap']['net_r']:+.2f}R。不能将总亏损统称为‘1R止损失效’：额外股数、管理线只收盘执行和真实开盘穿线是不同路径。",
        '可检验的修正限于已确认仓盘中挂单执行管理线，以及加仓时使整体在有效止损线的最大亏损不超过实际首仓1R；参数1取任务书及标准风险预算，不从收益选。跳空仍按开盘成交，不设虚假1R封顶。两项必须分开和联动比较，并逐笔核对原≥10R赢家是否更早退出；本段尚未运行这些候选。', '',
        f"来源21项冻结输入摘要前后不变；原H4段外c组逐笔与R031完全相同，全部多头现金流核对通过。峰值RSS {data['checks']['peak_rss_mib']:.2f}MiB，单进程、单线程、850MiB限制。2026未读，无新数据，无独立G1。"]
    (Q.OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines) + '\n')


if __name__ == '__main__':
    main()
