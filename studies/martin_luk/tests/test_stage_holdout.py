import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studies.martin_luk import stage_holdout, stage_profile
from studies.trader_replication.rflow import rounds


class HoldoutContextTests(unittest.TestCase):
    def test_holdout_cannot_start_before_preregistration(self):
        with patch.object(rounds, 'state', return_value={'rounds': {'R005': {'step': 'REVIEWED'}}}):
            with self.assertRaisesRegex(ValueError, 'preregistration'):
                stage_holdout.run()

    def test_etf_reader_ignores_rows_beyond_holdout_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'etf.csv'
            path.write_text('time_key,open,high,low,close,volume,turnover\n'
                            '2026-10-16,10,11,9,10,100,1000\n'
                            '2026-10-19,999,999,999,999,999,999\n')
            values = stage_holdout.daily_csv(path, ['2026-10-16', '2026-10-19'])
            self.assertEqual(values['c'][0], 10.)
            self.assertNotEqual(values['c'][1], values['c'][1])

    def test_missing_optional_etf_is_reported_and_does_not_block_daily_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flow, daily, bench, etf = root/'flow', root/'daily/us', root/'benchmark', root/'etf'
            flow.mkdir()
            daily.mkdir(parents=True)
            bench.mkdir()
            def manifest(folder, names):
                lines = []
                for name in names:
                    path = folder/name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('daily')
                    lines.append(stage_profile.sha(path)+'  '+name+'\n')
                path = folder/'CHECKSUMS.sha256'
                path.write_text(''.join(lines))
                return stage_profile.sha(path)
            items = [
                {'name': 'trader-data-v1', 'checksums_sha256': manifest(daily.parent,
                    ('us/bars_raw.csv.gz', 'us/actions.csv.gz', 'us/universe.json'))},
                {'name': 'martin-luk-benchmarks-v1', 'checksums_sha256': manifest(bench,
                    ('US.QQQ.csv', 'US.IWM.csv'))},
                {'name': 'martin-luk-etf-v1', 'checksums_sha256': 'unavailable'},
            ]
            (flow/'datasets.lock.json').write_text(json.dumps({'items': items}))
            with patch.multiple(stage_profile, FLOW=flow, DAILY=daily, BENCH=bench, ETF=etf):
                self.assertFalse(stage_profile.verify_inputs())
                etf.mkdir()
                with self.assertRaises(OSError):
                    stage_profile.verify_inputs()
        if not os.environ.get('RFLOW_SELECTION_ONLY'):
            fixture = holdout_fixture()
            fixture['sources']['etf_manifest_sha256'] = None
            self.assertIn('补充 ETF 日线未取得', stage_holdout.render(fixture))


def holdout_fixture():
    path = Path(stage_holdout.__file__).parent/'flow/stage-profile-holdout.json'
    return json.loads(path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
