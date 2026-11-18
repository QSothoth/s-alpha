import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import numpy as np

from studies.ark_invest import account, behaviour, ledger, recognition


def trade(line, side, weight='1', *, date='2023-01-03', code='US.U', fund='ARKF'):
    return ledger.Trade(f'{fund}/2023/{line}', date, fund, 'U', side, 100, Decimal(weight), code, '', '', line)


class LedgerTest(unittest.TestCase):
    def test_explicit_allowlist_and_exact_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for fund, path in zip(ledger.FUNDS, ledger.paths(2023, root)):
                rows = []
                if fund == 'ARKF':
                    rows = [{'fund': fund, 'date': '2023-01-03', 'ticker': ticker, 'direction': 'Buy',
                             'shares': 40, 'etf_percent': .023, 'company': 'Example', 'cusip': ''}
                            for ticker in ('U', 'PORT.U', '123 HK')]
                path.write_text(json.dumps({'symbol': fund, 'date_from': '2023-01-01',
                                            'date_to': '2023-12-31', 'trades': rows}))
            with self.assertRaisesRegex(ValueError, 'outside ARK selection'):
                ledger.load_year(2025, [], root)
            rows, sources = ledger.load_year(2023, ['US.PORT.U'], root)
        self.assertEqual([t.code for t in rows], [None, 'US.PORT.U', None])
        self.assertEqual([str(t.etf_percent) for t in rows], ['0.023'] * 3)
        self.assertEqual(len({x['sha256'] for x in sources}), 6)
        reach = ledger.reach(rows, {})
        self.assertAlmostEqual(reach['matched_weight_share'], 1 / 3)
        self.assertEqual(reach['categories']['overseas_listing']['codes'], 1)


class BehaviourTest(unittest.TestCase):
    def test_directions_runs_repeats_and_weights(self):
        rows = [trade(1, 'buy'), trade(2, 'buy'), trade(3, 'sell', '2'),
                trade(1, 'sell', fund='ARKG'), trade(4, 'sell', date='2023-01-04')]
        result = behaviour.trades_profile(rows)
        self.assertEqual(result['activity']['buy_share'], .4)
        self.assertEqual(result['runs']['buy']['median'], 2)
        self.assertEqual(result['runs']['sell']['n'], 2)
        self.assertEqual(result['repeat']['both_directions_pairs'], 1)
        self.assertEqual(result['repeat']['same_day_both_directions'], 1)
        self.assertEqual(result['repeat']['direction_changes'], 1)
        self.assertEqual(result['concentration']['codes'], 1)
        self.assertEqual(result['trade_weight']['all']['mean'], 1.2)

    def test_windows_and_exclusion_of_the_target_from_peers(self):
        dates = [f'2023-01-{d:02d}' for d in range(1, 31)]
        codes = np.array([f'US.X{j:02d}' for j in range(20)])
        close = np.ones((30, 20)) * 10
        close[24, 1], close[29, 1] = 20, 30
        turnover = np.ones_like(close)
        turnover[24, 1] = 0
        liq = behaviour.prior_liquidity(turnover)
        self.assertEqual(liq[24, 1], 1)
        self.assertTrue(np.isnan(liq[25, 1]))
        rows = [trade(1, 'buy', date=dates[0], code=codes[1]),
                trade(2, 'buy', date=dates[24], code=codes[1])]
        result = behaviour.price_profile(rows, {'days': dates, 'codes': codes, 'close': close}, liq)['2023']['buy']
        self.assertEqual(result['past_percentile']['5']['median'], 1)
        self.assertEqual(result['past_percentile']['5']['missing'], {'outside_window': 1})
        self.assertEqual(result['future_excess_pp']['5']['median'], 50)
        self.assertEqual(result['future_excess_pp']['5']['missing'], {'missing_prior_liquidity': 1})
        self.assertEqual(result['past_percentile']['60']['n'], 0)


class AccountTest(unittest.TestCase):
    def test_zero_opening_and_outside_range_are_visible(self):
        rows = [trade(1, 'sell', '2'), trade(2, 'buy', '3'), trade(3, 'sell', '5'),
                trade(4, 'sell', '1', date='2023-01-04'), trade(1, 'sell', fund='ARKG')]
        bars = {('US.U', '2023-01-03'): (10, 9, 11), ('US.U', '2023-01-04'): (12, 9, 11)}
        result, journal = account.replay(rows, bars)
        self.assertEqual(result['uncovered_sale_rows'], 3)
        self.assertEqual(result['uncovered_sale_etf_percent'], 5)
        self.assertEqual(result['outside_raw_range'], 1)
        self.assertEqual(journal[2]['booked_delta'], -3)
        self.assertEqual(journal[4]['weight_before'], 0)
        self.assertTrue(result['checks']['passed'])
        journal[2]['weight_after'] = Decimal('-2')
        self.assertFalse(account.verify(journal, result)['passed'])


class RecognitionTest(unittest.TestCase):
    def test_release_delay_and_future_history_cannot_change_prefix(self):
        pool = np.ones((8, 3), dtype=bool)
        returns = np.zeros(pool.shape)
        returns[4:, 0] = .5
        first = list(recognition.daily_lists([(0, 0), (1, 1)], pool, returns, 1, 1, 5, 2))
        second = list(recognition.daily_lists([(0, 0), (1, 1), (3, 2)], pool, returns, 1, 1, 5, 2))
        self.assertEqual(first[:5], second[:5])
        self.assertEqual([picked for _, picked in first], [[], [], [0], [1], [0], [0], [1], []])
        self.assertIn(2, second[5][0])

    def test_open_nomination_does_not_use_current_close_or_turnover(self):
        close, turnover = np.ones((23, 2)), np.ones((23, 2))
        decisions = recognition.decision_inputs({'close': close}, behaviour.prior_liquidity(turnover))
        close[-1], turnover[-1] = np.nan, np.nan
        after = recognition.decision_inputs({'close': close}, behaviour.prior_liquidity(turnover))
        np.testing.assert_equal(decisions[0], after[0])
        np.testing.assert_equal(decisions[1], after[1])
        self.assertTrue(after[0][-1].all())


if __name__ == '__main__':
    unittest.main()
