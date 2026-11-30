"""Martin's overview adapter; read recorded evidence without replaying the strategy."""
from collections import defaultdict
from bisect import bisect_left
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import mean, median

from studies.trader_replication.rflow import profile, scoring


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fmt(value, spec='.1%'):
    return format(value, spec) if isinstance(value, (int, float)) and math.isfinite(value) else '未量'


def issue(rows, key, text, impact):
    rows.append({'id': key, 'text': text, 'impact': round(max(0, impact), 1)})


def account_detail(directory, evidence, current, account_path=None, input_round="R004"):
    """Attribute recorded executions and daily marks, leaving financing in the residual."""
    from studies.trader_replication.rflow import rounds
    account_path = account_path or directory/'rounds/R004_DIAGNOSE/work/original-account.json'
    record = current.get('rounds', {}).get(input_round, {})
    panel = rounds.input_path(directory, record)/'selection-panel' if record.get('input_path') else directory/f'rounds/{input_round}/inputs/selection-panel'
    cache_info = current.get('components', {}).get('merge', {}).get('cache', {})
    rules_path = (directory/cache_info.get('path', '')).resolve()
    if not rules_path.is_relative_to(directory.resolve()) or not rules_path.is_file() or sha(rules_path) != cache_info.get('sha256'):
        return None
    rules = read(rules_path)['rules']
    buy_cost, sell_cost = rules['buy_cost'], rules['sell_cost']
    files = [account_path, *(panel/(name+'.npy') for name in ('days', 'codes', 'close')), rules_path]
    expected = evidence.get('source_sha256', {}).get(str(account_path.relative_to(directory))) or evidence.get('source_sha256', {}).get('studies/martin_luk/flow/rounds/R004_DIAGNOSE/work/original-account.json')
    if not all(p.is_file() for p in files) or not expected or sha(account_path) != expected:
        return None
    digests = [sha(p) for p in files]
    pinned = record.get('input_sha256', {})
    if any(digests[i] != pinned.get(f'selection-panel/{name}.npy')
           for i, name in enumerate(('days', 'codes', 'close'), 1)):
        return None
    key = hashlib.sha256(('account-v3:' + ':'.join(digests) + ':' + sha(Path(__file__))).encode()).hexdigest()
    cache = directory/'cache/overview'/f'{key}.json'
    if cache.is_file():
        return read(cache)
    import numpy as np
    days = list(map(str, np.load(files[1], mmap_mode='r')))
    codes = list(map(str, np.load(files[2], mmap_mode='r')))
    close = np.load(files[3], mmap_mode='r')
    day_index, code_index = {d: i for i, d in enumerate(days)}, {c: i for i, c in enumerate(codes)}
    account = read(account_path)['candidate']
    curve = account['curve']
    equity = dict(zip(curve['days'], curve['equity']))
    contributions = defaultdict(lambda: [0., 0.])
    by_code = defaultdict(lambda: defaultdict(float))
    prior_profit = defaultdict(lambda: defaultdict(float))
    exposure = defaultdict(lambda: defaultdict(float))
    missing = set()
    for trade in account['trades']:
        if trade['entry'] not in day_index or trade['exit'] not in day_index or trade['code'] not in code_index:
            missing.add(trade['code'])
            continue
        j, side = code_index[trade['code']], trade['side']
        by_day = defaultdict(list)
        for execution in trade.get('executions', []):
            if execution['action'] != 'end':
                by_day[execution['time']].append(execution)
        size, previous_mark, cumulative = 0., 0., 0.
        for d in range(day_index[trade['entry']], day_index[trade['exit']]+1):
            date = days[d]
            if date not in equity:
                continue
            cash = 0.
            for execution in by_day[date]:
                quantity, price = execution['shares'], execution['price']
                is_open = execution['action'] in ('entry', 'add')
                size += quantity if is_open else -quantity
                cost = buy_cost if (side > 0) == is_open else sell_cost
                cash += (-side if is_open else side)*quantity*price - quantity*price*cost
            if abs(size) < 1e-10:
                size = 0.
            k = d
            while k >= 0 and not np.isfinite(close[k, j]):
                k -= 1
            if size and k < 0:
                missing.add(trade['code'])
                continue
            mark = side*size*float(close[k, j]) if size else 0.
            change = cash + mark - previous_mark
            contributions[date][0 if trade['entry'] == date else 1] += change
            by_code[date][trade['code']] += change
            if trade['entry'] != date:
                prior_profit[date][trade['code']] += cumulative
            cumulative += change
            exposure[date][trade['code']] += abs(mark)
            previous_mark = mark
    if missing:
        return None
    rows, last_equity, last_positions = [], 1., {}
    for date, value in zip(curve['days'], curve['equity']):
        current_positions = exposure.get(date, {})
        options = [(amount/last_equity, code, '昨收') for code, amount in last_positions.items()] if last_equity else []
        options += [(amount/value, code, '今收') for code, amount in current_positions.items()] if value else []
        largest = max(options, default=(0., '无', '今收'))
        loss_code, loss = min(by_code.get(date, {}).items(), key=lambda pair: pair[1], default=('无', 0.))
        new, carried = contributions[date]
        rows.append({'day': date, 'return': value/last_equity-1 if last_equity else 0.,
                     'new': new/last_equity if last_equity else 0.,
                     'carried': carried/last_equity if last_equity else 0.,
                     'residual': (value-last_equity-new-carried)/last_equity if last_equity else 0.,
                     'largest': largest[1], 'largest_fraction': largest[0], 'mark': largest[2],
                     'loss_code': loss_code, 'loss_fraction': loss/last_equity if last_equity else 0.,
                     'loss_prior_pnl': prior_profit[date].get(loss_code),
                     'gross': sum(current_positions.values())/value if value else 0.,
                     'max_stock': max(current_positions.values(), default=0.)/value if value else 0.})
        last_equity, last_positions = value, current_positions
    result = {'daily': rows}
    cache.parent.mkdir(parents=True, exist_ok=True)
    profile.write(cache, result, compact=True)
    return result


def stage_detail(directory, current, account):
    """Rebuild the saved R015 entry-night classifications in bounded day slices."""
    from studies.trader_replication.rflow import rounds

    record = current.get('rounds', {}).get('R015', {})
    if not record.get('input_sha256'):
        return None
    inputs = rounds.input_path(directory, record)
    panel_dir = inputs/'selection-panel'
    names = ['selection-inputs.json'] + [f'selection-panel/{key}.npy' for key in
             ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover')]
    if any(not (inputs/name).is_file() or sha(inputs/name) != record['input_sha256'].get(name) for name in names):
        return None
    report = directory/'rounds/R015/REPORT_CN.md'
    if not report.is_file():
        return None
    root = Path(__file__).resolve().parents[2]
    code = [Path(__file__), root/'studies/martin_luk/stage_profile.py',
            root/'studies/trader_replication/stage.py', root/'studies/trader_replication/standard_indicators.py',
            root/'studies/trader_screens/screens.py']
    identity = hashlib.sha256((json.dumps([record['input_sha256'][x] for x in names]) +
                               ''.join(sha(p) for p in code) + sha(report)).encode()).hexdigest()
    cache = directory/'cache/overview'/('stages-'+identity+'.json')
    if cache.is_file():
        return read(cache)
    import numpy as np
    from studies.martin_luk import stage_profile
    from studies.trader_replication import stage, standard_indicators as indicators
    from studies.trader_screens import screens

    snapshot = read(inputs/'selection-inputs.json')
    panel = {key: np.load(panel_dir/(key+'.npy'), mmap_mode='r') for key in
             ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover')}
    days, codes = list(map(str, panel['days'])), list(map(str, panel['codes']))
    if days != snapshot['calendar']:
        return None
    di, ci = {day: i for i, day in enumerate(days)}, {code: i for i, code in enumerate(codes)}
    q = {key: np.array([np.nan if v is None else v for v in snapshot['qqq_ohlcv'][key]]) for key in ('c', 'h', 'l')}
    qe21, qe50 = indicators.ema(q['c'], 21), indicators.ema(q['c'], 50)

    def label(c, e21, e50, high, low):
        with np.errstate(all='ignore'):
            values = np.asarray(high[-20:])/np.asarray(low[-20:])-1
        valid = values[np.isfinite(values)]
        adr = np.mean(valid) if len(valid) >= 15 else np.nan
        if not np.isfinite((c, e21, e50, adr)).all() or adr <= 0:
            return '缺失'
        return ('上升' if c >= e21 else '松动') if e21 >= e50 else ('修复' if c >= e21 else '下跌')

    averages, pools, tags = {}, {}, {}
    groups = defaultdict(lambda: [0, 0.])
    for trade in account['trades']:
        if trade['side'] != 1 or trade['entry'] not in di or trade['code'] not in ci:
            continue
        t, j = di[trade['entry']]-1, ci[trade['code']]
        if (t, j) not in tags:
            if t < 0:
                tags[t, j] = ('缺失',)*3
            else:
                if j not in averages:
                    column = panel['close'][:, j:j+1]
                    averages[j] = (screens.ema(column, 21)[:, 0], screens.ema(column, 50)[:, 0])
                e21, e50 = averages[j]
                market = label(q['c'][t], qe21[t], qe50[t], q['h'][:t+1], q['l'][:t+1])
                own = label(panel['close'][t, j], e21[t], e50[t], panel['high'][:t+1, j], panel['low'][:t+1, j])
                if t not in pools:
                    a, b = stage_profile.completed_week(days, t)
                    if b is None or b < 21:
                        pools[t] = np.array([], dtype=int)
                    else:
                        with np.errstate(all='ignore'):
                            amount = panel['close'][b]*panel['volume'][a:b+1].sum(axis=0)
                            gain = panel['close'][b]/panel['close'][b-21]
                        pools[t] = np.flatnonzero((amount > 3e8) & np.isfinite(gain) &
                                                  np.isfinite(panel['close'][t]) & (panel['close'][t] > 0))
                basket, _ = stage.peer_basket(panel, t, j, pools[t], **stage_profile.PEER)
                peer = '缺失' if basket is None else label(basket['c'][-1], indicators.ema(basket['c'], 21)[-1],
                          indicators.ema(basket['c'], 50)[-1], basket['h'], basket['l'])
                tags[t, j] = (market, peer, own)
        for level, state in zip(('大盘', '同伴', '个股'), tags[t, j]):
            row = groups[trade['entry'][:4], level, state]
            row[0] += 1
            row[1] += trade['pnl']
    result = [{'year': year, 'level': level, 'stage': label, 'count': value[0], 'pnl': value[1]}
              for (year, level, label), value in sorted(groups.items())]
    expected = re.findall(r'^\| v4 \| (个股|同伴|大盘) \| ([^|]+) \|\s*(\d+) \|\s*([+-][\d.]+) \|',
                          report.read_text(encoding='utf-8'), re.M)
    totals = defaultdict(lambda: [0, 0.])
    for row in result:
        total = totals[row['level'], row['stage']]
        total[0] += row['count']
        total[1] += row['pnl']
    if not expected or any(totals[level, label.strip()][0] != int(n) or
                           abs(totals[level, label.strip()][1]-float(pnl)) > .000051
                           for level, label, n, pnl in expected):
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    profile.write(cache, result, compact=True)
    return result


def start_pool(directory, evidence):
    path = directory/'rounds/R004_DIAGNOSE/work/upstream-funnel.json'
    source = 'studies/martin_luk/flow/rounds/R004_DIAGNOSE/work/upstream-funnel.json'
    if not path.is_file() or path.stat().st_size > 16*1024*1024 or sha(path) != evidence.get('source_sha256', {}).get(source):
        return {}
    upstream = read(path)
    if not upstream.get('daily_sha_matches_r003'):
        return {}
    daily = upstream['daily']
    nights = sorted(daily)
    result = {}
    for row in evidence.get('segments', []):
        code, start, _ = row['key'].split(':')
        index = bisect_left(nights, start)
        if start in daily and index and isinstance(daily[nights[index-1]].get('filtered'), list):
            result[row['key']] = code in daily[nights[index-1]]['filtered']
    return result


def funnel(evidence, current, years, holdout_year, version_row, issues, start_pools=None):
    start_pools = start_pools or {}
    lines = ['选择年口径为截至 2025-12-31 已完成段。起涨日可用池取前一交易日收盘后的过滤池；段内曾在池、信号与买入可以发生在之后，并非同日漏斗。三段待定不计分母；选择期快照仅保存数量，未保存其逐段身份。',
             '| 年份 | 已知已完成段 | 起涨日可用池 | 段内曾在池 | 段内有固定信号 | 实际买入 | 峰前持有 |', '|---|---:|---:|---:|---:|---:|---:|']
    data = evidence.get('segments') if current else None
    for year in years:
        rows = [r for r in data or [] if r['key'].split(':')[1].startswith(year)]
        if not rows:
            lines.append(f'| {year} | 未量 | 未量 | 未量 | 未量 | 未量 | 未量 |')
            continue
        n = len(rows)
        values = [sum(r.get('filtered_days', 0) > 0 for r in rows),
                  sum(bool(r.get('signal_day')) for r in rows), sum(bool(r.get('first_fill')) for r in rows),
                  sum(bool(r.get('peak_held')) for r in rows)]
        known = [start_pools[r['key']] for r in rows if r['key'] in start_pools]
        start = sum(known)
        start_text = f'{start}/{n} ({start/n:.1%})' if len(known) == n else '未量'
        lines.append(f'| {year} | {n}/{n} (100.0%) | {start_text} | ' + ' | '.join(f'{v}/{n} ({v/n:.1%})' for v in values) + ' |')
        if len(known) == n and start < n:
            issue(issues, 'A-start-pool-'+year, f'{year} 起涨日可用池覆盖 {start}/{n} ({start/n:.1%})；其余段可能在随后入池', 30*(1-start/n))
        if values[1] > values[3]:
            gap = (values[1]-values[3])/n
            issue(issues, 'A-signal-'+year, f'{year} 峰前持有比信号覆盖低 {gap*100:.1f} 个百分点（{values[1]}/{n} → {values[3]}/{n}）', 30*gap)
    h = version_row.get('scorecard', {}).get('L2.8', {}).get(holdout_year, {})
    total, held = h.get('segments'), h.get('peak_held')
    held_text = f'{int(held)}/{int(total)} ({held/total:.1%})' if total and held is not None else '未量'
    lines.append(f'| {holdout_year} 留出* | {f"{int(total)}/{int(total)} (100.0%)" if total else "未量"} | 留出段未拆（需用户同意） | 留出段未拆（需用户同意） | 留出段未拆（需用户同意） | 留出段未拆（需用户同意） | {held_text} |')
    if total and held is not None:
        issue(issues, 'A-holdout-'+holdout_year, f'{holdout_year} 留出*峰前持有 {held_text}；仅复述已报告结果，不进入候选选择', 30*(1-held/total))
    if data:
        lines += ['', '两年合计：信号 {}/{}，峰前持有 {}/{}。'.format(
            sum(bool(r.get('signal_day')) for r in data), len(data), sum(bool(r.get('peak_held')) for r in data), len(data)),
            '', '| 段 | 起涨日可用池 | 曾在池 | 信号 | 买入 | 吃到比例 | 状态与直接原因 |', '|---|---|---|---|---|---:|---|']
        for r in data:
            in_pool = '未量' if r['key'] not in start_pools else ('是' if start_pools[r['key']] else '否')
            lines.append(f"| {r['key']} | {in_pool} | {'是' if r['filtered_days'] else '否'} | {r['signal_day'] or '无'} | {r['first_fill'] or '无'} | {fmt(r.get('capture'))} | {r['reason']} |")
    else:
        lines += ['', '逐段状态与直接原因：未量。']
    return lines


def yearly_b(directory, cfg, version_row, account, daily, stages, issues):
    lines = ['| 年份 | 本人收益（来源） | 当前版本收益 |', '|---|---:|---:|']
    cards = cfg['behaviour_card']
    annuals = version_row.get('scorecard', {}).get(cfg['capital']['acceptance_profile'], {})
    for year in [*map(str, cfg['selection_years']), str(cfg['holdout']['year'])]:
        card, actual = cards.get(year, {}), annuals.get(year, {})
        target = card.get('return') if card.get('sources', {}).get('return') else None
        a = actual.get('return')
        source = card.get('sources', {}).get('return', '无出处')
        lines.append(f'| {year}{" 留出*（本人截至7月）" if year == str(cfg["holdout"]["year"]) else ""} | {fmt(target, "+.1%")}（{source}） | {fmt(a, "+.1%")} |')
        if year in map(str, cfg['selection_years']) and target is not None and a is not None and target > -1 and a > -1:
            gap = max(0., 30*(1-(1+a)/(1+target)))
            if gap >= 1:
                issue(issues, 'B-return-'+year, f'{year} 本人收益 {target:+.1%}，当前版本 {a:+.1%}', gap)
    lines += ['', '2026 本人收益截至 7 月，系统截至 10 月 16 日，时间范围不一致。', '',
              '### 按月净值倍数', '本人月度收益未量；以下是当前版本（每月末权益 ÷ 上月末权益）。']
    if not account:
        lines += ['未量', '', '### 最差 10 个交易日', '未量', '', '### 亏损日新仓与带入持仓', '未量', '', '### 离场原因及前夜阶段', '未量']
        return lines
    curve = account['curve']
    monthly = {}
    previous = 1.
    for date, equity in zip(curve['days'], curve['equity']):
        month = date[:7]
        if month not in monthly:
            monthly[month] = [previous, equity]
        else:
            monthly[month][1] = equity
        previous = equity
    lines += ['| 月份 | 倍数 |', '|---|---:|'] + [f'| {m} | {b/a:.3f} |' for m, (a,b) in monthly.items() if a]
    lines += ['', '2026 留出*月度倍数：未量（未拆分留出记录）。']
    lines += ['', '### 最差 10 个交易日', '最大单票取昨收或今收的较大仓位，分母为对应收盘净值；不代表盘中峰值。',
              '| 年份 | 日期 | 当日跌幅 | 最大持仓 | 占净值 | 时点 | 当日损失最大单票及贡献 |', '|---|---|---:|---|---:|---|---|']
    if daily:
        for year in map(str, cfg['selection_years']):
            rows = sorted((x for x in daily['daily'] if x['day'].startswith(year)), key=lambda x:x['return'])[:10]
            for row in rows:
                lines.append(f"| {year} | {row['day']} | {row['return']:+.2%} | {row['largest']} | {row['largest_fraction']:.1%} | {row['mark']} | {row['loss_code']} {row['loss_fraction']:+.2%} |")
            if rows and rows[0]['return'] < -.10:
                worst = rows[0]
                prior_pnl = worst['loss_prior_pnl']
                before = f'，相关持仓此前累计盈亏 {prior_pnl:+.4f}（初始权益单位）' if prior_pnl is not None else ''
                issue(issues, 'B-worst-'+year, f"{worst['day']} 净值 {worst['return']:+.2%}；{worst['loss_code']} 当日贡献 {worst['loss_fraction']:+.2%}{before}", 30*abs(worst['return']))
        lines += ['', '### 亏损日新仓与带入持仓', '只统计账户当日下跌的交易日；分别累加新开仓与前夜已持仓的当日损益 / 前收权益，含成交费用，融资与四舍五入列在余项；百分比为日比例之和，不是复利收益。',
                  '| 年份 | 新开仓 | 带入持仓 | 余项 |', '|---|---:|---:|---:|']
        for year in map(str, cfg['selection_years']):
            rows = [x for x in daily['daily'] if x['day'].startswith(year) and x['return'] < 0]
            new, old, residual = (sum(r[k] for r in rows) for k in ('new', 'carried', 'residual'))
            lines.append(f'| {year} | {new:+.2%} | {old:+.2%} | {residual:+.2%} |')
            if old < new:
                loss = sum(-r['return'] for r in rows)
                issue(issues, 'B-carry-'+year, f'{year} 亏损日带入持仓损益合计 {old:+.1%}，新仓 {new:+.1%}（日比例之和）', min(15., 15*abs(old)/loss) if loss else 0.)
    else:
        lines += ['未量', '', '### 亏损日新仓与带入持仓', '未量']
    lines += ['', '2026 留出*最差交易日及新仓、带入持仓拆分：未量（未拆分留出记录）。']
    lines += ['', '### 离场原因', '以入场年归类；盈亏为初始账户权益单位，期末未平仓按期末估值。',
              '| 年份 | 原因 | 笔数 | 盈亏 |', '|---|---|---:|---:|']
    groups = defaultdict(list)
    for t in account['trades']:
        groups[(t['entry'][:4], t.get('why', '未量'))].append(t['pnl'])
    for (year, why), values in sorted(groups.items()):
        lines.append(f'| {year} | {why} | {len(values)} | {sum(values):+.4f} |')
    lines += ['', '### 前夜大盘、同伴、个股阶段', '新多按入场前夜归类，不含空头；盈亏为初始权益单位。空头阶段盈亏未量。',
              '| 年份 | 层级 | 阶段 | 笔数 | 盈亏 |', '|---|---|---|---:|---:|']
    path = directory/'rounds/R015/REPORT_CN.md'
    rows = re.findall(r'^\| v4 \| (个股|同伴|大盘) \| ([^|]+) \|\s*(\d+) \|\s*([+-][\d.]+) \|', path.read_text(encoding='utf-8'), re.M) if path.is_file() else []
    if stages:
        lines += [f"| {r['year']} | {r['level']} | {r['stage']} | {r['count']} | {r['pnl']:+.4f} |" for r in stages]
    else:
        lines += ['分年未量。']
    return lines


def profile_section(cfg, version_row, account, daily, issues):
    lines = ['本人样本为公开年度汇总；模拟亏损单与赢单按已平仓交易计算，收益按投入成本，天数按交易日；首次仓位用首次成交额 / 前收权益近似。',
             '| 年份 | 指标 | 本人（有出处） | 当前版本 | 差距 |', '|---|---|---:|---:|---|']
    annuals = version_row.get('scorecard', {}).get(cfg['capital']['acceptance_profile'], {})
    rows_daily = {r['day']:r for r in (daily or {}).get('daily', [])}
    curve = account['curve'] if account else None
    prior = {}
    previous = 1.
    if curve:
        for date, value in zip(curve['days'], curve['equity']):
            prior[date] = previous
            previous = value
    for year in map(str, cfg['selection_years']):
        card, annual = cfg['behaviour_card'].get(year, {}), annuals.get(year, {})
        trades = [t for t in (account or {}).get('trades', []) if t['entry'].startswith(year)]
        closed = [t for t in trades if t.get('why') != 'end']
        losses = [t for t in closed if t['pnl'] <= 0]
        wins = [t for t in closed if t['pnl'] > 0]
        def med(rows, key):
            vals = [t[key] for t in rows if isinstance(t.get(key), (int, float))]
            return median(vals) if vals else None
        def avg(rows, key):
            vals = [t[key] for t in rows if isinstance(t.get(key), (int, float))]
            return mean(vals) if vals else None
        valid_returns = all(isinstance(t.get('ret_invested'), (int, float)) and
                            math.isfinite(t['ret_invested']) for t in closed)
        win_return, loss_return = avg(wins, 'ret_invested'), avg(losses, 'ret_invested')
        payoff = (win_return/-loss_return if valid_returns and win_return is not None and
                  loss_return is not None and loss_return < 0 else None)
        first = [e['shares']*e['price']/prior[t['entry']] for t in trades for e in t.get('executions', [])
                 if e['action'] == 'entry' and prior.get(t['entry'])]
        daily_year = [r for date, r in rows_daily.items() if date.startswith(year)]
        pairs = [('笔数', card.get('n'), annual.get('trades'), '.0f'),
                 ('胜率', card.get('win'), annual.get('win'), '.1%'),
                 ('盈亏比 / 投入', card.get('payoff'), payoff, '.2f'),
                 ('亏损单中位 / 投入', None, med(losses, 'ret_invested'), '.1%'),
                 ('亏损单中位 / R', None, med(losses, 'r'), '.2f'),
                 ('赢单平均 / 投入', {'2024': .15, '2025': .141}.get(year), avg(wins, 'ret_invested'), '.1%'),
                 ('持有天数', card.get('days'), avg(closed, 'days'), '.1f'),
                 ('首次仓位中位', None, median(first) if first else None, '.1%'),
                 ('最大单票占比（收盘）', None, max((x['max_stock'] for x in daily_year), default=None), '.1%'),
                 ('最大总敞口（收盘）', None, annual.get('max_gross'), '.2f')]
        for label, target, actual, spec in pairs:
            different = target is not None and actual is not None and target != 0 and abs(actual-target)/abs(target) > .20
            marker = '**超过 20%**' if different else ('未量' if target is None or actual is None else '≤20%')
            lines.append(f'| {year} | {label} | {fmt(target, spec)} | {fmt(actual, spec)} | {marker} |')
            if different:
                issue(issues, 'C-'+year+'-'+re.sub('[^a-z0-9]+','-', {'笔数':'trades','胜率':'win','盈亏比 / 投入':'payoff','赢单平均 / 投入':'win-avg'}.get(label, label.lower())).strip('-'),
                      f'{year} {label}本人 {fmt(target,spec)}、版本 {fmt(actual,spec)}，相对差距超过 20%', min(15., 5*abs(actual-target)/abs(target)))
    lines += ['', '本人笔数、胜率、盈亏比及赢单均值来源：`studies/martin_luk/notes/SOURCES.md`；没有来源的本人指标标为未量。',
              '2026 留出*逐笔画像：未量（未拆分留出记录）。']
    return lines


def rules_section(directory, current, issues):
    if current != 'v4':
        return ['未量：当前版本尚无逐组件原话核对。']
    rules_file = directory/'frozen/merge/R003_S1.json'
    if not rules_file.exists():
        return ['未量：v4 冻结组件缺失。']
    rules = read(rules_file)['rules']
    rows = [
        ('选股与观察', 7, '部分', 'IE47 使用流动性/波动代理和固定点名；没有完整还原三类名单'),
        ('入场', 14, '偏离', '本人用 1/5 分钟突破；实现为日线前高与收盘确认近似'),
        ('止损', 15, '部分', '日线止损与盘中当日低点不可等同；确认仓位还使用收盘止损'),
        ('3R/5R 减仓', 16, '部分', f"配置 {rules['trims']}R 各卖 {rules['trim_frac']:.0%}；小时线过度伸展未实现"),
        ('9 EMA 离场', 16, '偏离', '本人后来在 9 EMA 下方设盘中止损；实现含收盘确认与不同持仓阶段的均线止损'),
        ('确认后 21 EMA 离场', 16, '偏离', '成功加仓或达到 5R 后转为 21 EMA 收盘跟踪；本人条目写的是 9 EMA'),
        ('回撤时积极卖出', 16, '未实现', '未见随自身回撤加强离场的当前配置'),
        ('高位放量全卖', 16, '未实现', '未见按高位成交额创新高全卖的当前配置'),
        ('每笔风险', 17, '部分', f"基础风险 {rules['risk']:.1%}，另用池宽缩放；不等同每笔恒定风险"),
        ('单只仓位', 17, '部分', f"新仓上限 {rules['max_position']:.0%}；未区分小盘 20% 以下，价格变动可超上限"),
        ('同时只数', 17, '部分', f"最多 {rules['max_open']} 只；没有保证常态为 3–4 只"),
        ('最大敞口', 17, '部分', f"总多空敞口上限 {rules['max_gross']:.1f} 倍，与本人约 280% 多头不完全等同"),
        ('新仓顺利才加', 17, '部分', '实现有确认与跟踪加仓；是否等价于本人整体新仓反馈未量'),
        ('市况反馈优先级', 18, '偏离', '使用 E8 池宽/市场风险缩放；没有证明自己新仓反馈优先于 QQQ/IWM'),
        ('每日新多上限', None, '无出处', f"实现每日最多 {rules['max_new_long']} 笔新多；原话没有固定每日上限"),
        ('空头日限', None, '无出处', 'Z15 每日最多一单；公开原话未给每日固定空单上限'),
        ('换仓', None, '无出处', '满仓时可按规则换仓；未找到本人对应的固定换仓规则'),
        ('空头形态', 19, '部分', 'Z15 是首次跌破 50 EMA 后反抽的日线近似；盘中次序未量'),
    ]
    lines = ['原话行号以 `studies/martin_luk/notes/RULES_CN.md` 为准；状态是基于 v4 冻结配置与引擎的核对。',
             '| 组件 | 原话条目 | 一致性 | 实现与偏离 |', '|---|---|---|---|']
    for component, line, status, detail in rows:
        lines.append(f'| {component} | {"RULES_CN.md 第 " + str(line) + " 行" if line else "无出处"} | {status} | {detail} |')
        if status == '无出处':
            issue(issues, 'D-'+{'每日新多上限':'daily-long','空头日限':'short-cap','换仓':'rotate'}[component], f'当前组件「{component}」无原话或已核实常见做法出处', 5.)
    return lines


def ceiling(evidence, current, issues, later=None):
    if not evidence or 'results' not in evidence:
        issue(issues, 'E-missing', '当前版本缺少分层先知诊断', 20.)
        return ['未量：当前版本没有登记分层先知诊断。'], None
    version = 'v4'
    stale = current != version
    result = evidence['results']
    lines = [f'R013 先知诊断基于 {version}，当前版本 {current}：' + ('**已过期**' if stale else '版本一致') + '；均是事后机械情景，不是数学最优或可交易上限。分数按 R013 当时口径，不能与现行 v3 直接比较。',
             '| 环节 | 诊断 | 两年分数 | 2024 覆盖 | 2025 覆盖 |', '|---|---|---:|---:|---:|']
    for label, name, description in [('排序', 'O1', '同成交时点先知排序'), ('名额', 'O2', '排序加放宽名额'), ('时机', 'O3', '指定逆风月停新多，非完美择时'), ('选股', 'O5', '只交易事后主升段股票，含原执行')]:
        row = result.get(name)
        if not row:
            lines.append(f'| {label} | {description} | 未量 | 未量 | 未量 |')
            continue
        a = row['record']['annual']
        lines.append(f"| {label} | {description} | {row['score']['score']:.2f} | {a['2024']['peak_held']}/{a['2024']['segments']} | {a['2025']['peak_held']}/{a['2025']['segments']} |")
    if later and later.get('baseline_reconciled'):
        a = later['record']['annual']
        lines.append(f"| 时机（R014 D0） | 逆风月停新多，其余月份新仓风险翻倍，事后诊断 | {later['score']['score']:.2f}（v2） | {a['2024']['peak_held']}/{a['2024']['segments']} | {a['2025']['peak_held']}/{a['2025']['segments']} |")
    else:
        lines.append('| 时机（R014 D0） | 未量 | 未量 | 未量 | 未量 |')
    lines.append('R013 的 O5 改变了交易样本，不能把差距全归因于选股；O3 不是理想时机的数学上限。')
    if stale:
        issue(issues, 'E-stale', f'先知诊断属于 {version}，当前 {current}，已过期', 20.)
    return lines, (version if all(x in result for x in ('O1','O2','O3','O5')) else None)


def tried(directory, current, cfg, version_row):
    from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import recorded_candidates

    categories = ('选股', '入场', '止损离场', '仓位市况', '名额', '空头')
    grouped = {x: [] for x in categories}
    older = {x: 0 for x in categories}
    selection = version_row.get('selection_annual', {})
    evidence_path = directory/'matching-v4.json'
    evidence = read(evidence_path) if evidence_path.is_file() else {}
    settings = cfg['user']['matching']
    if (evidence.get('cutoff') != max(map(str, cfg['selection_years']))+'-12-31' or
            evidence.get('legs_sha256') != cfg['legs']['sha256'] or
            evidence.get('coverage_min_weight') != settings.get('coverage_min_weight') or
            evidence.get('coverage_full_capture') != settings.get('coverage_full_capture')):
        evidence = {}
    for row in current.get('history', []):
        if re.fullmatch(r'R\d{3}', str(row.get('id', ''))):
            continue
        fields = set(row.get('sections_changed') or [])
        line = row.get('line')
        words = str(row.get('mechanism') or '').lower()
        tags = set()
        if line == 'selection' or fields & {'universe', 'selection'}: tags.add('选股')
        if 'signal' in fields or '入场' in words or '买点' in words: tags.add('入场')
        if 'trade' in fields or any(k in words for k in ('止损', '离场', '退出')): tags.add('止损离场')
        if line in ('regime', 'conversion') or 'allocate' in fields or any(k in words for k in ('仓位', '市况')): tags.add('仓位市况')
        if any(k in words for k in ('名额', '换仓', '排序')): tags.add('名额')
        if '空头' in words or 'short' in words: tags.add('空头')
        for tag in tags: older[tag] += 1
    for rid, row in current.get('rounds', {}).items():
        if row.get('step') != 'RECORDED':
            continue
        folder = directory/'rounds'/rid
        if not (folder/'plan.json').is_file() or not (folder/'result.json').is_file():
            continue
        plan, result = read(folder/'plan.json'), recorded_candidates(folder/'result.json')
        for name, candidate in plan.get('candidates', {}).items():
            words = json.dumps(candidate, ensure_ascii=False).lower()
            tags = set()
            if plan.get('line') == 'selection' or any(k in words for k in ('selection', 'universe', 'turnover', 'watch_retry', 'breadth')): tags.add('选股')
            if any(k in words for k in ('entry', 'signal', 'retest', 'breakout', 'extension')): tags.add('入场')
            if any(k in words for k in ('stop', 'exit', 'trim', 'trail', '"q2"')): tags.add('止损离场')
            if any(k in words for k in ('risk', 'feedback', 'market', 'stage', 'pyramid', 'position', 'regime', 'drawdown', 'weak')): tags.add('仓位市况')
            if any(k in words for k in ('slot', 'max_open', 'max_new', 'capacity', 'priority', 'room', 'rotate')): tags.add('名额')
            if 'short' in words or '空头' in words: tags.add('空头')
            if not tags: tags.add({'selection':'选股', 'trading':'止损离场', 'conversion':'仓位市况', 'regime':'仓位市况'}.get(plan.get('line'), '仓位市况'))
            item = result.get(name, {})
            decision = item.get('decision', {})
            record = item.get('record', {})
            annual = record.get('annual', {})
            comparable = bool(selection) and all(
                set(annual.get(y, {}).get('segment_ids', [])) == set(row.get('segment_ids', [])) and
                annual.get(y, {}).get('segments') == row.get('segments') and
                annual.get(y, {}).get('peak_pending') == row.get('peak_pending')
                for y, row in selection.items())
            score = scoring.match_score(record, cfg)['score'] if comparable else None
            saved = evidence.get('candidates', {}).get(rid+'/'+name, {})
            source = (directory.parents[2]/saved.get('source', '')).resolve()
            if (score is None and comparable and source.is_file() and
                    source.is_relative_to(directory.parents[2]) and sha(source) == saved.get('sha256')):
                score = saved.get('score')
            for tag in tags:
                grouped[tag].append((rid, name, score, decision.get('status', '未量')))
    lines = ['结构化候选只计本流程已记账且保有计划和结果的轮次。更早历史按账本条目计数，条目可能含多个候选，其候选数未量。候选按配置关键词分环节，一项可计入多个环节。最好结果只包括段身份一致、保有 v4 评分凭据的候选，不改变原判。',
             '| 环节 | 结构化候选数 | 更早历史条目 | v4 最好结果 | 一句话结论 |', '|---|---:|---:|---|---|']
    conclusions = {
        '选股': 'R013 有在池无信号段；段内先知选股同时受原执行影响。',
        '入场': '日线确认与本人盘中入场不等同，R013 仍有信号缺口。',
        '止损离场': '回撤中带入持仓回吐明显，高位放量全卖未实现。',
        '仓位市况': 'R015 的 B3 未达到增分门槛，原判为分支。',
        '名额': 'R013 放宽名额改善覆盖，但不是数学最优或单独因果收益。',
        '空头': 'R004 观察到固定空单日限会缩小信号，放宽后的收益未必提高。',
    }
    for tag, rows in grouped.items():
        eligible = [r for r in rows if isinstance(r[2], (int,float)) and math.isfinite(r[2])]
        best = max(eligible, key=lambda r:r[2]) if eligible else None
        text = f'{best[0]}/{best[1]} {best[2]:.2f}（原判 {best[3]}）' if best else '未量（无可比结果）'
        conclusion = conclusions[tag] if current.get('current_version') == 'v4' else '未量'
        lines.append(f'| {tag} | {len(rows)} | {older[tag]} | {text} | {conclusion} |')
    return lines


def summary_matches(summary, version, components, years, cache_ok, cache_sha):
    return (summary.get('version') == version and summary.get('components') == components and
            summary.get('cutoff') == max(years)+'-12-31' and cache_ok and
            summary.get('merge_sha256') == cache_sha)


def overview(directory, current, cfg):
    directory = Path(directory).resolve()
    version = current.get('current_version')
    row = next((v for v in current.get('versions', []) if v['version'] == version), {})
    path = directory/'rounds/R013_DIAGNOSE/results.json'
    evidence = read(path) if path.exists() else {}
    components = {k: v.get('version') for k, v in current.get('components', {}).items()}
    recorded_merge = current.get('rounds', {}).get('R003', {}).get('components', {}).get('merge', {}).get('version')
    expected_components = {**row.get('components', {}), 'merge': recorded_merge}
    merge_cache = current.get('components', {}).get('merge', {}).get('cache', {})
    cache_path = (directory/merge_cache.get('path', '')).resolve()
    cache_ok = (cache_path.is_relative_to(directory.resolve()) and cache_path.is_file() and
                sha(cache_path) == merge_cache.get('sha256'))
    valid_v4 = (version == 'v4' and recorded_merge is not None and components == expected_components and cache_ok and
                bool(evidence.get('baseline_comparison', {}).get('matched')))
    issues = []
    selection_years = list(map(str, cfg['selection_years']))
    holdout = str(cfg['holdout']['year'])
    account_path = directory/'rounds/R004_DIAGNOSE/work/original-account.json'
    expected = evidence.get('source_sha256', {}).get('studies/martin_luk/flow/rounds/R004_DIAGNOSE/work/original-account.json')
    account = read(account_path)['candidate'] if valid_v4 and account_path.exists() and expected and sha(account_path) == expected else None
    daily = account_detail(directory, evidence, current) if account else None
    stages = stage_detail(directory, current, account) if account else None
    start_pools = start_pool(directory, evidence) if valid_v4 else {}
    summary_path = directory/'overview-account-v5.json'
    valid_summary = False
    if summary_path.is_file():
        summary = read(summary_path)
        valid_summary = summary_matches(summary, version, components, selection_years, cache_ok,
                                        sha(cache_path) if cache_ok else None)
        source_account = directory/'rounds/R020/work/selection-account-M2.json'
        if source_account.is_file() and sha(source_account) != summary.get('account_sha256'):
            valid_summary = False
        if valid_summary:
            account, daily = summary['account'], summary['daily']
            evidence = {**evidence, 'segments': summary['segments']}
            matching_path = directory/'matching-v4.json'
            if matching_path.is_file():
                matching = read(matching_path)
                own = matching.get('versions', {}).get(version, {})
                settings = cfg['user']['matching']
                if (matching.get('cutoff') == max(selection_years)+'-12-31' and
                        matching.get('legs_sha256') == cfg['legs']['sha256'] and
                        matching.get('coverage_min_weight') == settings['coverage_min_weight'] and
                        matching.get('coverage_full_capture') == settings['coverage_full_capture'] and
                        own.get('sha256') == summary.get('account_sha256')):
                    captures = {item['key']: item['capture'] for item in own.get('segments', [])}
                    evidence['segments'] = [{**item, 'capture': captures.get(item['key'])}
                                            for item in summary['segments']]
            start_pools = summary['start_pools']
            stages = None
    sections = {}
    sections['A'] = funnel(evidence, version if valid_v4 or valid_summary else None, selection_years, holdout, row, issues, start_pools)
    sections['A'].insert(0, '旧漏斗只看段内有没有信号，不看早晚；及时性见首屏逐层时点表。')
    sections['B'] = yearly_b(directory, cfg, row, account, daily, stages, issues)
    sections['C'] = profile_section(cfg, row, account, daily, issues)
    sections['D'] = rules_section(directory, version if valid_v4 else None, issues)
    display_version = version if valid_v4 or version != 'v4' else 'v4（组件已变）'
    d0_path = directory/'rounds/R014/d0-result.json'
    later = read(d0_path) if d0_path.exists() else None
    sections['E'], diagnosis = ceiling(evidence if evidence.get('baseline_comparison', {}).get('matched') else {}, display_version, issues, later)
    if not valid_v4:
        diagnosis = None
    sections['F'] = tried(directory, current, cfg, row)
    if not account:
        issue(issues, 'B-account-missing', '当前版本已保存账户或其摘要不可用，逐日归因与画像未量', 15.)
    if account and not daily:
        issue(issues, 'B-daily-missing', '逐日估值输入不可用，最差交易日及持仓回吐未量', 15.)
    sources = [{'path': str(p.relative_to(directory)), 'sha256': sha(p)}
               for p in (path, d0_path, cache_path) if p.is_file()]
    return {'sections': sections, 'issues': issues, 'diagnosis_version': diagnosis,
            'diagnosis_evidence': sources}
