"""Check that overlapping held-out windows cannot enter fitting rows."""
import unittest

import numpy as np

from .fit import rows_for, stratify


class FitIsolation(unittest.TestCase):
    def test_strata_preserve_disjoint_training_groups(self):
        phase = np.repeat([0, 1, 2], [11, 10, 7])
        legs = [dict(first=i+1, key=str(i)) for i in range(28)]
        a, b = stratify(legs, phase)
        self.assertEqual((len(a), len(b)), (12, 12))
        self.assertFalse({g['key'] for g in a} & {g['key'] for g in b})
        self.assertEqual([phase[g['first']-1] for g in a], [phase[g['first']-1] for g in b])

    def test_training_day_with_held_out_ticker_purges_its_rows(self):
        index = dict(lookup=np.arange(12).reshape(4, 3))
        context = dict(ci={'US.A': 0, 'US.B': 1, 'US.C': 2})
        train = [dict(code='US.A', first=11, peak=13)]
        held_out = [dict(code='US.B', first=12, peak=13)]
        ids, positive, _ = rows_for(index, range(10, 14), context, train, held_out)
        self.assertEqual(ids.tolist(), [3, 5, 6, 8])
        self.assertEqual(positive.tolist(), [True, False, True, False])


if __name__ == '__main__':
    unittest.main()
