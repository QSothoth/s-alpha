"""Check rejection of mixed-period inputs and proof activation through the replay."""
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest, TestCase
from unittest.mock import patch

import numpy as np

from studies.martin_luk.flow.rounds.KF1.engine import orders
from studies.martin_luk.flow.rounds.PFH1.regression import MARTIN
from studies.martin_luk.flow.rounds.SL4 import cache
from studies.trader_replication import system

from .run import BASE, TARGET, W, W_SIZE, make_engine, qo, vr


class WS1Tests(TestCase):
    def test_guard_blocks_full_ledger(self):
        with self.assertRaisesRegex(SkipTest, 'selection-only guard'):
            (MARTIN / 'notes/trades.csv').open('rb')

    def test_cache_rejects_future_max_before_opening_arrays(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            cache.write_json(path / 'MANIFEST.json', {'max_date': '2026-01-02'})
            with patch.object(cache, 'describe') as describe:
                with self.assertRaisesRegex(AssertionError, 'extends beyond selection period'):
                    cache.validate(path, checksum=True)
                describe.assert_not_called()

    def test_proof_uses_entry_close_then_next_open_with_intended_size(self):
        warm = 16

        def col(values):
            return np.array([values[0]] * warm + values, dtype=np.float32)[:, None]

        days = [(date(2024, 1, 2) + timedelta(days=i)).isoformat() for i in range(warm + 4)]
        px = dict(dates=np.array(days), codes=['US.TEST'], open=col([99, 107, 108, 108]),
                  high=col([108, 110, 111, 111]), low=col([98, 106, 106, 106]),
                  close=col([107, 108, 108, 108]), volume=col([100] * 4),
                  e9=col([101] * 4), e21=col([99] * 4))
        # Supply the previous session's known breakout and risk anchor.
        px['high'][warm - 1, 0] = 100
        px['low'][warm - 1, 0] = 95
        ema = {k: px[k] for k in ('e9', 'e21')}
        rules = system.Rules(max_position=.30, trims=(), trail='', risk=.005, gross_cost=True,
                             max_open=15, max_new_all=5, max_new_long=5)
        proof = system.DailyProof(targets=(.25,), risk_fraction=None, freeze_stop=True)
        book = {i: ({0: 'A'} if i == warm else {}) for i in range(warm, len(days))}

        def manage(q, d):
            loc = (px['close'][d, q.j] - px['low'][d, q.j]) / (px['high'][d, q.j] - px['low'][d, q.j])
            if d == q.d0 and vr.e20.weak_exit('C-50', loc, px['close'][d, q.j], q.fill):
                return 'weak_close', 1.
            return None

        for arm in (BASE, W, W_SIZE):
            with self.subTest(arm=arm):
                _, (simulate, _, _), activation = make_engine(arm)
                gate = qo.e19.Gate('R-idx', days, {})
                provider = orders(px, None, book, px['close'], 'E-a', False, None, {}, None,
                                  gate=gate, ep={}, cap=False)
                policy = vr.e20.Policy({'days': days, 'di': {vr.PERIOD[0]: warm}}, None, 'L1', 'C-50')
                market = dict(px, e2e1_manage=manage, e2e5_policy=policy,
                              e2e2_gate=gate, e2e13_prior_orders=provider)
                _, _, trades = simulate(market, ema, rules, [], days[warm], days[-1],
                                        audit=True, track={'capital_trace': []}, trial_weight=.15,
                                        daily_trial=True, daily_long='ema', daily_proof=proof,
                                        day_book_filter=provider)
                trade, = trades
                add, = [e for e in trade['executions'] if e['action'] == 'add']
                proof_day = warm + int(arm == BASE)
                self.assertEqual((add['proof_day'], add['time']), (days[proof_day], days[proof_day + 1]))
                self.assertEqual(activation['filled'], int(arm != BASE))
                self.assertAlmostEqual(add['weight_after'], TARGET[arm])
                self.assertEqual(add['stop'], 95. if arm == BASE else 98.)
