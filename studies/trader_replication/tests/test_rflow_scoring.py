from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest

from studies.trader_replication.rflow import events, machine, profile, rounds, runner, scoring, versions


class MatchScoreTests(unittest.TestCase):
    def setUp(self):
        self.rules = {'weights': {'return': 30, 'coverage': 30, 'payoff': 15, 'win': 15, 'short': 10},
                      'min_side_sample': 30, 'min_gain': 2, 'success_score': 80,
                      'success_return_score': 80,
                      'hard_lines': {'annual_return': 0, 'win_rate': .35, 'entries': 52}}
        self.card = {'return': 1., 'win': .2, 'payoff': 5.,
                     'sources': {'return': 's', 'win': 's', 'payoff': 's'},
                     'side': {'source': 's', 'sample_n': 30, 'value': {'short': {'fraction': .2}}}}
        self.cfg = {'user': {'matching': self.rules}, 'selection_years': ['2024'],
                    'behaviour_card': {'2024': self.card}}
        self.row = {'return': 1., 'peak_held': 7, 'segments': 15, 'win': .2, 'payoff': 5.,
                    'short_share': .2, 'trades': 52, 'closed': 52,
                    'effective_coverage': 7/15, 'payoff_invested': 5.,
                    'segment_ids': [f'leg-{i}' for i in range(15)], 'peak_pending': 0}

    def score(self, row):
        return scoring.match_score({'annual': {'2024': row}}, self.cfg, standard='v3')

    def test_return_and_short_remain_symmetric_and_missing_targets_redistribute_weights(self):
        low = dict(self.row, **{'return': 0., 'payoff': 2.5, 'win': .1, 'short_share': .1})
        high = dict(self.row, **{'return': 3., 'payoff': 10., 'win': .4, 'short_share': .4})
        a, b = (scoring.match_score({'annual': {'2024': row}}, self.cfg, standard='v2') for row in (low, high))
        for key in ('return', 'short'):
            self.assertEqual(a['annual']['2024']['parts'][key]['score'], 50.)
            self.assertEqual(a['annual']['2024']['parts'][key]['score'],
                             b['annual']['2024']['parts'][key]['score'])
        self.card['side']['sample_n'] = 29
        self.card['sources'].pop('payoff')
        result = self.score(self.row)['annual']['2024']
        self.assertEqual(result['included_weight'], 75)
        self.assertEqual(result['parts']['short']['excluded'], 'no_sourced_target')
        self.assertEqual(result['parts']['payoff']['excluded'], 'no_sourced_target')
        self.assertAlmostEqual(result['score'], (30+30*7/15+15)/75*100)

    def test_payoff_is_one_sided_at_and_above_the_sourced_target(self):
        for actual, expected in ((0., 0.), (2.5, 50.), (4.999, 99.98), (5., 100.), (5.001, 100.), (10., 100.)):
            with self.subTest(actual=actual):
                part = self.score(dict(self.row, payoff=actual))['annual']['2024']['parts']['payoff']
                self.assertAlmostEqual(part['score'], expected)
        self.card['payoff'] = 0.
        self.assertEqual(self.score(dict(self.row, payoff=0.))['annual']['2024']['parts']['payoff']['score'], 100.)
        self.assertEqual(self.score(dict(self.row, payoff=1.))['annual']['2024']['parts']['payoff']['score'], 100.)

    def test_win_is_one_sided_at_and_below_thirty_percent(self):
        for actual, expected in ((0., 100.), (.1, 100.), (.299, 100.), (.3, 100.),
                                 (.301, 100*.3/.301), (.4, 75.), (1., 30.)):
            with self.subTest(actual=actual):
                part = self.score(dict(self.row, win=actual))['annual']['2024']['parts']['win']
                self.assertAlmostEqual(part['score'], expected)
                self.assertEqual(part['target'], .3)

    def test_one_sided_items_still_require_valid_evidence_and_sourced_targets(self):
        for key, invalid in (('win', -.01), ('win', 1.01), ('win', None), ('win', float('nan')),
                             ('payoff', -.01), ('payoff', None), ('payoff', float('inf'))):
            with self.subTest(key=key, invalid=invalid):
                result = self.score(dict(self.row, **{key: invalid}))
                self.assertIsNone(result['score'])
                self.assertIn(key, result['annual']['2024']['missing'])
        for key in ('win', 'payoff'):
            with self.subTest(key=key):
                self.card['sources'][key] = None
                self.assertEqual(self.score(self.row)['annual']['2024']['parts'][key]['excluded'],
                                 'no_sourced_target')
                self.card['sources'][key] = 's'

    def test_missing_own_side_is_excluded_but_missing_coverage_is_not_zero(self):
        row = dict(self.row, short_share=None)
        result = self.score(row)['annual']['2024']
        self.assertEqual(result['parts']['short']['excluded'], 'no_own_short_evidence')
        self.assertIsNotNone(result['score'])
        self.assertIn('本系统逐笔方向无凭据', versions.format_year('2024', result))
        row['peak_held'] = None
        result = self.score(row)
        self.assertIsNone(result['score'])
        self.assertEqual(result['annual']['2024']['missing'], ['coverage'])

    def test_zero_side_and_unavailable_side_are_distinct(self):
        result = self.score(dict(self.row, short_share=0))['annual']['2024']
        self.assertEqual(result['parts']['short']['score'], 0)
        self.card['side']['value'] = {'long': {'fraction': 1.}}
        self.assertEqual(self.score(dict(self.row, short_share=0))['annual']['2024']['parts']['short']['score'], 100)

    def test_gain_boundary_hard_lines_and_g1(self):
        reference = {'annual': {'2024': dict(self.row)}}
        candidate = {'annual': {'2024': dict(self.row, peak_held=8)}}
        result = scoring.accept_by_score(candidate, reference, self.cfg, standard='v3')
        self.assertAlmostEqual(result['gain'], 2.)
        self.assertEqual(result['status'], 'eligible')
        self.assertEqual(scoring.accept_by_score(candidate, reference, self.cfg, g1=True, standard='v3')['status'], 'accepted')
        self.assertEqual(scoring.accept_by_score(candidate, reference, self.cfg, g1=False, standard='v3')['status'], 'branch')
        for key, invalid in (('return', -.01), ('win', .351), ('trades', 51), ('closed', 0)):
            changed = deepcopy(candidate)
            changed['annual']['2024'][key] = invalid
            self.assertEqual(scoring.accept_by_score(changed, reference, self.cfg, g1=True, standard='v3')['status'], 'branch')

    def test_registered_credibility_checks_can_block_an_otherwise_accepted_candidate(self):
        reference = {'annual': {'2024': dict(self.row, effective_coverage=.3)}}
        candidate = {'annual': {'2024': dict(self.row, effective_coverage=.5)}}
        self.assertEqual(scoring.accept_by_score(candidate, reference, self.cfg, g1=True)['status'], 'accepted')
        evidence = {'profiles': {name: {'candidate': deepcopy(candidate), 'reference': deepcopy(reference)}
                                for name in ('L1', 'L2', 'L2.8')}, 'increment_without_top1': .1}
        candidate['credibility'] = evidence
        self.assertEqual(scoring.accept_by_score(candidate, reference, self.cfg, g1=True)['status'], 'accepted')
        evidence['profiles']['L1']['candidate'] = deepcopy(reference)
        result = scoring.accept_by_score(candidate, reference, self.cfg, g1=True)
        self.assertEqual(result['status'], 'branch')
        self.assertFalse(next(c for c in result['checks'] if c['rule'] == 'credible_positive_profiles')['ok'])
        evidence['profiles']['L1']['candidate'] = deepcopy(evidence['profiles']['L2']['candidate'])
        evidence['increment_without_top1'] = 0.
        result = scoring.accept_by_score(candidate, reference, self.cfg, g1=True)
        self.assertEqual(result['status'], 'branch')
        self.assertFalse(next(c for c in result['checks'] if c['rule'] == 'credible_without_top1')['ok'])

    def test_pending_segments_are_excluded_and_matching_sets_can_be_accepted(self):
        reference = {'annual': {'2024': dict(self.row, peak_pending=3)}}
        candidate = {'annual': {'2024': dict(self.row, peak_held=9, peak_pending=3)}}
        result = scoring.accept_by_score(candidate, reference, self.cfg, g1=True, standard='v3')
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual(result['candidate']['annual']['2024']['parts']['coverage']['target'], 15)
        self.assertEqual(result['candidate']['annual']['2024']['parts']['coverage']['actual'], 9)
        self.assertAlmostEqual(result['gain'], 4.)

    def test_same_count_with_different_or_missing_segment_ids_is_rejected(self):
        reference = {'annual': {'2024': dict(self.row, peak_pending=3)}}
        candidate = {'annual': {'2024': dict(self.row, peak_held=9, peak_pending=3)}}
        for ids in (['different'] + self.row['segment_ids'][1:], None,
                    [self.row['segment_ids'][0]] * 15):
            candidate['annual']['2024']['segment_ids'] = ids
            result = scoring.accept_by_score(candidate, reference, self.cfg, g1=True, standard='v3')
            self.assertEqual(result['status'], 'branch')
            self.assertIsNone(result['gain'])
            self.assertFalse(next(check['ok'] for check in result['checks'] if check['rule'] == 'segment_set'))

    def test_highest_score_selected_after_independent_g1(self):
        ref = {'annual': {'2024': self.row}}
        plan = {'line': 'trading', 'selection_rule': 'max_score_then_first'}
        candidates = {name: {'record': {'annual': {'2024': dict(self.row, peak_held=held, effective_coverage=held/15)}}, 'reference': ref}
                      for name, held in (('A', 8), ('B', 10))}
        self.assertEqual(runner.choose(plan, candidates, self.cfg, require_g1=False), 'B')
        self.assertEqual(runner.choose(plan, candidates, self.cfg, proofs={'A': {'passed': True},
                                                                          'B': {'passed': False}}), 'A')

    def test_guarded_choice_receives_only_selection_cards(self):
        reference = {'annual': {'2024': self.row}}
        candidates = {name: {'record': {'annual': {'2024': dict(self.row, peak_held=held, effective_coverage=held/15)}}, 'reference': reference}
                      for name, held in (('A', 8), ('B', 10))}
        plan = {'line': 'trading', 'selection_rule': 'max_score_then_first'}
        self.cfg['behaviour_card']['2026'] = {'private_holdout': 98765}
        self.cfg['holdout'] = {'year': '2026'}
        candidates['A']['record']['annual']['2026'] = {'private_holdout': 98765}
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)/'flow'
            work = flow/'rounds/R1/work'
            work.mkdir(parents=True)
            self.assertEqual(runner.guarded_choose(plan, candidates, self.cfg, directory=flow, work=work,
                                                   index=1, require_g1=False), 'B')
            saved = profile.read(work/'choice-1.json')['cfg']
            self.assertNotIn('2026', saved['behaviour_card'])
            self.assertNotIn('holdout', saved)
            request = profile.read(work/'choice-1.json')
            self.assertNotIn('2026', request['candidates']['A']['record']['annual'])

    def test_win_hard_line_uses_all_selection_period_closed_trades(self):
        self.cfg['selection_years'].append('2025')
        self.cfg['behaviour_card']['2025'] = deepcopy(self.card)
        ref = {'annual': {year: dict(self.row, peak_held=0) for year in ('2024', '2025')}}
        candidate = {'annual': {'2024': dict(self.row, peak_held=15, win=.4, trades=100, closed=100),
                                '2025': dict(self.row, peak_held=15, win=.2, trades=100, closed=100)}}
        result = scoring.accept_by_score(candidate, ref, self.cfg, g1=True, standard='v3')
        win = next(row for row in result['checks'] if row['rule'] == 'win_rate')
        self.assertAlmostEqual(win['value'], .3)
        self.assertTrue(win['ok'])
        self.assertEqual(result['status'], 'accepted')

    def test_success_requires_each_year_return_item(self):
        perfect = dict(self.row, peak_held=15)
        self.assertTrue(scoring.succeeded(self.score(perfect), self.cfg))
        perfect['return'] = 0.
        self.assertFalse(scoring.succeeded(self.score(perfect), self.cfg))

    def test_holdout_cannot_change_selection(self):
        reference = {'annual': {'2024': dict(self.row)}}
        candidate = {'annual': {'2024': dict(self.row, peak_held=8), '2026': {'return': -1.}}}
        before = scoring.accept_by_score(candidate, reference, self.cfg, g1=True, standard='v3')
        candidate['annual']['2026']['return'] = 1000.
        self.assertEqual(scoring.accept_by_score(candidate, reference, self.cfg, g1=True, standard='v3'), before)

    def test_saved_versions_and_equal_weight_crosscheck(self):
        root = Path(__file__).resolve().parents[2]/'martin_luk/flow'
        selection_only = bool(os.environ.get('RFLOW_SELECTION_ONLY'))
        cfg = profile.load(root, selection_only=selection_only)
        state = rounds.state(root)
        rows = {v['version']: v for v in state['versions']}
        for name, expected, equal, promotion in (('v0', 55.33, 57.79, 55.75815),
                                                  ('v1', 40.47, 45.78, 39.85789),
                                                  ('v2', 60.40, 69.72, 60.11751)):
            record = versions.account(rows[name], cfg, root)
            score = scoring.match_score(record, cfg, standard='v1')
            holdout = (None if selection_only else
                       scoring.match_score(record, cfg, [cfg['holdout']['year']], standard='v1'))
            self.assertAlmostEqual(score['score'], expected, delta=.02)
            selected = versions.selection_account(rows[name], cfg, root)
            self.assertAlmostEqual(scoring.match_score(selected, cfg, standard='v1')['score'], promotion, places=4)
            self.assertEqual(score['worst_year'], '2025')
            if holdout is not None:
                self.assertIsNotNone(holdout['annual']['2026']['score'])
            alternate = deepcopy(cfg)
            alternate['user']['matching']['weights'] = {'return': 25, 'coverage': 25, 'payoff': 25,
                                                         'win': 25, 'short': 0}
            self.assertAlmostEqual(scoring.match_score(record, alternate, standard='v1')['score'], equal, delta=.02)

    def test_standard_change_records_baseline_without_rewriting_old_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            events.append(flow, [{'type': 'adopted', 'data': {'lifecycle': 'ITERATING', 'current_version': 'v4'}}])
            old = (flow/'events.jsonl').read_bytes()
            change = {'type': 'standard_change', 'data': {'version': 'v4', 'from': 'v1', 'to': 'v2',
                      'by': 'owner', 'authority': 'User decision', 'before': {'score': 66.},
                      'after': {'score': 70.}}}
            state = events.append(flow, [change])
            self.assertTrue((flow/'events.jsonl').read_bytes().startswith(old))
            self.assertEqual(state['standard_changes'], [change['data']])
            self.assertEqual(machine.replay(events.read(flow/'events.jsonl')), state)
            busy = dict(state, active_round='R001')
            with self.assertRaises(ValueError):
                machine.transition(busy, change)
            with self.assertRaises(ValueError):
                machine.transition(state, change)

    def test_saved_decision_replays_under_v1_and_new_decisions_identify_v4(self):
        root = Path(__file__).resolve().parents[2]/'martin_luk/flow'
        from studies.martin_luk.flow.rounds.R003.reconciliation.recalculate import recorded_candidates

        cfg = profile.load(root, selection_only=True)
        item = recorded_candidates(root/'rounds/R003/result.json')['S1']
        old = scoring.accept_by_score(item['record'], item['reference'], cfg, g1=True, standard='v1')
        self.assertEqual(old, item['decision'])
        current = scoring.accept_by_score(item['record'], item['reference'], cfg, g1=True)
        self.assertEqual(current['standard'], 'v4')
        self.assertIsNone(current['candidate']['score'])

    def test_every_line_compares_the_current_version_on_completed_segments(self):
        from studies.martin_luk import rflow_adapter

        root = Path(__file__).resolve().parents[2]/'martin_luk/flow'
        cfg, state = profile.load(root, selection_only=True), rounds.state(root)
        state['current_version'] = 'v2'
        references = [rflow_adapter.reference(state, cfg, line, directory=root)
                      for line in ('selection', 'trading', 'conversion', 'merge')]
        self.assertTrue(all(row == references[0] for row in references))
        self.assertEqual(set(references[0]['annual']), set(cfg['selection_years']))
        self.assertEqual(references[0]['annual']['2025']['segments'], 19)
        self.assertEqual(references[0]['annual']['2025']['peak_held'], 10)
        self.assertEqual(references[0]['annual']['2025']['peak_pending'], 3)


class ReturnStandardV3Tests(unittest.TestCase):
    def test_return_is_one_sided_and_v2_stays_symmetric(self):
        from studies.trader_replication.rflow import scoring
        cfg = {'selection_years': [2024], 'user': {'matching': {'weights': {'return': 100, 'coverage': 0, 'payoff': 0, 'win': 0, 'short': 0}, 'min_side_sample': 30}}, 'behaviour_card': {'2024': {'return': 1., 'sources': {'return': 'source'}}}}
        record = {'annual': {'2024': {'return': 3., 'peak_held': 1, 'segments': 1}}}
        self.assertEqual(scoring.match_score(record, cfg, standard='v3')['score'], 100)
        self.assertEqual(scoring.match_score(record, cfg, standard='v2')['score'], 50)
        record['annual']['2024']['return'] = 1.
        self.assertEqual(scoring.match_score(record, cfg, standard='v3')['score'], 100)
        record['annual']['2024']['return'] = 0.
        self.assertEqual(scoring.match_score(record, cfg, standard='v3')['score'], 50)


if __name__ == '__main__':
    unittest.main()
