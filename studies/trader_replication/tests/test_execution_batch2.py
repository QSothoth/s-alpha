"""Stock execution boundary, timing and unchanged registration summaries."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import unittest

import numpy as np

from studies.martin_luk import wf05_engine
from studies.trader_replication import system, systems
from studies.trader_replication.contract import Timing, timing
from studies.trader_replication.execution import ExecutionAudit, prior_close_row


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.dates = ['2024-01-02', '2024-01-03', '2024-01-04', '2024-01-05']
        self.px = dict(dates=self.dates, codes=['US.A', 'US.B'],
                       close=np.full((4, 2), 10.), open=np.full((4, 2), 10.),
                       high=np.full((4, 2), 10.5), low=np.full((4, 2), 9.5))
        self.rules = system.Rules(trail='', trims=())
        self.contract = Timing(**systems.CLOSE)
        self.empty = [[], [], [], []]

    def replay(self, book, audit=None, **options):
        return system.simulate(self.px, {}, self.rules, book, self.dates[0], self.dates[-1],
                               audit=True, execution_audit=audit, **options)

    def test_workflow_uses_the_registered_stock_loop(self):
        self.assertIs(system.simulate, wf05_engine.simulate)

    def test_reject_same_close_volume_ranking_even_with_proxy(self):
        volume = np.array([[1, 2], [20, 10]])
        prior = prior_close_row(volume, 1)
        self.assertEqual(prior.tolist(), [1, 2])
        self.assertFalse(prior.flags.writeable)
        orders = [(int(-v), j, 1, 10., 9., 'close', None) for j, v in enumerate(volume[1])]
        book = [[], orders, [], []]
        with self.assertRaisesRegex(ValueError, 'ranking read at close cannot order fills at close'):
            self.replay(book, ExecutionAudit(replace(self.contract, rank_inputs='close')))

    def test_multi_path_declarations_report_all_rank_violations(self):
        left = Timing(**systems.OPEN)
        right = Timing(**dict(systems.CLOSE, rank_inputs='close'))
        combined = Timing(paths=(left, right))
        self.assertEqual(combined.problems(), right.problems())

    def test_symmetric_post_fee_trial_weights(self):
        for side, column in ((1, 0), (-1, 1)):
            with self.subTest(side=side):
                orders = [[(0, column, side, 10., 10.-.2*side, 'trial', None)], [], [], []]
                curve, _, trades = self.replay(orders, ExecutionAudit(self.contract), trial_weight=.015)
                first = trades[0]['executions'][0]
                weight = first['shares'] * first['price'] / curve[0]
                self.assertAlmostEqual(weight, .015, places=14)

    def test_add_respects_post_fee_value_cap(self):
        self.rules = replace(self.rules, max_position=.30, add_r=1., add_frac=30.)
        self.px['close'][1:, 0] = 12.
        self.px['open'][1:, 0] = 12.
        self.px['low'][1:, 0] = 11.
        self.px['high'][1:, 0] = 13.
        book = [[(0, 0, 1, 10., 9., 'close', None)], [], [], []]
        audit = ExecutionAudit(self.contract)
        curve, _, trades = self.replay(book, audit, trial_weight=.015)
        initial, added, _mark = trades[0]['executions']
        weight = (initial['shares'] + added['shares']) * 12. / curve[1]
        self.assertAlmostEqual(weight, .30, places=14)
        self.assertEqual([d.action for d in audit.decisions], ['open', 'add'])

    def test_risk_caps_trial_without_enlarging_other_trials(self):
        self.rules = replace(self.rules, risk=.001)
        for side in (1, -1):
            orders = [[(0, 0, side, 10., 10.-2*side, 'trial', None)], [], [], []]
            curve, _, trades = self.replay(orders, ExecutionAudit(self.contract), trial_weight=.015)
            first = trades[0]['executions'][0]
            self.assertLess(first['shares'] * first['price'] / curve[0], .0051)

    def test_same_bar_stop_is_conservative_and_is_a_real_exit(self):
        self.rules = replace(self.rules, intraday_kinds=('resting',))
        self.px['high'][0, 0], self.px['low'][0, 0] = 12., 9.
        timing_audit = ExecutionAudit(self.contract)
        _, _, trades = self.replay([[(0, 0, 1, 11., 9.5, 'resting', 9.5)], [], [], []], timing_audit)
        self.assertEqual(trades[0]['why'], 'stop_day0')
        self.assertEqual(timing_audit.path_unknown, [('US.A', 0)])
        self.assertEqual([d.action for d in timing_audit.decisions], ['open', 'exit'])
        self.assertEqual(timing.check(timing_audit.decisions), [])

    def test_strict_replay_uses_next_open_for_close_entry_and_exit(self):
        self.rules = replace(self.rules, exit_signal='signal')
        self.px['open'][1, 0], self.px['open'][3, 0] = 10.1, 9.8
        audit = ExecutionAudit(self.contract)
        trigger = np.zeros((4, 2), bool)
        trigger[2, 0] = True
        _, _, tr = system.simulate(self.px, {'signal': trigger}, self.rules,
                                   [[(0, 0, 1, 10., 9., 'close', None)], [], [], []],
                                   *self.dates[::3], audit=True, execution_audit=audit, next_open=True)
        self.assertEqual([(e['time'], e['price']) for e in tr[0]['executions']],
                         [(self.dates[1], 10.1), (self.dates[3], 9.8)])
        self.assertEqual([(d.known.session, d.fill.session, d.fill.phase) for d in audit.decisions],
                         [(0, 1, 'open'), (2, 3, 'open')])
        self.assertEqual(timing.check(audit.decisions), [])

    def test_missing_exit_proxy_is_reported_from_complete_audit(self):
        self.rules = replace(self.rules, exit_signal='signal')
        trigger = np.zeros((4, 2), bool)
        trigger[1, 0] = True
        known = Timing('prior_close', 'prior_close', 'close')
        with self.assertRaisesRegex(ValueError, 'fills at the close that confirmed it'):
            system.simulate(self.px, {'signal': trigger}, self.rules,
                            [[(0, 0, 1, 10., 9., 'close', None)], [], [], []],
                            *self.dates[::3], execution_audit=ExecutionAudit(known))

    def test_close_execution_uses_declared_proxy(self):
        with self.assertRaisesRegex(ValueError, 'signal read at close cannot fill at close'):
            self.replay([[(0, 0, 1, 10., 9., 'close', None)], [], [], []],
                        ExecutionAudit(replace(self.contract, proxy='')))


class RegisteredResultsTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('BATCH2_RESULTS'), 'requires bounded Batch 2 compare output')
    def test_registered_results_match_original_hashes(self):
        directory = Path(os.environ['BATCH2_RESULTS'])
        original = (directory / 'baseline.jsonl').read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest(),
                         '9c3c6b8b1a4740f38eb3699154e46d045beb1f12f09f9f88c80c407aeda32b2e')
        def rows(data):
            parsed = [json.loads(row) for row in data.splitlines()]
            self.assertEqual(len(parsed), 19)
            return {(row['system'], row['market']): row for row in parsed}
        self.assertEqual(rows(original), rows((directory / 'shared-engine.jsonl').read_bytes()))

    @unittest.skipUnless(os.environ.get('BATCH2_RESULTS'), 'requires bounded R74 audit output')
    def test_r74_full_audit_preserves_registered_returns(self):
        directory = Path(os.environ['BATCH2_RESULTS'])
        audit = [json.loads(row) for row in (directory / 'r74-timing.jsonl').read_text().splitlines()]
        base = [json.loads(row) for row in (directory / 'baseline.jsonl').read_text().splitlines()]
        self.assertEqual({row['market'] for row in audit}, {'us', 'hk'})
        for row in audit:
            expected = next(r for r in base if r['market'] == row['market'] and r['system'] == 'martin_luk')
            self.assertEqual(row['by_year'], expected['by_year'])
            self.assertGreater(row['timing']['decisions'], 0)
            self.assertGreater(row['timing']['proxy'], 0)
        self.assertGreater(next(row['timing']['path_unknown'] for row in audit if row['market'] == 'us'), 0)

    def test_registered_legacy_rank_has_no_promotion(self):
        for trader in ('dan_zanger_r13', 'alfredo_holguin_err7'):
            manifest = systems.get(trader).manifest('us', ('2024-01-02', '2025-12-31'))
            self.assertTrue(any(reason.startswith('ranking read at') for reason in manifest.problems()))
        for trader in ('dan_zanger', 'alfredo_holguin'):              # the v5 twins rank the night before
            self.assertEqual(systems.get(trader).manifest('us', ('2024-01-02', '2025-12-31')).timing.problems(), [])
