from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studies.martin_luk import stage_holdout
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


if __name__ == '__main__':
    unittest.main()
