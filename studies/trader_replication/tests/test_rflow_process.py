from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.trader_replication.rflow import diagnostics, layers, machine, overview, rounds


class TimingLayersTests(unittest.TestCase):
    def setUp(self):
        self.days = [f'2024-01-0{i}' for i in range(1, 6)]
        self.codes = ['US.'+c for c in 'DSFWHC']
        close = np.tile(np.array([10., 10., 20., 25., 40.])[:, None], (1, 6))
        close[:, 0] = [10, 25, 30, 35, 40]
        self.A = dict(days=self.days, codes=self.codes, close=close)
        self.segments = [dict(key=f'{c}:{self.days[1]}:{self.days[-1]}') for c in self.codes]
        self.account = dict(curve=dict(days=self.days, equity=[100.]*5), attempts=[], trades=[])
        for c, signal, fill, quantity in [('US.S', 3, None, 0), ('US.F', 2, 3, 1),
                                          ('US.W', 1, 1, .1), ('US.H', 1, 1, 1),
                                          ('US.C', 2, 2, .5)]:
            self.account['attempts'].append(dict(code=c, day=self.days[signal], kind='ie47_close', reason='filled'))
            if fill is not None:
                price = close[fill, self.codes.index(c)]
                events = [dict(time=self.days[fill], action='entry', price=price, shares=quantity)]
                if c == 'US.H':
                    events.append(dict(time=self.days[2], action='stop', price=14., shares=quantity))
                self.account['trades'].append(dict(code=c, entry=self.days[fill], side=1, executions=events))

    def test_each_layer_and_exact_half_capture_and_weight_boundaries(self):
        table = layers.measure(self.A, self.account, self.segments)
        self.assertEqual(table['annual']['2024']['counts'], dict(daily=5, signal=4, fill=3, weight=2, capture=1))
        self.assertEqual(table['annual']['2025']['total'], 0)
        self.assertEqual(table['annual']['all']['counts'], table['annual']['2024']['counts'])
        row = table['segments'][-1]
        self.assertEqual(row['remaining_signal'], .5)
        self.assertAlmostEqual(row['capture'], .5)
        self.assertTrue(row['passed']['capture'])
        self.assertIn(self.segments[0]['key'], table['annual']['all']['missing']['daily'])
        self.assertIn(self.segments[3]['key'], table['annual']['all']['missing']['weight'])
        self.assertIn('不计分', '\n'.join(layers.render(table, table)))
        self.assertIn('（+0）', '\n'.join(layers.render(table, table)))

    def test_missing_equity_and_future_panel_are_rejected_and_pending_is_excluded(self):
        self.account['curve']['equity'][2] = None
        with self.assertRaisesRegex(ValueError, '权益'):
            layers.measure(self.A, self.account, self.segments)
        self.account['curve']['equity'][2] = 100.
        pending = dict(key='US.D:2025-12-01:2026-01-02')
        self.assertEqual(layers.measure(self.A, self.account, self.segments+[pending])['annual']['all']['total'], 6)
        self.A['days'][-1] = '2026-01-02'
        with self.assertRaisesRegex(ValueError, 'selection-only'):
            layers.measure(self.A, self.account, self.segments)

    def test_first_signal_is_used_even_if_a_later_one_is_better_and_inputs_are_unchanged(self):
        original = deepcopy(self.account)
        layers.measure(self.A, self.account, self.segments)
        self.assertEqual(self.account, original)
        self.account['attempts'].append(dict(code='US.S', day=self.days[4], kind='ie47_close'))
        table = layers.measure(self.A, self.account, self.segments)
        self.assertEqual(table['segments'][1]['signal_day'], self.days[3])

    def test_short_attempts_do_not_inflate_long_timing_and_annual_grouping(self):
        self.account['attempts'].append(dict(code='US.S', day=self.days[1], kind='short_trial', side=-1))
        table = layers.measure(self.A, self.account, self.segments)
        self.assertEqual(table['annual']['all']['counts']['signal'], 4)
        self.A['days'] = [d.replace('2024', '2025') for d in self.A['days']]
        self.account['curve']['days'] = self.A['days']
        for a in self.account['attempts']:
            a['day'] = a['day'].replace('2024', '2025')
        for t in self.account['trades']:
            t['entry'] = t['entry'].replace('2024', '2025')
            for e in t['executions']:
                e['time'] = e['time'].replace('2024', '2025')
        segments = [dict(key=s['key'].replace('2024', '2025')) for s in self.segments]
        newer = layers.measure(self.A, self.account, segments)
        self.assertEqual(newer['annual']['2025']['counts'], table['annual']['2024']['counts'])
        self.assertEqual(newer['annual']['2024']['total'], 0)


class LayerRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.baseline = {'largest_loss_layer': '点名'}
        self.plan = dict(candidates={'A': {}, 'B': {}}, current_max_loss_layer='点名', layer_targets={
            'A': {'layer': '点名'}, 'B': {'layer': '仓位', 'off_target_reason': '按已登记证据成对处理生命周期'}})

    def test_missing_wrong_enum_stale_baseline_and_blank_reason(self):
        layers.validate_targets(self.plan, self.baseline)
        for change in ({'current_max_loss_layer': None}, {'current_max_loss_layer': '仓位'},
                       {'layer_targets': {}}, {'layer_targets': {'A': {'layer': '未知'}, 'B': {'layer': '点名'}}},
                       {'layer_targets': {'A': {'layer': '点名'}, 'B': {'layer': '触发', 'off_target_reason': ' '}}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                layers.validate_targets({**self.plan, **change}, self.baseline)

    def test_new_events_enforce_fields_and_legacy_events_still_replay(self):
        initial = machine.transition(machine.initial(), {'type': 'adopted', 'data': {'lifecycle': 'READY'}})
        old = machine.transition(initial, {'type': 'round_opened', 'data': {'id': 'OLD', 'kind': 'strategy'}})
        self.assertEqual(machine.transition(old, {'type': 'plan_registered', 'data': {'round': 'OLD'}})
                         ['rounds']['OLD']['step'], 'PLANNED')
        new = machine.transition(initial, {'type': 'round_opened', 'data': {
            'id': 'NEW', 'kind': 'strategy', 'layer_check_version': 1, 'layer_baseline': self.baseline}})
        with self.assertRaises(ValueError):
            machine.transition(new, {'type': 'plan_registered', 'data': {'round': 'NEW'}})
        data = dict(round='NEW', layer_candidates=['A', 'B'], **layers.validate_targets(self.plan, self.baseline))
        registered = machine.transition(new, {'type': 'plan_registered', 'data': data})
        self.assertEqual(registered['rounds']['NEW']['layer_targets'], self.plan['layer_targets'])
        self.assertIn('off_target_reason', registered['rounds']['NEW']['layer_targets']['B'])

    def test_plan_rejects_missing_fields_before_creating_registered_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            source, why = flow/'draft.json', flow/'why.md'
            source.write_text(json.dumps(dict(line='joint', scope='common', kind='strategy', candidates={'A': {}})))
            why.write_text('理由')
            current = dict(id='R1', line='joint', scope='common', kind='strategy', step='OPENED',
                           layer_check_version=1, layer_baseline=self.baseline)
            with patch.object(rounds, 'active', return_value=({}, current)), patch.object(rounds, 'guard'), \
                 patch.object(rounds.profile, 'load', return_value={}), patch.object(rounds.planlint, 'validate'), \
                 patch.object(rounds.overview, 'require_current'), patch.object(rounds.overview, 'validate_plan'), \
                 patch.object(rounds, 'current_layers', return_value=self.baseline):
                with self.assertRaisesRegex(ValueError, 'current_max_loss_layer'):
                    rounds.plan(flow, source, why)
            self.assertFalse((flow/'rounds').exists())


class MechanismRatesTests(unittest.TestCase):
    def setUp(self):
        self.days = [f'2024-01-{i:02d}' for i in range(1, 16)]
        self.A = dict(days=self.days, codes=['US.X'], close=np.ones((15, 1))*10,
                      high=np.ones((15, 1))*11)
        self.picks = {self.days[0]: ['US.X']}
        self.trade = dict(code='US.X', entry=self.days[1], exit=self.days[3], observed=self.days[0],
            kind='ie47_close', side=1, why='stop', r=-1., risk_budget=1., risk_pct=.1,
            executions=[dict(action='entry', price=10., shares=1., time=self.days[1])])
        self.account = dict(candidate=dict(trades=[self.trade], attempts=[dict(code='US.X', day=self.days[1],
            kind='ie47_close', reason='max_open')]), risk_track={'long_risks': [dict(code='US.X', day=self.days[1],
            requested_risk=.01)]})
        self.rules = dict(probe_hard_mult=2.)

    def measure(self):
        return diagnostics.measure(self.account, A=self.A, picks=self.picks, rules=self.rules)

    def test_nightly_denominators_and_explicit_unavailable_inputs(self):
        rates = self.measure()
        self.assertIsNone(rates['unpicked']['n'])
        self.assertIn('缺逐夜', rates['top3_cooldown']['missing'])
        nights = [dict(pool=['A', 'B', 'C', 'D'], cooldown=['B'], picked=['A'], top3=['B', 'C', 'D'])]
        rows = diagnostics.measure(self.account, nights=iter(nights))
        self.assertEqual((rows['unpicked']['n'], rows['unpicked']['denominator']), (2, 4))
        self.assertEqual((rows['top3_cooldown']['n'], rows['top3_cooldown']['denominator']), (1, 3))

    def test_breakout_day_five_six_and_censored_nomination(self):
        for d, expected in ((5, 0), (6, 1)):
            self.A['close'][:] = 10
            self.A['close'][d] = 12
            row = self.measure()['late_break']
            self.assertEqual((row['n'], row['denominator']), (expected, 1))
        self.picks[self.days[-1]] = ['US.X']
        self.assertEqual(self.measure()['late_break']['denominator'], 1)
        self.picks[self.days[4]] = ['US.X']
        self.assertEqual(self.measure()['late_break']['n'], 0)

    def test_attempt_caps_are_exclusive_and_daily_kinds_are_included(self):
        attempts = self.account['candidate']['attempts']
        for reason in ('daily_long', 'daily_all', 'daily_kind', 'year', 'same_code'):
            attempts.append(dict(code='US.X', day=self.days[2], kind='ie47_close', reason=reason))
        attempts.append(dict(code='US.X', day=self.days[2], kind='short_test', reason='max_open'))
        rows = self.measure()
        self.assertEqual((rows['max_open']['n'], rows['max_open']['denominator']), (1, 6))
        self.assertEqual((rows['daily_limit']['n'], rows['daily_limit']['denominator']), (3, 6))

    def test_sizing_uses_batch_equity_and_exact_ten_percent_boundary(self):
        # risk_budget/(2*requested_risk)=50, initial fraction=10/50=20%.
        rows = self.measure()
        self.assertEqual(rows['small_entry']['n'], 0)
        self.trade['executions'][0]['shares'] = .5
        self.assertEqual(self.measure()['small_entry']['n'], 0)
        self.trade['executions'][0]['shares'] = .25
        self.assertEqual(self.measure()['small_entry']['n'], 1)
        # 1% / (2 * 10%) = 5%, the actual fraction now matches the risk constraint.
        self.assertEqual(self.measure()['double_stop']['n'], 1)
        self.account['risk_track']['long_risks'] = []
        rows = self.measure()
        self.assertIsNone(rows['small_entry']['n'])
        self.assertEqual(rows['small_entry']['denominator'], 1)
        self.assertIsNone(rows['double_stop']['rate'])

    def test_retry_counts_stop_cases_and_signals_with_inclusive_cooldown_end(self):
        attempts = self.account['candidate']['attempts']
        attempts += [dict(code='US.X', day=self.days[d], kind='ie47_close', reason='filled') for d in (3, 10, 11)]
        row = self.measure()['retry_in_cooldown']
        self.assertEqual((row['n'], row['denominator'], row['signals']), (1, 1, 1))
        self.trade['observed'] = self.days[8]
        self.assertEqual(self.measure()['retry_in_cooldown']['denominator'], 0)

    def test_profitable_rotation_uses_all_longs_including_end(self):
        trades = self.account['candidate']['trades']
        trades += [dict(self.trade, why=why, r=r, side=side) for why, r, side in
                   [('rotate', 1, 1), ('rotate', 0, 1), ('rotate', -1, 1), ('end', 1, 1), ('rotate', 1, -1)]]
        row = self.measure()['profitable_rotate']
        self.assertEqual((row['n'], row['denominator']), (1, 5))


class CheckpointLayersTests(unittest.TestCase):
    setUp = TimingLayersTests.setUp

    def test_generated_block_preserves_answers_recomputes_and_remembers_previous(self):
        table = layers.measure(self.A, self.account, self.segments)
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            target = flow/'CHECKPOINT_CN.md'
            answers = '\n'.join(f'{key}：原判断。' for key in overview.NAMES)+'\n'
            target.write_text(answers)
            rounds.checkpoint_layers(flow, table)
            self.assertTrue(target.read_text().startswith(answers))
            self.assertIn('首次基线', target.read_text())
            rounds.checkpoint_layers(flow, table, same_checkpoint=True)
            self.assertIn('首次基线', target.read_text())
            changed = deepcopy(table)
            changed['largest_loss_layer'] = '仓位'
            rounds.checkpoint_layers(flow, changed)
            self.assertIn('相比上一检查点变了', target.read_text())
            content = target.read_text()
            rounds.checkpoint_layers(flow, changed, same_checkpoint=True)
            self.assertEqual(target.read_text(), content)
            rounds.checkpoint_layers(flow, changed)
            self.assertIn('相比上一检查点没变', target.read_text())

    def test_round_report_contains_current_candidate_deltas_and_all_diagnostics(self):
        from studies.martin_luk import rflow_adapter
        from studies.trader_replication.rflow import profile

        table = layers.measure(self.A, self.account, self.segments)
        evidence = {'layers': table, 'rates': diagnostics.measure({'trades': [], 'attempts': []})}
        candidate = deepcopy(evidence)
        candidate['layers']['annual']['2024']['counts']['signal'] += 1
        plan = {'compare': 'v5', 'candidates': {'C1': {}}}
        result = {'candidates': {'C1': {'frozen_cache': {'merge': {'rules': {}}}}}}
        with patch.object(rounds, 'state', return_value={'current_version': 'v5'}), \
             patch.object(profile, 'load', return_value={}), \
             patch.object(profile, 'read', side_effect=[plan, result]), \
             patch.object(rflow_adapter, 'process_evidence', side_effect=[evidence, candidate]):
            report = '\n'.join(rflow_adapter.process_report(Path('/tmp/flow'), 'R999'))
        self.assertIn('现行 v5', report)
        self.assertIn('候选 C1 相对 v5', report)
        self.assertIn('（+1）', report)
        for label in diagnostics.LABELS.values():
            self.assertIn(label, report)

    def test_checkpoint_recomputes_even_when_existing_answers_are_preserved(self):
        from studies.trader_replication import pipeline

        table = layers.measure(self.A, self.account, self.segments)
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            (flow/'profile.json').write_text('{}')
            (flow/'CHECKPOINT_CN.md').write_text('\n'.join(f'{key}：已回答。' for key in overview.NAMES))
            current = dict(lifecycle='CHECKPOINT', current_version='v5', active_round=None,
                           versions=[], components={}, required_decisions=[])
            with patch.object(rounds, 'state', return_value=current), \
                 patch.object(rounds.profile, 'load', return_value={}), \
                 patch.object(pipeline, 'checkpoint', return_value={'stop': False, 'reasons': []}), \
                 patch.object(rounds, 'current_layers', return_value=table) as calculate:
                rounds.checkpoint(flow)
                calculate.assert_called_once()
            text = (flow/'CHECKPOINT_CN.md').read_text()
            self.assertIn('A：已回答。', text)
            self.assertIn('首次基线', text)


if __name__ == '__main__':
    unittest.main()
