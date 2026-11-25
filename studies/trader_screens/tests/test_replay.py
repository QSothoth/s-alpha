"""scan.run replays each trader of a stored-panel board in its own short-lived process (replay.py): the result is the
in-process one field by field, a trader's RuntimeError / FileNotFoundError still lands in `unavailable` (or stops
an explicit --traders run), and a stand-in runner.run / systems.board keeps the in-process loop."""
import json
import os
import unittest
from functools import partial
from types import SimpleNamespace
from unittest import mock

import numpy as np

from studies.trader_replication import runner, systems
from studies.trader_replication.tests.test_runner import panel, system
from studies.trader_screens import replay, scan

REAL_RUN = runner.run                               # the in-process loop below stands toy_run in for it


class Unpicklable(Exception):
    def __init__(self, text):
        super().__init__(text)
        self.hook = lambda: None                    # a lambda attribute: the exception does not pickle


def toy_panel():
    p = panel()
    p.update(volume=np.full(p['close'].shape, 1e6), turnover=np.full(p['close'].shape, 1e8),
             raw_close=p['close'].copy(), digest='synthetic')
    return p


def toy_systems():
    p = toy_panel()
    out = []
    for i in ('toy', 'toy_missing', 'toy_stale', 'toy_crash', 'toy_value', 'toy_unpicklable'):
        x = system(p, str(p['days'][-1]))
        x.id = i
        out.append(x)
    return out


def toy_board(market=None, versions=False):
    return toy_systems()


def toy_run(x, market, mode=None, days=1):
    """runner.run, except for the systems that stand for a trader's failures."""
    if x.id == 'toy_missing':
        raise FileNotFoundError('no prebuilt cache')
    if x.id == 'toy_stale':
        raise RuntimeError('stale benchmark ETFs')
    if x.id == 'toy_crash':
        os._exit(9)                                 # killed: no result written
    if x.id == 'toy_value':
        raise ValueError('a bug, not missing inputs')
    if x.id == 'toy_unpicklable':
        raise Unpicklable('a bug that does not pickle')
    return REAL_RUN(x, market, mode, days)


child = partial(replay.replay, entry='studies.trader_screens.tests.replay_child')


def board_run(isolate, ids, only=None):
    """scan.run on the toy panel: isolated (real child processes) or the in-process loop."""
    p = toy_panel()
    ds = SimpleNamespace(id='synthetic', panel=lambda: p, names=lambda: {})
    picked = [x for x in toy_systems() if x.id in ids]
    from studies import trader_data
    with mock.patch.object(trader_data, 'dataset', return_value=ds), \
            mock.patch.object(systems, 'board', return_value=picked), \
            mock.patch.object(runner, 'run', side_effect=toy_run), \
            mock.patch.object(scan, 'isolated', return_value=isolate), \
            mock.patch.object(replay, 'replay', side_effect=child) as spawned, \
            mock.patch.object(scan.data, 'industries', return_value={}):
        r = scan.run('us', 'frozen', 1, only)
    return r, spawned.call_count


class ReplayProcessTests(unittest.TestCase):
    def test_child_result_equals_in_process_result_field_by_field(self):
        x = toy_systems()[0]
        peaks = {}
        got = child('toy', 'us', 'frozen', 1, False, peaks)
        want = runner.run(x, 'us', 'frozen', 1)
        self.assertEqual(json.dumps(got, sort_keys=True, default=repr), json.dumps(want, sort_keys=True, default=repr))
        self.assertGreater(peaks['toy'], 0)

    def test_child_errors_come_back_with_their_type(self):
        for sid, kind, text in (('toy_missing', FileNotFoundError, 'no prebuilt cache'),
                                ('toy_stale', RuntimeError, 'stale benchmark ETFs'),
                                ('toy_value', ValueError, 'a bug'),
                                ('toy_unpicklable', replay.ReplayError, 'Unpicklable: a bug that does not pickle'),
                                ('toy_crash', replay.ReplayError, 'toy_crash: replay process exited 9 without a result'),
                                ('nobody', RuntimeError, 'nobody: not on the us board')):
            with self.subTest(sid=sid), self.assertRaisesRegex(kind, text) as got:
                child(sid, 'us', 'frozen', 1, False)
            if sid not in ('toy_crash',):
                self.assertIsInstance(got.exception.__cause__, replay.ReplayTraceback)


class IsolatedBoardTests(unittest.TestCase):
    def test_isolated_board_equals_in_process_board(self):
        ids = {'toy', 'toy_missing', 'toy_stale'}
        isolated, spawned = board_run(True, ids)
        self.assertEqual(spawned, 3)
        inproc, none = board_run(False, ids)
        self.assertEqual(none, 0)
        self.assertEqual(json.dumps(isolated['traders'], sort_keys=True, default=repr),
                         json.dumps(inproc['traders'], sort_keys=True, default=repr))
        self.assertEqual([t['id'] for t in isolated['traders']], ['toy'])
        self.assertEqual(isolated['unavailable'], inproc['unavailable'])
        self.assertEqual([(u['id'], u['error']) for u in isolated['unavailable']],
                         [('toy_missing', 'FileNotFoundError: no prebuilt cache'),
                          ('toy_stale', 'RuntimeError: stale benchmark ETFs')])
        rest = {k: v for k, v in isolated.items() if k not in ('traders', 'unavailable')}
        self.assertEqual(json.dumps(rest, sort_keys=True, default=repr),
                         json.dumps({k: v for k, v in inproc.items() if k not in ('traders', 'unavailable')},
                                    sort_keys=True, default=repr))

    def test_explicit_traders_still_stop_on_the_error(self):
        for sid, kind in (('toy_stale', RuntimeError), ('toy_missing', FileNotFoundError)):
            with self.subTest(sid=sid), self.assertRaises(kind):
                board_run(True, {sid}, only={sid})

    def test_other_errors_are_not_swallowed(self):
        with self.assertRaisesRegex(ValueError, 'a bug'):
            board_run(True, {'toy', 'toy_value'})

    def test_a_child_killed_after_its_result_is_not_read(self):
        with mock.patch.dict(os.environ, TOY_DIE_AFTER_RESULT='1'), \
                self.assertRaisesRegex(replay.ReplayError, 'toy: replay process exited -9 without a result'):
            child('toy', 'us', 'frozen', 1, False)

    def test_a_killed_replay_stops_the_board(self):
        # in-process the kill took the whole board down (the unit fails and notifies); never a board without him
        with self.assertRaisesRegex(replay.ReplayError, 'toy_crash: replay process exited 9'):
            board_run(True, {'toy', 'toy_crash'})


class IsolationChoiceTests(unittest.TestCase):
    def test_stored_panel_boards_are_isolated(self):
        self.assertTrue(scan.isolated(None))

    def test_shared_panel_stays_in_process(self):
        self.assertFalse(scan.isolated(dict(days=[])))

    def test_stand_ins_keep_the_in_process_loop(self):
        with mock.patch.object(runner, 'run', return_value={}):
            self.assertFalse(scan.isolated(None))
        with mock.patch.object(systems, 'board', return_value=[]):
            self.assertFalse(scan.isolated(None))

    def test_patched_runner_never_starts_a_process(self):
        p = toy_panel()
        day = str(p['days'][-1])
        trader = dict(id='toy', name='Toy', last_day=day, wanted=[], sells=[], holdings=[], buys=[])
        from studies import trader_data
        ds = SimpleNamespace(id='synthetic', panel=lambda: p, names=lambda: {})
        with mock.patch.object(trader_data, 'dataset', return_value=ds), \
                mock.patch.object(systems, 'board', return_value=[SimpleNamespace(id='toy')]), \
                mock.patch.object(runner, 'run', return_value=trader), \
                mock.patch.object(replay, 'replay', side_effect=AssertionError('no process')), \
                mock.patch.object(scan.data, 'industries', return_value={}):
            r = scan.run('us', 'frozen')
        self.assertEqual([t['id'] for t in r['traders']], ['toy'])


if __name__ == '__main__':
    unittest.main()
