"""Render the saved R040 diagnostics without reading market data or the ledger."""
from studies.martin_luk.flow.r040_search import OUT, read


def table(headers, rows):
    return '\n'.join(['| ' + ' | '.join(map(str, headers)) + ' |',
                      '|' + '|'.join(['---']*len(headers)) + '|'] +
                     ['| ' + ' | '.join(map(str, row)) + ' |' for row in rows])


def pct(value):
    return '未量' if value is None else f'{100*value:.2f}%'


def diagnosis():
    saved = read(OUT / 'diagnosis.json')
    lines = ['# R040 第一段：RU 全市场行为差距', '',
             '本段先恢复被误删的 R039 中间账户，再分析行为；没有选择新参数，也没有回改 R039。', '',
             '## 重建核对', '',
             '以已提交 6101dbe 的引擎、RU 并集、D25 管理和20交易日名单重建。三档总分、年度五项、原始 measured、逐层覆盖和峰敞口均与 R039 execution.json 逐字段一致；账户序列化、将独立路由名 audit_watch_retry 统一为 r039_retry（含嵌套持仓快照）后，与树外独立账户逐字段一致。', '']
    lines.append(table(['档', 'v4', '吃到/28', '2024收益', '2025收益', '账户规范JSON SHA256', '撮合秒'],
        [(lev, f"{row['score']['score']:.9f}", row['layers']['annual']['all']['counts']['capture'],
          pct(row['attribution']['2024']['return']), pct(row['attribution']['2025']['return']),
          row['reconstruction']['account_sha256'], f"{row['reconstruction']['replay_seconds']:.3f}")
         for lev,row in saved.items()]))
    lines += ['', '独立参照：`/root/replication-jobs/r039-audit/independent/B_RU-{档}-2_account.json`，文件摘要见 diagnosis.json；未复制快照。', '',
              '## 行为表与偏离', '',
              '笔数按入场年；胜率、均赚亏和赢亏持有期只算真实已平仓，期末虚拟清仓排除。收益分母为每笔累计实际买入金额（含加仓），包括费用和空头借券。单票与总敞口是收盘峰值，允许涨价自然漂移；不是盘中峰值或强制卖回上限。', '']
    targets = {'2024': (423,.25,.15,-.03), '2025': (940,.22,.141,-.021)}
    headers = ['档/年', '笔数（偏离）', '胜率（百分点差）', '均赚（百分点差）', '均亏（百分点差）', '单票峰值', '总敞口峰值', '赢/亏持有日', '同时持仓均值/峰值']
    rows = []
    for lev in ('L1','L2.8'):
        for y,b in saved[lev]['behavior'].items():
            n,w,m,l = targets[y]
            diff = lambda value,target: f'{pct(value)}（{(value-target)*100:+.2f}）'
            rows.append([lev+'/'+y, f"{b['entries']}（{b['entries']/n-1:+.1%}）",diff(b['win_rate'],w),
                         diff(b['mean_win'],m),diff(b['mean_loss'],l),pct(b['single_peak']),pct(b['gross_peak']),
                         f"{b['holding_win']:.2f}/{b['holding_loss']:.2f}",f"{b['concurrent_mean']:.2f}/{b['concurrent_peak']}"])
    lines.append(table(headers, rows))
    lines += ['', '本人目标依次为423/940笔、25%/22%、+15%/+14.1%、−3%/−2.1%、单票25%～30%、总敞口约280%；L1受100%档位约束，不能按280%目标评价其杠杆可达性。本人没有完整赢亏持有日均值与同时持仓分布目标，这两项只报告，不编造误差。', '',
              '## 亏损机制拆分', '',
              '下表每格为亏损笔数/平均投入收益；加仓与未加仓互斥，跳空与其他互斥，两组划分之间重叠，不能重复相加。初始止损为首仓真实成交止损距离。', '']
    lines.append(table(['档/年','初始止损均值/中位','跳空止损亏单','其他亏单','加过仓亏单','未加仓亏单'],
        [[lev+'/'+y,pct(b['stop_width_mean'])+'/'+pct(b['stop_width_median'])] +
         [str(b['loss_groups'][k]['n'])+'/'+pct(b['loss_groups'][k]['mean_loss']) for k in ('gap_stop','other','added','unadded')]
         for lev in ('L1','L2.8') for y,b in saved[lev]['behavior'].items()]))
    lines += ['', '偏离最大的三项是：2024验收803笔比423笔多89.8%，2025均亏−4.37%约为本人2.08倍，单票收盘峰值2024/25为65.28%/57.06%，明显超过25%～30%。2025未加仓亏单平均−4.44%，加仓亏单−4.12%，因此不能把均亏过大主要归咎于加仓；初始止损均值3.65%、中位3.82%已偏宽，跳空组129笔均亏−6.89%。若只用“其他亏单”的均值替代跳空组，整体均亏机械上会少0.697个百分点，这是分组均值桥，不是可实现的跳空过滤收益。', '',
              '## 逐项旋钮归因与搜索方向', '',
              '- 年笔数：RU把原生和似然两路并入同一每日4笔、同时11只和总资金约束；先原生、再似然、最后名单。2024供给过多而2025不足，不能只增大所有年份的同一个名额。检查K、两路候选配额、每日新开和持仓上限，并报告拒单分布。',
              '- 胜率与均赚：入场供给与止损夹取会改变两者；持有、EMA离场、加仓时机和分批固定。v4对≤30%胜率给满分，所以搜索必须使用无封顶的行为距离。',
              '- 均亏：当前止损夹1%～5%、上限半ADR，宽止损与跳空均可能放大亏损；加仓预算仍按请求风险而非资金受限后的首仓实际风险确定。上表是完整亏单的分层描述，不能当作已做控制实验的因果贡献；联合搜索分别测试止损、入场跳过和整笔风险上限。',
              '- 单票峰值：首仓D25请求25%，确认加仓目标30%，随后允许价格上涨或权益下降引起占比漂移。搜索加仓当时市值上限，保留漂移，不按涨价后比例卖回。',
              '- 总敞口和同时只数：由下单资金上限、持仓名额和持有期共同决定；只调下单上限，不启用收盘强制减仓。赢亏持有日只作诊断，因为本轮不调A类退出机制。', '',
              '已读树外 knobs/REPORT_CN.md：每日新开2、似然K=3在其D25底座两年行为距离均改善，但年度收益/覆盖异号；止损上限3%只在2025行为改善；proof_risk关闭、winner_target_weight=25%可改善行为距离但不能直接晋升。该任务底座不是RU，本轮只据此定范围，所有联合结果必须在RU重测。', '',
              '## 环境、勘误与边界', '',
              '21项冻结输入摘要、54条选择期台账摘要沿R036，唯一台账入口为R036受限读取器；未解码/显示2026行，没有新数据、G1、策略晋升或历史记账修改。单进程、BLAS单线程、CPU30%（首个失败调用40%）、850MiB硬内存与0 swap；本段累计峰值见 diagnosis_checks.json。',
              '重建首跑只替换max_gross而遗漏L1资金档位的费率与含费限制，分项断言拦截；改用capital.candidate_rules后评分完全一致。第二次对比内存tuple与JSON list发生类型差异，改为规范JSON后逐字段比较；没有改变候选、行情或撮合算术。失败日志留在本轮work，轮末只留摘要。',
              '两年已反复研究，静态股票池、公开赢家池和日K同收成交代理的限制沿R039。本段没有把诊断分层当作因果消融或新样本外证据。', '']
    (OUT/'DIAGNOSIS_CN.md').write_text('\n'.join(lines))


if __name__ == '__main__':
    diagnosis()
