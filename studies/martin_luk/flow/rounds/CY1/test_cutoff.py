from collections import Counter
from datetime import date, timedelta
import unittest

import numpy as np

from .fit_lists import HORIZON, labels
from .replay import select_cell


class TrainingCutoffTest(unittest.TestCase):
    def test_mature_peak_and_censored_exact_entry(self):
        days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(HORIZON + 2)]
        columns = {'US.KEEP': 0, 'US.LATE': 1}
        rows = [dict(side='long', ticker=ticker, entry_date=days[i], window_lo='', id=ticker)
                for i, ticker in enumerate(('KEEP', 'LATE'), 1)]
        close = np.full((len(days), 2), 100.)
        high = close.copy()
        high[11] = 150.

        positives, segments, censored = labels(days, rows, columns, high, close)

        self.assertEqual(positives, {i: {'US.KEEP'} for i in range(1, 7)})
        self.assertEqual([(g['peak_day'], g['known_on']) for g in segments], [(days[11], days[-1])])
        self.assertEqual([g['code'] for g in censored], ['US.LATE'])

    def test_cell_selection_prefers_losing_cell_with_fewer_segment_entries(self):
        grid = {('both', 2, 2): Counter(inside_n=1, outside_pnl=-10.),
                ('both', 1, 2): Counter(inside_n=0, outside_pnl=-2.),
                ('dk2_only', 1, 2): Counter(inside_n=0, outside_pnl=-1.),
                ('preference_only', 1, 2): Counter(inside_n=0, outside_pnl=1.)}
        self.assertEqual(select_cell(grid), ('both', 1, 2))


if __name__ == '__main__':
    unittest.main()
