"""R023 descriptive profile extensions survive the selection-only loader."""
from pathlib import Path
import unittest

from studies.trader_replication.rflow import profile


class SameNameProfileTests(unittest.TestCase):
    def test_extensions_preserve_scoring_and_source_boundaries(self):
        folder = Path('studies/martin_luk/flow')
        raw = profile.read(folder / 'profile.json')
        loaded = profile.load(folder, selection_only=True)
        for key in ('same_name_style', 'substitutes', 'user'):
            self.assertEqual(loaded[key], raw[key])
        self.assertEqual(len(loaded['same_name_style']['rules']), 5)
        for rule in loaded['same_name_style']['rules']:
            self.assertTrue(rule.get('quote_lines') or rule.get('status') == '证据不足')
        self.assertNotIn('2026', loaded['behaviour_card'])
