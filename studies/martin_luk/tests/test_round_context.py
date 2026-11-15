import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studies.martin_luk import round_context
from studies.trader_replication.rflow import context


class RoundContextTests(unittest.TestCase):
    def test_report_contains_each_factor_and_candidate(self):
        metric = {'n': 1, 'available': 1, 'median': .5}
        row = {'n': 1, 'stock': {'ext_ema21_adr': metric, 'stages': {'上升': 1}, 'available': 1,
                                 'stable': 1, 'stability_n': 1},
               'peer': {'stages': {'上升': 1}, 'available': 1},
               'market': {'stages': {'下跌': 0}, 'available': 1},
               **{name: metric for name in ('turnover_pct', 'adr_pct', 'stop_adr', 'held',
                                             'gap_today_adr', 'gap_previous_adr', 'relative_volume')},
               **{name: {'yes': 1, 'n': 1} for name in ('stop_touched', 'reentered_10', 'in_snapshot', 'warmed')}}
        summary = {'groups': {f'{year}/{half}/long': {'v4': row}
                              for year in ('2024', '2025') for half in ('year', 'H1', 'H2')},
                   'monthly': {'v4_equity_return': {'2025-01': .1}, 'v4': {'2025-01': {'trades': 1}}},
                   'sample': {'trader': 1, 'v4': 1}}
        diagnosis = {'missing_segments': [{'key': 'US.CRCL:2025-01-01:2025-01-10', 'reason': 'pool'}]}
        profile = {'score': 60., 'annual': {'2024': {'score': 70.}, '2025': {'score': 50.}}}
        decision = {'reference': profile, 'candidate': profile, 'gain': 0., 'min_gain': 2., 'checks': []}
        legs = [{'key': row['key'], 'layer': 'L0', 'reason': 'missing', 'peak_held': False}
                for row in diagnosis['missing_segments']]
        candidate = {'decision': decision, 'record': {'per_leg_diagnostic': legs}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root/'rounds/R005'
            folder.mkdir(parents=True)
            (root/'rounds/R004').mkdir(parents=True)
            (root/'rounds/R004/diagnostic-evidence.json').write_text(json.dumps(diagnosis))
            (root/'stage-profile-selection.json').write_text(json.dumps(summary))
            (root/'profile.json').write_text(json.dumps({'stage': {'distribution': {
                'summary': 'stage-profile-selection.json'}}}))
            plan = {'compare': 'v4', 'candidates': {'E1': {}, 'D1': {}}}
            (folder/'plan.json').write_text(json.dumps(plan))
            (folder/'result.json').write_text(json.dumps({'selected': None, 'g1': {}, 'ablations': {},
                                                        'candidates': {'E1': candidate, 'D1': candidate}}))
            for name in plan['candidates']:
                (folder/f'context-{name}.json').write_text(json.dumps(summary))
            with patch.object(round_context, 'FLOW', root), \
                 patch.object(round_context, 'baseline_summary', return_value=summary), \
                 patch('studies.martin_luk.rflow_adapter.process_report', return_value=[]):
                round_context.main('R005')
            context.validate_report(folder/'REPORT_CN.md', plan)
            text = (folder/'REPORT_CN.md').read_text(encoding='utf-8')
            self.assertIn('US.CRCL', text)
            self.assertIn('日线触及止损价', text)
            self.assertIn('未核验（未达转正门槛）', text)


if __name__ == '__main__':
    unittest.main()
