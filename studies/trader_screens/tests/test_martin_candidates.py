"""Stock-only board regression: US scan no longer attaches option-volume martin_candidates, while board.render
remains backward compatible when rendering historical cached JSONs that contain the legacy field."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from studies.trader_screens import board, focus, scan


class StockOnlyCandidateTests(unittest.TestCase):
    def test_scan_omits_legacy_option_volume_martin_candidates(self):
        from studies import trader_data
        from studies.trader_replication import runner, systems
        from studies.trader_replication.tests.test_runner import panel, system

        p = panel()
        p.update(volume=np.full(p['close'].shape, 1e6), turnover=np.full(p['close'].shape, 1e8),
                 raw_close=p['close'].copy(), digest='synthetic')
        selected = system(p, str(p['days'][-1]))
        records = runner.run(selected, 'us')
        ds = SimpleNamespace(id='synthetic', panel=lambda: p, names=lambda: {})
        with patch.object(trader_data, 'dataset', return_value=ds), \
                patch.object(systems, 'board', return_value=[selected]), \
                patch.object(runner, 'run', return_value=records), \
                patch.object(scan.data, 'industries', return_value={}):
            r = scan.run('us', 'frozen')
        self.assertNotIn('martin_candidates', r)
        self.assertEqual(r['traders'][0]['buys'], records['buys'])
        self.assertEqual(r['traders'][0]['holdings'], records['holdings'])

    def test_board_render_remains_compatible_with_historical_cached_candidates(self):
        from studies.trader_screens.tests.test_review_fixes import result, trader

        r = result([trader('Martin Luk')])
        original = json.dumps(r['traders'], sort_keys=True)
        original_groups = focus.stock_groups(r)
        pool = dict(label='研究观察版、未验证', asof=r['last_day'], count=12, status='partial',
                    note='历史归档字段测试。', candidates=[
            dict(code=f'SYN_{j}', name=f'Company {j}', industry='半导体', label='研究观察版、未验证', rank=j + 1,
                 reference=j < 5, reason='历史记录', ranking_reason='内包日次日；靠近9日线')
            for j in range(12)])
        r['martin_candidates'] = pool
        rendered = board.render(r)
        self.assertIn('共 12 只', rendered)
        self.assertEqual(rendered.count('排名参考'), 5)
        self.assertIn('Company 0（SYN_0；半导体）', rendered)
        self.assertNotIn('Company 5', rendered)
        self.assertEqual(focus.stock_groups(r), original_groups)
        self.assertEqual(json.dumps(r['traders'], sort_keys=True), original)
        self.assertEqual(rendered.count('<details>'), rendered.count('</details>'))


if __name__ == '__main__':
    unittest.main()
