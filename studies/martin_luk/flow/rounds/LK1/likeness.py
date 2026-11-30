"""Render a Martin Luk comparison from existing pooled account ledgers."""

import argparse
from collections import defaultdict
import gzip
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
from statistics import fmean, median


YEARS = ('2024', '2025')
PERIOD = ('2024-01-02', '2025-12-31')
PUBLIC = {
    '2024': (2.83, 423, 104 / 423, .15, -.03),
    '2025': (9.698, 940, 209 / 940, .1412, -.0208),
}
ANNUAL = (
    ('return', '净收益', '+.2%'),
    ('entries', '首开笔数', '.2f'),
    ('win_rate', '胜率', '.2%'),
    ('mean_win', '平均赢', '+.2%'),
    ('mean_loss', '平均亏', '+.2%'),
    ('payoff', '盈亏比', '.2f'),
    ('short_share', '空头首开占比', '.2%'),
)
SHARED = (
    ('holding', '持有交易日中位（合并）', None, '.2f'),
    ('holding_2025', '持有交易日中位（2025）', 7, '.2f'),
    ('money_share', '钱在他段上的比例', None, '.2%'),
    ('single_peak', '单票最大仓位', (.25, .30), '.2%'),
    ('gross_mean', '毛敞口均值', None, '.2%'),
    ('gross_peak', '毛敞口峰值', 2.8, '.2%'),
    ('concurrent_mean', '同时持仓均值', (3, 4), '.2f'),
    ('concurrent_peak', '同时持仓峰值', 11, '.2f'),
)


def read_rows(path):
    if path.suffix == '.json':
        with path.open(encoding='utf-8') as stream:
            record = json.load(stream)
        if 'accounts' in record:
            for by_leverage in record['accounts'].values():
                for account in by_leverage.values():
                    yield account['row']
        else:
            yield record
        return
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def annual_stats(trades):
    closed = [trade for trade in trades if trade['why'] != 'end']
    returns = [trade['ret_invested'] for trade in closed]
    wins = [value for value in returns if value > 0]
    losses = [value for value in returns if value <= 0]
    mean_win = fmean(wins) if wins else None
    mean_loss = fmean(losses) if losses else None
    return dict(entries=len(trades), win_rate=len(wins) / len(closed) if closed else None,
                mean_win=mean_win, mean_loss=mean_loss,
                payoff=mean_win / -mean_loss if mean_win and mean_loss else None,
                short_share=sum(trade['side'] < 0 for trade in trades) / len(trades) if trades else None)


def measure(ledger, summary=None):
    curve = ledger['curve']
    dates = curve['days']
    year_ends = {day[:4]: equity for day, equity in zip(dates, curve['equity'], strict=True)}
    if not dates or (dates[0], dates[-1]) != PERIOD or set(year_ends) != set(YEARS):
        raise ValueError('expected the pooled 2024–25 equity curve')
    trades = ledger['trades']
    by_year = {year: [] for year in YEARS}
    for trade in trades:
        if not PERIOD[0] <= trade['entry'] <= trade['exit'] <= PERIOD[1]:
            raise ValueError('trade outside the pooled 2024–25 period')
        by_year[trade['entry'][:4]].append(trade)
    annual = {year: annual_stats(by_year[year]) for year in YEARS}
    annual['2024']['return'] = year_ends['2024'] - 1
    annual['2025']['return'] = year_ends['2025'] / year_ends['2024'] - 1
    stats = {f'{year}/{key}': value for year, row in annual.items() for key, value in row.items()}
    for field, rows in (('holding', trades), ('holding_2025', by_year['2025'])):
        days = [trade['days'] for trade in rows if trade['side'] > 0 and trade['why'] != 'end']
        stats[field] = median(days) if days else None

    if summary is not None:
        digest = sha256(json.dumps([trades, curve], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if digest != ledger['sha256'] or digest != summary.get('ledger_sha256'):
            raise ValueError('account summary does not match the trades and equity curve')
        stats['money_share'] = summary['capital']['money_share']
        behavior = summary['behavior']
        day_counts = [sum(day.startswith(year) for day in dates) for year in YEARS]
        for field in ('single_peak', 'gross_peak', 'concurrent_peak'):
            stats[field] = max(behavior[year][field] for year in YEARS)
        for field in ('gross_mean', 'concurrent_mean'):
            total = sum(behavior[year][field] * count for year, count in zip(YEARS, day_counts))
            stats[field] = total / len(dates)
    return stats


def read_accounts(ledger_path, summary_path, filters):
    summaries = {}
    if summary_path:
        for row in read_rows(summary_path):
            digest = row['ledger_sha256']
            if digest in summaries:
                raise ValueError('duplicate account summary fingerprint')
            summaries[digest] = {key: row[key] for key in ('ledger_sha256', 'behavior', 'capital')}

    groups = defaultdict(dict)
    names = set()
    for ledger in read_rows(ledger_path):
        if any(ledger.get(key, 'full' if key == 'pool' else None) != value
               for key, value in filters.items() if value is not None):
            continue
        names.add((ledger['arm'], ledger.get('pool', 'full')))
        if len(names) > 1:
            raise ValueError('select one account configuration with --arm and --pool')
        group = groups[ledger['leverage']]
        seed = ledger['seed']
        if seed in group:
            raise ValueError(f'duplicate seed {seed} for {ledger["leverage"]}')
        summary = summaries.get(ledger.get('sha256'))
        if summary_path and summary is None:
            raise ValueError(f'no matching summary for {ledger["arm"]}, {ledger["leverage"]}, seed {seed}')
        group[seed] = measure(ledger, summary)
    if not groups:
        raise ValueError('no ledgers matched the requested account')
    return groups


def gap(value, reference):
    if value is None or reference is None:
        return None, ''
    # Compare loss magnitude so that a deeper loss is reported as "偏多".
    if isinstance(reference, tuple):
        low, high = reference
        target = min(max(value, low), high)
    else:
        target = reference
    delta = (value - target) / abs(target)
    if target < 0:
        delta = -delta
    error = abs(delta)
    if error < .20 or isclose(error, .20, abs_tol=1e-12):
        return error, '≤20%'
    return error, '偏多' if delta > 0 else '偏少'


def metrics():
    for year, (ret, entries, win, mean_win, mean_loss) in PUBLIC.items():
        references = (ret, entries, win, mean_win, mean_loss, mean_win / -mean_loss, None)
        for (key, label, fmt), reference in zip(ANNUAL, references, strict=True):
            yield f'{year}/{key}', f'{year} {label}', reference, fmt
    yield from SHARED


def render(groups):
    levels = sorted(groups, key=lambda level: float(level.removeprefix('L')), reverse=True)
    header = ['指标', 'Martin Luk']
    for level in levels:
        count = len(groups[level])
        label = f'种子 {next(iter(groups[level]))}' if count == 1 else f'{count} 种子均值'
        header += [f'{level}（{label}）', '相对差']
    rows = [header, ['---'] * len(header)]
    for key, label, reference, fmt in metrics():
        if isinstance(reference, tuple):
            benchmark = '–'.join(format(value, fmt) for value in reference)
        elif reference is None:
            benchmark = '未公开'
        else:
            benchmark = format(reference, fmt)
        if key == 'holding_2025':
            benchmark += '（7 笔样本）'
        if key == 'gross_peak':
            benchmark = f'约 {benchmark}（多头）'
        if key == 'concurrent_mean':
            benchmark += '（通常）'
        row = [label, benchmark]
        for level in levels:
            values = [seed.get(key) for seed in groups[level].values()]
            value = None if None in values else fmean(values)
            error, direction = gap(value, reference)
            row += [format(value, fmt) if value is not None else '—',
                    f'{error:.2%}，{direction}' if error is not None else '—']
        rows.append(row)
    return '\n'.join('| ' + ' | '.join(row) + ' |' for row in rows)


def sources():
    root = Path(__file__).resolve().parents[3]
    return (
        '公开年度收益、胜负和平均赢亏见资料出处及全景 B、C 表。'
        '仓位、持仓只数和峰值杠杆见 TraderLion 访谈仓位行。'
        '持有样本为 2025 年 7 笔多头，逐笔日期见 MH1。 '
        f'[资料出处]({root}/notes/SOURCES.md) · [全景]({root}/flow/OVERVIEW_CN.md) · '
        f'[访谈整理]({root}/notes/RULES_CN.md) · '
        '[MH1 持有样本](/root/replication-jobs/owner-l0/mh1/profile.json)'
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ledger', type=Path)
    parser.add_argument('--accounts', type=Path, help='matching account summaries for close exposure and segment capital')
    parser.add_argument('--arm')
    parser.add_argument('--pool')
    parser.add_argument('--leverage')
    parser.add_argument('--seed', type=int)
    args = parser.parse_args()
    filters = {key: getattr(args, key) for key in ('arm', 'pool', 'leverage', 'seed')}
    try:
        groups = read_accounts(args.ledger, args.accounts, filters)
        print(render(groups))
        print(f'\n{sources()}')
    except (KeyError, OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
