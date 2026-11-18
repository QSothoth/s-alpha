from types import SimpleNamespace
import unittest

import numpy as np

from studies.martin_luk.flow import js1_system
from studies.martin_luk.flow.rounds.DN1.run import long_order


class TimingTest(unittest.TestCase):
    def test_wider_cap_uses_unchanged_close_and_two_day_stop(self):
        order = ((0, (3, 1, 'US.X')), 0, 1, None, None, 'js1_close')
        A = {k: np.array(v, dtype=float)[:, None] for k, v in
             dict(close=[98, 100, 1000], low=[91, 96, 0.1], adr=[6, 1, 99]).items()}
        prefix = {k: v[:2] for k, v in A.items()}
        self.assertIsNone(long_order(prefix, 1, order, 'ema', 1))
        widened = long_order(prefix, 1, order, 'ema', 1, structure_adr_mult=2)
        self.assertEqual(widened[3:5], (100., 91.))
        self.assertEqual(widened, long_order(A, 1, order, 'ema', 1, structure_adr_mult=2))
        prefix['low'][1, 0] = 87
        self.assertIsNone(long_order(prefix, 1, order, 'ema', 1, structure_adr_mult=2))

    def test_pending_depth_changes_only_prior_score_shortlist(self):
        from .orders import Orders, POLICIES

        n, m, d = 24, 23, 21
        close = np.full((n, m), 101.)
        a = dict(close=close, open=close.copy(), high=close+1, low=close-3, adr=np.full_like(close, 6.),
                 e8_scale=np.ones(n), codes=[f'US.{j:02}' for j in range(m)])
        a['close'][d], a['high'][d], a['open'][d] = 104, 105, 101
        score = np.repeat(np.arange(m, 0, -1, dtype=float)[None, :], n, axis=0)
        score[d:] = -score[d:]
        base = dict(days=[str(i) for i in range(n)], native=[{} for _ in range(n)],
                    shorts={0: [[] for _ in range(n)]}, highs={10: close+9},
                    recognition={'2024': dict(scores={'likelihood': score},
                    ranks={'likelihood': np.zeros_like(score)}, basic=np.ones_like(close, dtype=bool))})
        t = {**js1_system.DEFAULT, 'V': False, 'E': False, 'H': False, 'I': False, 'EP': False, 'N': False}
        config = SimpleNamespace(risk=.005)

        def supply(arm, end):
            x = {**base, 'days': base['days'][:end], 'native': base['native'][:end]}
            panel = {k: v[:end] if isinstance(v, np.ndarray) else v for k, v in a.items()}
            gate = js1_system.Orders(x, panel, config, t.copy(), '2024', 2, None)
            adapter = Orders(gate, {}, np.full_like(close, 15, dtype=np.uint8), True, False, policy=POLICIES[arm])
            adapter.morning(d, [], {}, [])
            return {i: [e[1] for e in adapter.close(d, [], {}, []) if e[0][1][0] == i] for i in range(2)}

        control = supply('DK4-0', n)
        widened = supply('DK4-b', n)
        self.assertEqual(control[0], list(range(10)))
        self.assertEqual(widened[0], list(range(20)))
        self.assertEqual(widened[1], control[1])
        self.assertEqual(widened, supply('DK4-b', d+1))
        # Neither current-day close nor a gap beyond the unchanged opening cap can backfill a pending order.
        a['close'][d, 10] = 110
        a['open'][d, 10] = 109
        a['high'][d, 10] = 111
        self.assertNotIn(10, supply('DK4-b', d+1)[0])


if __name__ == '__main__':
    unittest.main()
