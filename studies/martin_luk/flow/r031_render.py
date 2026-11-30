"""Verify and render the entry-time diagnostic before candidate registration."""
import math
from pathlib import Path

import numpy as np

from studies.martin_luk.flow import r031_diagnose as R


def fmt(value):
    return '缺失' if value is None else f'{value:.3f}'


def table(headers, rows):
    return ['| ' + ' | '.join(headers) + ' |', '|' + '---|' * len(headers)] + [
        '| ' + ' | '.join(map(str, row)) + ' |' for row in rows]


def main():
    x = R.P.read(R.OUT / 'diagnosis.json')
    checks = 0
    for name, digest in x['sources'].items():
        assert R.P.sha(R.P.ROOT / name) == digest, name
        checks += 1
    pref = R.P.read(R.P.OUT / 'result.json')
    original = {(r['name'], r['offset']): r for r in pref['distributions']}
    for r in x['dimensions']:
        for fit in r['fits'].values():
            if fit is None:
                continue
            curve = fit['curve']
            assert sum(curve['market']) == curve['market_n']
            assert sum(curve['his']) == curve['his_n']
            np.testing.assert_allclose(np.dot(np.asarray(curve['market']) / curve['market_n'], curve['ratio']), 1)
            for g, a in fit['groups'].items():
                assert sum(a['counts']) == a['n'] == a['distribution']['n']
        if (r['name'], r['offset']) in original:
            old = original[r['name'], r['offset']]['his']
            actual = r['fits']['all']['groups']['his']['distribution'] if r['fits']['all'] else None
            if old['n']:
                assert actual['n'] == old['n'] and actual['total'] == old['total']
                np.testing.assert_allclose([actual[q] for q in ('p10', 'p25', 'p50', 'p75', 'p90')],
                    [old[q] for q in ('p10', 'p25', 'p50', 'p75', 'p90')], rtol=2e-6, atol=1e-6,
                    err_msg=str((r['name'], r['offset'])))
    assert len(x['dimensions']) == len(R.P.FIELDS) * 2 == 138
    assert sum(x['groups']['all'][g]['n'] for g in 'abcd') == 1179
    assert math.isclose(sum(x['groups']['all'][g]['net_r'] for g in 'abcd'),
                        x['daily_pnl']['inside_r'] + x['daily_pnl']['outside_r'], abs_tol=1e-6)
    lines = ['# R031 第1段：画像相似的段外亏损票差在哪里', '',
        '可用一个未进入 H4 的本人偏好维度区分分布：**前收 20 日高点回撤 / ADR**，两折本人平均 log 似然比均比段外亏损组高约 0.394。曲线偏向中段，不能简化成“回撤越小越好”。这只是区分本人公开买入与亏损票，不证明能区分所有赢家与输家；该维度也会惩罚若干原账户赢家，第2段必须完整重放。', '',
        '依据用户 task-r031-lookalikes.md，口径先固定于 [DIAGNOSTIC_PLAN_CN.md](DIAGNOSTIC_PLAN_CN.md)。本段没有运行候选。输入截止2025-12-31，2024反向拟合只作迁移诊断；2024–2025已反复研究，不是独立样本外。本人只有12/21笔日级公开买入，偏赢单、含重复买入与chart日期误差，不能代替完整交易台账。', '',
        '## 全部多头与两种段内外口径', '',
        'a按入场日位于该票主升段；b/c/d均为段外入场，分别是净R≥5、净R<0和0≤R<5。余组d保证不遗漏小赚。2025的c、d各有3笔期末未平，采用选择期末标记，未查看后续结果。下表按入场年、整笔损益计，金额为初始权益=1。', '']
    lines += table(['年', '组', '笔数/已平', '净R', '金额'], [[y, g, f"{a['n']}/{a['closed']}", f"{a['net_r']:+.2f}", f"{a['pnl']:+.6f}"]
        for y in ('2024', '2025', 'all') for g, a in x['groups'][y].items() if g != 'his'])
    p = x['daily_pnl']
    lines += ['', f"原报告的逐日发生口径：全部多头段内{p['inside']:+.6f}（{p['inside_r']:+.2f}R），段外{p['outside']:+.6f}（{p['outside_r']:+.2f}R）。入场标签a的整笔金额只有+1.602090，因为段前入场也可在段内获利、段内入场也可在峰后亏损。不能将这两张账互换。融资及空头不硬分给入场维度；R030报告的分年段内外百分比保留原样。", '',
        '## 全部维度的差异', '',
        '全部69字段×前/当收共138视图均在diagnosis.json。市场边界、本人及亏损组逐档计数、有效/缺失数、分位数和五组似然完整保存。下表按两年TV较小值降序列出全部视图；TV比较检验年本人和c，不平滑，log差用另一年本人/市场拟合的+1平滑曲线。稳定指两年log差均>0，不等于统计显著。raw表示可作为原始指标，状态与冻结综合分只描述。', '']
    lines += table(['字段', '视图', 'TV24', 'TV25', 'log差24', 'log差25', '两年同向', '原始指标'], [[r['name'], '当收' if r['offset'] == 0 else '前收',
        *[fmt(r['fits'][y]['tv']) if r['fits'][y] else '无样本' for y in ('2024', '2025')],
        *[fmt(r['fits'][y]['log_gap']) if r['fits'][y] else '无样本' for y in ('2024', '2025')],
        '是' if r['stable'] else '否', '是' if r['raw_candidate'] else '仅描述'] for r in x['dimensions']])
    stable = [r for r in x['dimensions'] if r['stable'] and r['raw_candidate']]
    lines += ['', '### 差异最大的稳定原始维度与曲线出处', '',
        '曲线按市场十分位从低到高，边界为该拟合年本人买入日的同日基本市场；“他的票偏哪档”直接读本人/市场频率比，不从收益找阈值。前收20日回撤的拟合峰分别在第3档和第5档，亏损组的分布更分散；两年不能用一个共同的单调上限概括。', '']
    for r in stable[:5]:
        lines += [f"### {r['name']}（{'前收' if r['offset'] else '当收'}）", '']
        for y in ('2024', '2025'):
            a = r['fits'][y]
            lines += [f"检验{y}，拟合{a['train']}；H4原7维中{'已选' if a['in_H4'] else '未选'}。",
                '边界：' + ' / '.join(fmt(v) for v in a['curve']['edges']) + '。',
                '本人/市场：' + ' / '.join(fmt(v) for v in a['curve']['ratio']) + '。',
                '亏损/市场：' + ' / '.join(fmt(v) for v in a['groups']['c']['ratio']) + '。', '']
            lines += table(['组', '有效/全部', 'P25', 'P50', 'P75', '平均log似然'], [[g,
                f"{b['n']}/{b['distribution']['total']}", *[fmt(b['distribution'][q]) for q in ('p25', 'p50', 'p75')], fmt(b['mean_log_likelihood'])]
                for g, b in a['groups'].items()])
            lines += ['']
    lines += ['watch_age前收的TV排名最高，但本人有效样本稀疏，且是冻结IE47观察状态，不能把它当作本人独立偏好，亦不能借此建观察池。所有指标的有效n和缺失数均保留，不把缺失强塞尾部。', '',
        '## 市况、相似票宽度与同伴', '',
        '市况、QQQ21日涨幅与距252日高点均截止前收；E8保持原定义。同日相似票数量为基本市场中H4分数严格超过拟合折本人分数P25的只数。阈值2024=' + fmt(x['score_thresholds']['2024']) + '、2025=' + fmt(x['score_thresholds']['2025']) + '，两折尺度不同，不能直接对绝对分数设一个共同阈值。', '']
    lines += table(['年/组', 'n', 'QQQ≥EMA21', 'E8=.25/.5/1', 'QQQ21%中位', '距高%中位', '相似票P25/中位/P75', '无选中同伴/有效'], [[y + '/' + g,
        x['groups'][y][g]['n'], a['counts']['market_stage'].get('1', 0),
        '/'.join(str(a['counts']['e8'].get(str(v), 0)) for v in (.25, .5, 1.)),
        fmt(a['qqq21_pct']['p50']), fmt(a['qqq_high252_pct']['p50']),
        '/'.join(fmt(a['lookalike_count'][q]) for q in ('p25', 'p50', 'p75')),
        f"{a['counts']['selected_peer_count'].get('0', 0)}/{a['selected_peer_count']['n']}"]
        for y in ('2024', '2025', 'all') for g, a in x['contexts'][y].items()])
    lines += ['',
        '相似票宽度本人两年中位22/12，c为20/5，但b为16.5/5.5，与c仍重叠。QQQ在EMA21上方的本人比例9/12与18/21、c为320/441与323/520；同一情境里仍有大量赢家和亏损，不能据此宣布一个盈利开关。E8=1本人8/12、10/21，c为208/441、174/520，也不支持只怪最低E8。', '',
        '同伴只量“入场前60日收益相关≥0.6且同日进入K5”的其他票数，逐中心计算，不传递合并，不是真实产业题材。本人即使没入选也与同一K5比较，最多有5个同伴；股票缺历史则缺失。现有industry.json是2026事后静态快照，未用它补历史板块；真实板块/催化题材无时点标签，未量。本人25/32有效买入没有选中同伴，c为643/961；没有证据把“必须同题材成组”当作本人稳定硬门。', '',
        '## 拉伸与K5名次', '']
    focus = {(r['name'], r['offset']): r for r in x['dimensions']}
    lines += table(['年/组', '当日涨幅/ADR中位', '距EMA21/ADR中位', '当日强度分位中位', 'K5各名次笔数1–5'], [[y + '/' + g,
        fmt(focus['day_gain_adr', 0]['fits'][y]['groups'][g]['distribution']['p50']),
        fmt(focus['ema21_distance_adr', 0]['fits'][y]['groups'][g]['distribution']['p50']),
        fmt(a['gain_percentile']['p50']), '/'.join(str(a['counts']['rank'].get(str(k), 0)) for k in range(1, 6))]
        for y in ('2024', '2025') for g, a in x['contexts'][y].items()])
    lines += ['',
        '2024的c入场当日中位−0.195ADR、EMA21距离−0.042ADR，本人是+2.372、+3.059；2025的c则+0.935、+1.667，本人+0.417、+0.946。拉伸差异翻转，不能统一限追涨。2024亏损较多落第4/5名（213/441），2025却较多在第1/2/3名（370/520），不能只砍后排。各名次需以全部成交为分母判断亏损率，原始逐笔和余组均已保存。', '',
        '下表以各名次全部多头为分母，亏损只数仍特指c，避免把某名次入场多误作更差。', '']
    lines += table(['年/名次', '全部多头', '段外亏损c', 'c/全部', '全部净R'], [[y + '/' + str(rank),
        len(all_rows), len(losses), f'{len(losses) / len(all_rows):.1%}' if all_rows else '缺失',
        f"{sum(r['net_r'] for r in all_rows):+.2f}"] for y in ('2024', '2025') for rank in range(1, 6)
        for all_rows in [[r for g in 'abcd' for r in x['rows'][g] if r['day'].startswith(y) and r['rank'] == rank]]
        for losses in [[r for r in x['rows']['c'] if r['day'].startswith(y) and r['rank'] == rank]]])
    lines += ['',
        '## 第2段边界与验证', '',
        '已找到稳定原始偏好维度，因此允许第2段。优先检验排名第一的前收20日回撤/ADR，把原始本人/市场曲线加入H4或按曲线≥1硬筛；随后才考虑第二个不重复的稳定维度。参数、折间曲线及阈值必须在运行账户前冻结，不能根据本段赢家收益另调峰值。对照真实赢家的平均似然并非都更高，所以目前没有收益改善结论。横截面指标足够表达这些假设，不新增观察池。', '',
        f"核对{x['checks']['views']}视图、1179笔多头全覆盖，{checks}项来源摘要前后相同；本人分位与原PREF_BANDS逐字段核对（float32误差容限2e-6），逐日R和整笔R核对一致。诊断进程峰值RSS为{x['checks']['peak_rss_mib']:.2f}MiB，systemd组受850MiB约束。测试和命令另见TESTS_CN.md。没有G1、候选、2026账户或新数据。"]
    (R.OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines) + '\n')
    R.write('stage1_verification.json', dict(source_hashes_checked=checks, views=138, all_longs=1179,
        original_trader_distributions_match=True, likelihood_frequencies_reconcile=True,
        daily_and_whole_trade_r_reconcile=True, no_candidate_replay=True,
        report_sha256=R.P.sha(R.OUT / 'DIAGNOSIS_CN.md')))
    print('R031 stage 1 independently reconciled and rendered', flush=True)


if __name__ == '__main__':
    main()
