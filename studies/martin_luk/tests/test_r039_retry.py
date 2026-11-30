"""R039 checks observable EMA protection and causal retry memory."""
from dataclasses import replace
import unittest

import numpy as np

from studies.martin_luk import wf05_engine as engine
from studies.martin_luk.flow.r039_ladder import RetryList, KIND


class R039Tests(unittest.TestCase):
    def test_armed_ema_stop_protects_an_unconfirmed_probe(self):
        days = np.array(['2024-01-02', '2024-01-03', '2024-01-04'])
        close = np.array([[100.], [99.5], [100.]])
        px = dict(dates=days, codes=np.array(['US.TEST']), close=close,
            open=np.array([[100.], [100.], [100.]]), high=close + 1,
            low=np.array([[99.], [97.5], [99.]]))
        book = [[((0,), 0, 1, 100., 95., 'initial')], [], []]
        rules = engine.Rules(trail='e9', arm_trail_on_entry=True, stop_ema_only=True,
            stop_ema_buffer=.01, probe_hard_mult=1, trims=(), probe_ema_priority=True)
        _, _, trades = engine.simulate(px, {'e9': np.full((3, 1), 99.)}, rules, book, days[0], days[-1], audit=True)
        self.assertEqual((trades[0]['exit'], trades[0]['why']), ('2024-01-03', 'stop'))
        self.assertAlmostEqual(trades[0]['executions'][-1]['price'], 98.01)
        _, _, old = engine.simulate(px, {'e9': np.full((3, 1), 99.)},
            replace(rules, probe_ema_priority=False), book, days[0], days[-1], audit=True)
        self.assertEqual(old[0]['why'], 'end')

    def test_retry_memory_expires_and_cannot_resurrect_after_trend_break(self):
        days = np.array([f'2024-01-{d:02}' for d in range(2, 8)])
        A = dict(days=days, codes=np.array(['US.TEST']), close=np.full((6, 1), 100.),
            high=np.full((6, 1), 99.), low=np.full((6, 1), 98.), adr=np.full((6, 1), 5.),
            e9=np.full((6, 1), 99.), e21=np.full((6, 1), 98.), e8_scale=np.ones(6))
        rules = engine.Rules()
        prior = dict(code='US.TEST', side=1, kind='initial', entry=days[0], exit=days[1], why='stop')
        gate = RetryList(A, rules, retention=2)
        self.assertEqual(gate(1, [], {}, [prior]), [])
        self.assertEqual(gate(2, [], {}, [prior])[0][5], KIND)
        self.assertEqual(gate(4, [], {}, [prior]), [])
        gate = RetryList(A, rules, retention=20)
        A['e9'][2, 0] = 97.
        self.assertEqual(gate(2, [], {}, [prior]), [])
        self.assertEqual(gate(3, [], {}, [prior]), [])
        newer = dict(prior, entry=days[3], exit=days[4])
        self.assertEqual(gate(5, [], {}, [prior, newer])[0][5], KIND)


if __name__ == '__main__':
    unittest.main()
