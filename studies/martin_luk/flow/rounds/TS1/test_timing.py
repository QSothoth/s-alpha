import unittest

import numpy as np

from studies.trader_replication import system
from studies.trader_replication.tests.test_system import one, px

from .engine import instrument


class TrialTiming(unittest.TestCase):
    simulate = staticmethod(instrument(system.simulate))

    def replay(self, arm, rows, *, ema9=10., adr=10., retry=False):
        bars = [(10., 10.4, 9.6, 10.)] * 16 + rows
        panel = px(bars)
        n = len(bars)
        panel.update(ts1_arm=arm, ts1_adr=np.full((n, 1), 900.))
        panel['ts1_adr'][14, 0] = adr
        ema = dict(e9=np.full((n, 1), ema9), e21=np.full((n, 1), 10.1))
        track = {'daily_long_stops': []}
        orders = one(n, 15, 1, 10., 8.)
        if retry:
            orders[15] = [(0, 0, 1, 10., 9.7, 'daily_signal_open_retry', 9.7)]
        _, dates, trades = self.simulate(
            panel, ema, system.Rules(trims=(), buy_cost=.001, sell_cost=.001),
            orders, panel['dates'][15], panel['dates'][-1],
            audit=True, track=track, trial_weight=.015, daily_long='ema',
            daily_proof=system.DailyProof(freeze_stop=True),
            daily_exit=system.DailyLongExit(ema21_after_r=2.))
        return trades[0], dates, track

    def test_low_breach_uses_the_next_available_open(self):
        rows = [(10., 10.2, 9.1, 9.6), (10., 10.1, 9.2, 9.5),
                (np.nan, 10., 9.1, 9.6), (9.2, 18., 9., 17.)]
        trade, dates, track = self.replay('TS-a', rows)
        self.assertEqual((trade['trail_signal'], trade['exit'], trade['why']),
                         (dates[2], dates[4], 'close_stop'))
        self.assertEqual(trade['executions'][-1]['price'], 9.2)
        self.assertEqual(track['daily_long_stops'][0]['active'], 9.6)
        self.assertFalse(track['daily_long_stops'][0]['signal'])
        self.assertEqual(self.replay('G1', rows)[0]['why'], 'end')

    def test_time_evidence_differs_from_a1(self):
        quiet = (10., 10.5, 9.7, 10.4)
        rows = [quiet] * 4 + [(9.9, 13., 9.8, 12.8), quiet]
        for arm, reason in (('TS-a', 'time_open'), ('TS-b', 'time_open'), ('TS-c', 'trial_rotation')):
            trade, dates, track = self.replay(arm, rows)
            self.assertEqual((trade['exit'], trade['why']), (dates[5], reason))
            self.assertEqual(trade['executions'][-1]['price'], 9.9)
            self.assertEqual(next(iter(track['ts1_trials'].values())).timeout, 19)

        rows[3] = (10., 10.7, 9.7, 10.6)
        self.assertEqual(self.replay('TS-a', rows)[0]['why'], 'end')
        self.assertEqual(self.replay('TS-c', rows)[0]['why'], 'trial_rotation')

    def test_close_thresholds_and_next_open_adds(self):
        rows = [(10.1, 10.6, 9.7, 10.5), (10.8, 11.6, 10.5, 11.5),
                (11.7, 14.2, 11.6, 14.), (13., 13.2, 9.9, 10.), (9.8, 10., 9.6, 9.7)]
        trade, dates, track = self.replay('TS-b', rows)
        adds = [e for e in trade['executions'] if e['action'] == 'add']
        self.assertEqual([(e['proof_day'], e['time'], e['price'], e['target']) for e in adds],
                         [(dates[1], dates[2], 10.8, .15), (dates[2], dates[3], 11.7, .30)])
        self.assertEqual((trade['trail_signal'], trade['exit']), (dates[4], dates[5]))
        self.assertEqual(track['daily_long_stops'][-1]['active'], 10.1)
        changed = list(rows)
        changed[1] = (10.8, 19., 6., 7.)
        changed_add = next(e for e in self.replay('TS-b', changed)[0]['executions'] if e['action'] == 'add')
        self.assertEqual(adds[0], changed_add)

    def test_at_ema_does_not_confirm_and_missing_adr_times_out(self):
        rows = [(10., 10.6, 9.7, 10.5)] * 5
        for kwargs in (dict(ema9=10.5), dict(adr=np.nan)):
            trade, _, track = self.replay('TS-b', rows, **kwargs)
            self.assertEqual(trade['why'], 'time_open')
            self.assertIsNone(next(iter(track['ts1_trials'].values())).proof)

    def test_open_retry_does_not_keep_the_old_intraday_stop(self):
        rows = [(9.7, 10., 9.5, 9.5), (9.4, 9.8, 9.2, 9.6)]
        original, dates, _ = self.replay('G1', rows, retry=True)
        self.assertEqual((original['why'], original['exit']), ('stop_day0', dates[0]))
        narrow, dates, _ = self.replay('TS-a', rows, retry=True)
        self.assertEqual((narrow['trail_signal'], narrow['exit']), (dates[1], dates[2]))
