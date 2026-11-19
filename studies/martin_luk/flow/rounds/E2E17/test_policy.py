import unittest

from .exposure import first_open, proved_on
from .policy import due


class ProbeExitTest(unittest.TestCase):
    def test_only_an_unproved_probe_at_or_under_cost_on_the_registered_day(self):
        for age in (2, 3):
            self.assertTrue(due(age, age, False, 10., 10.))
            self.assertTrue(due(age, age, False, 9.99, 10.))
            self.assertFalse(due(age, age, False, 10.01, 10.))
            self.assertFalse(due(age, age, True, 9.99, 10.))
            self.assertFalse(due(age, age, False, float('nan'), 10.))
            self.assertFalse(due(age+1, age, False, 9.99, 10.))
        self.assertFalse(due(2, None, False, 9.99, 10.))

    def test_confirmation_is_remembered_and_exit_waits_for_the_first_valid_open(self):
        close = [10., 12., 9.]
        self.assertTrue(proved_on(close, [9., 11., 9.], 0, 2, 10., 8.))
        self.assertFalse(proved_on(close, [9., 12., 9.], 0, 2, 10., 8.))
        op = [10., 11., 9., float('nan'), 0., 8.]
        self.assertEqual(first_open(op, 2, 5), 5)
        self.assertIsNone(first_open(op, 2, 4))
