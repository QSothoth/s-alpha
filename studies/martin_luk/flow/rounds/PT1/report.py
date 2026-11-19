"""Render the PT1 recognition evidence from the completed measurement."""
import json
from pathlib import Path
from statistics import fmean

from . import fit, measure, samples


def table(headers, rows):
    return ['| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join(['---'] * len(headers)) + ' |',
            *['| ' + ' | '.join(map(str, row)) + ' |' for row in rows], '']


def dec(value, digits=3):
    return '—' if value is None else f'{value:.{digits}f}'


def pct(value):
    return '—' if value is None else f'{value:.2%}'


def target_band(rule):
    i = max(range(len(rule['log_ratio'])), key=rule['log_ratio'].__getitem__)
    edges = rule['edges']
    if rule['kind'] == 'category':
        band = f'= {edges[i]:.4g}'
    else:
        lo = '−∞' if i == 0 else f'{edges[i - 1]:.4g}'
        hi = '+∞' if i == len(edges) else f'{edges[i]:.4g}'
        band = f'({lo}, {hi}{")" if i == len(edges) else "]"}'
    return band, rule['log_ratio'][i], rule['positive'][i], rule['negative'][i]


def t3(result, name, width=20):
    return result['arms'][name]['tiers'][str(width)]['metrics']['3']


def behavior():
    """Quote the original records for context without creating an account."""
    root = Path(__file__).resolve().parents[5]
    trader = json.loads((root / 'studies/martin_luk/notes/TRADER_PROFILE.json').read_text())['targets']
    records = [r for r in samples.archive.rows('kn4/accounts-pooled.jsonl') if r['arm'] == 'G1']
    rows = {lev: [r for r in records if r['leverage'] == lev] for lev in ('L2.8', 'L1')}
    assert all(len(values) == 11 for values in rows.values())

    def g1(lev, year, group, field):
        return fmean(r[group][year][field] for r in rows[lev])

    def paired(group, field, formatter):
        return ['／'.join(formatter(g1(lev, y, group, field)) for y in ('2024', '2025')) for lev in rows]

    def status(g1_vals, target_vals):
        return '／'.join('—' if t is None else '是' if abs(g - t) <= .2 * abs(t) else '否'
                        for g, t in zip(g1_vals, target_vals, strict=True))

    def render(name, targets, group, field, formatter):
        return (name, '／'.join(formatter(t) if t is not None else '—' for t in targets),
                *paired(group, field, formatter), status([g1('L2.8', y, group, field)
                                                         for y in ('2024', '2025')], targets))

    output = [
        render('年收益', [trader[f'return_{y}']['value'] for y in ('2024', '2025')], 'annual', 'return', pct),
        render('年交易笔数', [423, trader['trades_2025']['value']], 'behavior', 'entries', lambda x: dec(x, 1)),
        render('年胜率', [trader[f'win_{y}']['value'] for y in ('2024', '2025')],
               'behavior', 'win_rate', pct),
        render('平均赢幅', [.15, None], 'behavior', 'mean_win', pct),
        render('平均亏幅', [-.03, None], 'behavior', 'mean_loss', pct),
        ('平均持有交易日', '—', *paired('behavior', 'holding_mean', lambda x: dec(x, 1)), '—'),
        ('钱在公开段上（两年）', '—',
         *(pct(fmean(r['summary']['money_share'] for r in rs)) for rs in rows.values()), '—'),
        ('主动单票上限', '25%–30%', '30%', '30%', '是'),
        ('定仓毛敞口上限', '约 2.8×', '2.8×', '1.0×', '是'),
    ]
    lines = ['## G1 原账与公开行为', '',
             '年份列按 2024／2025 排列。G1 数字沿 KN4 归档取各档 11 种子。20% 相对差按 L2.8 列核对，'
             '本金收益、笔数、胜负均幅和持有期沿原账口径。',
             ' [公开机制档案](../../../notes/TRADER_PROFILE.json) · [G1 原报告](../KN4/REPORT_CN.md)', '']
    return lines + table(('指标', 'Martin 公开值', 'G1 L2.8', 'G1 L1', '相差 ≤20%'), output)


def render(data):
    all_results = data['results']
    result = all_results['pooled']
    baseline = measure.BASELINE
    winner = result['preferred']
    old = result['arms'][baseline]
    selected = result['arms'][winner]
    model = selected['model']
    primary_old, primary_new = (t3(result, arm) for arm in (baseline, winner))
    influence = {a['name']: selected['auc']['common'] - a['auc']
                 for a in selected['ablation'][:len(model['features'])]}
    prominent = sorted(model['features'], key=lambda k: -influence[k])[:3]
    close_to_words = {
        'dollar_vol20_M': 'Martin ①流动性分层，方向一致。拟合下限远高于 premier 的 1 亿美元',
        'days_since_10pct_gap': 'Martin ④用大跳空识别 EP。71 日后的偏好缺乏原话依据，120 也含未见过该事件',
        'adx14': '③关注领涨名单，ADX 中段为日 K 代理，具体区间无公开原话',
        'macd_hist_pct': '②追踪个股动量，MACD 柱及阈值是研究代理',
        'gap_today_adr': '②④关注跳空，前夜 ADR 归一化开盘跳空只对应日 K 近似',
        'ema21_retest_count': '④偏好底部里的头次回调。累计回踩为零与等待头次相容，无法确认形态',
        'low50_lift_pct': '④关注底部回调后的再启动。距 50 日低位的涨幅区间来自样本',
        'supertrend_flip_days': '③关注个股阶段升级。Supertrend 翻转后的天数为研究代理',
    }
    units = {'dollar_vol20_M': '20 日均成交额（百万美元）',
             'days_since_10pct_gap': '距上次 10% 向上跳空的交易日数', 'adx14': 'ADX14'}
    short = '、'.join(f'{units.get(name, name)} {target_band(model["rules"][name])[0]}' for name in prominent)
    case_note = '流动性方向对得上 Martin 原话，长跳空间隔和 ADX 精确区间来自样本'
    verdict = ('值得进入已成交试仓的早期加仓对照，先用小仓证实和原 A1 配对。'
               if result['passed'] else '本轮未达到接回账户的条件，保留 G1 的首仓、加仓和让位规则。')
    lines = ['# PT1 · G1 已成交试仓的段内识别', '',
             f'合并拟合的同样本成交日 AUC 为 **{selected["auc"]["common"]:.3f}**，'
             f'PF1 LOG+ 为 **{old["auc"]["common"]:.3f}**，前 20% 的 T+3 认出 '
             f'**{primary_new["segments"]}/28 段**，原模型为 **{primary_old["segments"]}/28 段**。',
             f'逐项消融下最有用的特征档为 {short}，{case_note}。',
             verdict, '']
    lines += behavior()
    lines += ['## 样本与时点', '',
              '实际成交均来自 KN4 的 G1 合并拟合全池，覆盖两档各 11 个种子。冻结池为 3,433 只，区间内退市股票覆盖不全。每笔多头首开与已成交再试均计一试，'
              '段首至峰日含两端。拟合给每一股日同权，原账逐笔保留在读数分母。负类以公开段为准，'
              '段首的图表标注可能有 1–2 个交易日误差。',
              ' [预登记](PREREG_CN.md) · [逐笔成交与标签](/root/replication-jobs/pt1/fills.csv.gz)', '']
    scopes = {'合计': result['sample'], **data['scopes'],
              **{yr: all_results[yr]['sample'] for yr in ('2024', '2025')}}
    lines += table(('范围', '试仓', '正类', '负类', '不同股票', '正类股票', '股日', '正类股日', '曾成交段', '再试'),
                   [(k, *(r[x] for x in ('trials', 'positive', 'negative', 'stocks', 'positive_stocks',
                                         'unique', 'unique_positive', 'filled_segments', 'retries')))
                    for k, r in scopes.items()])
    lines += ['T+0 用成交日前夜。T+1、T+3、T+5 从次日开始累计，机会截至该笔原交易实际离场日开盘前'
              '和公开段峰日。还剩半段按几何中点判断，T+0 用成交价，T+1 起用对应交易日实际开盘价。'
              '加仓行动仍受原 G1 的持仓与次开约束。每档按训练成交日分数定一个阈值，等分整档进出。'
              '似然比的 sigmoid 是等先验偏好读数，试仓中实际段内频率为 '
              f"{pct(result['sample']['positive'] / result['sample']['trials'])}。",
              ' [逐日分数与截点](/root/replication-jobs/pt1/scores.csv.gz)', '']
    lines += ['## 合并拟合主读数', '']
    lines += table(('模型', '入选项', '同样本 AUC', '同样本去重股日 AUC', '全量 AUC', '共同有分试仓'),
                   [(name, '108' if arm['model'] is None else len(arm['model']['features']),
                     *(dec(arm['auc'][k]) for k in ('common', 'unique_common', 'all')), arm['auc']['common_n'])
                    for name, arm in result['arms'].items()])
    leverage_auc = '，'.join(f"{k} " + '／'.join(dec(v['common']) for v in a['auc_by_leverage'].values())
                             for k, a in result['arms'].items())
    lines += [f'按 L2.8／L1 拆开，同样本成交日 AUC 为 {leverage_auc}。', '',
              '全量 AUC 将 PF1 资格不足的成交放在末位。下表每格是该窗口的认段数／误认笔数（占全部试仓）。'
              '使用固定阈值连续观察，次日到第五日任何一次过线都计入该笔，累计误认可超过成交日的阈值分位。', '']
    tier_rows = []
    for name, arm in result['arms'].items():
        for width, tier in arm['tiers'].items():
            metrics = tier['metrics']
            cut = tier['cut']
            cells = [f'{m["segments"]}／{m["false_positive"]}（{pct(m["false_rate"])}）'
                     for m in metrics.values()]
            tier_rows.append((name, f'{width}%', f'{cut["probability"]:.6f}',
                              f'{cut["train_pass"]}/{cut["train_n"]}', *cells))
    denominators = tuple(result['oracle'][str(h)]['segments'] for h in measure.HORIZONS)
    lines += table(('模型', '档', '概率阈值', '拟合池通过', *[f'T+{h}' for h in measure.HORIZONS]), tier_rows)
    lines += [f'28 段中，有段内成交的上限是 {denominators[0]} 段，次日、三日、五日窗口的原路径上限为 '
              f'{denominators[1]}／{denominators[2]}／{denominators[3]} 段。'
              '两档种子共享历史行情，下表列两档分别取并集及逐种子均值。', '']
    lines += table(('模型 · 前 20% T+3', 'L2.8 并集／每种子／误认', 'L1 并集／每种子／误认',
                    '还剩半段', '还剩半段且在首加前'), [
        (name, *(f"{v['union']}／{v['mean']:.2f}／{pct(v['false_rate'])}" for v in m['per_leverage'].values()),
         m['timely_segments'], m['early_add_segments']) for name, m in
        [('原路径上限', result['oracle']['3']), *((a, t3(result, a)) for a in result['arms'])]])
    lines += table(('预登记 · 前 20% T+3', 'AUC 至少 +0.02', '至少多 2 段', '误认率不升', '还剩半段数不降'),
                   [(name, *('通过' if item else '未过' for item in gates.values()))
                    for name, gates in result['criteria'].items()])

    limit = result['oracle']['3']['segments']
    old_zero, extended_zero = (result['arms'][name]['tiers']['20']['metrics']['0']
                               for name in (baseline, '扩展重训'))
    old_keys, new_keys = (set(m['segment_keys']) for m in (primary_old, primary_new))
    gained = '、'.join(data['segments'][key][0] for key in sorted(new_keys - old_keys))
    lost = '、'.join(data['segments'][key][0] for key in sorted(old_keys - new_keys))
    lines += [
        f'预登记的增量门槛相当于 {primary_old["segments"] + 2} 段，'
        f'超过原成交路径的 {limit} 段上限。该门槛在此样本不可达。'
        '两臂的实测覆盖均下降，且误认升高，即使以旧模型持平为线，结论也相同。',
        f'前 20% 下，{winner} 新认出 {gained or "—"}，漏掉原模型已认出的 {lost or "—"}。'
        '前 10% 两臂各多认出两段，同时误认笔数增加。',
        f'扩展重训在前 20% 的成交日认出 {extended_zero["segments"]} 段，原模型 {old_zero["segments"]} 段，'
        f'误认由 {pct(old_zero["false_rate"])} 降到 {pct(extended_zero["false_rate"])}。'
        '已成交样本说明成交日前夜有区分信息，首仓是否获益需要评估完整可下单集合。', '',
    ]
    lines += ['## 28 段逐段核对', '',
              '成交和可观察窗口取全部 22 路原账的并集。末三列写前 20% T+3 窗口内的最早过线日。', '']
    earliest = {}
    for name in result['arms']:
        first = {}
        for item in t3(result, name)['firsts']:
            key, day = item['segment'], item['day']
            first[key] = min(first.get(key, day), day)
        earliest[name] = first
    lines += table(('股票', '段首', '段峰', '有段内成交', 'T+3 可观察', *result['arms']), [
        (*segment, '有' if key in result['oracle']['0']['segment_keys'] else '—',
         '有' if key in result['oracle']['3']['segment_keys'] else '—',
         *(first.get(key, '—') for first in earliest.values()))
        for key, segment in sorted(data['segments'].items(), key=lambda item: (item[1][1], item[1][0]))])

    lines += ['## 偏好区间与消融', '',
              '下表的首选档按平滑后的正负类频率比最高定义，贡献为自然对数。完整每档边界和权重在结果文件，'
              '可表达中段偏好，也允许数据支持单侧区间。 [结果、各档权重与逐段首达](/root/replication-jobs/pt1/results.json)', '']
    for name in fit.CANDIDATES:
        arm = result['arms'][name]
        fitted = arm['model']
        intervals = []
        for feature, rule in fitted['rules'].items():
            band, log_ratio, p, n = target_band(rule)
            note = close_to_words.get(feature, '见日 K 代理与原话对照')
            intervals.append((f'`{feature}`', band, f'{log_ratio:+.3f}', f'{p:.0f}／{n:.0f}', note))
        lines += [f'### {name}', '']
        lines += table(('因子', '首选原值档', '对数似然比', '正／负股日', '原话关系'), intervals)
        lines += table(('移除项', '同样本 AUC', '较未消融', '认段 T+3', '误认 T+3'),
                       [(a['name'], dec(a['auc']), f"{a['auc'] - arm['auc']['common']:+.3f}",
                         a['metrics']['segments'], pct(a['metrics']['false_rate'])) for a in arm['ablation']])
        path = ' → '.join(f"`{step['added']}` {step['auc']:.3f}" for step in fitted['path'])
        lines += [f'拟合逐项加入的股日 AUC 为 {path}。保留子集的股日 AUC 为 '
                  f'{fitted["selected_train_auc"]:.3f}。', '']
    lines += ['每次移除后在训练成交日重新定前 20% 阈值，剩余区间权重沿原拟合。'
              '扩展重训入选的新增项是距 50 日低点涨幅。显式 ETF 三态、日 K SMC、筹码及新增的观察池年龄'
              '均参加搜索，本轮的精简模型未保留这些项。',
              ' [指标准备与原话](../../../../../skills/trader-replication/references/STANDARD_INDICATORS_CN.md) · '
              '[Martin 原话](../../../notes/RULES_CN.md)', '']
    lines += ['## 跨年参考与五日收益目标', '',
              '跨年参考各自用训练年定档、选项及定阈值，按评估年收盘截断观察。'
              'PF1 使用原档对应折，G1 成交依然来自合并拟合账户。'
              '含跨年段时两折的公开段分母有重叠。', '']
    rows = []
    for fold in ('2024', '2025'):
        split = all_results[fold]
        for name, arm in split['arms'].items():
            tier = arm['tiers']['20']['metrics']
            rows.append((f'{"2025" if fold == "2024" else "2024"}→{fold}', name, dec(arm['auc']['common']),
                         '/'.join(str(tier[h]['segments']) for h in ('1', '3', '5')),
                         split['segment_denominator'], pct(tier['3']['false_rate']),
                         f"{split['train_positive']}/{split['train_used']}"))
    lines += table(('拟合→评估', '模型', 'AUC', 'T+1／3／5', '公开段分母', 'T+3 误认', '训练正类／总量'), rows)
    lines += ['辅助目标要求成交后五个交易日内在同股公开段中收盘涨到至少半段对数收益，和原仓实际离场分开。'
              '若未来五个收盘不完整，或跨年参考标签尚未定案，按未知处理。', '']
    rows = []
    for fold, split in all_results.items():
        for name, arm in split['arms'].items():
            aux = arm['half']
            rows.append((fold, name, f"{split['half_positive']}/{split['half_n']}",
                         split['half_positive_days'], split['half_fit_positive'],
                         dec(aux['original_target_auc']['common']),
                         dec(aux['auc']['common'] if aux['auc'] else None),
                         dec(aux['hits'], 0), dec(aux['false_positive'], 0)))
    lines += table(('评估', '模型', '五日正类／可标注', '正股日', '训练正类', '段内模型 AUC',
                    '五日重训 AUC', '前 20% 命中', '前 20% 误认'), rows)
    lines += ['五日目标的 12 笔只来自两个股日，合并重训 AUC 0.998 属于这两处价量路径的拟合。'
              '2024 没有正例，前向折无法训练该目标。', '',
              '## 对照与复算', '',
              '等宽随机和打乱股日标签各 30 次。以下范围按 P05／P50／P95，标签打乱后执行同样的拟合与选项。', '']
    lines += table(('对照', '拟合标签股日 AUC', '原标签股日 AUC', 'T+3 认段', 'T+3 误认率'),
                   [(k, *(('／'.join(pct(x) if field == 'false_rate' else dec(x) for x in r[field]))
                         for field in ('fitted_auc', 'true_auc', 'segments', 'false_rate')))
                    for k, r in result['nulls'].items()])
    evidence = data['evidence']
    check = evidence['pf1_checks']['pooled']
    lines += [
        f'前夜附加特征做了 {len(evidence["prefix_checks"])} 个独立截断日复算。'
        f'合并 LOG+ 与 AD1 存档的最大对数赔率差为 {check["max_abs_ad1_difference"]:.2g}，'
        '三套 LOG+ 的训练负股日参考分布 SHA256 均与 PF1 原档相同。',
        '已用导出的逐笔成交与前夜分数独立复算全部 108 个阈值与窗口组合，并对照冻结日 K 复算五日标签。'
        ' [独立复算日志](/root/replication-jobs/pt1/verify.log)',
        f'特征构建、样本提取、拟合统计的峰值 RSS 分别为 {evidence["build_rss_mib"]:.1f}、'
        f'{evidence["collect_rss_mib"]:.1f}、{data["rss_mib"]:.1f} MiB。', '',
    ]
    status_path = samples.OUT / 'status.log'
    if status_path.is_file():
        statuses = dict(line.split() for line in status_path.read_text().splitlines())
        tests = ('test-custody', 'test-watch', 'test-martin', 'test-replication')
        if all(statuses.get(suite) == '0' for suite in tests):
            lines += ['Custody、看板、Martin 和通用复刻回归通过。'
                      ' [回归状态](/root/replication-jobs/pt1/status.log)', '']
    lines += [
        '完整复算从特征重建开始。外部目录的 work/probes.json 与 work/probes.npz 保留本轮取样和评分输入，'
        '可直接从拟合命令复算结果。',
        '项目虚拟环境下从仓库根目录串行运行以下命令。设置 `RFLOW_SELECTION_ONLY=1`、`OPENBLAS_NUM_THREADS=1`、'
        '`OMP_NUM_THREADS=1`、`MKL_NUM_THREADS=1`，外层设 CPU1、80% 配额及 850 MiB 内存硬上限。', '',
        '```bash', 'python -B -m studies.martin_luk.flow.rounds.PT1.samples build',
        'python -B -m studies.martin_luk.flow.rounds.PT1.samples collect',
        'python -B -m studies.martin_luk.flow.rounds.PT1.measure',
        'python -B -m studies.martin_luk.flow.rounds.PT1.verify',
        'python -B -m studies.martin_luk.flow.rounds.PT1.report', '```', '',
    ]
    return '\n'.join(lines)


if __name__ == '__main__':
    results = json.loads((samples.OUT / 'results.json').read_text())
    text = render(results)
    repo_report = Path(__file__).parent
    for link in ('../../../notes/TRADER_PROFILE.json', '../KN4/REPORT_CN.md', '../../../notes/RULES_CN.md',
                 '../../../../../skills/trader-replication/references/STANDARD_INDICATORS_CN.md'):
        text = text.replace(f']({link})', f']({(repo_report / link).resolve()})')
    (samples.OUT / 'REPORT_CN.md').write_text(text, encoding='utf-8')
