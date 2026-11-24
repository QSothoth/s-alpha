"""Post-training uses the pre-reservation book, prior-close features and held-out calendar years."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from studies.trader_replication import onboard, preference as P, pref_train as T


class Conditional(unittest.TestCase):
    def test_gradient_multiple_positives_stages_and_shift(self):
        rng = np.random.default_rng(23)
        base = rng.normal(size=(8, 7))
        base[:, 0] = 1
        groups = np.array([0, 1, 0, 1, 1, 0, 1, 1])
        y = np.array([1, 0, 0, 1, 1, 0, 0, 0], bool)
        ids = np.arange(8)[:, None] % 4
        for interactions, n in ((False, 11), (True, 27)):
            param = rng.normal(size=n)

            def loss(p):
                return P._logistic_eval(base, ids, None, y, p, .7, interactions, group_ids=groups)

            value, grad = loss(param)
            numeric = [(loss(param + delta)[0] - loss(param - delta)[0]) / 2e-6 for delta in np.eye(n) * 1e-6]
            np.testing.assert_allclose(grad, numeric, atol=2e-8)
            param[0] += 1000
            self.assertAlmostEqual(loss(param)[0], value, places=10)

    def test_invalid_groups_and_artifact(self):
        X = np.array([[99.], [0.], [1.], [99.], [2.], [3.]])
        y = np.array([1, 0, 0, 1, 0, 0], bool)
        g = np.repeat([1, 2], 3)
        solver = P.RankLogisticPreference(penalty=1)
        for groups in (None, [1], y):
            with self.assertRaises(ValueError):
                solver.fit(X, y, ['value'], groups=groups, objective='conditional')
        model = solver.fit(X, y, ['value'], groups=g, objective='conditional')
        self.assertEqual(model, solver.fit(X, y, ['value'], groups=g, objective='conditional'))
        self.assertEqual(model['rank_features']['value']['knots'][-1], 3.)
        self.assertEqual(model['fit_stats']['negatives_per_group'], 2.)


class Book(unittest.TestCase):
    def test_resting_and_setup_books_share_unique_long_names(self):
        mask = np.array([[False, False], [True, False]])

        def setups(A, cfg):
            A['v5'].update(long=dict(armed=mask, pivot=mask), ep=dict(armed=~mask, pivot=None),
                           s_short=dict(armed=~mask, pivot=mask))

        orders = [[], [(0, 0, 1), (0, 0, 1), (0, 1, -1)]]
        for st in (SimpleNamespace(setups=setups), SimpleNamespace(book=lambda A, cfg: (orders, None))):
            self.assertEqual(T.groups(st, {}, {}, [1]), {1: [0]})

    def test_real_sample_entry_point_reads_d_minus_one_and_separates_years(self):
        days = np.array(['2023-12-29', '2024-01-02', '2024-12-31', '2025-01-02', '2025-01-03'])
        x = np.arange(15.).reshape(5, 3)
        incumbent = P.UnimodalPreference().fit(np.tile(x, (3, 1)), np.tile([1, 0, 0, 0, 0], 3).astype(bool),
                                               ['x', 'y', 'z'])
        model = SimpleNamespace(book=lambda A, cfg: ([[(0, j, 1) for j in range(3)] for _ in days], None),
                                features=lambda A, columns, cfg: {columns[0]: A['x']}, rs=lambda A: x / 15)
        A = dict(x=x, days=days, codes=np.array(['C', 'A', 'B']), F=SimpleNamespace(), mode='frozen',
                 digest='1234567890abcdef', bounded_upto=T.END)
        loc = [(SimpleNamespace(id='one', entry_date=days[1]), 1, 1, 1, 1),
               (SimpleNamespace(id='two', entry_date=days[3]), 2, 3, 4, 3)]
        with patch.object(T.twin_kit, 'located', return_value=loc), patch.object(T.panels, 'arrays', return_value=A) as load:
            data = T.samples(model, dict(pref_model=incumbent, tiebreak='rs'))
            load.assert_called_once_with('us', upto='2025-12-31', mode='frozen', bounded=True)
        np.testing.assert_array_equal(data.x[:, 0], x[[0, 2]].ravel())
        np.testing.assert_array_equal(data.positive, [False, True, False, False, False, True])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'model.json'
            got = T.fit(data, ['x'], path=path)
            self.assertEqual(json.loads(path.read_text()), got)
            self.assertEqual(onboard._validate_preference_model(got), [])
            self.assertEqual(got['mode'], 'rank_logistic')
            # Replacing a three-byte ASCII ID with one CJK character preserves its UTF-8 length.
            padding = onboard.MAX_PREF_BYTES - 1 - path.stat().st_size
            ticket = ['票' + 'a' * padding]
            ids = [ticket if row == ['one'] else row for row in data.ids]
            with patch.object(data, 'ids', ids):
                T.fit(data, ['x'], path=path)
                accepted = path.read_bytes()
                self.assertEqual(len(accepted), 49_999)
                ticket[0] += 'a'
                with self.assertRaisesRegex(ValueError, '50000 bytes'):
                    T.fit(data, ['x'], path=path)
                self.assertEqual(path.read_bytes(), accepted)
        folds = T.cv(data, ['x'])
        self.assertEqual(set(folds['2024']['conditional']['ranks']), {'one'})
        self.assertEqual(set(folds['2025']['conditional']['ranks']), {'two'})
        self.assertEqual(folds['2024']['train_year'], '2025')
        with self.assertRaises(ValueError):
            T.samples(model, {}, end='2026-01-01')
        with self.assertRaisesRegex(ValueError, 'frozen panel'):
            T.samples(model, {}, load_panel=lambda *args, **kw: dict(A, bounded_upto=None))
