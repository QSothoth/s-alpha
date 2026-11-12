"""Summarize selection-period realized loss budgets and end-of-day exposure."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import statistics

import numpy as np


CUT = '2025-12-31'
YEARS = ('2024', '2025')


def distribution(trades):
    ratios = sorted(-trade['pnl'] / trade['risk_budget'] for trade in trades)
    return {'count': len(ratios), 'at_most_1': sum(x <= 1 for x in ratios),
            'over_1_to_2': sum(1 < x <= 2 for x in ratios),
            'over_2': sum(x > 2 for x in ratios),
            'median': statistics.median(ratios) if ratios else None,
            'p90_nearest_rank': ratios[math.ceil(.9 * len(ratios)) - 1] if ratios else None,
            'max': max(ratios) if ratios else None}


def audit(account, panel):
    record = account['record']
    trades = record['trades']
    if any(trade['side'] != 1 for trade in trades if trade['entry'] <= CUT):
        raise ValueError('R002 is a long-only account')
    result = {}
    for year in YEARS:
        closed = [trade for trade in trades if trade['entry'].startswith(year)
                  and trade['exit'] <= CUT and trade['why'] != 'end']
        losses = [trade for trade in closed if trade['pnl'] < 0]
        if any(trade.get('risk_budget', 0) <= 0 for trade in losses):
            raise ValueError('a loss has no positive recorded risk budget')
        stops = [trade for trade in losses if trade['confirmed']
                 and trade['why'] in ('stop', 'gap_stop')]
        result[year] = {'closed': len(closed), 'losses': distribution(losses),
                        'confirmed_hard_stop_losses': distribution(stops),
                        'confirmed_gap_stop_losses': distribution(
                            [trade for trade in stops if trade['why'] == 'gap_stop'])}

    codes = np.load(panel/'codes.npy', mmap_mode='r')
    days = np.load(panel/'days.npy', mmap_mode='r')
    close = np.load(panel/'close.npy', mmap_mode='r')
    indices = {str(code): i for i, code in enumerate(codes)}
    day_indices = {str(day): i for i, day in enumerate(days)}
    changes = defaultdict(lambda: defaultdict(float))
    for trade in trades:
        if trade['entry'] > CUT:
            continue
        for event in trade['executions']:
            if event['time'] <= CUT and event['action'] != 'end':
                sign = 1 if event['action'] in ('entry', 'add') else -1
                changes[event['time']][trade['code']] += sign * event['shares']
    positions = defaultdict(float)
    for day, equity in zip(record['curve']['days'], record['curve']['equity']):
        if day > CUT:
            break
        for code, amount in changes.get(day, {}).items():
            positions[code] += amount
            if positions[code] < -1e-8:
                raise ValueError('reconstructed position is negative')
            if abs(positions[code]) < 1e-8:
                del positions[code]
        year = day[:4]
        if year not in result:
            continue
        if equity <= 0:
            raise ValueError('nonpositive account equity')
        values = []
        for code, shares in positions.items():
            row, col = day_indices[day], indices[code]
            while row > 0 and np.isnan(close[row, col]):
                row -= 1
            values.append((float(close[row, col]) * shares / equity, code))
        gross = sum(value for value, _ in values)
        biggest, code = max(values, default=(0., None))
        if gross > result[year].get('max_close_gross', {}).get('ratio', -1):
            result[year]['max_close_gross'] = {'ratio': gross, 'day': day}
        if biggest > result[year].get('max_close_single', {}).get('ratio', -1):
            result[year]['max_close_single'] = {'ratio': biggest, 'day': day, 'code': code}
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('account', type=Path)
    parser.add_argument('panel', type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(json.loads(args.account.read_text()), args.panel),
                     ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
