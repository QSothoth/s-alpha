"""Render the R033 diagnostic evidence without rerunning candidate accounts."""
from collections import Counter, defaultdict
import csv
import json

from studies.martin_luk.flow import r033_diagnose as D


def table(lines, header, rows):
    lines += ['', '| '+' | '.join(header)+' |', '|'+'---|'*len(header)]
    lines += ['| '+' | '.join(map(str, row))+' |' for row in rows]


def number(x, digits=2):
    return '缺失' if x is None else f'{x:.{digits}f}'


def render():
    d = D.R.P.read(D.OUT / 'diagnosis.json')
    e = D.R.P.read(D.FLOW / 'rounds/R032/evidence.json')
    lines = ['# R033 第1段：覆盖率与杠杆去向只读诊断', '',
        '本段只读冻结2024–2025账户、日K及已核对摘要的R028因果特征，没有候选账户、G1、新数据或2026读取；计分v4、IE47及历史判定不变。2024用2025曲线仅为跨年迁移诊断；两年均已反复研究，不是样本外。', '',
        '口径：及时性沿用逐层表的段内**第一笔**信号/新开成交日收盘；不把段首前持仓记成段内新开。逐日排名另报所有剩余对数涨幅≥50%的日子，价格回落后可再次满足，不能与第一笔口径混为一谈。', '',
        '## 1. 分差逐项对账']
    rows = []
    for name in ('v5', 'H4', 'B'):
        for lev in ('L1', 'L2.8'):
            score = d['scores'][name+'/'+lev]
            for year, row in score['annual'].items():
                rows.append([name+'/'+lev, year, number(row['score']),
                    *[number(row['parts'][k]['score']) for k in D.PARTS]])
    table(lines, ['系统/档', '年', '年分', '收益', '覆盖', '盈亏比', '胜率', '空头'], rows)
    lines += ['', '以下为对**两年平均总分**的贡献：分项分差×该项权重÷该年有效权重÷2。2024空头缺少达标样本、有效权重90；2025有效权重100。胜率≤30%计满分、盈亏比达本人封顶，均不代表交易行为已相同。']
    rows = []
    for lev in ('L1', 'L2.8'):
        ref = d['scores']['v5/'+lev]
        for name in ('H4', 'B'):
            score = d['scores'][name+'/'+lev]
            aggregate = dict.fromkeys(D.PARTS, 0.)
            for year, row in score['annual'].items():
                deltas = {k: (row['parts'][k]['score']-ref['annual'][year]['parts'][k]['score'])*
                    row['parts'][k]['weight']/row['included_weight']/2 if row['parts'][k]['score'] is not None else 0.
                    for k in D.PARTS}
                for k in D.PARTS:
                    aggregate[k] += deltas[k]
                rows.append([name+'−v5/'+lev, year, *[f'{deltas[k]:+.3f}' for k in D.PARTS], f'{sum(deltas.values()):+.3f}'])
            assert abs(sum(aggregate.values())-(score['score']-ref['score'])) < 1e-9
            rows.append([name+'−v5/'+lev, '合计', *[f'{aggregate[k]:+.3f}' for k in D.PARTS], f'{sum(aggregate.values()):+.3f}'])
    table(lines, ['对比', '年', '收益贡献', '覆盖贡献', '盈亏比贡献', '胜率贡献', '空头贡献', '总差'], rows)
    lines += ['', 'Owner的分项数值核对一致；“差几乎全在收益分”需细化为：收益是最大负项，同时被B的盈亏比优势部分抵消，不能把收益贡献直接等同最终净分差。覆盖双方均低，仍是共同的主要空间。', '',
        '## 2. 点名逐段与迁移', '']
    groups = defaultdict(list)
    for s in d['segments']:
        groups[('共同及时' if s['signals']['v5'] and s['signals']['H4'] else
                'v5独有' if s['signals']['v5'] else 'H4独有' if s['signals']['H4'] else '共同漏掉')].append(s['key'])
    union = sum(s['signals']['v5'] or s['signals']['H4'] for s in d['segments'])
    lines += [f'及时信号并集 **{union}/28**；共同及时{len(groups["共同及时"])}段，v5独有{len(groups["v5独有"])}段，H4独有{len(groups["H4独有"])}段。这是两套历史信号的并集上限，不保证共享名额后都成交或吃到。']
    for k, values in groups.items():
        lines += ['', k+'：'+'、'.join(values)]
    lines += ['', '### v5独有四段：原生触发及似然缺口']
    for n in d['native']:
        s = n['likelihood']
        lines += ['', '#### '+n['key'], '',
            f"原生在{n['day']}收盘{n['close']:.4f}越过前高{n['prior_high']:.4f}，E6c实际止损宽{n['stop_width']:.2%}；此前点名{n['nomination_candidates']}。原生观察/首次突破沿用冻结实现，元信息为{n['metadata']}。", '',
            f"同日似然名次{s['rank']}，总log分{s['score']:.4f}，第5名{s['cutoff_code']}为{s['cutoff_score']:.4f}；最大相对压制为{s['suppressor']}。"]
        table(lines, ['维度/时点', '值', '档', 'log比贡献', '相对第5名贡献差'],
            [[k, number(v['value'], 4), v['bin'], f"{v['log_ratio']:+.4f}", f"{s['penalties'][k]:+.4f}"] for k, v in s['logs'].items()])
    lines += ['', '### 所有H4漏段：逐日名次与三种曲线', '',
        '完整从段首至峰值的日表见[ranks-daily.tsv](ranks-daily.tsv)，含每一天的剩余涨幅、全集资格、三种名次及crossfit逐维贡献；截止日是最后一个仍剩50%的日子，不假设价格单调。三种曲线保持相同基本全集、K5和7维TV/去重方法；本年曲线直接复用原crossfit中由本年训练的另一折，不再拟合收益。全样本/本年均只诊断，不作为可部署结果。']
    rows = []
    for s in d['segments']:
        if s['signals']['H4']:
            continue
        rows.append([s['key'], s['deadline'] or '日K不可达', s['category'],
            *[str(s['best'][k]['rank'])+' / '+str(s['best'][k]['day']) for k in ('crossfit', 'full', 'own')], s['suppressor']])
    table(lines, ['段', '50%末日', '分类', '交叉拟合最好名次/日', '全样本', '本年', '最大相对压制维'], rows)
    lines += ['', '“从未上榜”指未进K5，不是完全不在3433只候选面板。6–20档单列；同年能进而跨年不能进说明迁移/样本构成问题；全样本也失败不能单凭这一项证明整个维度库无效，只能定位固定独立7维曲线缺乏所需区分。', '',
        '逐段可用的因果形态缺口（只提出尚待验证的解释，不把补入即获救写成保证）：']
    explanations = {
        'SOFI': '平均ADR偏低被高ADR曲线压低；可用日涨幅/ADR、相对量及突破前高刻画低波动票当日点火。',
        'LMND': '历史60日爆发幅度受罚，成熟大波幅偏好压住新近点火；可用perf1、rvol20、over_prior_high_adr区分当前爆发。',
        'SOUN': '当日平均成交额相对最强同伴偏低；本年曲线能进K5，跨年/全样本未进，迁移与分档有实证，不宜直接归因缺数据。',
        'QUBT': '平均成交额压制；本年可进K5，跨年及全样本失败，不能把爆炸日一概当成大额常态。',
        'SMR': '实际已在1月6日及7日成交；逐层表取首信号1月6日，之后回落重新出现及时价。是首笔时点口径和持有路径，不是从未被似然看见。',
        'TEM': 'h4_history相对压制、三曲线均未进；历史相似度偏成熟旧赢家，可用上市有效历史长度、前高回收及EMA21距离刻画新领导者。',
        'CRCL': '2025-06-05首次有效K线，段首仅18根；基本全集已有资格，252日距离缺失记0而非低尾。可用上市以来高低点、20日内可得回撤和上市年龄，不需拉数据。',
        'FUTU': '低ADR绝对波动率被惩罚；相对ADR的点火/前高回收已有日K量可用。',
        'TSLA': '绝对ADR偏低；三曲线都不进K5，可用波动归一的点火与EMA回收，不能按名字例外。',
        'AMPX': '期权绝对量相对压制、进入K5太晚；可用日K相对量和成交额变化表达小票从安静到活跃，避免增加期权数据。',
        'ACHR': '五日回撤/ADR的独立档位压制；可用回调到EMA9/21后收复前高的联合形态。R030已试过简单加回撤20日曲线，不重复。',
        'AMD': '当日低点止损距离小受罚；静态曲线偏大幅启动，缺低波动大盘票的跳空/前高回收情境。',
        'RIVN': '距252低点升幅小受罚，K5出现太晚；10日观察记忆可在11月25日及时触发，5日不能。',
    }
    for s in d['segments']:
        if not s['signals']['H4'] and s['daily_reachable']:
            lines += ['', '- '+s['key']+'：'+explanations[s['key'].split(':')[0].split('.')[-1]]]
    lines += ['', '### 观察池：只报及时命中，不跑账户', '',
        'K固定5，历史窗口严格不含当天。pullback=前5/10日曾进K5，今日EMA9>EMA21、低点触及EMA9、收盘收复EMA9且阳线；native=同样记忆后收盘越前日高。均要求当日基本资格和可用日K止损。没有在命中后改N或改形态。']
    rows = []
    for s in d['segments']:
        if s['signals']['H4'] or not s['daily_reachable']:
            continue
        rows.append([s['key'], *[','.join(r['day'] for r in s['watch'][k]) or '无' for k in
                    ('5/pullback', '10/pullback', '5/native', '10/native')]])
    table(lines, ['H4漏段', 'N5回调', 'N10回调', 'N5原生触发', 'N10原生触发'], rows)
    lines += ['', '观察池能补个别段，不能解决从未进K5的大部分漏段；SMR的记忆命中也不等同新增一段第一笔及时信号。', '',
        '## 3. B成交层：13→9与IB的12', '',
        '这里完整列出B所有及时信号但段内首成交不及时的四段；每次尝试前的名额快照和占位持仓最终R保存在[diagnosis.json](diagnosis.json)的admissions。E8只调整风险，不自动拒绝这些订单；拒绝原因以真实attempt为准。']
    for a in d['admissions']:
        if a['system'] != 'B':
            continue
        lines += ['', '### '+a['key'], '', '段首前带入持仓：'+(str(a['already_held']) if a['already_held'] else '无')]
        for attempt in a['attempts']:
            lines += ['', f"{attempt['day']}：{attempt['reason']}；{attempt['positions']}只，今日新多{attempt['new_longs']}，E8={attempt['e8']}；占位："+
                '、'.join(f"{h['code']}({h['entry']},最终{h['final_r']:+.2f}R)" for h in attempt['held'])]
    lines += ['', 'HOOD、ASTS已有段首前仓位，不能说这两段经济上没买；PL和QBTS确被max_open挡。IB通过更早盘中退出改变名额路径，PL/QBTS/ASTS段内有首成交，HOOD仍是5月5日带入；IB吃到6段少于B的7段，12次及时成交不是全面更优。其首信号、首成交和capture逐段见diagnosis.json的layers。', '',
        '## 4. 杠杆增量去了哪里', '',
        '按FIFO拆实际成交批次：新开仓、加仓前含已实现损益并扣估算清仓费后浮盈的加仓、其余加仓；空头单列。后两组互斥，confirm与pyramid另在批次表标明。金额单位为初始账户权益（初始资金未知，乘实际初始资金可换算金额）；净R各除本笔首仓实际风险，不能当等额账户收益。', '',
        '逐日两档敞口见[capital-daily.tsv](capital-daily.tsv)，L2.8−L1带符号增量见[capital-delta-daily.tsv](capital-delta-daily.tsv)；最终批次金额/R见[capital-lots.tsv](capital-lots.tsv)。这是两条账户路径的观察差，包含本金、入场、持有与加仓变化，不是把额外融资单独投入某组的因果反事实。']
    rows = []
    for name, profiles in d['capital'].items():
        for cat in D.CATEGORIES:
            a, b = profiles['L1'][cat], profiles['L2.8'][cat]
            rows.append([name, cat, f"{b['mean_gross']-a['mean_gross']:+.4f}",
                f"{b['purchased']-a['purchased']:+.4f}", f"{b['pnl']-a['pnl']:+.4f}",
                f"{b['net_r']-a['net_r']:+.2f}", f"{a['pnl']:+.4f} / {b['pnl']:+.4f}"])
    table(lines, ['系统', '批次', '日均敞口比增量', '购入额增量', '最终利润增量', '净R增量', 'L1/L2.8利润'], rows)
    lines += ['', 'H4/B额外容量主要扩到首仓；B的首仓日均敞口增量大于盈利加仓增量，而H4盈利加仓的最终利润反而下降。v5额外容量主要支持盈利加仓与免于正常换仓，仍高度集中；浮盈判定在加仓当时，不能因为之后赚得多就把当时未浮盈改写为赢家。', '',
        '### v5杠杆放大前10笔（按两年最终净利润差）']
    lots = list(csv.DictReader((D.OUT / 'capital-lots.tsv').open(), delimiter='\t'))
    grouped = defaultdict(lambda: defaultdict(lambda: dict.fromkeys(D.CATEGORIES, 0.)))
    for r in lots:
        if r['system'] == 'v5':
            grouped[(r['code'], r['entry'])][r['lev']][r['category']] += float(r['pnl'])
    top = sorted(grouped, key=lambda k: sum(grouped[k]['L2.8'].values())-sum(grouped[k]['L1'].values()), reverse=True)[:10]
    table(lines, ['票/入场', '最终金额增量', '首仓', '盈利加仓', '未浮盈加仓', '空头'],
        [[str(k), f"{sum(grouped[k]['L2.8'].values())-sum(grouped[k]['L1'].values()):+.4f}",
          *[f"{grouped[k]['L2.8'][cat]-grouped[k]['L1'][cat]:+.4f}" for cat in D.CATEGORIES]] for k in top])
    lines += ['', 'RULES_CN第17行：每笔约0.5%权益，单票25–30%，最大约280%，新仓顺利才加。现行请求风险还乘E8/B2/阶段倍数；同为L1规则不等于固定0.5%现金风险。R030_SCALE没有试跑任何杠杆分配候选，其decisions.tsv记录的是诊断后无候选停止；本轮若限制首仓容量、额外容量只给浮盈仓，属于未运行过的账户级分配形态。', '',
        '## 5. B在L1为什么退步、底座选择', '',
        '全部逐笔并集在[B-H4-L1-pairs.tsv](B-H4-L1-pairs.tsv)，缺席计零且保留同票其他入场。下表完整列出H4≥10R、B同身份加仓后更早止损的赢家；它是路径账面差，不是单笔隔离反事实。']
    rows = []
    for p in d['pairs']:
        if p['early_added_stop'] and p['old_r'] >= 10:
            rows.append([str(p['identity']), number(p['old_r']), number(p['new_r']),
                str(p['old_exit']), str(p['new_exit']), f"{p['delta']:+.4f}"])
    table(lines, ['身份', 'H4 R', 'B R', 'H4退出', 'B退出', '金额差'], rows)
    old = {s['key']: s for s in e['H4']['profiles']['L1']['layers']['segments']}
    new = {s['key']: s for s in e['B']['profiles']['L1']['layers']['segments']}
    table(lines, ['段', 'H4 capture', 'B capture', '吃到变化'],
        [[k, f"{old[k]['capture']:.3f}", f"{new[k]['capture']:.3f}",
          f"{int(new[k]['passed']['capture'])-int(old[k]['passed']['capture']):+d}"]
         for k in old if old[k]['passed']['capture'] != new[k]['passed']['capture']])
    lines += ['', '另有RGTI 2025-09-12、MSTR 2024-02-21等身份缺席，被同票其他较早仓位替代，不能只把缺席一单的R归于保护线。B也在OPEN等同身份有更高R却更少金额，连续本金及首仓金额的差异必须保留。', '',
        '**本轮候选底座选H4**：H4在L1保留6段、46.78分，B仅4段、44.32分；B全仓1R保护实际洗出ASTS/SOUN等赢家。拟修的是新增杠杆分配，先保留H4持有路径；不同时承接B保护线这一已查实的收益代价。B继续作为所有候选的独立参照，不改R032原判。', '',
        '## 验证、勘误与下一段边界', '',
        f"21项冻结输入、特征文件/生成代码、六账户评分及四套验收档逐层表核对，H4完整502日K5名单重建一致；FIFO各笔净损益与逐日总敞口分别对原账户核对，峰值RSS{d['checks']['peak_rss_mib']:.2f}MiB。来源摘要见diagnosis.json/checks。", '',
        '诊断脚本首遍仅对账批次损益，随后补入虚拟期末清算前的真实收盘敞口及逐日总敞口核对，再以相同冻结账户重算；不涉及候选或收益调参。安装器因已有绝对hooksPath拒绝覆盖，已核对现有pre-commit/pre-push调用本checkout的secret_guard.py，沿用现有保护，不绕过钩子。', '',
        '下一段只按本诊断选择≤5个候选，预登记后运行。优先评估原生与似然互补路、严格5/10日记忆的有限增益，以及新增容量流向盈利加仓；至少一项覆盖与杠杆联动。全样本与本年曲线不进入候选。']
    (D.OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines)+'\n')
    raw = list(csv.DictReader((D.OUT / 'capital-daily.tsv').open(), delimiter='\t'))
    by = {(r['system'], r['lev'], r['day']): r for r in raw}
    delta = []
    for system in d['capital']:
        for r in raw:
            if r['system'] == system and r['lev'] == 'L1':
                b = by[system, 'L2.8', r['day']]
                delta.append(dict(system=system, day=r['day'], **{
                    cat+'_amount': float(b[cat])-float(r[cat]) for cat in D.CATEGORIES}, **{
                    cat+'_gross': float(b[cat])/float(b['equity'])-float(r[cat])/float(r['equity']) for cat in D.CATEGORIES}))
    D.tsv('capital-delta-daily.tsv', delta)


if __name__ == '__main__':
    render()
