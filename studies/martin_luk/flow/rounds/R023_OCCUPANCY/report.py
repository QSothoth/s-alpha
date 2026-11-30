"""Render the Chinese report from one derived account ledger at a time."""
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
KINDS = {'ie47_close_pdh':'原生 IE47', 'persistent_close_pdh':'持续观察',
         'roster_close_pdh':'花名册', 's_Z15':'Z15 空头', 'all':'池触发合计'}
CLASSES = {'big':'大赢家 ≥5R', 'small':'小赢 0–5R', 'loss':'亏损', 'target':'他的段票', 'other':'其余 end'}
MECHANISMS = {'a':'非活跃月新开的池仓', 'b':'止损后同票再试仓', 'c':'native_reserve 留位', 'd':'同日先成交的非段票'}


def read(label):
    return json.loads((HERE/f'audit-{label}.json').read_text())


def num(value):
    return '—' if value is None else f'{value:+.2f}'


def pct(value):
    return '—' if value is None else f'{100*value:.1f}%'


def ratio(n, d):
    return f'{n}/{d}（{pct(n/d) if d else "—"}）'


def table(headers, rows):
    return ['| '+' | '.join(headers)+' |', '| '+' | '.join('---' for _ in headers)+' |',
            *['| '+' | '.join(str(x) for x in row)+' |' for row in rows], '']


def short(key):
    code, first, peak = key.split(':')
    return code.removeprefix('US.')+' '+first


def cohort_stats(d):
    occ = d['occupancy']['buckets']
    return dict(days=sum(x['holding_days'] for x in occ), amount=sum(x['amount_days'] for x in occ),
                non_days=sum(x['holding_days'] for x in occ if not x['active']),
                non_amount=sum(x['amount_days'] for x in occ if not x['active']),
                non_exit=d['occupancy']['realized_exit_month']['False'],
                non_curve=d['occupancy']['saved_curve_equity_change']['False'],
                non_entry=d['occupancy']['entry_month_cohort']['False'])


def main():
    manifest = json.loads((HERE/'manifest.json').read_text())
    summaries = {}
    qualities = {}
    for label in ('v5','L4','L1','D1'):
        d = read(label)
        qualities[label] = {k:v for k,v in d['quality'].items() if k not in ('trades','daily_signals')}
        if label != 'D1':
            missed = sum(s['passed']['signal'] and not s['passed']['fill'] for s in d['segments'])
            summaries[label] = dict(occupancy=cohort_stats(d), missed=missed,
                layers=d['layers']['annual']['all']['counts'],
                bounds={k:len({x['segment'] for x in v}) for k,v in d['bounds'].items()},
                chains=d['chain_summary'])
        del d
    l4, l1 = summaries['L4'], summaries['L1']
    lines = ['# R023 资金占用审计', '',
        f'关键日挡住他的段票的，多数是最后赚到大钱的持仓，并非全是买错的亏损票。L4 的15个损失段首及时日，共163次持仓占位，其中95次最终≥5R、39次亏损；110次来自原生IE47，池仓只有53次。广义再试仓占127次，但很多是隔了较久重买后拿住的赢家。L4 的 21 个及时信号段只有 6 段及时成交，L1 是 8 段。'
        f'按冻结快照逐段做名额算术，L4 的 15 个损失段中，移除广义再试占仓可解除上限为 15/15，同日先成交的非段票为 11/15，非活跃月新开的池仓为 6/15，单独取消留位为 2/15；'
        f'L1 对应为 13/13、11/13、5/13、6/13。四项重叠，不能相加，也不是因果贡献率。'
        '池触发的亏损并不主要落在非活跃月：L4 活跃月新开池单合计 −58.95R，非活跃月反为 +148.87R。'
        'L4 的 native_reserve 6,908 次拒绝中，5,003 次已经满 11 仓，只有 1,905 次处在 10 仓；这个拒绝标签把“已经满仓”和“故意留空一位”混在了一起。', '',
        '本次只诊断 R023 保存的选择期结果。没有运行账户引擎、开轮、拟合排序、设计候选、拉取数据或读取 2026 行情。', '',
        '## 输入、可复算方式与共同口径', '',
        '- 原始账户为 R023 的 selection-account-L4/L1/D1.json，v5 取它们相同的 baseline。基准与 R020_M2 原账户逐字段摘要一致。L1/L4/D1 与各自既有 context 文件中的账户 SHA256 一致；实际三个候选均带 lifecycle_signals。',
        '- 段定义直接取 overview-account-v5.json 的 28 个 key，且与冻结 selection-inputs.json 的 legs 完全相同，共涉及 26 个不同代码。锚定日多数来自图表，日级可能偏移 1–2 天。',
        '- 直接调用 studies.trader_replication.rflow.layers.measure 及其 effective_coverage。原口径只在段首至峰日寻找信号和成交，分母是段首前收至峰值收盘的对数涨幅，当日收盘后剩余 ≥50% 为及时。Q1 用 attempts 与 lifecycle_signals 的去重并集找第一个及时日，已核对没有改变原表的 11/21 段计数。',
        '- 活跃月仅由锚定月定义：'+ '、'.join(manifest['active_months'])+'。这是事后诊断标签；例如 2024-03、2025-06 虽有段在运行，仍被标为非活跃月。',
        '- 持仓日为交易日区间 [entry, exit)，与保存的 days 逐笔相等；日内开平为 0 持仓日。退出日早先仍在 held 快照里的仓位会保留在 Q1，故快照占位次数与隔夜持仓日数不是同一单位。',
        '- 金额占用 = 首次 entry 的 price × shares × 持仓日，不使用 k2_shares，也不重放权益。忽略后续加减仓，适合账面占用近似，不代表真实资金峰值。金额和 pnl 都是保存账户的初始本金单位，两年求和不是两年复合收益。',
        '- 最终结果以整笔保存的净 r 分为 ≥5R、0≤R<5、R<0。end 是期末估值，并非真正最终退出。Q1 五类互斥标签先归他的段票，再归其余票的大赢家、小赢、亏损；其余用于非段票的 end。另保留独立的最终结果列，避免把“他的段票”和“亏损”混为同一个维度。',
        '- 全部已使用的选择输入 SHA256 在 manifest.json，分析前后均复核，未发现变动；选择面板为 '+str(manifest['panel_shape'])+'，以 mmap 只读，特征逐代码计算。峰值 RSS '+f"{manifest['peak_rss_mib']:.1f}"+' MiB。', '',
        '复算命令：', '',
        '```bash',
        '/opt/opend-us-options/.venv/bin/python -B studies/martin_luk/flow/rounds/R023_OCCUPANCY/audit.py',
        'python3 -B studies/martin_luk/flow/rounds/R023_OCCUPANCY/report.py',
        '/opt/opend-us-options/.venv/bin/python -B studies/martin_luk/flow/rounds/R023_OCCUPANCY/verify.py',
        '```', '',
        'audit.py 的运行边界禁止联网、子进程、账户引擎导入和目录外写入。它校验输入摘要、基准一致性、28 段计数、成交笔数、持仓日及金额加总、再试链笔数，并留下总量变动和归属交换的负对照，以及10仓、11仓、日限额、同票的名额算术检查。verify.py 再从原始账户逐项核对成交身份、快照全体成员、浮动R和上限的移除依据，结果在 [VERIFICATION.json](VERIFICATION.json)。', '',
        '仓库规范验证为 `PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s custody/tests`，238 项通过。原始输出保留在 [custody-tests.log](custody-tests.log)。', '',
        '## Q1 逐段堵点', '',
        '数据口径：每段首次及时信号日的全部队列项，及段内所有及时拒绝。原表的“第一信号日”另保留在 JSON。下表“首及时拒绝”不是对该段一生只贴一个原因；同段后续的原因可能变化。所有后续及时拒绝及其完整 held 表在 audit-L4/L1/v5.json 的 blocked_timely，首次的完整持仓表见附录。', '',
        '### 原逐层表的复核', '']
    lines += table(['账户','日 K 上限','及时信号','及时成交','及时成交且最大仓位≥10%','吃到半段'],
        [[label]+[f'{summaries[label]["layers"][k]}/28' for k in ('daily','signal','fill','weight','capture')]
         for label in ('v5','L4','L1')])
    for label in ('L4','L1','v5'):
        d = read(label)
        lines += [f'### {label} 的 28 段', '']
        data = []
        for s in d['segments']:
            reasons = '、'.join(f"{KINDS.get(a['kind'],a['kind'])}:{a['reason']}" for a in s['first_attempts']) or '未有及时触发'
            stops = sum(t['why'] in ('stop','stop_day0','gap_stop','close_stop') for t in s['related_trades'])
            rotates = sum(t['why']=='rotate' for t in s['related_trades'])
            outcome = '吃到半段' if s['passed']['capture'] else '无及时成交' if not s['passed']['fill'] else \
                ('最大仓位不足10%；' if s['max_weight'] < .1 else '')+f'止损退出{stops}笔、被换{rotates}笔'
            data.append([short(s['key']),s['first_timely_signal'] or '—',reasons,s['first_fill'] or '—',
                         pct(s['max_weight']),pct(s['capture']),outcome])
        lines += table(['段票与锚定日','首及时日','首及时队列结果','段内首成交','最大仓位','吃到比例','成交后路径'],data)
        missed = [s for s in d['segments'] if s['passed']['signal'] and not s['passed']['fill']]
        first = Counter(a['reason'] for s in missed for a in s['first_attempts'])
        lines += [f'{label} 有及时信号却未及时成交 {len(missed)}/'+str(d['layers']['annual']['all']['counts']['signal'])+
                  ' 段；首及时日的原因是 '+ '、'.join(f'{k}={v}/{len(missed)}' for k,v in first.items())+'。', '']
        occupants=[h for s in missed for a in s['first_attempts'] for h in a['holders']]
        lines += ['这些损失段首及时日的占位汇总如下。同仓挡住两段会出现两次，计的是段×首日的占位次数；结果类包含他的段票，和附录的互斥五类口径不同。', '']
        lines += table(['来源','全部占位','最终≥5R','小赢','亏损','他的段票','广义再试'],[
            [KINDS[k],sum(h['kind']==k for h in occupants),sum(h['kind']==k and h['result']=='big' for h in occupants),
             sum(h['kind']==k and h['result']=='small' for h in occupants),sum(h['kind']==k and h['result']=='loss' for h in occupants),
             sum(h['kind']==k and h['target_code'] for h in occupants),sum(h['kind']==k and h['retry'] for h in occupants)]
            for k in sorted({h['kind'] for h in occupants})])
        filled_not_captured = [s for s in d['segments'] if s['passed']['fill'] and not s['passed']['capture']]
        lines += ['及时成交但没吃到的实际成交链如下。每笔最终 R 包含峰值之后的结果，不能作为段内捕获的替代。', '']
        lines += table(['段','成交链：入场→退出、R、原因、持仓日、首仓金额'],
                       [[short(s['key']),'<br>'.join(f"{t['entry']}→{t['exit']} {num(t['r'])}R {t['why']} {t['days']}日 金额{t['entry_amount']:.4f}" for t in s['related_trades'])]
                        for s in filled_not_captured])
        del d
    lines += ['### SMCI 段前一天的核对', '',
        '任务书举例的 2024-01-04 SMCI 发生在 2024-01-05 段首前一交易日。原始 L4 attempts 的 reason 实为 daily_long，当时 positions=4、new_longs=4，并非 max_open。当天 ALT、KEEL、MARA、RIOT 四个花名册新仓先成交，最终均为亏损单。它说明同日先后次序会排掉原生票，但不算进既有 21→6 的损失；SMCI 在 1 月 8 日已及时成交。该快照也列入附录。', '',
        '保留意见：以上只描述实际路径。止损后没拿住、仓位不够和被换可能重叠；吃到比例按实际执行和收盘仓位计算，无法从一笔最终 R 直接倒推。', '',
        '## Q2 资金占用总账', '',
        '数据口径：包含多头和 Z15 空头，按来源 kind × 整笔最终结果 × 当个持仓日是否活跃月分桶。金额日以初始本金单位记。非活跃月实际净损益直接加总保存 curve 的当日权益差，含盯市、费用和融资，不重放权益。另列 exit 月归属整笔 pnl 和 entry 月群组的完整结果；exit 月含该笔之前部分退出的损益，不能替代实际日历月损益。JSON 中 apportioned_pnl/r 是按持仓日摊分的辅助量，不作为实际月度损益。', '']
    lines += table(['账户','非活跃月保存权益差合计（实际日历口径）'],[
        [label,f"{summaries[label]['occupancy']['non_curve']:+.6f} 初始本金单位"] for label in ('v5','L4','L1')])
    lines += table(['账户','非活跃持仓日/全部','非活跃金额日/全部','非活跃 exit 月笔数','exit 月归属净 pnl','非活跃 entry 月笔数','entry 群组净 pnl'],[
        [label,ratio(summaries[label]['occupancy']['non_days'], summaries[label]['occupancy']['days']),
         f"{summaries[label]['occupancy']['non_amount']:.3f}/{summaries[label]['occupancy']['amount']:.3f}（{pct(summaries[label]['occupancy']['non_amount']/summaries[label]['occupancy']['amount'])}）",
         summaries[label]['occupancy']['non_exit']['n'],num(summaries[label]['occupancy']['non_exit']['pnl']),
         summaries[label]['occupancy']['non_entry']['n'],num(summaries[label]['occupancy']['non_entry']['pnl'])]
        for label in ('v5','L4','L1')])
    for label in ('v5','L4','L1'):
        d = read(label)
        lines += [f'### {label} 分桶全表', '']
        lines += table(['来源','结果','月份','涉及笔数','持仓日','金额日'],
                       [[KINDS[x['kind']],CLASSES[x['result']], '活跃' if x['active'] else '非活跃',
                         x['touched_trades'],x['holding_days'],f"{x['amount_days']:.3f}"] for x in d['occupancy']['buckets']])
        losing = [x for x in d['occupancy']['buckets'] if x['result']=='loss']
        total = summaries[label]['occupancy']
        pool_non = [x for x in d['occupancy']['buckets'] if x['kind'] in ('persistent_close_pdh','roster_close_pdh') and not x['active']]
        lines += [f"最终亏损单占 {sum(x['holding_days'] for x in losing)}/{total['days']} 个持仓日（{pct(sum(x['holding_days'] for x in losing)/total['days'])}），"
                  f"金额日 {sum(x['amount_days'] for x in losing):.3f}/{total['amount']:.3f}。"
                  f"非活跃月内池仓占 {sum(x['holding_days'] for x in pool_non)}/{total['days']} 个持仓日、{sum(x['amount_days'] for x in pool_non):.3f}/{total['amount']:.3f} 金额日。", '']
        del d
    lines += ['保留意见：v5 与 L4 的初始仓位定仓方式、加仓和权益路径不同，因此金额日绝对值差异不能全部解释成“多花或少花钱”。非活跃月约占一半持仓日，也不能直接称为无效消耗：非活跃月 entry 群组的完整结果在三本账户里均为正，和 exit 月群组可以异号。', '',
        '## Q3 同票止损后的再试链', '',
        '数据口径：按代码将实际多头交易按入场日排序，前笔终止原因为 stop、stop_day0、gap_stop 或 close_stop，下一笔就接入同一链，其他退出原因断链。不跨过中间的非止损多头交易；不限定等待天数，不把 attempt 元数据当再试次数。链首之外的笔数称广义再试。每条链的成员、总 R、合计持仓日、等待间隔都在 [RETRY_CHAINS_CN.md](RETRY_CHAINS_CN.md)，单笔身份在各账户 JSON。', '']
    for label in ('L4','L1','v5'):
        d=read(label); c=d['chain_summary']; longs=[t for t in d['trades'] if t['side']>0]
        lines += [f'### {label}', '',
            f"{c['all_long_n']} 笔多头形成 {c['chain_n']} 条链，其中 {c['multi_chain_n']} 条长度≥2。广义再试 {ratio(c['retry_stats']['n'],c['all_long_n'])} 笔，"
            f"合计 {num(c['retry_stats']['sum_r'])}R，亏损 {c['retry_stats']['loss_n']}/{c['retry_stats']['n']}，≥5R {c['retry_stats']['big_n']}/{c['retry_stats']['n']}。"
            f"它占 {c['retry_days']}/{sum(t['holding_days'] for t in longs)} 个多头持仓日，金额日 {c['retry_amount_days']:.3f}。", '',
            f"再入场等待中位 {c['gap_median']} 个交易日，最长 {c['gap_max']} 日，≤5 日 {c['gap_le5']}/{c['gap_n']}。"
            f"仅这些短间隔再试占 {c['short_retry_days']} 个持仓日，合计 {num(c['short_retry_stats']['sum_r'])}R。5 日仅用于描述短间隔，不是新交易规则。", '']
        lines += table(['链长','链数','各链总 R 合计','占用持仓日合计'],[
            [length,n,num(sum(x['sum_r'] for x in d['chains'] if x['length']==int(length))),
             sum(x['holding_days'] for x in d['chains'] if x['length']==int(length))]
            for length,n in c['length_distribution'].items()])
        lines += [f"他的段票在段内及时被拒的 {c['snapshot_n']} 条去重队列快照里，{c['retry_snapshot_n']}/{c['snapshot_n']} 条含广义再试占仓，"
                  f"再试占位出现 {c['retry_holder_occurrences']}/{c['holder_occurrences']} 次。每条队列项只算一次，多个信号日仍分别计；不是独立事件发生率。", '']
        target=d['target_rejections']
        lines += [f"扩大到完整两年所有他的段代码的多头拒绝（不限段内、也不限及时），含再试的快照为 {sum(bool(a['retry_ids']) for a in target)}/{len(target)}，"
                  f"再试占位出现 {sum(len(a['retry_ids']) for a in target)}/{sum(len(a['held_ids']) for a in target)} 次。逐项身份在 target_rejections。", '']
        del d
    lines += ['保留意见：广义再试的等待时间很长，不能把全部占用称为短期“洪水”。广义再试整体仍为正 R，删掉它也会删掉实际赢家。Q5 另给短间隔再试的名额上限，防止名称夸大结论。', '',
        '## Q4 池触发质量与 D1 对照', '',
        '数据口径：池来源严格按 persistent_close_pdh 与 roster_close_pdh，不把原生 IE47 混入。L4 花名册票若同时符合持续观察条件会优先记为 persistent，所以 L4 的 37 笔 roster 是边际来源，不能拿它直接代表独立花名册。D1 仅用于本节。按入场月分组，整笔保存净 R 计入，end 仍是期末估值。', '',
        '### 每月笔数与合计 R', '']
    months=sorted({x['month'] for q in qualities.values() for x in q['monthly']})
    monthly=[]
    for month in months:
        row=[month,'活跃' if month in manifest['active_months'] else '非活跃']
        for label,kind in [('L4','persistent_close_pdh'),('L4','roster_close_pdh'),('L1','persistent_close_pdh'),('D1','roster_close_pdh')]:
            x=next(x for x in qualities[label]['monthly'] if x['month']==month and x['kind']==kind)
            row.append(f"{x['n']} / {num(x['sum_r'])}")
        monthly.append(row)
    lines += table(['月份','标签','L4 持续观察 n/R','L4 花名册 n/R','L1 持续观察 n/R','D1 花名册 n/R'], monthly)
    lines += ['### 活跃月内外', '']
    lines += table(['账户','来源','月份','笔数','平均 R','合计 R','亏损笔数','≥5R笔数','净 pnl'],[
        [label,KINDS[x['kind']],'活跃' if x['active'] else '非活跃',x['n'],num(x['mean_r']),num(x['sum_r']),
         f"{x['loss_n']}/{x['n']}",f"{x['big_n']}/{x['n']}",num(x['pnl'])]
        for label in ('L4','L1','D1') for x in qualities[label]['active'] if x['n']])
    lines += ['### 同日触发只数与当日成交质量', '',
        '成组度为该账户 lifecycle_signals 同日去重代码数，包含已持有而被 same_code 拒绝的票，不等同于行业题材成组，也不等同于可新买数量。下表只统计实际成交池单，分组宽度是描述刻度，未尝试排序或回测。', '']
    lines += table(['账户','同日触发只数','有触发日数','实际池成交笔数','平均 R','合计 R','亏损笔数'],[
        [label,x['group'],x['signal_days'],x['n'],num(x['mean_r']),num(x['sum_r']),f"{x['loss_n']}/{x['n']}"]
        for label in ('L4','L1','D1') for x in qualities[label]['grouping']])
    lines += ['L4 的1–5只触发组114笔合计−138.69R，21–40只组18笔合计+261.97R；L1 也主要由21–40只组贡献正R。41只以上在L4只成交1笔、L1没有成交，D1 的大组同样缺少实际成交，所以不能据此推导“只数越多质量越好”的单调关系。', '']
    lines += ['### 当日涨幅、相对量与亏损形态', '',
        '当日涨幅为 close/前收−1；相对量为当日 volume/此前完整20日均量。另保存成交额相对值。收盘位置为 (close−low)/(high−low)，前夜 EMA21 延伸为前收/EMA21−1。所有价格来自冻结面板，仅逐列读取。', '']
    lines += table(['账户','特征','分档','笔数','平均 R','合计 R','亏损笔数'],[
        [label,x['feature'],x['band'],x['n'],num(x['mean_r']),num(x['sum_r']),f"{x['loss_n']}/{x['n']}"]
        for label in ('L4','L1','D1') for x in qualities[label]['shape']])
    lines += ['形态的亏损与非亏损组中位数：', '']
    lines += table(['账户','整笔结果','笔数','当日涨幅','相对量','相对成交额','收盘位置'],[
        [label,result,qualities[label][key]['n'],pct(qualities[label][key]['day_return']['median']),
         num(qualities[label][key]['rvol']['median']),num(qualities[label][key]['relative_turnover']['median']),
         num(qualities[label][key]['close_location']['median'])]
        for label in ('L4','L1','D1') for result,key in [('亏损','loss_features'),('非亏损','nonloss_features')]])
    lines += ['L4 持续观察最差的月份是 2025-01（21 笔，−59.16R）、2024-12（16 笔，−40.64R）、2025-11（16 笔，−34.46R）；三个月都是活跃月。L1 的 2025-04 也很差，但活跃月内持续观察合计 −267.82R，比非活跃月的 +117.84R 差。D1 活跃、非活跃两组总 R 均为正，入场群组 pnl 却明显不同。池触发损失不能概括为“非活跃月全在买错”，也不能把持续观察和花名册当作同一种来源。', '',
        'L4 当日涨5–10%的池单70/78笔亏损，合计−88.44R；相对量<1的125/149笔亏损，合计−17.74R。相对量≥2仍有43/51笔亏损，但少数赢家使合计达到+99.44R。亏损频率与整组净R并不同向，不能由高胜率直推有利形态。', '',
        '保留意见：这些是被现有排序与名额筛选后实际成交的结果，未成交触发没有最终 R。平均 R、净 pnl、成组度和信号质量不具有因果等价关系；利润由少数赢家主导，分档不构成新排序证据。', '',
        '## Q5 四个机制的归因和名额上限', '',
        '数据口径：从有及时信号、没有及时成交的段出发，对该段每条及时拒绝快照单独做算术。移除指定实际交易后，检查同票、总名额 11、池来源留一位（须少于10仓）及每日新多4笔能否同时通过。删除的同日早先实际新多也从 new_longs 扣除。没有重新生成触发、重新排序全部名单、重放权益或推算新交易结果。gross 与资金风险仍未知，所以这是固定台账下的乐观上限。各段可用同一份释放名额，跨日状态不重建，因此这些是逐段可达上限的并集，不能承诺同时多成交这么多段。', '',
        '### 四机制上限的比较', '']
    lines += table(['机制','L4 可解除的损失段','L1 可解除的损失段'],[
        [MECHANISMS[k],ratio(l4['bounds'][k],l4['missed']),ratio(l1['bounds'][k],l1['missed'])] for k in MECHANISMS])
    for label in ('L4','L1'):
        d=read(label); trades={t['id']:t for t in d['trades']}
        lines += [f'### {label} 的机制账', '']
        lines += ['完整账户的来源×拒绝原因全表：', '']
        all_reasons=['filled','native_reserve','max_open','daily_long','same_code','risk_or_gross']
        lines += table(['来源','全部尝试']+all_reasons,
            [[KINDS.get(kind,kind),sum(counts.values())]+[counts.get(k,0) for k in all_reasons]
             for kind,counts in d['attempts_by_kind'].items()])
        first_rows=[a for s in d['segments'] if s['passed']['signal'] and not s['passed']['fill'] for a in s['first_attempts']]
        holders=[h for a in first_rows for h in a['holders']]
        a_h=[h for h in holders if h['kind'] in ('persistent_close_pdh','roster_close_pdh') and not h['entry_active']]
        b_h=[h for h in holders if h['retry']]
        lines += [f"(a) 首及时日拒绝快照中，非活跃月入场的池仓占位 {len(a_h)}/{len(holders)} 次，"
                  f"涉及 {sum(any(h['kind'] in ('persistent_close_pdh','roster_close_pdh') and not h['entry_active'] for h in a['holders']) for a in first_rows)}/{len(first_rows)} 个损失段。"
                  '它测量从非活跃月延续到关键日的占位；“非活跃月内发生的持仓日”另见 Q2，两个分母不能混用。', '',
                  f"(b) 首及时日广义再试占位 {len(b_h)}/{len(holders)} 次，"
                  f"涉及 {sum(any(h['retry'] for h in a['holders']) for a in first_rows)}/{len(first_rows)} 个损失段。"
                  f"若只移除等待≤5日的短间隔再试，上限降为 {len({x['segment'] for x in d['chain_summary']['short_retry_bound']})}/{len(first_rows)} 段，"
                  '所以“再试洪水”主要是广义同票重复参与的库存问题，并非已有证据证明每次止损后马上重买。', '']
        native=d['native_reserve']; n=len(native)
        nr_target=[a for a in native if a['target_code']]
        nr_timely={a['index'] for a in d['blocked_timely'] if a['reason']=='native_reserve'}
        next_known=sum(a['next_actual_r'] is not None for a in native)
        next_big=sum(a['next_actual_r'] is not None and a['next_actual_r']>=5 for a in native)
        target_next_big=sum(a['target_code'] and a['next_actual_r'] is not None and a['next_actual_r']>=5 for a in native)
        positions=Counter(a['positions'] for a in native)
        lines += [f"(c) native_reserve={n}/{sum(d['attempts_reasons'].values())} 次队列尝试；其中他的26个段代码 {len(nr_target)}/{n} 次，"
                  f"真正位于其段内且及时的拒绝 {len(nr_timely)}/{n} 次。"
                  f"当时已满11仓 {positions[11]}/{n}，10仓 {positions[10]}/{n}；10仓且 daily_long 尚有余量 {sum(a['vacant_slot_admissible'] for a in native)}/{n}。"
                  f"处于10仓的拒绝发生在 {d['reserve_vacant_days']} 个不同日期，其中 {len(d['reserve_idle_eod_days'])}/{d['reserve_vacant_days']} 日收盘仍只有10仓。", '',
                  f"拒绝单的假想最终 R 不可识别。按同代码下一笔实际多头成交联结，{next_known}/{n} 次能联结到后续成交，"
                  f"其中 {next_big}/{n} 次的下一笔最终≥5R，且为他的段代码的有 {target_next_big}/{n} 次。"
                  '这些是重复拒绝次数，一个未来赢家可被联结多次，而且入场日不同；不能写成“错过了这些笔大赢家”。基准同票同日成交联结为0，不能提供同日反事实 R。', '',
                  '真正填到第11位的实际交易，按 attempts.positions=10 且 reason=filled 识别：', '']
        slot=[trades[x['trade_id']] for x in d['eleventh_fills']]
        lines += table(['来源','第11位成交笔数','他的段票','≥5R','小赢','亏损','总 R'],[
            [KINDS[k],sum(t['kind']==k for t in slot),sum(t['kind']==k and t['target_code'] for t in slot),
             sum(t['kind']==k and t['r']>=5 for t in slot),sum(t['kind']==k and 0<=t['r']<5 for t in slot),
             sum(t['kind']==k and t['r']<0 for t in slot),num(sum(t['r'] for t in slot if t['kind']==k))]
            for k in sorted({t['kind'] for t in slot})])
        following=[trades[x['trade_id']] for x in d['eleventh_fills'] if x['after_idle_reserve']]
        lines += [f"其中紧接上一交易日留空10仓之后，第11位成交 {len(following)}/{len(slot)} 笔，来源为 "+
                  '、'.join(f"{KINDS[k]}={sum(t['kind']==k for t in following)}" for k in sorted({t['kind'] for t in following}))+
                  '。仓位没有独立编号，此处是日期关联，不是169个空位的逐个去向追踪。', '']
        comparisons=d['order_comparisons']
        rejected={a['index']:a['target'] for a in comparisons}
        prior={t['trade_id']:t for a in comparisons for t in a['prior_fills']}
        def med(rows,key):
            import statistics
            vals=[x['features'][key] for x in rows if x['features'][key] is not None]
            return statistics.median(vals) if vals else None
        lines += ['(d) 已有优先级在池机制打开时先按来源分层：原生 tier 0、持续观察 tier 1、花名册 tier 2；容量受限时再在层内用前夜 EMA21/ADR 延伸排序。队列中的先后按已保存的 attempts 索引确认。层内近似延伸按完整20日 ADR 算，和标准指标缺值时 min15 的细节略有不同；这里只作特征对比，不复建排序。', '',
            f"整份账户他的段代码被拒队列里，{sum(bool(a['prior_non_target_fill_ids']) for a in d['target_rejections'])}/{len(d['target_rejections'])} 条发生在同日已有非段票成交之后；"
            '这包含重复日和原本已持有的同票拒绝，只说明同日竞争的发生率。', '',
            '下表取所有损失段及时的 max_open、daily_long、native_reserve 拒绝，去重队列项；先成交组去重到实际交易身份，排除空头。这两个组大小不同，并非一对一匹配。', '']
        lines += table(['组','去重数量','当日涨幅中位','相对量中位','前夜EMA21延伸中位','前夜延伸/ADR中位','收盘位置中位'],[
            [name,len(rows),pct(med(rows,'day_return')),num(med(rows,'rvol')),pct(med(rows,'prior_extension_e21')),
             num(med(rows,'prior_extension_adr')),num(med(rows,'close_location'))]
            for name,rows in [('被拒他的段票',list(rejected.values())),('此前实际成交多头',list(prior.values()))]])
        lines += ['只移除同日更早实际成交的非段票，保留其余原仓和规则，所得各段上限见下表。它只说明已有的先后顺序占掉位置，不能证明用某个可见特征重排就会选到他的票。', '']
        bound_rows=[]
        for mechanism,witnesses in d['bounds'].items():
            unique={}
            for x in witnesses:
                unique.setdefault(x['segment'],x)
            for key,x in sorted(unique.items()):
                bound_rows.append([mechanism,short(key),x['day'],x['reason'],
                    '、'.join(f"#{i} {trades[i]['code'].removeprefix('US.')} {trades[i]['entry']}" for i in x['removed_ids']) or '仅去留位检查'])
        lines += table(['机制','最多可补的段','首个算术见证日','原拒绝','删去的实际交易'],bound_rows)
        uncovered={s['key'] for s in d['segments'] if s['passed']['signal'] and not s['passed']['fill']}
        union=set().union(*[{x['segment'] for x in v} for v in d['bounds'].values()])
        lines += [f'四机制并集覆盖 {len(union)}/{len(uncovered)} 个损失段。此处没有把重叠部分随意分摊给某一机制。完整快照、全部可达日期与移除身份在 JSON 的 bounds。', '']
        del d
    lines += ['保留意见：移除实际赢家或亏损单都会改变未来权益、以后再试信号的生命周期和其他竞争者，所以这些算术不能推出收益改善。取消留位还会把部分 native_reserve 改成 max_open、daily_long 或 risk_or_gross，不能把全部留位拒绝数当新增成交数。', '',
        '## 附录：首次及时被挡日的完整占位表', '',
        '每个被挡段列出首及时日的 held 全表，包括最终大赢家、亏损单及他的段票，不挑个别占用者。浮动 R 以当日收盘、原始 fill 与 stop 距离近似，含方向；盘中已可见的盈亏可能不同。表中“他的段票”只指代码在28段中出现，未要求该占用发生在相应段内。', '']
    for label in ('L4','L1','v5'):
        d=read(label)
        snapshots=[]
        for s in d['segments']:
            for a in s['first_attempts']:
                if a['reason'] != 'filled':
                    snapshots.append((s['key'],a))
        if label=='L4':
            snapshots += [(d['segments'][0]['key']+'（段前）',a) for a in d['segments'][0]['preceding_session_attempts']]
        for key,a in snapshots:
            lines += [f"### {label} {short(key.split('（')[0])} {a['day']} {a['reason']}"+('（段前）' if '（' in key else ''), '',
                f"队列 #{a['index']}，持仓 {a['positions']}，当日已新开多头 {a['new_longs']}。", '']
            lines += table(['交易#','代码','kind','入场日','浮动R','最终R','持仓日','退出原因','段票','五类归属','广义再试'],[
                [h['trade_id'],h['code'].removeprefix('US.'),h['kind'],h['entry'],num(h['float_r']),num(h['final_r']),
                 h['holding_days'],h['why'],'是' if h['target_code'] else '否',CLASSES[h['category']],'是' if h['retry'] else '否'] for h in a['holders']])
        del d
    (HERE/'REPORT_CN.md').write_text('\n'.join(lines).rstrip()+'\n')
    chain_lines=['# R023 逐链再试账', '',
        '同票下一笔接在止损退出后即续链，不限定间隔。链长1也列出，便于加总核对。等待天数为前笔 exit 到后笔 entry 的交易日差。交易#对应各账户 audit JSON 的 trades[].id。', '']
    for label in ('L4','L1','v5'):
        d=read(label)
        chain_lines += [f'## {label}', '']
        chain_lines += table(['链#','代码','链长','交易#','起日','止日','每链总R','合计持仓日','再试持仓日','各次等待日'],[
            [c['id'],c['code'].removeprefix('US.'),c['length'],','.join(map(str,c['trades'])),c['start'],c['end'],
             num(c['sum_r']),c['holding_days'],c['retry_days'],','.join(map(str,c['gaps'])) or '—'] for c in d['chains']])
        del d
    (HERE/'RETRY_CHAINS_CN.md').write_text('\n'.join(chain_lines).rstrip()+'\n')


if __name__=='__main__':
    main()
