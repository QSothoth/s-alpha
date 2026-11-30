"""Acceptance of the comparison, holdout, timing and profile contract (docs/TRADER_PROTOCOL_CN.md sections 7-10),
each case taken from a failure of the 2026-11 rounds (docs/TRADER_REPLICATION_REVIEW_20261118_CN.md)."""
from dataclasses import replace
from pathlib import Path
import json
import tempfile
import unittest

from studies.trader_data import symbols
from studies.trader_replication.contract import holdout, manifest, profile, timing
from studies.trader_replication.contract.manifest import Manifest, Timing
from studies.trader_replication.rflow import runner as rflow_runner

CAUSAL = Timing(signal_inputs='close', rank_inputs='prior_close', fill='close', proxy='preclose')


def run(**changes):
    base = Manifest(trader='martin_luk', tool='js_harness', instrument='stock',
                    pool={'id': 'trader-data-v1/us', 'kind': 'frozen_universe'},
                    data={'tag': 'trader-data-v1', 'digest': 'abc'}, period=('2024-01-02', '2025-12-31'),
                    timing=CAUSAL, costs='L2.8-financing', seeds=(1, 2, 3), code='x')
    return replace(base, **changes)


def score(result):
    return result['score']


class CompareTests(unittest.TestCase):
    def test_hindsight_pool_is_diagnostic_without_a_difference(self):
        # MH1: MH-a (his 2024-25 tickets) 62.70 against M (full pool) 49.95 was written as advance=true
        mh_a = run(pool={'id': 'his-2024-25-tickets', 'kind': 'hindsight'})
        out = manifest.compare((mh_a, {'score': 62.70}), (run(), {'score': 49.95}), score)
        self.assertEqual(out['kind'], 'diagnostic')
        self.assertIsNone(out['delta'])
        self.assertTrue(any('hindsight' in r for r in out['reasons']))
        self.assertTrue(any('pool differs' in r for r in out['reasons']))

    def test_supplied_dates_alone_make_it_diagnostic(self):
        a = run(hints={'tickets': True, 'dates': True})
        out = manifest.compare((a, {'score': 80}), (a, {'score': 60}), score)
        self.assertEqual(out['kind'], 'diagnostic')

    def test_same_setup_is_promotable_and_keeps_the_preclose_caveat(self):
        out = manifest.compare((run(code='y'), {'score': 61.}), (run(), {'score': 59.}), score)
        self.assertEqual(out['kind'], 'promotable', out['reasons'])
        self.assertAlmostEqual(out['delta'], 2.)
        self.assertEqual(len(out['caveats']), 1)

    def test_final_day_ranking_is_never_promotable(self):
        # SEL4: ranking by the day's final option volume / range 64.09, moved to the prior night 51.05
        sel4 = run(timing=replace(CAUSAL, rank_inputs='close'))
        out = manifest.compare((sel4, {'score': 64.09}), (run(), {'score': 51.05}), score)
        self.assertEqual(out['kind'], 'diagnostic')
        self.assertTrue(any('ranking read at close' in r for r in out['reasons']))

    def test_close_signal_filled_at_close_needs_the_declared_proxy(self):
        self.assertTrue(Timing('close', 'prior_close', 'close').problems())
        self.assertFalse(Timing('close', 'prior_close', 'close', 'preclose').problems())
        self.assertFalse(Timing('close', 'close', 'next_open').problems())
        self.assertFalse(Timing('open', 'prior_close', 'open').problems())

    def test_unknown_or_mismatched_conventions_are_diagnostic(self):
        for a in (run(timing=Timing()), run(costs=manifest.UNKNOWN), run(period=('2024-01-02', '2026-10-16')),
                  run(seeds=(1, 2)), run(instrument='stock_proxy'), run(data={'tag': 'trader-data-v1', 'digest': 'z'})):
            with self.subTest(a=a):
                self.assertEqual(manifest.compare((a, {'score': 70}), (run(), {'score': 60}), score)['kind'],
                                 'diagnostic')

    def test_missing_score_is_diagnostic(self):
        self.assertEqual(manifest.compare((run(), {'score': None}), (run(), {'score': 1.}), score)['kind'],
                         'diagnostic')

    def test_round_trip(self):
        a = run()
        self.assertEqual(Manifest.from_dict(json.loads(json.dumps(a.to_dict()))), a)

    def test_bad_values_are_rejected(self):
        with self.assertRaises(ValueError):
            run(instrument='future')
        with self.assertRaises(ValueError):
            run(pool={'id': 'x', 'kind': 'his_names'})
        with self.assertRaises(ValueError):
            Timing('close', 'prior_close', 'midday').problems()


class HoldoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'HOLDOUT_LEDGER.jsonl'
        self.ledger = holdout.Ledger('martin_luk', self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_final_test_opens_once_whatever_the_round_or_data_version(self):
        self.ledger.record('2024-01-02', '2025-12-31', 'selection', 'R001', 'trader-data-v1')
        self.assertEqual(self.ledger.label('2026-01-01', '2026-12-31'), 'first')
        self.ledger.open_final('2026-01-01', '2026-12-31', 'rflow:R002', 'trader-data-v1')
        for by, tag in (('rflow:R003', 'trader-data-v1'), ('js_harness', 'trader-data-v2')):
            with self.subTest(by=by), self.assertRaises(holdout.AlreadySeen):
                self.ledger.open_final('2026-03-01', '2026-06-30', by, tag)
        self.assertEqual(self.ledger.label('2026-05-01', '2026-05-31'), 'historical_review')
        self.ledger.record('2026-01-01', '2026-12-31', 'historical_review', 'rflow:R003', 'trader-data-v1')
        self.assertEqual(len(self.ledger.entries()), 3)

    def test_selection_dates_cannot_become_a_final_test(self):
        self.ledger.record('2024-01-02', '2025-12-31', 'selection', 'R001', 'trader-data-v1')
        with self.assertRaises(holdout.AlreadySeen):
            self.ledger.open_final('2025-07-01', '2026-06-30', 'x', 'trader-data-v1')

    def test_the_committed_ledgers_already_used_2026(self):
        for trader in ('martin_luk', 'alfredo_holguin'):
            with self.subTest(trader=trader):
                ledger = holdout.Ledger(trader)
                self.assertTrue(ledger.entries())
                self.assertEqual(ledger.label('2026-01-01', '2026-10-16'), 'historical_review')

    def test_rflow_cannot_open_the_same_holdout_in_a_second_round(self):
        flow = Path(self.tmp.name) / 'trader' / 'flow'
        flow.mkdir(parents=True)
        cfg = {'study': 'trader', 'holdout': {'year': '2026'},
               'datasets': {'items': [{'release_tag': 'trader-data-v1'}]}}
        rflow_runner.open_holdout(flow, cfg, 'R002')
        with self.assertRaises(holdout.AlreadySeen):
            rflow_runner.open_holdout(flow, cfg, 'R003')
        with self.assertRaises(ValueError):
            rflow_runner.open_holdout(flow, {'study': 'trader'}, 'R004')
        martin = rflow_runner.holdout_ledger_for(rflow_runner.ROOT / 'studies/martin_luk/flow', {'study': 'martin_luk'})
        self.assertEqual(martin.path, holdout.path_for('martin_luk'))
        row = holdout.Ledger('trader', flow / 'HOLDOUT_LEDGER.jsonl').entries()[0]
        self.assertEqual((row['by'], row['purpose'], row['data_tag']), ('rflow:R002', 'final', 'trader-data-v1'))


class TimingTests(unittest.TestCase):
    def test_close_confirmed_entry_fills_next_open_or_under_the_proxy(self):
        M = timing.Moment
        ok = [timing.Decision('US.A', 'open', M(5, 'close'), M(5, 'close'), M(5, 'next_open')),
              timing.Decision('US.A', 'open', M(5, 'close'), M(5, 'close'), M(5, 'close'), proxy='preclose'),
              timing.Decision('US.A', 'open', M(4, 'close'), M(4, 'close'), M(5, 'intraday')),
              timing.Decision('US.A', 'exit', M(5, 'close'), M(5, 'close'), M(5, 'close'), proxy='preclose')]
        bad = [timing.Decision('US.A', 'open', M(5, 'close'), M(5, 'close'), M(5, 'close')),
               timing.Decision('US.A', 'exit', M(5, 'close'), M(5, 'close'), M(5, 'close')),
               timing.Decision('US.A', 'open', M(6, 'open'), M(5, 'close'), M(6, 'open'))]
        self.assertEqual(timing.check(ok), [])
        self.assertEqual([i for i, _, _ in timing.check(bad)], [0, 1, 2])

    def test_same_bar_entry_and_stop_is_path_unknown(self):
        self.assertTrue(timing.same_bar_paths(7, 'intraday', [7]))
        self.assertFalse(timing.same_bar_paths(7, 'close', [7]))
        self.assertFalse(timing.same_bar_paths(7, 'open', [8]))


class SymbolTests(unittest.TestCase):
    def test_full_codes_only(self):
        # STK0: 'U' matched US.PORT.U first and lost the July US.U trade
        codes = ['US.PORT.U', 'US.U', 'US.MTB.PRL', 'US.MTB', 'HK.00700']
        self.assertEqual(symbols.match('U', codes), 'US.U')
        self.assertEqual(symbols.match('US.U', codes), 'US.U')
        self.assertEqual(symbols.match('MTB', codes), 'US.MTB')
        self.assertIsNone(symbols.match('PRL', codes))
        self.assertIsNone(symbols.match('U', ['US.PORT.U']))
        self.assertEqual(symbols.match('700', codes, 'hk'), 'HK.00700')
        with self.assertRaises(ValueError):
            symbols.full_code('600000', 'cn')


class ProfileTests(unittest.TestCase):
    def minimal(self, **mech):
        return {'trader': 't', 'version': 'P1', 'updated': '2026-11-18',
                'instrument': {'own': 'stock', 'replicated_as': 'stock'},
                'sources': {}, 'versions': {}, 'scoring': {}, 'targets': {},
                'mechanisms': [dict({'id': 'm1', 'layer': 'sizing', 'status': 'active',
                                     'evidence': [{'kind': 'quote', 'ref': 'RULES_CN.md'}]}, **mech)]}

    def test_active_mechanism_needs_evidence(self):
        self.assertEqual(profile.problems(self.minimal()), [])
        self.assertTrue(profile.problems(self.minimal(evidence=[])))
        self.assertEqual(profile.problems(self.minimal(evidence=[], status='exploration')), [])

    def test_execution_assumption_states_proxy_and_impact(self):
        ev = [{'kind': 'exec_assumption', 'ref': 'x'}]
        self.assertTrue(profile.problems(self.minimal(evidence=ev, layer='execution')))
        ev = [{'kind': 'exec_assumption', 'ref': 'x', 'proxy': 'close fill', 'impact': 'optimistic'}]
        self.assertEqual(profile.problems(self.minimal(evidence=ev, layer='execution')), [])
        # a trading rule that only we assumed is exploration, not his
        self.assertTrue(profile.problems(self.minimal(evidence=ev, layer='sizing')))

    def test_ledger_statistics_carry_their_sample_size(self):
        self.assertTrue(profile.problems(self.minimal(evidence=[{'kind': 'ledger_stat', 'ref': 'x'}])))
        self.assertEqual(profile.problems(self.minimal(evidence=[{'kind': 'ledger_stat', 'ref': 'x', 'n': 36}])), [])

    def test_option_trader_replicated_on_stock_is_a_proxy(self):
        p = self.minimal()
        p['instrument'] = {'own': 'option', 'replicated_as': 'stock'}
        self.assertTrue(profile.problems(p))
        p['instrument']['replicated_as'] = 'stock_proxy'
        self.assertEqual(profile.problems(p), [])

    def test_committed_profiles_load(self):
        for trader in ('martin_luk', 'alfredo_holguin'):
            with self.subTest(trader=trader):
                p = profile.load(trader)
                self.assertTrue(profile.provenance_table(p))


if __name__ == '__main__':
    unittest.main()
