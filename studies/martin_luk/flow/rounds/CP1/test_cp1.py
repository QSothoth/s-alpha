"""Check the fixed cohort boundaries and selection-only input handling."""

from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch

from .run import BUCKETS, PERIOD, bucket, check_period, vr


class SelectionTests(unittest.TestCase):
    def test_ledger_guard_covers_embedded_execution_dates(self):
        trade = dict(entry=PERIOD[0], exit=PERIOD[-1], signal_day=PERIOD[0],
                     executions=[dict(time=PERIOD[-1])])
        ledger = dict(curve=dict(days=list(PERIOD)), trades=[trade])
        check_period(ledger)
        for field in ('time', 'signal_day', 'proof_day'):
            with self.subTest(field=field):
                trade['executions'][0] = dict(time=PERIOD[-1])
                trade['executions'][0][field] = '2026-01-02'
                with self.assertRaisesRegex(ValueError, 'outside the frozen selection period'):
                    check_period(ledger)

    def test_benchmark_prefix_stops_without_any_read_ahead(self):
        prefix = b'time_key,open,close,high,low\n2025-12-31,10,10,11,9\n'

        class SelectionFile(BytesIO):
            def read(self, count=-1):
                if count < 0 or self.tell()+count > len(prefix):
                    raise AssertionError('read beyond the selection prefix')
                return super().read(count)

            def readline(self, count=-1):
                if self.tell() >= len(prefix):
                    raise AssertionError('read beyond the selection prefix')
                return super().readline(count)

        path = Path('cp1-prefix-fixture.csv')
        source = SelectionFile(prefix + b'2026-01-02,12,12,13,11\n')
        with patch.object(Path, 'open', return_value=source) as opened:
            fields, rows, end = vr.index_prefix.__wrapped__(path)
        opened.assert_called_once_with('rb', buffering=0)
        self.assertEqual(fields, ('close', 'high', 'low'))
        self.assertEqual(rows, {PERIOD[-1]: [10., 11., 9.]})
        self.assertEqual(end, len(prefix))

    def test_buckets_have_fixed_inclusive_lower_boundaries(self):
        self.assertEqual(tuple(map(bucket, (.09999, .1, .29999, .3))), (BUCKETS[0], BUCKETS[1], BUCKETS[1], BUCKETS[2]))
