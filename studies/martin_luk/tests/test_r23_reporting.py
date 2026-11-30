"""Report cash-flow reconciliation is outside the strategy timing sandbox."""
from dataclasses import asdict
import unittest

import numpy as np

from studies.martin_luk import rflow_evaluator as E
from studies.martin_luk.flow.r023_report import attribution
from studies.martin_luk.tests.test_wf05_joint import entry, fixture, policy


class ReportingTests(unittest.TestCase):
    def test_attribution_reconciles_marks_without_end_sale_fee(self):
        a, book = fixture(n=12, columns=1)
        a.update(e9=np.zeros_like(a['close']), e21=np.zeros_like(a['close']),
                 e8_scale=np.ones(len(a['days'])))
        book[2] = [entry(0)]
        a['close'][3:, 0] = 102.
        rec, _ = E.simulate(a, book, policy(), {}, str(a['days'][-1]))
        rec['curve']['days'].insert(0, '2024-12-31')
        rec['curve']['equity'].insert(0, 1.)
        result = attribution(a, rec, asdict(policy()),
            [dict(code=str(a['codes'][0]), first=2, peak=len(a['days'])-1)])
        row = result['2025']
        self.assertAlmostEqual(row['inside_return'], rec['curve']['equity'][-1]-1)
        self.assertAlmostEqual(row['outside_return'], 0.)
        self.assertAlmostEqual(row['financing_residual'], 0.)
