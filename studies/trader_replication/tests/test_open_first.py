"""Gate 1 of skills/trader-replication v5.2 for the short side: a short sold at the 9:30 open (at_open, or a sell-stop
the day opens through) is settled before a short that only trades up to its limit later in the day, one entry a name a
day keeps the earlier phase, and nothing that happens after the open (a later high touching another name's limit) can
take the open short's place under max_new.  Opt-in (short['open_first']): a configuration without it is unchanged."""
import unittest

import numpy as np

from studies.trader_replication import shorts as SH, system as Y

T, N = 6, 5
D = 3                                                   # the day under test


def arrays(highs):
    """Five names, six days: every open, low and close fixed; `highs` is row D's high of each name."""
    o = np.full((T, N), 100.0)
    c = np.full((T, N), 100.0)
    l = np.full((T, N), 99.0)
    h = np.full((T, N), 101.0)
    h[D] = highs
    to20 = np.tile(np.array([5e7, 4e8, 3e8, 2e8, 1e8]), (T, 1))      # name 1 is the most liquid
    adr = np.full((T, N), 4.0)
    codes = np.array([f'US.S{j}' for j in range(N)])
    days = np.array([f'2024-01-{i + 2:02d}' for i in range(T)])
    return dict(days=days, codes=codes, market='us', open=o, high=h, low=l, close=c, to20=to20, adr=adr,
                raw=c, turnover=to20, volume=np.full((T, N), 1e6))


class Base:
    """A long side with no entries and S7's two short paths: ptop (sold at the open) on names 0 and 1, pvwap (a
    limit at 103, above the open) on names 0, 2, 3 and 4."""
    legacy = True
    id = 'x'

    def build(self, A, cfg, trace=None):
        shape = A['close'].shape
        return [[] for _ in range(T)], Y.Rules(), np.zeros(shape, bool), np.ones(shape, bool)

    def short_setups(self, A, sc):
        on = np.zeros((T, N), bool)
        on[D] = True
        top, vwap = on.copy(), on.copy()
        top[:, [2, 3, 4]] = False
        vwap[:, 1] = False
        stop = np.full((T, N), 108.0)
        return ({'ptop': dict(armed=top, at_open=True, stop_line=stop),
                 'pvwap': dict(armed=vwap, level=np.full((T, N), 103.0), stop_line=stop)},
                np.ones((T, N), bool))


def entries_of(highs, opens=None, **short):
    A = arrays(highs)
    if opens is not None:
        A['open'][D] = opens
    sc = {**dict(setups=['pvwap', 'ptop'], max_new=2, max_width_adr=3.0), **short}
    ent = SH.LongShort(Base())._build(A, dict(short=sc))[0]
    return [(e[5], int(e[1])) for e in ent[D]], ent[D]


UNTOUCHED = [101.0] * N                                   # no limit is reached
TOUCHED = [104.0] * N                                     # every pvwap limit (103) trades


class OpenFirst(unittest.TestCase):
    def test_open_shorts_are_not_truncated_by_later_limit_touches(self):
        """The leak of the audit: names 2, 3 and 4 have better priority than name 0's open short; once their
        limits trade, max_new = 2 used to cut the open order away."""
        quiet, _ = entries_of(UNTOUCHED, open_first=True)
        busy, ent = entries_of(TOUCHED, open_first=True)
        self.assertEqual(quiet, [('s_ptop', 1), ('s_ptop', 0)])
        self.assertEqual(busy[:2], [('s_ptop', 1), ('s_ptop', 0)])      # both open shorts, ahead of every limit
        self.assertEqual(len(busy), 2)                                  # max_new still cuts
        self.assertTrue(all(isinstance(e[0], tuple) for e in ent))

    def test_one_entry_a_name_keeps_the_open_order(self):
        """Name 0 has both ptop (open) and pvwap (touched): only the open one stays, the later limit is dropped
        before the max_new cut, so it cannot occupy the second slot of the cut."""
        busy, _ = entries_of(TOUCHED, open_first=True)
        self.assertEqual([k for k, j in busy if j == 0], ['s_ptop'])
        both, _ = entries_of(TOUCHED, open_first=True, max_new=5)
        self.assertEqual(sorted(both), sorted([('s_ptop', 0), ('s_ptop', 1), ('s_pvwap', 2), ('s_pvwap', 3),
                                               ('s_pvwap', 4)]))

    def test_open_fill_order_does_not_depend_on_the_highs(self):
        quiet, _ = entries_of(UNTOUCHED, open_first=True, max_new=5)
        busy, _ = entries_of(TOUCHED, open_first=True, max_new=5)
        self.assertEqual([x for x in quiet if x[0] == 's_ptop'], [x for x in busy if x[0] == 's_ptop'])
        self.assertEqual(busy[:2], quiet[:2])

    def test_the_legacy_behaviour_is_the_default(self):
        """Without open_first the priority is minus the turnover only: the later touches of liquid names take the
        slots (the behaviour the audit found), and nothing is deduplicated."""
        busy, ent = entries_of(TOUCHED, max_new=5)
        self.assertEqual(len(busy), 5)                                  # nothing deduplicated: ptop 0 and pvwap 0 both
        self.assertTrue(all(isinstance(e[0], tuple) and e[0][0] == 1 for e in ent))
        legacy, _ = entries_of(TOUCHED)                                 # max_new = 2
        self.assertNotIn(('s_ptop', 0), legacy)                         # cut by the later touches: the old leak

    def test_the_open_first_group_order_leads_the_engine_sort(self):
        """Open longs, open shorts, intraday longs, intraday shorts."""
        longs = [[(-SH.OPEN_FIRST / 1e5 - 1.0, 0, 1, 1.0, .9, 'a'), (2.0, 1, 1, 1.0, .9, 'b')]]
        shorts = [[(-SH.OPEN_FIRST - 5e8, 2, -1, 1.0, 1.1, 's_c'), (-9e8, 3, -1, 1.0, 1.1, 's_d')]]
        out = SH.combine(longs, shorts, True, open_first=True)[0]
        order = [e[5] for e in sorted(out, key=lambda e: e[0])]
        self.assertEqual(order, ['a', 's_c', 'b', 's_d'])


class LimitAtTheOpen(unittest.TestCase):
    """A resting sell-short limit (103, stop 108) that the day opens at or above."""

    def limit(self, opened, high, **short):
        A = arrays([high] + [101.0] * (N - 1))
        A['open'][D, 0] = opened
        armed = np.zeros((T, N), bool)
        armed[D, 0] = True
        mask = dict(armed=armed, level=np.full((T, N), 103.0))
        sc = dict(short)
        if sc.pop('line', True):
            mask['stop_line'] = np.full((T, N), 108.0)
        return SH.short_entries(A, {'pvwap': mask}, sc)[D], SH.fired(A, mask, sc)[D, 0]

    def test_opening_at_or_above_the_limit_sells_at_the_open(self):
        for opened in (103.0, 104.0):
            first, hit = self.limit(opened, opened, open_first=True)
            later, _ = self.limit(opened, 106.0, open_first=True)
            self.assertEqual(first, later)                              # the later high decides nothing
            (pr, j, side, fill, stop, kind, day_exit, _), = first
            self.assertEqual((j, side, fill, stop, kind, day_exit), (0, -1, opened, 108.0, 's_pvwap', None))
            self.assertLess(pr, -SH.OPEN_FIRST / 2)
            self.assertTrue(hit)
        stopped, _ = self.limit(104.0, 108.0, open_first=True)
        self.assertEqual((stopped[0][3], stopped[0][6]), (104.0, 108.0))        # the stop touched after the fill

    def test_an_open_at_or_above_the_stop_is_not_sold(self):
        for opened in (108.0, 110.0):
            got, hit = self.limit(opened, opened, open_first=True)
            self.assertEqual(got, [])
            self.assertFalse(hit)
        self.assertEqual(self.limit(106.0, 106.5, open_first=True, line=False, stop_w=.02)[0], [])  # stop 105.06

    def test_a_limit_without_a_stop_line_keeps_the_stop_it_rested_with(self):
        (e,), _ = self.limit(104.0, 104.5, open_first=True, line=False, stop_w=.02)
        self.assertEqual(e[3], 104.0)
        self.assertAlmostEqual(e[4], 103 * 1.02, 12)

    def test_the_width_rule_is_measured_from_the_open(self):
        tight = dict(open_first=True, max_width_adr=1.0)                # ADR 4%
        self.assertEqual(len(self.limit(104.0, 104.5, **tight)[0]), 1)  # 108 / 104: 3.8%
        self.assertEqual(self.limit(103.0, 103.5, **tight)[0], [])      # 108 / 103: 4.9%

    def test_without_open_first_nothing_changes(self):
        for opened in (103.0, 104.0, 108.0):
            got, hit = self.limit(opened, 109.0)
            self.assertEqual(got, [])
            self.assertFalse(hit)

    def test_a_touch_from_under_the_limit_is_still_an_intraday_fill(self):
        (e,), _ = self.limit(102.0, 105.0, open_first=True)
        self.assertEqual(e[3], 103.0)
        self.assertGreater(e[0], -SH.OPEN_FIRST / 2)

    def test_the_open_filled_limit_is_ahead_of_later_touches(self):
        opens = [100.0, 100.0, 100.0, 100.0, 104.0]                     # name 4 (the least liquid) opens through
        quiet, _ = entries_of([101.0] * 4 + [104.0], opens, open_first=True, max_new=3)
        busy, ent = entries_of([104.0] * 4 + [106.0], opens, open_first=True, max_new=3)
        self.assertEqual(quiet, busy)
        self.assertEqual(busy, [('s_ptop', 1), ('s_pvwap', 4), ('s_ptop', 0)])      # by turnover inside the batch
        self.assertTrue(all(e[0][0] == 1 for e in ent))                 # all three in the open-short group

    def test_two_fills_at_the_same_open_keep_the_at_open_kind(self):
        opens = [104.0] + [100.0] * 4                                   # name 0: ptop and pvwap both sold at 104
        got, ent = entries_of([105.0] + [101.0] * 4, opens, open_first=True, max_new=5)
        self.assertEqual([k for k, j in got if j == 0], ['s_ptop'])
        self.assertEqual([e[3] for e in ent if e[1] == 0], [104.0])


if __name__ == '__main__':
    unittest.main()
