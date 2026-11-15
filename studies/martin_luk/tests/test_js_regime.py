"""Small synthetic behavior and prefix-causality checks; no frozen data access."""
import unittest
import numpy as np
from studies.martin_luk.flow import js_regime as R


class RegimeTests(unittest.TestCase):
    def panel(self, n=40):
        close = np.tile(np.arange(n, dtype=float)[:, None]+100, (1, 3))
        return dict(close=close, high=close+1, low=close-1,
                    adr=np.full_like(close, 2.), codes=['US.QQQ', 'US.IWM', 'US.A'])

    def test_prefix_invariance_and_membership(self):
        A = self.panel(); membership = np.tile([0, 0, 2], (40, 1))
        full = R.prepare(A, membership=membership)
        prefix = {k: v[:23] if isinstance(v, np.ndarray) else v for k, v in A.items()}
        short = R.prepare(prefix, membership=membership[:23])
        for key in vars(full):
            np.testing.assert_allclose(getattr(full, key)[:23], getattr(short, key), equal_nan=True)

    def test_lifecycle_applies_to_baskets(self):
        A = self.panel(); membership = np.tile([0, 0, 2], (40, 1))
        plain = R.prepare(A, membership=membership)
        cap = {'cap_cluster_days': np.full((40, 3), 8.)}
        aged = R.prepare(A, cap, membership)
        np.testing.assert_allclose(aged.theme_score-plain.theme_score, .2, atol=1e-6)

    def test_cached_states_equal_original_scalar_algorithm(self):
        rng = np.random.default_rng(11540)
        n, m = 23, 137  # Exercises two full column blocks and a partial block.
        arrays = [rng.normal(size=(n, m)).astype(np.float32) for _ in range(4)]
        market = rng.normal(size=n).astype(np.float32)
        relative = rng.normal(size=n).astype(np.float32)
        # Missing and infinite inputs are excluded by the original usable filter.
        market[2] = np.nan
        for value in arrays:
            value[rng.random(value.shape)<.15] = np.nan
            value[3, 0] = np.inf
        # Exact boundaries and adjacent float32 values must retain original bins.
        boundaries = np.array([-.5, np.nextafter(np.float32(-.5),np.float32(-1)),
            0., .5, np.nextafter(np.float32(.5),np.float32(1))], np.float32)
        market[:5] = boundaries
        relative[:5] = 0.
        for value in arrays[:2]: value[:5, :5] = boundaries[:, None]
        arrays[2][:5, :5] = np.array([2., 2., 2., np.nextafter(np.float32(2),np.float32(3)), np.nan])
        cache = R.RegimeCache(market, np.zeros(n,np.float32), relative,
            arrays[0], arrays[2], arrays[1], arrays[3])
        def old_state(bound, d, j):
            weights = [bound.params.get('regime_market_weight',1.),
                bound.params.get('regime_theme_weight',1.),bound.params.get('regime_stock_weight',1.)]
            values = [bound.market_score[d],cache.theme_score[d,j],cache.stock_score[d,j]]
            usable = [(w,x) for w,x in zip(weights,values) if w>0 and np.isfinite(x)]
            if not usable: return 255
            score = sum(w*x for w,x in usable)/sum(w for w,_ in usable)
            if bound.count==2: return int(score>=0)
            if bound.count==3: return 0 if score < -bound.threshold else 2 if score > bound.threshold else 1
            return (0 if score < -bound.threshold else 1 if score < 0 else 2 if score <= bound.threshold
                else 4 if cache.stock_extension[d,j] > bound.stretch else 3)
        for count in (2,3,5):
            for weights in ((1.,1.,1.),(.5,2.,0.),(0.,0.,1.),(0.,0.,0.),(-1.,1.,.5),(.1,.3,.7)):
                for relative_weight in (0., .5):
                    params = dict(R.DEFAULTS,regime_states=count,regime_relative_weight=relative_weight,
                        regime_market_weight=weights[0],regime_theme_weight=weights[1],regime_stock_weight=weights[2])
                    bound = cache.bind(params,np.arange(n)<12)
                    expected = np.array([[old_state(bound,d,j) for j in range(m)] for d in range(n)],np.uint8)
                    np.testing.assert_array_equal(bound.stock_states,expected)
                    self.assertEqual(bound.stock_states.nbytes,n*m)
                    for d,j in ((0,0),(2,136),(22,64)):
                        self.assertEqual(bound.state(d,j),expected[d,j])
                        self.assertEqual(bound.state(d+1,j,True),expected[d,j])
                    self.assertEqual(bound.state(0,0,True),255)
                    counts = np.bincount(expected[:12][expected[:12]!=255],minlength=count)
                    self.assertEqual(bound.summary()['combined_train_stock_days'],counts.tolist())

    def test_partition_and_missing(self):
        scores = np.array([-2., -.1, .1, 1., 2., np.nan])
        extension = np.array([0., 0., 0., 0., 3., 0.])
        self.assertEqual(R.states(scores, extension, 5).tolist(), [0, 1, 2, 3, 4, 255])
        for count in (2, 3):
            self.assertEqual(R.states(scores, extension, count)[-1], 255)

    def test_shrink_uses_training_only_and_behavior(self):
        cache = R.prepare(self.panel())
        train = np.arange(40) < 10
        p = dict(R.DEFAULTS, initial_risk=.01, daily=10, open=15, gross=2.8,
                 regime_states=2, regime_strength=10., regime_1_initial_risk=1.,
                 regime_1_daily=1., regime_1_long=-2.)
        bound = cache.bind(p, train)
        self.assertEqual(sum(bound.summary()['train_counts']), 10)
        self.assertEqual(sum(bound.summary()['combined_train_stock_days']), 30)
        self.assertEqual(bound.summary()['shrinkage_count_unit'], 'market_days')
        b = bound.behavior(39)
        self.assertAlmostEqual(b['initial_risk'], .015)
        self.assertEqual(b['daily'], 15)
        self.assertFalse(b['long'])
        self.assertEqual(bound.market(0, True), 255)
        self.assertFalse(bound.behavior(0, night=True)['short'])
        self.assertEqual(bound.behavior(20, night=True), bound.behavior(19))
        with self.assertRaises(ValueError): cache.bind(p)

    def test_zero_adjustments_preserve_common_parameters(self):
        cache = R.prepare(self.panel())
        p = dict(R.DEFAULTS, initial_risk=.01, initial_cap=.05, target=.3,
                 daily=6, open=15, gross=2.8, trail='e21', trims=(3, 5))
        bound = cache.bind(p, np.arange(40)<20)
        for key in ('initial_risk', 'initial_cap', 'target', 'daily', 'open', 'gross', 'trail', 'trims'):
            self.assertEqual(bound.behavior(39)[key], p[key])
        self.assertGreater(sum(k.split('_')[1].isdigit() for k in R.SPACE), len(R.SPACE)/2)


if __name__ == '__main__': unittest.main()
