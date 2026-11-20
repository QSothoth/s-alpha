from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from .report import DISPLAY, REQUIRED, paired_stats
from .run import SEEDS, index_prefix


class VerificationTest(unittest.TestCase):
    def test_index_reader_stops_before_the_holdout(self):
        with TemporaryDirectory() as temp:
            source = Path(temp)/'index.csv'
            prefix = (b'time_key,close,high,low\n2022-12-30,1,2,1\n'
                      b'2023-01-03,2,3,1\n2025-12-31,5,6,4\n')
            source.write_bytes(prefix + b'2026-01-02,\xff,\xff,\xff\n')
            _, rows, end = index_prefix(source)
        self.assertEqual(end, len(prefix))
        self.assertEqual(rows, {'2023-01-03': [2., 3., 1.], '2025-12-31': [5., 6., 4.]})

    def test_decision_uses_all_pairs_and_flags_only_new_losing_seeds(self):
        pairs = []
        for seed in SEEDS:
            scores = {k: dict(candidate=3 if seed else 0, reference=1) for k in DISPLAY}
            if seed == 0:
                scores['compound'] = dict(candidate=-2, reference=-1)
            pairs.append(dict(candidate=('C-50', 'L1', seed, 'written'),
                              reference=('K-pre', 'L1', seed, 'written'), metrics=scores))
        result = paired_stats(pairs)
        self.assertTrue(result['advances'])
        self.assertEqual(result['losses'], [0])
        self.assertEqual(result['metrics']['v4']['positive'], 10)
        self.assertAlmostEqual(result['metrics']['v4']['mean'], 19/11)
        self.assertAlmostEqual(result['metrics']['v4']['se'], 3/11)
        pairs[1]['metrics']['compound']['candidate'] = -1
        for pair in pairs:
            pair['metrics'][REQUIRED[-1]]['candidate'] = 1
        result = paired_stats(pairs)
        self.assertFalse(result['advances'])
        self.assertEqual(result['new_losses'], [1])
        self.assertEqual(result['blocked'], [DISPLAY[REQUIRED[-1]][0]])
