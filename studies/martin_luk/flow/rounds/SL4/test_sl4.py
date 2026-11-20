"""Exercise the shared-cache selection boundary without market data."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from . import cache


class SelectionTests(unittest.TestCase):
    def test_cache_rejects_late_index_before_opening_arrays(self):
        with TemporaryDirectory() as staging:
            folder = Path(staging)
            cache.write_json(folder / 'index.json',
                             dict(days=[cache.WARMUP, '2026-01-02'], codes=[],
                                  warmup_from=cache.WARMUP))
            with (patch.object(cache.np, 'load', side_effect=AssertionError('array opened')),
                  self.assertRaisesRegex(AssertionError, 'calendar extends beyond selection period')):
                cache.describe(folder)

    def test_cache_rejects_late_manifest_before_opening_index(self):
        with TemporaryDirectory() as staging:
            folder = Path(staging)
            cache.write_json(folder / 'MANIFEST.json', dict(max_date='2026-01-02'))
            with (patch.object(cache, 'describe', side_effect=AssertionError('index opened')),
                  self.assertRaisesRegex(AssertionError, 'manifest extends beyond selection period')):
                cache.validate(folder)
