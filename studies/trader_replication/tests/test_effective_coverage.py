import math
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from studies.trader_replication import funnel
from studies.trader_replication.rflow import scoring, versions


class EffectiveCoverageTests(unittest.TestCase):
    def setUp(self):
        self.days = [f'2024-01-0{i}' for i in range(1, 7)]
        self.A = {'days': self.days, 'codes': ['US.X'],
                  'close': np.array([[10.], [12.], [14.], [16.], [18.], [20.]])}
        self.leg = {'key': 'X', 'code': 'US.X', 'first': 1, 'peak': 5}

    def measure(self, executions, *, equity=100., prices=None):
        A = dict(self.A)
        if prices:
            A['close'] = np.array([[x] for x in prices], dtype=float)
        trades = [{'code': 'US.X', 'side': 1, 'executions': executions}]
        record = {'curve': {'days': self.days, 'equity': [equity] * len(self.days)}, 'trades': trades}
        return funnel.effective_coverage(A, record, [self.leg])[0]

    def fill(self, i, action, price, shares=2.):
        return {'time': self.days[i], 'action': action, 'price': price, 'shares': shares}

    def test_full_hold_and_first_day_entry(self):
        row = self.measure([self.fill(0, 'entry', 10)])
        self.assertAlmostEqual(row['capture'], 1.)
        row = self.measure([self.fill(1, 'entry', 12)])
        self.assertAlmostEqual(row['capture'], math.log(20/12)/math.log(2))
        self.assertEqual(row['score'], 1.)

    def test_late_entry_and_peak_eve_sale(self):
        late = self.measure([self.fill(5, 'entry', 20)])
        self.assertEqual(late['capture'], 0.)
        early_exit = self.measure([self.fill(0, 'entry', 10), self.fill(4, 'close', 18)])
        self.assertAlmostEqual(early_exit['capture'], math.log(18/10)/math.log(2))
        self.assertEqual(early_exit['score'], 1.)

    def test_small_holding_and_giveback(self):
        small = self.measure([self.fill(0, 'entry', 10, .1)])
        self.assertEqual(small['score'], 0.)
        giveback = self.measure([self.fill(0, 'entry', 10)], prices=[10, 14, 16, 13, 10, 12])
        self.assertAlmostEqual(giveback['capture'], 1.)
        loss = self.measure([self.fill(1, 'entry', 14), self.fill(4, 'close', 10)],
                            prices=[10, 14, 16, 13, 10, 12])
        self.assertEqual(loss['score'], 0.)

    def test_sell_and_reenter_and_missing_evidence(self):
        row = self.measure([self.fill(0, 'entry', 10), self.fill(2, 'close', 14),
                            self.fill(4, 'entry', 18)])
        expected = (math.log(14/10) + math.log(20/18))/math.log(2)
        self.assertAlmostEqual(row['capture'], expected)
        missing = self.measure([self.fill(1, 'entry', 12)], equity=0.)
        self.assertIsNone(missing['score'])
        self.assertIn('权益', missing['missing'])
        self.assertIsNone(self.measure([], prices=[10, 11, 12, 11, 10, 9])['score'])
        curve = {'days': self.days, 'equity': [100.] * len(self.days)}
        self.assertIsNone(funnel.effective_coverage(self.A, {'curve': curve}, [self.leg])[0]['score'])
        unknown_side = {'curve': curve, 'trades': [{'code': 'US.X', 'executions': []}]}
        self.assertIsNone(funnel.effective_coverage(self.A, unknown_side, [self.leg])[0]['score'])

    def test_invested_payoff_and_legacy_payoff(self):
        common = {'why': 'close', 'days': 1, 'r': 1}
        trades = [dict(common, ret=1., pnl=50., executions=[self.fill(0, 'entry', 10, 5),
                                                           self.fill(1, 'add', 10, 5)]),
                  dict(common, ret=-.1, pnl=-5., ret_invested=-.1)]
        stats = funnel.trade_stats(trades, invested=True)
        self.assertAlmostEqual(stats['payoff'], 10.)
        self.assertAlmostEqual(stats['payoff_invested'], 5.)
        del trades[0]['executions']
        self.assertIsNone(funnel.trade_stats(trades, invested=True)['payoff_invested'])

    def test_v4_uses_new_fields_and_pending_never_enters_denominator(self):
        cfg = {'selection_years': ['2024'], 'user': {'matching': {
            'weights': {'return': 30, 'coverage': 30, 'payoff': 15, 'win': 15, 'short': 10},
            'min_side_sample': 30}}, 'behaviour_card': {'2024': {
            'return': 1., 'payoff': 5., 'win': .2,
            'sources': {'return': 'x', 'payoff': 'x', 'win': 'x'}}}}
        row = {'return': 1., 'peak_held': 9, 'segments': 9, 'peak_pending': 3,
               'effective_coverage': .25, 'payoff': 10., 'payoff_invested': 2.5, 'win': .2}
        result = scoring.match_score({'annual': {'2024': row}}, cfg, standard='v4')['annual']['2024']
        self.assertEqual(result['parts']['coverage']['score'], 25.)
        self.assertEqual(result['parts']['payoff']['score'], 50.)
        old = scoring.match_score({'annual': {'2024': row}}, cfg, standard='v3')['annual']['2024']
        self.assertEqual(old['parts']['coverage']['score'], 100.)
        self.assertEqual(old['parts']['payoff']['score'], 100.)
        row['segments'] = 0
        self.assertIn('coverage', scoring.match_score({'annual': {'2024': row}}, cfg, standard='v4')
                      ['annual']['2024']['missing'])

    def test_saved_version_evidence_requires_matching_segments_and_parameters(self):
        row = {'segment_ids': ['X'], 'peak_pending': 3}
        version = {'version': 'v1', 'selection_annual': {'2024': row}}
        cfg = {'selection_years': ['2024'], 'legs': {'sha256': 'legs'}, 'user': {'matching': {
            'coverage_min_weight': .1, 'coverage_full_capture': .5}}}
        evidence = {'cutoff': '2024-12-31', 'legs_sha256': 'legs', 'coverage_min_weight': .1,
                    'coverage_full_capture': .5, 'versions': {'v1': {'annual': {'2024': {
                        **row, 'effective_coverage': .75, 'capture_full_count': 1,
                        'payoff_invested': 2.}}}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'matching-v4.json'
            path.write_text(json.dumps(evidence))
            loaded = versions.selection_account(version, cfg, tmp)['annual']['2024']
            self.assertEqual(loaded['effective_coverage'], .75)
            cfg['user']['matching']['coverage_min_weight'] = .15
            self.assertNotIn('effective_coverage', versions.selection_account(version, cfg, tmp)['annual']['2024'])
            cfg['user']['matching']['coverage_min_weight'] = .1
            evidence['versions']['v1']['annual']['2024']['segment_ids'] = ['other']
            path.write_text(json.dumps(evidence))
            self.assertNotIn('effective_coverage', versions.selection_account(version, cfg, tmp)['annual']['2024'])


if __name__ == '__main__':
    unittest.main()
