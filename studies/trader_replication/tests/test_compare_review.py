"""compare.py after the P3B-2a review: a natively two-sided study (Evan Medeiros) gets its short columns from its own
build, and a partial rerun drops the record of a market the system is no longer admitted to."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from studies.trader_replication import compare as C, panels, shorts as SH, system as Y, systems as SY
from studies.trader_replication.tests.wave_b_shared import arrays


def window_panel():
    """A falling liquid market with one stock rallying through Evan's three-day and RSI thresholds."""
    n = 300
    days = np.busday_offset('2023-12-01', np.arange(n)).astype(str)
    returns = np.tile(np.where(np.arange(n) % 2, .009, -.018)[:, None], (1, 3))
    returns[250:258, 0] = .045
    close = 100 * np.cumprod(1 + returns, axis=0)
    opening = np.vstack([close[:1], close[:-1]])
    volume = np.full_like(close, 10_000_000)
    return arrays(dict(days=days, codes=np.array(['US.A', 'US.B', 'US.C']), open=opening,
                       high=np.maximum(opening, close) * 1.02, low=np.minimum(opening, close) * .98,
                       close=close, volume=volume, turnover=volume * close, raw_close=close))


class NativeTwoSided(unittest.TestCase):
    def test_evan_short_columns_come_from_his_own_build(self):
        x = SY.get('evan_medeiros')
        st, cfg = x.study, x.config
        self.assertNotIsInstance(st, SH.LongShort)          # registered with wrap=False: natively two-sided
        self.assertIn('short', cfg)
        A = window_panel()
        entries, rules, mask, pool = st.build(A, cfg)
        self.assertTrue(any(e[2] < 0 for row in entries for e in row), 'the synthetic panel gave no short')
        px, ema = st.px(A), st.ema_inputs(A, pool, rules)
        curve, dates, tr = Y.simulate(px, ema, rules, entries, *panels.WINDOW, audit=True)
        d0 = int(np.searchsorted(A['days'], panels.WINDOW[0]))
        d1 = int(np.searchsorted(A['days'], panels.WINDOW[1], side='right'))
        days = A['days'][d0:d1]
        self.assertTrue(any(t['side'] < 0 and t['why'] != 'end' for t in tr))
        out = C.short_columns(st, A, cfg, tr, days, d0, d1, 2, 1, built=(entries, rules, pool))
        rebuilt = C.short_columns(st, A, cfg, tr, days, d0, d1, 2, 1)
        self.assertEqual(out['short_only']['trades'], rebuilt['short_only']['trades'])
        self.assertEqual(out['status'], 'long_short')
        self.assertEqual(out['short'], SH.side_stats(tr, -1))
        only = out['short_only']
        self.assertIn('placebo', only)
        self.assertEqual(only['trades'], out['short']['trades'])
        self.assertEqual(only['total'], float(curve[-1] - 1))   # the rally only triggered short entries
        se, _, spool = C.native_short_only(A, (entries, rules, pool))
        self.assertTrue(all(e[2] < 0 for row in se for e in row))
        np.testing.assert_array_equal(spool, A['kind_pools']['mrs'])


class PartialRerun(unittest.TestCase):
    def test_a_withdrawn_market_record_goes_and_other_versions_stay(self):
        old = {'_meta': {}, 'dan_zanger': {'markets': {'us': {'run': {}}, 'cn': {'run': {}}}},
               'dan_zanger_r13': {'markets': {'cn': {'run': {}}}}}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / f'compare{C.SUFFIX}.json').write_text(json.dumps(old), encoding='utf-8')
            calls = []
            with mock.patch.object(C, 'OUT', out), \
                    mock.patch.object(C, 'one', side_effect=lambda name, *a, **k: calls.append(name) or {'run': {}}), \
                    mock.patch.object(C, 'render'), mock.patch.object(SY, 'study_origin', return_value=(None, None, None)):
                C.run(['dan_zanger'], ['cn'])
            saved = json.loads((out / f'compare{C.SUFFIX}.json').read_text(encoding='utf-8'))
        self.assertNotIn('cn', saved['dan_zanger']['markets'])     # withdrawn: deleted and written back
        self.assertIn('us', saved['dan_zanger']['markets'])        # untouched market kept
        self.assertIn('cn', saved['dan_zanger_r13']['markets'])    # its own registered version keeps its row
        self.assertEqual(calls, ['dan_zanger_r13'])


if __name__ == '__main__':
    unittest.main()
