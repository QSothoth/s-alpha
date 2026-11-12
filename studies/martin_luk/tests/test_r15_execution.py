"""Exercise the conditional new-position cap using completed feedback."""
import unittest

import numpy as np

from studies.martin_luk import wf05_engine as engine
from studies.martin_luk.tests.test_wf05_joint import entry, fixture, policy


class R15ExecutionTests(unittest.TestCase):
    def test_tailwind_cap_applies_only_at_double_feedback_and_good_market(self):
        a, book = fixture(n=6, columns=6)
        book[0] = [entry(j) for j in range(5)]
        book[4] = [((5,), 5, 1, 100., 99., 'close', None, None, .30)]
        a['close'][3:, :3], a['high'][3:, :3] = 111., 112.
        px = {k: a[k] for k in ('open', 'high', 'low', 'close', 'codes')}
        px['dates'] = a['days']
        rules = policy(max_open=10, max_position=.30, risk=.05, progressive_feedback='B2', tailwind_cap=True)
        def opened(market):
            ema = {'always': np.ones_like(a['close'], dtype=bool), 'market_stage': np.full(len(a['days']), market)}
            _, _, trades = engine.simulate(px, ema, rules, book, a['days'][0], a['days'][-1], audit=True)
            return next(t['executions'][0]['shares'] for t in trades if t['code'] == 'SYN_05')
        self.assertGreater(opened(1), opened(-1) * 1.5)


if __name__ == '__main__':
    unittest.main()
