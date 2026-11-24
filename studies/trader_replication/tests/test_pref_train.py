"""Post-training uses the pre-reservation book, prior-close features and held-out calendar years."""
import gzip
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from studies import trader_data as TD
from studies.trader_replication import invariants, ledger, onboard, preference as P, pref_train as T, study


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
    def test_resting_book_has_unique_long_names(self):
        orders = [[], [(0, 0, 1), (0, 0, 1), (0, 1, -1)]]
        st = SimpleNamespace(book=lambda A, cfg: (orders, None))
        self.assertEqual(T.groups(st, {}, {}, [1]), {1: [0]})

    def test_setup_book_matches_overnight_eligibility_before_the_order_cap(self):
        st = study.SetupStudy()
        A = invariants.array_view(invariants.board_panel(), 'us')
        d = len(A['days']) - 1
        cfg = dict(setups=['brk_c'], entry='causal_stop', priority='turnover', orders=1,
                   pool=dict(turnover=1e6, adr=0., above50=False), brk_c=dict(near=1., tight=100.))
        orders, _ = st.next_orders(A, cfg)
        self.assertEqual(len(orders), 1)
        full, _ = st.next_orders(A, dict(cfg, orders=None))
        self.assertGreater(len(full), 1)
        candidates = T.groups(st, cfg, A, [d])[d]
        self.assertEqual({A['codes'][j] for j in candidates}, {o['code'] for o in full})

        strong = dict(cfg, strength_by_kind={'brk_c': ['rs80']})
        eligible, _ = st.next_orders(A, dict(strong, orders=None))
        self.assertLess(len(eligible), len(full))
        self.assertEqual({A['codes'][j] for j in T.groups(st, strong, A, [d])[d]}, {o['code'] for o in eligible})

        closed = dict(cfg, filter='idx1')
        self.assertFalse(st.market_ok(A, closed)[d])
        close_entry = dict(cfg, entry_by_kind={'brk_c': 'close_causal'})
        st.setups(A, close_entry)
        self.assertTrue(A['v5']['brk_c']['armed'][d].any())
        self.assertIsNotNone(A['v5']['brk_c']['pivot'])
        for excluded in (closed, close_entry):
            with self.subTest(excluded=excluded):
                self.assertEqual(st.next_orders(A, excluded)[0], [])
                self.assertEqual(T.groups(st, excluded, A, [d]), {d: []})

    def test_iso_week_cutoff_loads_the_same_frozen_panel_and_samples(self):
        cutoff = '2025-12-29'
        with tempfile.TemporaryDirectory() as tmp, patch.object(TD, 'ROOT', Path(tmp)), \
                patch.object(TD.benchmarks, 'BENCHMARKS', Path(tmp) / 'absent'):
            folder = Path(tmp) / 'data' / TD.tag() / 'us'
            folder.mkdir(parents=True)
            codes = ['US.A', 'US.B']
            (folder / 'universe.json').write_text(json.dumps({'stocks': [{'code': c} for c in codes]}))
            bars = ['code,date,open,high,low,close,volume,turnover']
            for code in codes:
                for day in ('2025-12-26', cutoff):
                    bars.append(f'{code},{day},10,11,9,10,100,1000')
                bars.append(f'{code},2026-01-02,invalid,invalid,invalid,invalid,invalid,invalid')
            (folder / 'bars_raw.csv.gz').write_bytes(gzip.compress(('\n'.join(bars) + '\n').encode()))
            (folder / 'actions.csv.gz').write_bytes(gzip.compress(b'code,ex_date,factor_a,factor_b\n'
                                                                  b'US.A,2026-01-02,invalid,invalid\n'))
            t = ledger.Trade('one', 'A', 'long', cutoff, cutoff, cutoff, 'exact', '', '', None, '', None, '', '')
            loaded = []

            def book(A, cfg):
                loaded.append(A)
                return [[(0, 0, 1), (0, 1, 1)]] * len(A['days']), None

            st = SimpleNamespace(trades=lambda: [t], book=book, feature=lambda A, name: A['close'],
                                 rs=lambda A: A['close'])
            cfg = dict(pref_model={'columns': ['close']})
            regular = T.samples(st, cfg, start='2025-12-26', end=cutoff)
            week = T.samples(st, cfg, start='2025-W52-5', end='2026-W01-1')
            for key in ('days', 'codes', 'open', 'high', 'low', 'close', 'volume', 'turnover', 'raw', 'digest'):
                np.testing.assert_equal(loaded[0][key], loaded[1][key])
            self.assertEqual(loaded[1]['days'].tolist(), ['2025-12-26', cutoff])
            for field in vars(regular):
                np.testing.assert_equal(getattr(week, field), getattr(regular, field))
            self.assertEqual((week.start, week.last, week.end), ('2025-12-26', cutoff, cutoff))
            self.assertEqual(week.ids, [['one'], []])
            self.assertEqual(T.fit(week, ['close'])['fit']['end'], cutoff)

    def test_window_competitor_is_ranked_in_test_and_excluded_from_training(self):
        days = np.array(['2023-12-29', '2024-01-02', '2025-01-02', '2025-01-03'])
        scores = np.tile([0., 1., 2.], (len(days), 1))
        st = SimpleNamespace(book=lambda A, cfg: ([[(0, j, 1) for j in range(3)]] * len(days), None),
                             feature=lambda A, name: scores, rs=lambda A: scores)
        loc = [(SimpleNamespace(id=label, entry_date=days[d]), j, a, d, d)
               for label, j, a, d in [('train', 1, 1, 1), ('target', 1, 2, 2), ('competitor', 2, 2, 3)]]
        A = dict(days=days, codes=np.array(list('ABC')), F=SimpleNamespace(), mode='frozen',
                 digest='1234567890abcdef', bounded_upto=T.END)
        incumbent = P.UnimodalPreference().fit(scores.ravel()[:, None], (scores == 2).ravel(), ['value'])
        with patch.object(T.twin_kit, 'located', return_value=loc):
            data = T.samples(st, dict(pref_model=incumbent), load_panel=lambda *a, **kw: A)
        night = data.dates == days[2]
        self.assertEqual(data.codes[night].tolist(), list('ABC'))
        self.assertEqual(data.codes[night & data.training].tolist(), list('AB'))
        self.assertEqual(T.cv(data, ['value'])['2025']['rs']['ranks']['target'], 2)
        self.assertEqual(T.fit(data, ['value'])['fit']['negatives_per_group'], 5 / 3)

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
