"""Check the cooldown's session boundaries and stop sequence."""

import unittest

from .cooldown import Cooldown


class TestCooldown(unittest.TestCase):
    def test_losing_stops_start_cooldown_on_the_next_session(self):
        def trade(code, day, reason='stop'):
            return dict(code=code, exit=day, why=reason, pnl=-1.)

        trades = [
            trade('A', 0), trade('B', 0),
            trade('C', 0), trade('C', 5, 'weak_close'), trade('C', 18),
            trade('A', 19, 'gap_stop'), trade('B', 20),
            trade('A', 31), trade('A', 32),
        ]
        sessions = {d: d for d in range(45)}
        gate = Cooldown()
        for day in range(45):
            events = gate.start(day, trades, sessions)
            self.assertEqual(events, ['A'] if day in (20, 33) else [])
            self.assertEqual(set(gate.until), {'A'} if 20 <= day <= 29 or 33 <= day <= 42 else set())
