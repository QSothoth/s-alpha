"""Normalize the six ARK disclosure files for one allowlisted selection year."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path

from studies.trader_data.symbols import full_code, match

FUNDS = ('ARKF', 'ARKG', 'ARKK', 'ARKQ', 'ARKW', 'ARKX')
YEARS = (2023, 2024)
RAW = Path('/root/replication-jobs/ark/raw')
SIDES = ('buy', 'sell')


@dataclass(frozen=True)
class Trade:
    id: str
    date: str
    fund: str
    ticker: str
    direction: str
    shares: int
    etf_percent: Decimal
    code: str | None
    company: str
    security_id: str
    line: int

    @property
    def window_lo(self):
        return self.date

    @property
    def window_hi(self):
        return self.date


def paths(year, root=RAW):
    if year not in YEARS:
        raise ValueError(f'year outside ARK selection: {year}')
    return [root / f'trades_{fund}_{year}.json' for fund in FUNDS]


def load_year(year, codes, root=RAW):
    rows, sources, matched = [], [], {}
    for fund, path in zip(FUNDS, paths(year, root)):
        raw = path.read_bytes()
        obj = json.loads(raw, parse_float=Decimal)
        if (obj['symbol'], obj['date_from'], obj['date_to']) != (fund, f'{year}-01-01', f'{year}-12-31'):
            raise ValueError(f'{path}: unexpected fund or date range')
        for line, row in enumerate(obj['trades'], start=1):
            trade_id = f'{fund}/{year}/{line}'
            day = date.fromisoformat(row['date']).isoformat()
            ticker = row['ticker'].strip().upper()
            side = row['direction'].lower()
            weight = Decimal(row['etf_percent'])
            shares = row['shares']
            if (row['fund'] != fund or day[:4] != str(year) or side not in SIDES or not ticker
                    or type(shares) is not int or shares < 0 or not weight.is_finite() or weight < 0):
                raise ValueError(f'{path}: invalid trade at row {line}')
            if ticker not in matched:
                matched[ticker] = match(ticker, codes, 'us')
            rows.append(Trade(trade_id, day, fund, ticker, side, shares, weight, matched[ticker],
                              row['company'].strip(), row['cusip'].strip(), line))
        sources.append({'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(), 'rows': len(obj['trades'])})
    return sorted(rows, key=lambda t: (t.date, t.fund, t.line)), sources


def ledger_digest(sources):
    return hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()


def identity(trade):
    return trade.code or full_code(trade.ticker, 'us')


def unmatched_reason(trade, known):
    ticker, company = trade.ticker, trade.company.upper()
    if ticker in known:
        return known[ticker]['reason']
    if ticker.endswith((' CN', ' JP', ' JT', ' HK', ' LN', ' SW', ' GR', ' AU', ' TT', ' KS', ' FP', ' SS', ' SZ')):
        return 'overseas_listing'
    if 'ETF' in company.split():
        return 'etf'
    return 'other'


def reach(rows, known):
    names, weight = {}, Counter()
    for t in rows:
        name = identity(t)
        default = {'tickers': set(), 'companies': set(), 'rows': 0, 'etf_percent': Decimal(0)}
        entry = names.setdefault(name, default)
        entry['tickers'].add(t.ticker)
        entry['companies'].add(t.company)
        entry['rows'] += 1
        entry['etf_percent'] += t.etf_percent
        category = 'matched' if t.code else unmatched_reason(t, known)
        if entry.setdefault('category', category) != category:
            raise ValueError(f'{name}: conflicting match categories')
        weight[category] += t.etf_percent
    categories = ('matched', 'overseas_listing', 'etf', 'delisted_or_renamed', 'other')
    totals = Counter(x['category'] for x in names.values())
    row_counts = Counter()
    for x in names.values():
        row_counts[x['category']] += x['rows']
    total_weight = sum(weight.values())
    return {'total_codes': len(names), 'total_rows': len(rows), 'total_etf_percent': total_weight,
            'matched_weight_share': float(weight['matched'] / total_weight) if total_weight else None,
            'categories': {c: {'codes': totals[c], 'rows': row_counts[c], 'etf_percent': weight[c]}
                           for c in categories},
            'unmatched': {code: {**x, 'tickers': sorted(x['tickers']), 'companies': sorted(x['companies'])}
                          for code, x in sorted(names.items()) if x['category'] != 'matched'}}
