"""The JS1 order adapter admits candidates using only prior-close ranking rows."""
import unittest

from studies.martin_luk import rflow_evaluator, wf05_engine
from studies.martin_luk.flow import js1_system as js1
from studies.martin_luk.tests import test_js_integration


class RankingTests(unittest.TestCase):
    def test_formal_evaluator_rejects_legacy_same_close_freshness(self):
        rules = wf05_engine.Rules(fresh_ignition_order=True)
        with self.assertRaisesRegex(ValueError, 'ranking read at close cannot order fills at close'):
            rflow_evaluator.simulate({}, [], rules, {}, '2025-12-31')

    def test_final_close_rank_cannot_change_same_close_truncation(self):
        market, context, theta = test_js_integration.IntegrationTests().fixture(m=3)
        theta.update(breadth=1, retry_boost=1., supply='close')
        day = 1
        features = context['recognition']['2024']
        ranks = features['ranks']['likelihood']
        scores = features['scores']['likelihood']

        def offered():
            gate = js1.Orders(context, market, wf05_engine.Rules(), theta, '2024', 2, None)
            return [e[1] for e in gate.close(day, [], {}, [])]

        scores[0] = [3., 2., 1.]
        self.assertEqual(offered(), [0])
        ranks[day] = [2, 1, 0]
        scores[day] = [1., 2., 3.]
        self.assertEqual(offered(), [0])
        ranks[0] = [2, 1, 0]
        scores[0] = [1., 2., 3.]
        self.assertEqual(offered(), [2])
