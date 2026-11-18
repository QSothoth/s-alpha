"""Real, selection-only account agreement. Opt in with BATCH2_MARTIN=1."""
from collections import Counter
import json
import os
from unittest.mock import patch
import unittest

import numpy as np

from studies.martin_luk import r14_stage, rflow_evaluator as evaluator
from studies.martin_luk.flow import js_harness as harness, r034_diagnose as fast_v5
from studies.martin_luk.tests import batch2_independent
from studies.trader_replication.contract.timing import check


def fills(account):
    return sorted((e['time'], t['code'], t['side'], t['entry'], e['action'], e['shares'], e['price'])
                  for t in account['trades'] for e in t['executions'] if e['action'] != 'end')


def timing_summary(audit):
    assert not check(audit.decisions)
    return dict(decisions=len(audit.decisions), path_unknown=len(audit.path_unknown),
                actions=dict(Counter(d.action for d in audit.decisions)),
                proxy=sum(d.proxy == 'preclose' for d in audit.decisions))


@unittest.skipUnless(os.environ.get('BATCH2_MARTIN') == '1', 'runs frozen 2024–25 inputs')
class RealAccountTests(unittest.TestCase):
    def assert_account(self, left, right):
        a, b = fills(left), fills(right)
        self.assertEqual([row[:5] for row in a], [row[:5] for row in b])
        np.testing.assert_allclose([row[5:] for row in a], [row[5:] for row in b], rtol=0, atol=1e-9)
        self.assertEqual(left['curve']['days'], right['curve']['days'])
        x, y = left['curve']['equity'], right['curve']['equity']
        np.testing.assert_allclose(x, y, rtol=0, atol=1e-9)
        return dict(fills=len(a), sessions=len(x), equity_max_error=float(np.max(np.abs(np.array(x)-y))),
                    shares_max_error=max(abs(p[5]-q[5]) for p, q in zip(a, b)),
                    price_max_error=max(abs(p[6]-q[6]) for p, q in zip(a, b)))

    def test_v5_native_and_independent_quarter(self):
        context = harness.load_context()
        A, snapshot, cfg = (context[k] for k in ('A', 'snap', 'cfg'))
        self.assertEqual(snapshot['end'], '2025-12-31')
        quick_rules = fast_v5.configuration(snapshot, cfg, 'v5', 'L2.8')
        book, metadata, quick_rules = fast_v5.native_book(A, snapshot, quick_rules, 'v5')
        fast, _ = evaluator.simulate(A, book, quick_rules, metadata, snapshot['end'])
        formal, track, rules, _, _ = evaluator.replay_native(snapshot, cfg)
        self.assertEqual(quick_rules, rules)
        saved = fast_v5.D.load('v5', 'L2.8')['account']
        self.assert_account(formal, saved)
        print(json.dumps(dict(system='v5', parity=self.assert_account(fast, formal),
                   timing=timing_summary(track['timing']), entries=len(formal['trades']),
                   costs=harness.systems.stock_costs(rules.buy_cost, rules.sell_cost, rules.margin_rate,
                                                      rules.borrow_rate, rules.max_gross))), flush=True)
        flags = r14_stage.acceleration(A, A['_stage_panel'], book)
        print(json.dumps(dict(system='v5-independent', **batch2_independent.compare(A, book, flags, formal))),
              flush=True)

    def test_js1_default_fast_and_formal(self):
        context = harness.load_context()
        theta = harness.config({})
        for level in (0, 1, 2):
            with self.subTest(level=level):
                audit = evaluator.execution_timing()
                fast = harness.J.run(context, theta, level=level)[0]
                formal, _, _, _, _ = evaluator.evaluate_js1(context, theta, level=level, timing_audit=audit)
                parity = self.assert_account(fast, formal)
                row = harness.summary(context, theta, level)
                self.assertEqual(row['account_sha256'], harness.J.Q.digest(fast))

                # Isolate ranking from the market-value sizing change for the report.
                simulate = evaluator.simulate
                def unchanged_sizing(*args, **kwargs):
                    return simulate(*args, **{**kwargs, 'trial_weight': 0.})
                with patch.object(evaluator, 'simulate', unchanged_sizing):
                    ranking = harness.summary(context, theta, level)
                print(json.dumps(dict(system='JS1', level=level, parity=parity, timing=timing_summary(audit),
                         score=row['score'], annual=row['annual'], manifest=row['manifest'],
                         ranking_score=ranking['score'], ranking_annual=ranking['annual'],
                         account_sha256=row['account_sha256'])), flush=True)
