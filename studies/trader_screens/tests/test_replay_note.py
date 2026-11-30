import unittest

from studies.trader_screens import board


def result(*rows):
    return {'traders': [dict(id=i, name=n, freeze=f, registered=r) for i, n, f, r in rows]}


class ReplayNote(unittest.TestCase):
    def test_versions_registered_after_their_freeze_day_are_labelled_a_historical_review_replay(self):
        text = board.replay_note([result(('a', 'A', '2026-10-16', '2026-11-21'), ('b', 'B', '2026-10-16', '2026-10-16'),
                                         ('a', 'A', '2026-10-16', '2026-11-21'))])
        self.assertIn('历史复核续跑', text)
        self.assertIn('A 2026-10-16→2026-11-21', text)
        self.assertEqual(text.count('A 2026-10-16'), 1)                  # once a trader
        self.assertNotIn('B ', text)
        self.assertIn('前向观察', text)

    def test_no_note_when_every_freeze_day_is_the_registered_day(self):
        self.assertEqual(board.replay_note([result(('a', 'A', '2026-10-16', ''), ('b', 'B', '2026-10-16', '2026-10-16'))]), '')

    def test_footnote_states_each_systems_own_fill_time(self):
        import inspect
        src = inspect.getsource(board.render)
        self.assertIn('各系统按其声明时点成交', src)
        self.assertNotIn('多头买入和跟踪线离场按收盘价', src)


if __name__ == '__main__':
    unittest.main()
