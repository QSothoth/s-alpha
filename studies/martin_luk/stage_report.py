"""Render the recorded selection-period context summary and pin it in the profile."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLOW = ROOT/'studies/martin_luk/flow'


def number(item, scale=1, digits=2):
    value = item.get('median')
    return '—' if value is None else f"{value*scale:.{digits}f} (n={item['available']})"


def share(value, total):
    return f'{value}/{total} ({value/total:.0%})' if total else '—'


def render(summary):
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
              '市场同日比较、本人反馈、本人止损触及、本人持仓数和本人月收益缺证据，暂不用于规则。'
              '名单宽度和新仓反馈的具体口径在其他指标首次计算后补充，单独作为描述，不用于本轮候选选择。',
              f"v4 逐笔账户 SHA256 `{summary['sources']['account_sha256']}`，"
              f"台账 SHA256 `{summary['sources']['ledger_sha256']}`，"
              f"R004 诊断 SHA256 `{summary['sources']['diagnosis_sha256']}`。"
              '原始模拟账户只留本机，复算需 R003 的选择期逐笔凭据。',
              f"程序峰值 RSS {summary['max_rss_kib']/1024:.1f} MiB。"
              '首版将一条月份窗口误作入场日，其摘要保留为 `stage-profile-selection-before-feedback.json`，不用于选择。', '']
    return '\n'.join(lines)


def write_profile():
    from studies.trader_replication.rflow import context

    summary_path = FLOW/'stage-profile-selection.json'
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    report = FLOW/'STAGE_PROFILE_CN.md'
    report.write_text(render(summary), encoding='utf-8')
    path = FLOW/'profile.json'
    profile = json.loads(path.read_text(encoding='utf-8'))
    sources = profile['regime']['words']
    factors = {
        'F0': ('本轮使用','公开资料偏向赢单，逐表列来源与样本量。'),
        'F1': ('不使用','个股延伸两年方向一致，作为后续候选线索；当前没有新增阶段规则。'),
        'F2': ('证据不足','分年分半年公开笔数太少，不能假定本人做法静态。'),
        'F3': ('不使用','本人两年偏向高 ADR；v4 已同方向，成交额年度差距不一致。'),
        'F4': ('证据不足','本人缺成交价或止损价；日 K 无法识别盘中先后。'),
        'F5': ('证据不足','本人公开交易不完整，且缺逐日出场；承接 R004。'),
        'F6': ('不使用','R004 九段逐一核对，缺失或暖机不足不补行情。'),
        'F7': ('证据不足','跳空和放量只作代理，当日值不能当作入场前已知。'),
        'F8': ('证据不足','本人没有可核实的同期月度收益。'),
    }
    for key in context.factor_ids():
        factors.setdefault(key, ('证据不足', '新增清单尚无可核实的画像。'))
    selected = {}
    for year in ('2024', '2025'):
        group = summary['groups'][f'{year}/year/long']
        selected[year] = {key: {'n': group[key]['n'],
                                'stock_ema21_adr': group[key]['stock']['ext_ema21_adr'],
                                'peer_coverage': group[key]['peer']['available']}
                          for key in ('trader','trader_base','v4','v4_base')}
    profile['stage'] = {'quotes': sources,
                        'distribution': {'selection': selected, 'summary': summary_path.name,
                                         'sha256': hashlib.sha256(summary_path.read_bytes()).hexdigest()},
                        'mapping': {'objects': ['QQQ', 'IWM', 'same-day peers', 'stock', 'daily scope', 'own feedback'],
                                    'indicators': ['ext_ema21_adr','ext_ema50_adr','smc_bos','smc_choch'],
                                    'basis': '原话及选择年台账与配对样本对照；四档只为试算复核，无新增硬线。'},
                        'factors': {key: {'decision': value[0], 'basis': value[1]} for key,value in factors.items()},
                        'report': report.name, 'sha256': hashlib.sha256(report.read_bytes()).hexdigest()}
    path.write_text(json.dumps(profile,ensure_ascii=False,indent=2)+'\n', encoding='utf-8')
    print('wrote',report)


if __name__ == '__main__':
    write_profile()
