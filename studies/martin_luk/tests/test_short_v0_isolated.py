import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from studies.martin_luk import short_v0_isolated
from studies.martin_luk.short_v0_isolated import compare
from studies.trader_replication.rflow import rounds


class ReplayReconciliationTest(unittest.TestCase):
    def test_replay_rejects_a_changed_truncated_market_panel(self):
        with tempfile.TemporaryDirectory() as tmp:
            flow = Path(tmp)
            panel = flow/'rounds/R002/inputs/selection-panel'
            panel.mkdir(parents=True)
            days = ['2024-01-02', '2025-12-31']
            for name in ('days', 'codes', 'open', 'high', 'low', 'close'):
                values = days if name == 'days' else ['US.A'] if name == 'codes' else [[1.], [2.]]
                np.save(panel/(name+'.npy'), np.array(values))
            expected = {'selection-panel/'+path.name: rounds.digest(path) for path in panel.iterdir()}
            market = {'panel': str(panel), 'calendar': days}
            with patch.object(short_v0_isolated, 'FLOW', flow):
                short_v0_isolated.check_panel(market, expected)
                np.save(panel/'close.npy', np.array([[9.], [2.]]))
                with self.assertRaisesRegex(ValueError, 'fingerprint'):
                    short_v0_isolated.check_panel(market, expected)
                np.save(panel/'close.npy', np.array([[1.], [2.], [3.]]))
                expected['selection-panel/close.npy'] = rounds.digest(panel/'close.npy')
                with self.assertRaisesRegex(ValueError, 'cutoff'):
                    short_v0_isolated.check_panel(market, expected)

    def test_preparation_guard_blocks_full_period_caches(self):
        code = ('import json,sys; from pathlib import Path; '
                'from studies.martin_luk import short_v0_isolated as s; '
                'from studies.trader_replication.rflow import profile; '
                'print(json.dumps(s.install_guard(profile.load(s.FLOW, selection_only=True),Path(sys.argv[1]))))')
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, '-c', code, tmp], check=True, capture_output=True, text=True,
                                    env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1'))
        blocked = json.loads(result.stdout)
        self.assertEqual(set(blocked), {'IE9_order', 'inside', 'master_book', 'historical_trades'})
        self.assertTrue(all(blocked.values()))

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
