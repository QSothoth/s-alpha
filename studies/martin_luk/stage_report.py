"""Render Martin selection-period context summaries."""


def number(item, scale=1, digits=2):
    value = item.get('median')
    return '—' if value is None else f"{value*scale:.{digits}f} (n={item['available']})"


def share(value, total):
    return f'{value}/{total} ({value/total:.0%})' if total else '—'


def render(summary, reference='v4', summary_name='stage-profile-selection.json'):
    sample = summary['sample']
    lines = [
        '# Martin 的情境画像：2024–25 选择期', '',
        '本画像只用于评测和设计，不是策略输入。2026 是已反复查看的留出*，在下一轮候选固定前不读取其画像。',
        f"公开台账有 {sample['trader']} 条选择年记录，其中 {sample['trader_precision'].get('window', 0)} 条只有日期窗口，"
        f"{sample['excluded_undated']} 条跨全部年份没有入场日。v4 有 {sample['v4']} 笔模拟成交。"
        '公开样本偏向赢单且不完整；以下差异只是描述，不代表本人的完整行为或因果关系。',
        '每笔已知日记录各配一只同池同日股票，样本小且单次抽样不稳定。均使用入场前一晚。'
        '名单是 2026 年快照，有幸存者偏差。', '',
        '固定公式、数据范围和时间规则见 [预登记](STAGE_PREREG_CN.md)。'
        '全部按年、半年及多空分列的分布见 [摘要凭据](stage-profile-selection.json)。', '',
        '## F1：市场、个股与同伴', '',
        '距离数值为（收盘 ÷ EMA21 − 1）÷ ADR20，越大表示越延伸。四档只是方便与旧试算比较。'
        '本人及 v4 的“配对”分别按各自交易日抽样，分母为有效对象数。', '',
        '| 年份 | 样本 | 笔数 | 个股距 EMA21 中位 | 个股上升 | 同伴覆盖 | 同伴上升 | QQQ 下跌 |',
        '|---|---|---:|---:|---:|---:|---:|---:|']
    names = [('trader', '本人'), ('trader_base', '本人配对'), ('v4', 'v4'), ('v4_base', 'v4 配对')]
    for year in ('2024', '2025'):
        group = summary['groups'][f'{year}/year/long']
        for key, title in names:
            row = group[key]
            stock, peer, market = row['stock'], row['peer'], row['market']
            lines.append(f"| {year} | {title} | {row['n']} | {number(stock['ext_ema21_adr'])} | "
                         f"{share(stock['stages']['上升'], stock['available'])} | {peer['available']}/{row['n']} | "
                         f"{share(peer['stages']['上升'], peer['available'])} | "
                         f"{share(market['stages']['下跌'], market['available'])} |")
    if 'calendar' in summary:
        lines += ['', '同日对所有股票相同的指数状态使用日历基准。日历每个交易日计一次，'
                  '其状态取前一交易日收盘；入场组按笔数计，同一天多笔会重复计数。'
                  '比例的分母为状态有效数，缺失为总数与有效数之差。', '',
                  '| 年份 | 对象 | 样本 | 有效 / 总数 | 上升 | 松动 | 下跌 | 修复 |',
                  '|---|---|---|---:|---:|---:|---:|---:|']
        for year in ('2024', '2025'):
            group = summary['groups'][f'{year}/year/long']
            for name, title in (('market', 'QQQ'), ('iwm', 'IWM')):
                calendar = summary['calendar'][year][name]
                rows = [('日历', calendar['n'], calendar['available'],
                         {key: value['count'] for key, value in calendar['stages'].items()})]
                rows += [(label, group[key]['n'], group[key][name]['available'],
                          group[key][name]['stages']) for key, label in (('trader', '本人多头'), ('v4', 'v4 多头'))]
                for label, total, available, counts in rows:
                    cells = ' | '.join(share(counts[state], available) for state in ('上升', '松动', '下跌', '修复'))
                    lines.append(f'| {year} | {title} | {label} | {available}/{total} | {cells} |')
        lines += ['', '日 K 扫描范围宽度尚无阶段划分，以下保留连续值，按相同时点对照：', '',
                  '| 年份 | 日历宽度中位 | 本人多头宽度中位 | v4 多头宽度中位 |',
                  '|---|---:|---:|---:|']
        for year in ('2024', '2025'):
            group = summary['groups'][f'{year}/year/long']
            lines.append(f"| {year} | {number(summary['calendar'][year]['scope_width'], digits=0)} | "
                         f"{number(group['trader']['scope_width'], digits=0)} | {number(group['v4']['scope_width'], digits=0)} |")
    lines += ['', '本人与同池同日样本的市场状态必然相同，不能用它检验市场状态偏好。'
              '这里的 QQQ 与试算所用流动池等权指数不同，市场比例不能直接判一致。'
              '个股上升比例与试算方向相近；同伴采用更严格的完整历史和扫描范围，覆盖较低，'
              '2024 年的比较只作弱线索。', '',
              '| 年份 | 样本 | 个股 BOS 中位 | 个股 CHoCH 中位 | 个股扰动稳定 | 同伴扰动稳定 |',
              '|---|---|---:|---:|---:|---:|']
    for year in ('2024', '2025'):
        group = summary['groups'][f'{year}/year/long']
        for key, title in names:
            row = group[key]; stock, peer = row['stock'], row['peer']
            lines.append(f"| {year} | {title} | {number(stock['smc_bos'])} | {number(stock['smc_choch'])} | "
                         f"{share(stock['stable'], stock['stability_n'])} | {share(peer['stable'], peer['stability_n'])} |")
    lines += ['', '稳定性只改变当晚收盘 ±1%，保持过去价格和同伴成员不变；这不是独立未来验证。'
              'B4_PCT2 是既有冻结日历，未改写。本人自己的逐笔名单与新仓反馈不可重建；'
              '下表宽度是日 K 扫描范围，不是 B4 过滤池。v4 的反馈只用当晚之前已成熟的新仓。', '',
              '| 年份 | 样本 | 日线扫描范围宽度中位 | 最近五笔新仓两日内止损比例中位 |',
              '|---|---|---:|---:|']
    for year in ('2024', '2025'):
        for key, title in [('trader','本人'),('v4','v4')]:
            row=summary['groups'][f'{year}/year/long'][key]
            lines.append(f"| {year} | {title} | {number(row['scope_width'], digits=0)} | "
                         f"{number(row['recent_early_stop_rate'], scale=100, digits=0)} |")
    lines += ['', '## F2：按半年核对', '',
              '| 时段 | 样本 | 多头笔数 | 个股距 EMA21 中位 | ADR 池内分位中位 |',
              '|---|---|---:|---:|---:|']
    for year in ('2024','2025'):
        for half in ('H1','H2'):
            group=summary['groups'][f'{year}/{half}/long']
            for key,title in names:
                row=group[key]
                lines.append(f"| {year} {half} | {title} | {row['n']} | "
                             f"{number(row['stock']['ext_ema21_adr'])} | {number(row['adr_pct'],100,0)} |")
    lines += ['', '年度个股延伸的本人－配对差异两年同向，v4 的中位延伸两年均高于本人；'
              '半年样本很小且方向并非各半年度都一致，不视为确定结论。'
              '2024 年无公开空单，2025 年仅三笔，空头阶段不能用两年一致性筛选。', '',
              '## F3 与 F7：票档和事件代理', '',
              '| 年份 | 样本 | 成交额中位（百万美元） | 成交额分位中位 | ADR 分位中位 | 入场日跳空 / ADR 中位 | 前一日跳空 / ADR 中位 | 入场日相对量中位 |',
              '|---|---|---:|---:|---:|---:|---:|---:|']
    for year in ('2024','2025'):
        group=summary['groups'][f'{year}/year/long']
        for key,title in names:
            row=group[key]
            lines.append(f"| {year} | {title} | {number(row['dollar_vol20_M'],digits=0)} | "
                         f"{number(row['turnover_pct'],100,0)} | {number(row['adr_pct'],100,0)} | "
                         f"{number(row['gap_today_adr'])} | {number(row['gap_previous_adr'])} | "
                         f"{number(row['relative_volume'])} |")
    lines += ['', f"账户倍数以 2024 年初为 1，按公开 2024 年收益累乘，2025 年初估算为 "
              f"{summary['account_multiple_estimate']['2025']:.2f} 倍；不是实际资金流水。"
              '当日跳空和相对量是事后标签，不代表入场时已知。财报数据未使用。', '',
              '## F4：止损与日内先后', '',
              '| 年份 | 样本 | 止损宽度 / ADR 中位 | 当日日线触及 | 触及后收盘回到止损有利侧 | 止损后 10 日内再入场 |',
              '|---|---|---:|---:|---:|---:|']
    for year in ('2024','2025'):
        group=summary['groups'][f'{year}/year/long']
        for key,title in [('trader','本人'),('v4','v4')]:
            row=group[key]; touched=row['stop_touched']; recovered=row['stop_recovered']; retry=row['reentered_10']
            lines.append(f"| {year} | {title} | {number(row['stop_adr'])} | "
                         f"{share(touched['yes'],touched['n'])} | {share(recovered['yes'],recovered['n'])} | "
                         f"{share(retry['yes'],retry['n'])} |")
    lines += ['', '本人多数记录缺少可核实的入场价或止损价，不能判断是否触及或收回。'
              'v4 许多多头按收盘入场：当天最低价可能在入场之前出现，表中的触及不等于成交后止损或被洗。'
              '日 K 不能还原盘中先后；同池股票没有实际入场与止损，相关基准缺失。', '',
              '## F5 与 F8：出手和月度收益', '',
              '本人月度数据来自不完整公开交易，不能与 v4 笔数解释为完整账户节奏。'
              '本人没有可核实的逐日出场，无法计算同时持仓；v4 入场后持仓数中位为 '
              f"2024 年 {number(summary['groups']['2024/year/long']['v4']['held'],digits=0)}、"
              f"2025 年 {number(summary['groups']['2025/year/long']['v4']['held'],digits=0)}。"
              '月份重复入场及相邻入场间隔列在摘要凭据；本人月度收益无出处，不作收益对照。', '',
              '| 月份 | 本人公开笔数 | v4 笔数 | v4 同票月内重复入场 | v4 月收益 |',
              '|---|---:|---:|---:|---:|']
    monthly=summary['monthly']
    for month, ret in monthly['v4_equity_return'].items():
        own=monthly['v4'].get(month, {}); his=monthly['trader'].get(month, {})
        lines.append(f"| {month} | {his.get('trades', 0)} | {own.get('trades', 0)} | "
                     f"{own.get('repeat_entries', 0)} | {ret:+.1%} |")
    lines += ['', '## F6：R004 未覆盖段的状态', '',
              '状态取实际首次成交、名额挡单，或没有成交时的首个可核实扫描日期之前一晚。'
              '面板首日只是上市时间上界；暖机为至少 201 个交易日。', '',
              '| 段 | R004 原因 | 对照日 | QQQ | 同伴 | 个股 | 同伴数 | 暖机 |',
              '|---|---|---|---|---|---|---:|---|']
    for row in summary['segment_context']:
        lines.append(f"| {row['key']} | {row['reason']} | {row['day']} | {row['market'] or '缺失'} | "
                     f"{row['peer'] or '缺失'} | {row['stock'] or '缺失'} | {row['peer_count'] or 0} | "
                     f"{'足够' if row['warmed'] else '不足' if row['warmed'] is False else '缺失'} |")
    lines += ['', 'SMR、TSLA、ACHR 有日线，R004 已证实扫描或过滤通过但未点名；'
              'CRCL 面板首日接近其 2025-06 上市，暖机不足。ETF 补充日线只限获批五只，'
              '本人 2026 ETF 交易留待留出报告，不添加进股票池。', '',
              '## 可用证据和边界', '',
              '个股距 EMA21 的连续值是下一轮候选线索。是否采用仍取决于预登记后的完整账户对照、'
              '逐组件消融、独立 G1 与现有接受规则。原话中的市况表述是偏好，不新增绝对硬线；'
              '阶段不进入五项匹配度。',
              '市场状态另用日历比较；本人反馈、本人止损触及、本人持仓数和本人月收益缺证据。'
              '名单宽度和新仓反馈的具体口径在其他指标首次计算后补充，单独作为描述，不用于本轮候选选择。',
              f"v4 逐笔账户 SHA256 `{summary['sources']['account_sha256']}`，"
              f"台账 SHA256 `{summary['sources']['ledger_sha256']}`，"
              f"R004 诊断 SHA256 `{summary['sources']['diagnosis_sha256']}`。"
              '原始模拟账户只留本机，复算需 R003 的选择期逐笔凭据。',
              f"程序峰值 RSS {summary['max_rss_kib']/1024:.1f} MiB。"
              '首版将一条月份窗口误作入场日，其摘要保留为 `stage-profile-selection-before-feedback.json`，不用于选择。', '']
    result = '\n'.join(lines)
    if reference != 'v4':
        result = result.replace('个股上升比例与试算方向相近；同伴采用更严格的完整历史和扫描范围，覆盖较低，2024 年的比较只作弱线索。',
                                '与旧试算比较时须区分定义、时点和同伴覆盖范围。')
        result = result.replace(
            '年度个股延伸的本人－配对差异两年同向，v4 的中位延伸两年均高于本人；',
            '年度个股延伸的本人、配对和当前版本差异见上表；')
        result = result.replace('2024 年无公开空单，2025 年仅三笔，空头阶段不能用两年一致性筛选。',
                                '空头样本及覆盖见摘要，须按两年分别核对。')
        result = result.replace('v4 许多多头按收盘入场：', '对于按收盘入场的多头，')
        result = result.replace('个股距 EMA21 的连续值是下一轮候选线索。',
                                '是否存在可用候选，须按当前画像逐年核对。')
        result = result.replace('原话中的市况表述是偏好，不新增绝对硬线；',
                                '本画像所引市况表述是偏好；')
        result = result.replace('名单宽度和新仓反馈的具体口径在其他指标首次计算后补充，单独作为描述，不用于本轮候选选择。',
                                '名单宽度和新仓反馈的口径此前补充登记，候选须按当前证据和计划判断。')
        result = result.replace('v4', reference)
        result = result.replace('状态取实际首次成交', '下表保留 R004 中 v4 的历史诊断；状态取实际首次成交')
    if summary['sources'].get('etf_available') is False:
        result += '\n补充 ETF 日线未取得，相关标的记为数据不可达。\n'
    return result.replace('stage-profile-selection.json', summary_name)
