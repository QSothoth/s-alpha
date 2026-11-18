"""Render bounded R030 path evidence and the daily capital comparison."""
from collections import Counter, defaultdict
import csv
import math
import resource

from studies.martin_luk.flow import r030_scale as S

R, OUT, OLD = S.R, S.OUT, S.OLD


def build():
    directory, snap = S.D.inputs()
    S.guard(directory)
    data = R.P.read(OUT / 'diagnosis.json')
    evidence = {'systems': {}, 'comparisons': {}, 'risk_groups': {}}
    sources = {}
    independent = {}
    for label in ('H4', 'v5'):
        evidence['systems'][label] = data['systems'][label]
        comparisons = []
        risk_groups = {}
        for lev in ('L1', 'L2', 'L2.8'):
            saved = S.load(label, lev)
            path = OUT / f'work/H4-{lev}.json' if label == 'H4' else OLD / f'work/diagnostic-v5-{lev}.json'
            sources[str(path.relative_to(OUT.parent.parent))] = R.B.sha(path)
            trades = R.P.read(OUT / f'trades-2024-{label}-{lev}.json')
            pnls = {S.identity(t): t['pnl'] for t in trades}
            assert len(pnls) == len(trades)
            daily_rows = R.P.read(OUT / f'daily-{label}-{lev}.json')
            interest = 0.
            for previous, today in zip(daily_rows, daily_rows[1:]):
                if today['day'].startswith('2024'):
                    longs = (previous['gross'] * previous['equity'] + previous['equity'] - previous['cash']) / 2
                    interest += saved['rules']['margin_rate'] / 252 * max(0., longs - previous['equity'])
            assert math.isclose(interest, -data['systems'][label][lev]['financing_residual'], abs_tol=1e-8)
            checked = 0
            for trade in saved['account']['trades']:
                if trade['side'] != 1 or trade['exit'] >= '2025':
                    continue
                cash = sum(event['shares'] * event['price'] *
                    (-(1 + saved['rules']['buy_cost']) if event['action'] in ('entry', 'add')
                     else (1 - saved['rules']['sell_cost'])) for event in trade['executions'])
                assert math.isclose(cash, trade['pnl'], abs_tol=1e-9)
                checked += 1
            independent[f'{label}/{lev}'] = dict(financing_from_prior_holdings=interest,
                financing_matches_residual=True, closed_long_cash_flows_checked=checked)
            grouped = {}
            for basis in ('requested', 'actual_initial'):
                groups = defaultdict(Counter)
                for row in saved['opens']:
                    if not (row['filled'] and row['side'] > 0 and row['day'].startswith('2024')):
                        continue
                    risk = row['frac'] if basis == 'requested' else row['val'] * row['risk'] / row['equity']
                    pnl = pnls[row['code'], row['day'], row['side']]
                    groups['above_0.5pct' if risk > .005 + 1e-8 else 'at_most_0.5pct'].update(
                        n=1, pnl=pnl, positive=max(0., pnl), negative=min(0., pnl))
                grouped[basis] = dict(groups)
            risk_groups[lev] = grouped
        for comparison in data['comparisons'][label]:
            by_code = defaultdict(float)
            for row in comparison['trade_differences']:
                by_code[row['identity'][0]] += row['delta']
            slim = {k: v for k, v in comparison.items() if k != 'trade_differences'}
            slim['trade_differences'] = [dict(identity=row['identity'], delta=row['delta'],
                L1=None if row['L1'] is None else row['L1']['pnl'],
                leveraged=None if row['leveraged'] is None else row['leveraged']['pnl'])
                for row in comparison['trade_differences']]
            slim['by_code'] = dict(sorted(by_code.items(), key=lambda r: (-abs(r[1]), r[0])))
            comparisons.append(slim)
        evidence['comparisons'][label] = comparisons
        evidence['risk_groups'][label] = risk_groups
    checks = R.P.read(S.D.OLD / 'verification.json')['frozen_inputs']
    for name, digest in checks.items():
        assert R.B.sha(directory / name) == digest
    for lev in ('L1', 'L2', 'L2.8'):
        replay = S.load('H4', lev)
        assert replay['source_sha256'] == R.B.sha(S.__file__)
        assert replay['engine_sha256'] == R.B.sha(R.wf05_engine.simulate.__code__.co_filename)
    evidence['checks'] = dict(data['checks'], input_hashes=checks, account_hashes=sources,
        replays_match_R029=True, replay_source_matches=True,
        independent_capital_and_cash_flow=independent,
        report_source_sha256=R.B.sha(__file__),
        report_peak_rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    evidence['checks']['R029_evidence_sha256'] = R.B.sha(OLD / 'evidence.json')
    S.write(OUT / 'evidence.json', evidence)
    daily = {(n, lev): R.P.read(OUT / f'daily-{n}-{lev}.json') for n in ('H4', 'v5') for lev in ('L1', 'L2.8')}
    with (OUT / 'daily-comparison-2024.tsv').open('w', newline='') as stream:
        writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
        keys = ('gross', 'positions', 'equity', 'margin_call_signals', 'margin_call_sales', 'gross_sales', 'forced_sold_codes')
        columns = ['day'] + [f'{n}_{lev}_{key}' for n, lev in daily for key in keys]
        writer.writerow(columns)
        for i, row in enumerate(daily['H4', 'L1']):
            if row['day'].startswith('2024'):
                assert all(rows[i]['day'] == row['day'] for rows in daily.values())
                values = []
                for (label, lev), rows in daily.items():
                    profile = data['systems'][label][lev]
                    sales = [s for s in profile['forced_sales'] if s['time'] == row['day']]
                    values += [rows[i][k] for k in ('gross', 'positions', 'equity')]
                    values += [sum(c['signal_day'] == row['day'] for c in profile['margin_calls']),
                               sum(s['action'] == 'margin_call' for s in sales),
                               sum(s['action'] == 'gross' for s in sales), ','.join(s['code'] for s in sales) or 'none']
                writer.writerow([row['day']] + values)
    print('R030 bounded evidence and 252-day comparison saved', flush=True)


def render():
    e = R.P.read(OUT / 'evidence.json')
    old_e = R.P.read(OLD / 'evidence.json')
    lines = ['# R030 第1段：H4 加杠杆为什么变差', '',
        '只读重放，未运行修正规则。H4 三档完整成交、净值与年度计分输入逐项对 R029；v5 复用其三档已核对原账户。输入截止 2025-12-31，没有读取 2026 行情或留出台账。2024 用 2025 拟合只作迁移诊断，两年已反复研究，不是独立样本外。', '',
        '## 1. 三档实际改变的量', '',
        '| 配置 | L1 | L2 | L2.8 |', '|---|---|---|---|',
        '| max_gross，新开及加仓容量 | 1 | 2 | 2.8 |',
        '| maintenance，权益/总敞口 | None | 0.25 | 0.30 |',
        '| 收盘追保触发 | 无 | gross/equity >4 | gross/equity >3.3333 |',
        '| gross_cost | true | false | false |',
        '| margin_rate | 7%年率 | 7%年率 | 7%年率 |',
        '| deleverage | weakest_first | weakest_first | weakest_first |', '',
        '来源为 workflow/capital.py:candidate_rules、rflow_evaluator.py:evaluate 与 simulate、wf05_engine.py:open_pos、try_proof、execute_margin_call。L1 开仓余量把交易费纳入约束；L2/L2.8 允许融资。gross_close 在现行三档均为 false，超 initial 不立即机械卖出。触发 maintenance 后次日有效开盘减至该档 initial，等待期间不新开仓或加仓；没有有效开盘价的票暂不能卖。默认卖出顺序是按现有平均成本计算的每单位初始 R 浮盈从低到高，再按代码排序，已是先卖最弱。', '',
        '单笔请求风险没有直接乘 1、2 或 2.8。基础 risk=0.5%，乘前夜 E8 的0.25/0.5/1，再乘 min(3, B2反馈×阶段倍数)；B2 为0.5/1/2，阶段为1/2，所以可能请求0.0625%至1.5%。这些规则三档完全相同，只有账户成交路径不同才使后续反馈不同。实际首仓取请求风险/1R宽度、单票30%、总敞口余量的最小值；H4 的硬保护为1R，v5 仍按2R宽度定仓。', '',
        '确认目标仍是4×K2参考股数，后续最多一次1×K2加仓，且受30%单票、总容量和整笔风险预算约束；K2参考股数本身也会被当时余量截小。整笔预算是2×请求风险×入场批次权益，不是2×实际首仓风险。融资按前夜超权益的多头市值每日收7%/252，空头借券单独计算。', '',
        '## 2. 2024 路径与强制卖出', '',
        '逐日全表为 [daily-comparison-2024.tsv](daily-comparison-2024.tsv)，252个交易日同时列 H4、v5 的 L1/L2.8 敞口、持仓只数、权益、追保信号/卖出、gross卖出和被卖票名。完整三档每日重建在本机 daily-系统-档位.json，逐日对引擎 gross/open；这里按损益发生年计贡献，跨年单仅计截至2024年末已发生损益，end虚拟清算不提前扣费。', '',
        '| 系统/档位 | 2024收益 | 日均/最高敞口 | 日均持仓 | 追保信号 | 追保卖出 | gross卖出 | 融资残差 |',
        '|---|---:|---|---:|---:|---:|---:|---:|']
    for n, profiles in e['systems'].items():
        for lev, row in profiles.items():
            sales = Counter(s['action'] for s in row['forced_sales'])
            lines.append(f"| {n}/{lev} | {row['net']:+.2%} | {row['mean_gross']:.3f}/{row['peak_gross']:.3f} | {row['mean_positions']:.2f} | {len(row['margin_calls'])} | {sales['margin_call']} | {sales['gross']} | {row['financing_residual']:+.2%} |")
    lines += ['', '六个账户2024均没有追保或强制去杠杆卖出，被这两种机制卖掉的后来大赢家为零；rotate是正常换仓，不能混称追保。', '',
        'H4 第一笔成交分叉在2024-01-02 AFRM，同日顺序为CVNA、MARA、ALT、AFRM。两档批次权益均1、请求风险均1%、初始止损宽1.8884%；L1 余量仅0.09950025，买9.9500%权益，L2.8买30%。第五个UPST在两档都被daily_long拒绝。第一笔大小分叉来自总容量，不是追保或档位风险倍乘。', '',
        '## 3. 配对贡献差及同票抵消', '',
        '交易按代码、入场日、方向配对，缺席一侧计零，单位为初始权益百分点。前十按绝对贡献差排序；这是账面敏感度，不是删除交易后重新执行的因果收益。不同入场日期可能属于同一波，必须同时看下方整票合计。']
    for n in ('H4', 'v5'):
        comparison = e['comparisons'][n][1]
        lines += ['', f'### {n}：L2.8 减 L1 的前十笔', '',
            '| 代码/入场日/方向 | L1贡献 | L2.8贡献 | 差值 |', '|---|---:|---:|---:|']
        for row in comparison['trade_differences'][:10]:
            code, day, side = row['identity']
            fmt = lambda value: '无此入场' if value is None else f'{value*100:+.3f}'
            lines.append(f"| {code}/{day}/{side:+d} | {fmt(row['L1'])} | {fmt(row['leveraged'])} | {row['delta']*100:+.3f} |")
        lines += ['', '| 配对范围 | 身份数 | 贡献差 | 有利差合计 | 不利差合计 |', '|---|---:|---:|---:|---:|']
        for group, row in comparison['groups'].items():
            lines.append(f"| {group} | {row['n']} | {row['delta']*100:+.3f} | {row['positive']*100:+.3f} | {row['negative']*100:+.3f} |")
        lines += [f"| 融资差 | — | {comparison['financing_delta']*100:+.3f} | — | — |",
            f"| 账户净差 | — | {comparison['net_delta']*100:+.3f} | — | — |", '',
            '| 同票全年合计，按绝对差前十 | 贡献差 |', '|---|---:|']
        for code, value in list(comparison['by_code'].items())[:10]:
            lines.append(f'| {code} | {value*100:+.3f} |')
    lines += ['', 'H4 的MSTR 2月21日入场单L1赚50.408个百分点，杠杆档当天已有2月8日盈利仓，因same_code拒绝新开。L1在2月8日被总容量拒绝、2月9日起多次重试，直到2月21日这次入场拿至3月14日climax；杠杆档2月8日仓赚24.307个百分点并于3月4日climax，3月5日另一单再赚14.749个百分点。不能只把缺席2月21日的−50.408当MSTR全部损失，全年该票净差是−10.746个百分点。', '',
        'CVNA同理：L1的9月30日仓10月4日被rotate，10月7日再进赚11.231个百分点；杠杆档保留9月30日仓至12月9日，同日10月7日因same_code拒绝。9月30日配对却有+8.590个百分点有利差；该票全年净差−7.286。不能事后卖掉已有盈利仓只为了买中特定入场日。', '',
        '## 4. 风险与 v5 的放大机制', '',
        '| 系统/档位 | 请求>0.5%的笔数/贡献 | 实际首仓风险>0.5%的笔数/贡献 |', '|---|---|---|']
    for n in ('H4', 'v5'):
        for lev in ('L1', 'L2.8'):
            groups = e['risk_groups'][n][lev]
            request = groups['requested']['above_0.5pct']
            actual = groups['actual_initial']['above_0.5pct']
            lines.append(f"| {n}/{lev} | {request['n']}/{request['pnl']:+.2%} | {actual['n']}/{actual['pnl']:+.2%} |")
    lines += ['', '分组是原路径上的描述，不能把群组差当作把风险夹到0.5%后的账户收益。请求与实际风险不可混用：容量限制可令请求1%的单实际仅风险0.17%，而整笔预算仍以请求值为基准。放宽容量确实会提高部分实际风险和亏损金额，但不能仅凭亏损金额更大就认定固定风险修复有益。', '',
        'v5 的2024 L1→L2.8净差+165.627个百分点，共同交易+190.320、L1独有+1.696、杠杆档独有−17.448、融资−8.941。最大来源RGTI 12月6日同一入场+135.216个百分点；IONQ 10月17日+30.017、SMCI 1月24日+18.248、NVDA 1月9日+16.540。不是每笔同时按2.8倍放大。', '',
        'RGTI初仓占权益L1为9.52%、L2.8为10.00%，但12月9日确认加仓股数为0.006897对0.104748，双方都在12月27日climax退出；权益路径、参考股数和确认容量一起放大赢家。SMCI的1月24日仓在L1无加仓、1月29日rotate，L2.8有两次加仓、持至2月12日climax；NVDA的1月9日仓在L1于1月12日rotate，L2.8持至4月4日。v5额外容量既扩大加仓也避免正常资金换仓卖出已有赢家，其收益优势仍集中且2024多数来自段外，不能承诺杠杆普遍改善。', '',
        '## 5. 三档分数与原结果核对', '',
        '| 系统/档位 | 匹配度v4 | 2024收益 | 2025收益 | 吃到半段 |', '|---|---:|---:|---:|---:|']
    for n in ('v5', 'H4'):
        for lev in ('L1', 'L2', 'L2.8'):
            row = old_e[n] if lev == 'L2.8' else old_e[n]['profiles'][lev]
            lines.append(f"| {n}/{lev} | {row['score']['score']:.2f} | {row['measured']['annual']['2024']['return']:+.2%} | {row['measured']['annual']['2025']['return']:+.2%} | {row['layers']['annual']['all']['counts']['capture']}/28 |")
    lines += ['', '21项冻结输入摘要未变，H4三档完整重放一致；每日总敞口和持仓数独立重建一致，配对交易损益加融资差逐项还原年度净差。由于融资最初按残差定义，单靠此对账不能证明归因正确；另按前日持仓重算六账户利息，均与残差一致，并逐笔核对全部2024已平多头的实际成交净现金流。明细及源账户摘要见evidence.json，完整诊断本机diagnosis.json，回放命令见DIAGNOSTIC_PLAN_CN.md及r030_scale.py入口。未变更引擎、IE47、v4或已记账历史。', '',
        '## 6. 一句结论与候选边界', '',
        'H4加杠杆变差来自容量放松后的入场、确认加仓、止损与持有路径分叉，未查实风险按档倍乘或去杠杆卖赢家等可修机制；它也不是已证明只由1–2笔独立偶然解释。', '',
        '原配对最不利两笔合计−61.639个百分点，占净差约89%，但同票其他入场有大额抵消，不能按这个比例宣称因果集中。收益差还分散在MARA、SOUN等多条路径；融资仅−2.610个百分点。若把这类路径依赖归入任务的“路径偶然”分支，其含义限于没有找到可稳定修复的档位机制，不声称已证明随机性。', '',
        '本轮不登记候选。固定0.5%风险或关闭反馈的参数虽有公开档案出处，但现有分组不能证明它修的是本次下降机制；只给新增交易限资或卖掉旧盈利仓会改变其他执行，缺少本轮因果依据。先卖最弱本来就是默认且未触发。为指定MSTR/CVNA入场改规则会事后拟合，不做。按任务边界停止，完整版本保持v5。']
    (OUT / 'DIAGNOSIS_CN.md').write_text('\n'.join(lines) + '\n')


if __name__ == '__main__':
    build()
    render()
