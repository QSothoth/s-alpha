import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from studies.martin_luk.short_v0_isolated import compare, selection_rows


class ReplayReconciliationTest(unittest.TestCase):
    def test_preparation_guard_blocks_full_period_caches(self):
        code = ('import json,sys; from pathlib import Path; '
                'from studies.martin_luk import short_v0_isolated as s; '
                'from studies.trader_replication.rflow import profile; '
                'print(json.dumps(s.install_guard(profile.load(s.FLOW),Path(sys.argv[1]))))')
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, '-c', code, tmp], check=True, capture_output=True, text=True,
                                    env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1'))
        blocked = json.loads(result.stdout)
        self.assertEqual(set(blocked), {'IE9_order', 'inside', 'master_book', 'historical_trades'})
        self.assertTrue(all(blocked.values()))

    def test_selection_rows_stop_before_future_records(self):
        rows = [{'day': '2025-12-31', 'price': 1}, {'day': '2026-01-02', 'price': 2}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'rows.json'
            path.write_text(json.dumps(rows, indent=1), encoding='utf-8')
            self.assertEqual(selection_rows(path, 'day'), rows[:1])

    def test_identity_prices_and_pnl_are_compared_per_trade(self):
        trade = {'entry': '2024-01-02', 'exit': '2024-01-03', 'code': 'US.A', 'side': -1,
                 'kind': 's_Z15', 'fill': 10., 'pnl': .01,
                 'executions': [{'time': '2024-01-02', 'action': 'entry', 'price': 10.},
                                {'time': '2024-01-03', 'action': 'stop', 'price': 11.}]}
        nearby = dict(trade, pnl=.0100005, fill=10.000005,
                      executions=[dict(trade['executions'][0], price=10.000005), trade['executions'][1]])
        self.assertTrue(compare([nearby], [trade])['pnl_equal'])
        self.assertFalse(compare([dict(nearby, pnl=.010002)], [trade])['pnl_equal'])
        self.assertFalse(compare([dict(nearby, side=1)], [trade])['identity_equal'])
        self.assertFalse(compare([dict(nearby, executions=[nearby['executions'][0],
                                                          dict(nearby['executions'][1], price=11.01)])],
                                 [trade])['identity_equal'])
        self.assertFalse(compare([nearby, nearby], [trade])['identity_equal'])
