"""Check the completed-day boundaries and one-time extension sale."""

from types import SimpleNamespace
from unittest import TestCase

import numpy as np

from .execution import Policy, replay_functions
from .signals import EXTENSION_EXIT, EXTENSION_TRIM, Drawdown, price_signals


class SignalTests(TestCase):
    def test_volume_requires_a_strict_high_and_complete_history(self):
        turnover = np.ones((51, 2))
        turnover[49:] = 2
        turnover[0, 1] = np.nan
        close = np.ones((51, 2))*10
        panel = dict(turnover=turnover, close=close, e21=close-3, e9=close-2.9)
        volume, extension = price_signals(panel, np.ones_like(close), 0)
        self.assertEqual(np.argwhere(volume).tolist(), [[49, 0]])
        self.assertFalse(extension.any())

    def test_drawdown_uses_current_close_and_prior_trailing_return(self):
        indicator = Drawdown(['2024-01-02', '2024-04-02', '2024-04-03', '2024-04-04'])
        self.assertFalse(indicator.close([1.])[0])
        self.assertFalse(indicator.close([1., 1.5])[0])
        active, drawdown, trailing = indicator.close([1., 1.5, .85*1.5])
        self.assertTrue(active)
        self.assertAlmostEqual(drawdown, .15)
        self.assertEqual(trailing, .5)
        self.assertFalse(indicator.close([1., 1.5, .85*1.5, 1.1])[0])

    def test_extension_switches_line_only_after_the_sale(self):
        flags = (np.ones((1, 1), dtype=bool),)*2
        position = SimpleNamespace(j=0, daily_exit_ema21=True, executions=[])
        policy = Policy('T-E', {}, flags)
        self.assertIsNone(policy.sale(position, 0, 1.99))
        self.assertEqual(policy.sale(position, 0, 2.), (EXTENSION_TRIM, 1/3))
        self.assertEqual(policy.line(position, 10., 9.), (9., 'ema21'))
        position.executions.append(dict(action=EXTENSION_TRIM))
        self.assertIsNone(policy.sale(position, 0, 3.))
        self.assertEqual(policy.line(position, 10., 9.), (10., EXTENSION_EXIT))

    def test_replay_applies_round_local_source_hooks(self):
        control, candidate = replay_functions()
        self.assertNotIn('top_exit', control[0].__code__.co_varnames)
        self.assertIn('top_exit', candidate[0].__code__.co_varnames)
