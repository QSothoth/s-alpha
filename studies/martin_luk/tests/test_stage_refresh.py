import hashlib
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studies.martin_luk import stage_profile, stage_refresh
from studies.trader_replication.rflow import context


class StageRefreshTests(unittest.TestCase):
    def test_recorded_account_refreshes_current_version_without_rewriting_history(self):
        fixture = stage_refresh.ROOT/'studies/martin_luk/flow/stage-profile-selection.json'
        summary = json.loads(fixture.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ledger = folder/'trades.csv'
            ledger.write_text('synthetic test ledger', encoding='utf-8')
            self.enterContext(patch.object(stage_profile, 'LEDGER', ledger))
            account = folder/'rounds/R099/work/selection-account-A.json'
            account.parent.mkdir(parents=True)
            account.write_text('{}', encoding='utf-8')
            summary['sources']['account_sha256'] = hashlib.sha256(account.read_bytes()).hexdigest()
            annual = {}
            for year in ('2024', '2025'):
                trades = sum(summary['groups'][f'{year}/year/{side}']['v4']['n']
                             for side in ('long', 'short'))
                months = [ret for month, ret in summary['monthly']['v4_equity_return'].items()
                          if month.startswith(year)]
                annual[year] = {'trades': trades, 'return': math.prod(1+x for x in months)-1}
            old_report = folder/'STAGE_PROFILE_CN.md'
            old_report.write_text('历史画像', encoding='utf-8')
            (folder/'datasets.lock.json').write_text('{}', encoding='utf-8')
            (folder/'rounds/R004').mkdir(parents=True)
            (folder/'rounds/R004/diagnostic-evidence.json').write_text('{}', encoding='utf-8')
            (folder/'profile.json').write_text(json.dumps({'flow_adapter': 'studies.martin_luk.rflow_adapter',
                'regime': {'words': [
                {'text': '原话', 'source': '出处'}]}}), encoding='utf-8')
            components = {'regime': 'market', 'trading': 'R099_A', 'merge': 'R099_A'}
            state = {'current_version': 'v5', 'components': {k: {'version': v} for k, v in components.items()},
                     'versions': [{'version': 'v5', 'name': 'R099_A',
                                   'components': {'regime': 'market', 'trading': 'R099_A'},
                                   'selection_annual': annual}],
                     'rounds': {'R099': {'step': 'RECORDED',
                                         'history': {'selected': 'A', 'status': 'accepted'}}}}
            with patch.object(stage_refresh, 'make_summary', return_value=summary):
                stage_refresh.build(folder, state)
            profile = json.loads((folder/'profile.json').read_text(encoding='utf-8'))
            report = context.validate_profile(folder, profile, state).read_text(encoding='utf-8')
            saved = json.loads((folder/profile['stage']['distribution']['summary']).read_text(encoding='utf-8'))
            self.assertEqual(saved['reference'], context.reference(state))
            self.assertIn('system', saved['groups']['2024/year/long'])
            self.assertNotIn('v4', saved['groups']['2024/year/long'])
            self.assertIn('v5 有', report)
            self.assertIn('R004 中 v4', report)
            self.assertNotIn('v5 的中位延伸两年均高于本人', report)
            self.assertEqual(old_report.read_text(encoding='utf-8'), '历史画像')
            state['components']['trading']['version'] = 'R100_B'
            with self.assertRaisesRegex(ValueError, 'components differ'):
                stage_refresh.recorded_account(folder, state)


if __name__ == '__main__':
    unittest.main()
