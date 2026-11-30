"""Render R041 from compact local evidence; no market or trader ledger reads."""
from collections import defaultdict
import argparse
import csv
import json
import statistics

from studies.martin_luk.flow.r041_run import OUT
from studies.martin_luk.flow.r040_report import table, pct, part

V5_SCORE = 57.56663942596104


def read(name):
    return json.loads((OUT/name).read_text())


def capture(row):
    return row['layers']['annual']['all']['counts']['capture']


def number(value, digits=6):
    return '缺失' if value is None else f'{value:.{digits}f}'


def ladder(cases):
    return table(['配置/档','0级分/段','1级分/段','2级分/段','较v5/L2.8','收益24/25'],
        [[name+'/'+lev]+[number(rows[str(k)]['score']['score'])+'/'+str(capture(rows[str(k)])) for k in (0,1,2)]+
         [number(rows['2']['score']['score']-V5_SCORE) if lev=='L2.8' and rows['2']['score']['score'] is not None else '见三档对照',
          '/'.join(pct(rows['2']['attribution'][y]['return']) for y in ('2024','2025'))]
         for name,profiles in cases.items() for lev,rows in profiles.items()])


def annual(cases):
    rows = []
    for name,profiles in cases.items():
        for lev,levels in profiles.items():
            for level,row in levels.items():
                for y,b in row['behavior'].items():
                    score = row['score']['annual'][y]
                    widths = row['stop_widths'][y]['quantiles']
                    rows.append([name+'/'+lev+'/'+level+'/'+y,number(score['score'],5),
                        '/'.join(part(score['parts'],p,2) for p in ('return','coverage','payoff','win','short')),
                        str(b['entries'])+'/'+str(b['closed']),pct(b['win_rate']),pct(b['mean_win']),pct(b['mean_loss']),
                        f"{abs(b['mean_win']/b['mean_loss']):.4f}" if b['mean_win'] and b['mean_loss'] else '缺失',
                        '/'.join(pct(widths.get(k)) for k in ('p10','p50','p90'))])
    return table(['配置/档/级/年','年度v4','收益/覆盖/盈亏比/胜率/空头分','新开/真实闭合','胜率','均赚','均亏','投入盈亏比','止损p10/p50/p90'],rows)


def diagnosis():
    cases = read('diagnosis.json')
    text = ['# R041 第一段：前夜挂单三级诊断','',
        '默认参数在[机制预登记](MECHANISM_PLAN_CN.md)固定，四类分别跑完，未按本段结果调默认值。默认关闭的三档第0/1/2级score与measured逐字段复现R039 RU，第2级账户与树外独立RU规范哈希一致。','',
        ladder(cases),'',
        '第0级开启后只在本人指定买入日挂单，不触发算错过，之后只由真实已完成成交生成20日再买资格；关闭基准仍为原PE，含段峰截止。因此相邻差包含资格变化，不能全部归为纯成交价效应。第1级仅给本人票名，第2级无票名或日期标签。','',
        '## 分年五分项与投入行为','',
        '均赚、均亏和胜率只取非end真实闭合交易，分母为该笔entry/add累计投入、含交易费用；年度按入场年。首仓止损统计所有多头新开，完整min/p25/p75/max保存在diagnosis.json，表列p10/p50/p90。本人目标2024/25为423/940笔、约25%/22%胜率、+15%/+14.1%均赚、−3%/−2.1%均亏。','',
        annual(cases),'',
        'v4的胜率≤30%封顶100，部分盈亏比也会封顶；第二段不用这些封顶分数搜索。空头输入冻结，实际成交会随资金竞争改变。L1收益在首表独立列出，不用L2或第0级分数替代L2.8全市场验收。','',
        '## 成交机制与资源边界','',
        '前夜名单使用d−1原生点名与冻结似然排名，价位只读至d−1；EP量能只读前一日及其前20日。成交以日K判定，突破max(open,价位)、回踩min(open,价位)、EP为open；同日low触止损无条件按止损。收盘收复变体在收盘批次买入，仍施加同日最坏止损压力。日K没有开盘15分钟区间，EP不是原话分钟形态的完整实现。','',
        '下单请求首仓25%，之后沿RU确认加仓、分批与离场；没有按涨价比例卖回。逐层时点表、段内/外收益、利润集中度、三档行为保存在同一JSON摘要，完整边界和启动时误显示旧2026摘要的记录见MECHANISM_PLAN_CN.md。','',
        '独立事件向量和冻结分数公式已重算每个账户的总分、五分项、28段capture及段内外收益；关闭时另核逐笔账户哈希。所有行情回放只用冻结日K至2025-12-31，无新数据、G1、晋升或历史改写。','']
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(text))


def marginals():
    plan = read('plan.json')
    samples = [json.loads(s) for s in (OUT/'trials.jsonl').read_text().splitlines()]
    groups = defaultdict(list)
    for row in samples:
        for key in plan['space']:
            if (key in ('n','epsilon','gap_adr') and row['theta']['kind']!='breakout' or
                key in ('delta','reclaim') and row['theta']['kind'] not in ('ema9','ema21') or
                key in ('gap','volume_ratio') and row['theta']['kind']!='ep' or
                key=='stop_pct' and row['theta']['stop_mode']!='percent' or
                key=='stop_adr' and row['theta']['stop_mode']!='adr' or
                key=='retry_max' and row['theta']['retry_days']==0):
                continue
            groups[row['fold'],key,str(row['theta'][key])].append(row)
    data = []
    for (fold,key,value),rows in sorted(groups.items()):
        base = plan['baseline'][fold]
        data.append(dict(fold=fold,knob=key,value=value,n=len(rows),
            objective_delta=statistics.fmean(r['metric']['objective']-base['objective'] for r in rows),
            behavior_delta=statistics.fmean(r['metric']['behavior_distance']-base['behavior_distance'] for r in rows),
            capture_delta=statistics.fmean(r['metric']['capture_mean']-base['capture_mean'] for r in rows),
            mean_loss=statistics.fmean((r['metric']['behavior']['mean_loss'] or 0.) for r in rows)))
    with (OUT/'marginal_effects.tsv').open('w') as stream:
        writer = csv.DictWriter(stream,fieldnames=list(data[0]),delimiter='\t',lineterminator='\n')
        writer.writeheader()
        writer.writerows(data)
    text = ['# R041 旋钮边际关联','',
        '每行来自预抽随机组合的训练摘要；排除父机制关闭的字段，标出样本数，不保证每次扰动实际改变成交。Δobjective、Δ行为距离为负才改善，Δcapture为正才改善。不同字段同时改变，表中是边际关联，不是单变量因果效应；不使用验证或v4排序。','',
        table(['训练折','旋钮','值','n','Δobjective','Δ行为距离','Δcapture均值','均亏'],
              [[r['fold'],r['knob'],r['value'],r['n'],f"{r['objective_delta']:+.6f}",f"{r['behavior_delta']:+.6f}",
                f"{r['capture_delta']:+.6f}",pct(r['mean_loss'])] for r in data]),'']
    (OUT/'MARGINAL_EFFECTS_CN.md').write_text('\n'.join(text))


def results():
    plan,selected,validation,result = [read(n) for n in ('plan.json','selections.json','validation.json','results.json')]
    samples = [json.loads(s) for s in (OUT/'trials.jsonl').read_text().splitlines()]
    cases = result['cases']
    qualified = [r['id'] for r in validation['checks'] if r['train']!='cluster' and r['passed']]
    independent = read('final_independent.json') if (OUT/'final_independent.json').exists() else {}
    text = ['# R041：前夜条件单与贴价止损搜索','',
        f'实际随机配置{len(samples)}个，年度两年objective同向改善{len(qualified)}项：'+('、'.join(qualified) or '无')+'。三份交付按训练前封存顺序先列合格项，再补失败诊断；未把失败项列为保留配置。','',
        '操作边界有偏差：启动通用入口和首次遗漏RFLOW_SELECTION_ONLY的历史测试读取了旧全期凭据，包含2026；因此不能认定“全程2026隔离”通过。R041候选计算全部走受限2024–2025入口，没有新2026回放或将2026值用于本轮选择，细节和纠正记录见自我复核。','',
        '第一段先提交机制与三级诊断，第二段搜索空间与完整预抽池见[预登记](PLAN_CN.md)、plan.json；全部训练封存后才开始一次验证。两年历史和冻结跨年画像均已反复使用，本轮是条件交叉拟合，不是新独立样本外。','',
        '## 年度两向与簇留一','',
        table(['配置','训练→验证','训练objective/基点','验证objective/基点','训练capture均值/基点','验证capture均值/基点','两段同号'],
            [[r['id'],r['train']+'→'+r['test'],f"{r['training']['objective']:.6f}/{plan['baseline'][r['train']]['objective']:.6f}",
              f"{r['validation']['objective']:.6f}/{plan['baseline'][r['test']]['objective']:.6f}",
              f"{r['training']['capture_mean']:.5f}/{plan['baseline'][r['train']]['capture_mean']:.5f}",
              f"{r['validation']['capture_mean']:.5f}/{plan['baseline'][r['test']]['capture_mean']:.5f}",r['passed']]
             for r in validation['checks']]),'',
        '两向同号指同一配置在训练年和对侧验证年的无封顶objective均比同窗收盘RU下降。capture与行为距离各自保留，允许目标两块之间权衡，不能把objective改善说成每个指标均改善。簇训练为2025年1–8月及11月4日起两个独立平仓账户，9月2日–11月3日验证，跨窗段剔除；簇通过单列，不给年度合格资格。','',
        '## 三份交付的完整三级阶梯','',
        table(['配置','身份'],[[name,'年度行为/capture综合目标合格' if c['qualified'] else '失败诊断'] for name,c in cases.items()]),'',
        ladder({name:c['profiles'] for name,c in cases.items()}),'',
        table(['参数']+list(cases),[[key]+[str(c['theta'][key]) for c in cases.values()] for key in plan['defaults']]),'',
        '第0级使用本人票/日期，但不使用段峰结束再买；第1级本人票名+自己前夜名单；第2级全市场。同收RU关闭基准L2.8为79.804320→68.742843→52.930803、22→11→7段；旧因果再买第0级约75.80/21段，资格仍与本轮新挂单不同。','',
        '## 分年五分项、赚亏与止损分布','',annual({name:c['profiles'] for name,c in cases.items()}),'',
        '## 利润来源、集中度、杠杆与时点','',
        table(['配置/档/年','段内贡献','段外贡献','融资/余项','净收益','前三笔/净利','去最大一笔收益','多头/空头新开','逐层时点'],
          [[name+'/'+lev+'/'+y]+[pct(row['attribution'][y][k]) for k in ('inside_return','outside_return','residual_return','return')]+
           [pct(row['attribution'][y]['top3_share']),pct(row['attribution'][y]['without_top1_return']),
            str(row['behavior'][y]['long_entries'])+'/'+str(row['behavior'][y]['entries']-row['behavior'][y]['long_entries']),
            '/'.join(str(v) for v in row['layers']['annual'][y]['counts'].values())]
           for name,c in cases.items() for lev,levels in c['profiles'].items() for row in [levels['2']] for y in ('2024','2025')]),'',
        f'计划每折{plan["fold_trials"]}个，实际'+ '、'.join(f'{fold}={sum(r["fold"]==fold for r in samples)}' for fold in plan['pools'])+
        f'；{len(validation["checks"])}次逐配置一次验证，没有替补验证。训练每次仅存trials.jsonl一行，v4只用于最终验收。参数边际均值和有效样本数见[MARGINAL_EFFECTS_CN.md](MARGINAL_EFFECTS_CN.md)。','',
        '## 首日最坏止损与独立现金账','',
        table(['配置/L2.8','挂单多头成交','首日止损','比例','现金账权益最大误差','真实截断前缀数'],
            [[name,row['fills']['checked'],row['fills']['first_day_stops'],
              pct(row['fills']['first_day_stops']/row['fills']['checked']) if row['fills']['checked'] else '缺失',
              f"{row['cash']['curve_max_error']:.3g}",len(row['prefixes'])] for name,row in independent.items()]),'',
        '时点列依次为日K上限/及时信号/实际成交/最大仓位≥10%/吃到半段，沿旧口径按成交日收盘判断及时；实际盘中入场价体现在账户与capture，不改旧上限。未触发挂单不算触发信号。','',
        '关键算术、执行前缀、截断单测、独立复核与测试状态见[自我复核](SELF_REVIEW_CN.md)。不修改v5、IE47、v4或历史账，未运行独立G1。下一轮优先把前夜认票与首日存活的入场结构配套：先量及时可成交、首日存活和名额的可达上限，再扩名单或配置；不能用均亏改善掩盖capture或收益退步。','']
    (OUT/'REPORT_CN.md').write_text('\n'.join(text))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=('diagnosis','marginals','results'))
    globals()[parser.parse_args().action]()
