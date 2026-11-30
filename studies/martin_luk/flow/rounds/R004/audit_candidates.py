"""Audit selection-period exposure, entries and realized loss budgets for R004."""
from collections import Counter
from pathlib import Path

from studies.martin_luk.flow.rounds.R002.audit_risk import distribution
from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import recorded_candidates
from studies.trader_replication.rflow import profile, rounds

ROOT = Path.cwd()
FLOW = ROOT/'studies/martin_luk/flow'
ROUND = FLOW/'rounds/R004'
CUT = '2025-12-31'


def main():
    candidates = recorded_candidates(ROUND/'result.json')
    paths = {'v4': (FLOW/'rounds/R003/work/selection-S1.json',
                    FLOW/'rounds/R003/work/selection-account-S1.json')}
    paths.update({name: (ROUND/'work'/f'selection-{name}.json',
                         ROUND/'work'/f'selection-account-{name}.json') for name in ('W1', 'W2', 'S2')})
    output = {}
    for name, (evaluation_path, account_path) in paths.items():
        evaluation = profile.read(evaluation_path)
        account = profile.read(account_path)['candidate']
        annual = {}
        for year in ('2024', '2025'):
            trades = [trade for trade in account['trades'] if trade['entry'].startswith(year)]
            losses = [trade for trade in trades if trade['exit'] <= CUT and trade['why'] != 'end'
                      and trade['pnl'] < 0]
            budgeted = [trade for trade in losses if (trade.get('risk_budget') or 0) > 0]
            unbudgeted = [trade for trade in losses if (trade.get('risk_budget') or 0) <= 0]
            if any(trade['side'] > 0 for trade in unbudgeted):
                raise ValueError('a long loss has no recorded budget')
            annual[year] = {'entries': len(trades), 'long_entries': sum(t['side'] > 0 for t in trades),
                'short_entries': sum(t['side'] < 0 for t in trades),
                'watch_retry_entries': sum(t['kind'] == 'ie47_close_retry' for t in trades),
                'recorded_budget_losses': distribution(budgeted),
                'no_recorded_budget_losses_by_side': dict(Counter('short' if t['side'] < 0 else 'long'
                                                                   for t in unbudgeted)),
                'exposure': evaluation['diagnostics'][year]}
        output[name] = {'annual': annual, 'account_sha256': rounds.digest(account_path)}
        if name != 'v4':
            output[name]['decision'] = candidates[name]['decision']
    profile.write(ROUND/'risk-audit.json', output)
    for name, value in output.items():
        row = value['annual']['2025']
        print(name, 'long/short/retry', row['long_entries'], row['short_entries'], row['watch_retry_entries'],
              'losses', row['recorded_budget_losses'], 'no_budget', row['no_recorded_budget_losses_by_side'],
              'max_single/gross', round(row['exposure']['max_single'], 4),
              round(row['exposure']['max_gross'], 4))


if __name__ == '__main__':
    main()
