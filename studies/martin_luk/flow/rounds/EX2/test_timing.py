import unittest

import numpy as np

from studies.martin_luk.flow import js1_system as js
from studies.trader_replication import system
from studies.trader_replication.tests.test_system import px

from .orders import RetryOrders, keep_shorts


class RetryTiming(unittest.TestCase):
    def replay(self, count=28, opening_bar=None, why='close_stop', cooldown=1, trend=False):
        bars = [(10., 10.4, 9.6, 10.)] * 24 + [
            (10.5, 12., 10., 11.),
            (11., 12.5, 10.6, 12.25),
            (11.5, 14., 11., 13.),
            (13., 14., 12., 13.),
        ]
        if opening_bar:
            bars[26] = opening_bar
        panel = px(bars[:count])
        days = list(map(str, panel['dates']))
        shape = (count, 1)
        A = dict(panel, days=days, e9=np.full(shape, 10.), e21=np.full(shape, 9.),
                 adr=np.full(shape, 8.), e8_scale=np.ones(count))
        a = np.zeros(shape)
        context = dict(days=days, di={day: i for i, day in enumerate(days)},
                       recognition={'2024': dict(basic=a, scores={'likelihood': a},
                                                ranks={'likelihood': a})},
                       native=[{} for _ in days], highs={10: np.full(shape, 20.)})
        t = dict(js.DEFAULT, EP=False, cooldown=cooldown, retry_trend=trend)
        A['e9'][24:26] = 12.5
        A['e21'][24:26] = 12.6
        gate = js.Orders(context, A, system.Rules(), t, '2024', 0, None, targets={23: [0], 24: [0]})
        retry = RetryOrders(gate, None)
        trades = [dict(code=gate.codes[0], side=1, entry=days[23], exit=days[24], kind='js1_close', why=why)]
        output = {}
        for d in range(24, count):
            output[d] = retry.morning(d, [], {}, trades)
            gate.update(trades, d, False)
            retry.close(d, [], {}, trades)
        return output, retry

    def test_completed_bar_and_next_open(self):
        self.assertFalse(any(self.replay(count=26)[0].values()))
        self.assertEqual(self.replay(count=26)[1].signals, self.replay(count=27)[1].signals[:1])
        output, retry = self.replay(count=27)
        fill, = output[26]
        self.assertEqual(fill[3:7], (11.5, 10., 'daily_signal_open_retry', None))
        self.assertEqual(self.replay()[0][26], output[26])
        self.assertEqual(self.replay(opening_bar=(11.5, 55., 9., 54.))[0][26][0][:6], fill[:6])
        self.assertEqual(self.replay(opening_bar=(11.5, 55., 9., 54.))[0][26][0][6], 10.)
        self.assertEqual(retry.opening.trace[0]['signal'], retry.gate.days[25])

    def test_cooldown_and_prior_ema(self):
        self.assertEqual(self.replay(cooldown=2)[0][26], [])
        self.assertEqual(self.replay(trend=True)[0][26], [])
        self.assertEqual(self.replay(why='margin')[0][26], [])

    def test_old_orders_cannot_reopen_on_exit_day(self):
        _, retry = self.replay(count=25)
        long = ((0, (0,)), 0, 1, 11., 10., 'js1_pending', None)
        old = dict(code=retry.gate.codes[0], side=1, entry=retry.gate.days[23], exit=retry.gate.days[24],
                   kind='js1_close', why='close_stop')
        self.assertEqual(retry.close(24, [long], {}, [old]), [])
        self.assertEqual(retry.opening.queued, [])

    def test_chain_count_survives_expiry_while_retry_is_still_open(self):
        _, retry = self.replay(count=25)
        gate = retry.gate
        gate.t['retry_days'] = 2
        gate.chains[0] = 2
        retry.retire_old_watch(27, {0: object()}, True)
        self.assertEqual(gate.chains[0], 2)

    def test_close_short_reaches_account_unchanged(self):
        short = ((1, 0), 0, -1, 11., 12., 's_r036_close', None)
        close = keep_shorts(lambda d, orders, *args: [])
        self.assertEqual(close(24, [short], {}, []), [short])


if __name__ == '__main__':
    unittest.main()
