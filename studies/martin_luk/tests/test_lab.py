"""Exact arithmetic, strategy hooks and selection-boundary checks for lab."""
import ast
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
import os
import socket
import subprocess
from tempfile import mkdtemp
import unittest

import numpy as np

from studies.martin_luk.flow.lab import engine, guard, spec
from studies.martin_luk.flow.lab.replay import account_rules
from studies.martin_luk.flow.lab.verify_parity import cases
from studies.trader_replication import fast_indicators as fast, standard_indicators as standard


class LabTests(unittest.TestCase):
    def test_runtime_has_no_dynamic_source_edits(self):
        lab = Path(engine.__file__).parent
        forbidden = {'getsource', 'getsourcelines', 'exec', 'eval', 'patch'}
        for file in lab.rglob('*.py'):
            tree = ast.parse(file.read_text(), str(file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, 'id', getattr(node.func, 'attr', ''))
                    self.assertNotIn(name, forbidden, (file, node.lineno))
                if isinstance(node, ast.ImportFrom):
                    self.assertFalse(any(alias.name in forbidden for alias in node.names), (file, node.lineno))
                if isinstance(node, ast.Import):
                    self.assertFalse(any(alias.name == 'unittest.mock' for alias in node.names), (file, node.lineno))

    def test_guard_rejects_before_opening_any_real_data(self):
        folder = Path(mkdtemp(prefix='lab-test-'))
        try:
            active = guard._guard
            local = active or guard.SelectionGuard(folder, (folder,), (folder,), ())
            actions = (
                ('open', (folder/'prices-2026.npy', 'r', os.O_RDONLY)),
                ('open', (folder/'trades.csv', 'r', os.O_RDONLY)),
                ('open', (folder/'holdout.json', 'r', os.O_RDONLY)),
                ('open', (folder.parent.parent/'foreign.npy', 'r', os.O_RDONLY)),
                ('open', (folder.parent.parent/'out-of-bounds', 'w', os.O_WRONLY)),
                ('socket.__new__', ()), ('subprocess.Popen', ()), ('os.system', ()), ('os.fork', ()),
            )
            for event, args in actions:
                with self.assertRaises(PermissionError):
                    local.audit(event, args)
            source = guard.ROOT/'studies/trader_replication/contract/holdout.py'
            local.audit('open', (source, 'r', os.O_RDONLY))
            with self.assertRaises(ValueError):
                guard.check_dates(('2025-12-31', '2026-01-02'))
            if active is not None:
                with self.assertRaises(PermissionError):
                    socket.socket()
                with self.assertRaises(PermissionError):
                    subprocess.run(['/usr/bin/true'], check=True)
                with self.assertRaises(PermissionError):
                    (folder/'trades.csv').open()
                self.assertTrue(source.read_bytes())
                ledger = folder/'selected.csv'
                ledger.write_text('entry_date,window_hi\n2025-12-31,2026-01-02\n')
                with self.assertRaises(ValueError):
                    guard.load_selection_ledger(ledger)
                ledger.unlink()
        finally:
            folder.rmdir()

    def test_rank_queue_and_gate(self):
        rank = engine.RankerHook()
        self.assertEqual(rank.order((0, 1), 0, np.array([[2., 3.]]), ('A', 'B'), True), [1, 0])
        self.assertEqual(replace(rank, mode='code_order').order((1, 0), 0, None, ('A', 'B'), True), [0, 1])
        gate = engine.GateSession(engine.GateHook('DR1'), ['2024-01-02', '2024-01-03'],
                                  {'QQQ': [True], 'IWM': [True]}, [.29])
        rules = gate.start(1, [], account_rules('L2.8'))
        self.assertEqual((rules.max_gross, rules.max_new_all), (1., 0))
        self.assertTrue(gate.trace[1]['deep_red'])
        self.assertFalse(engine.prior_liquidity(np.ones((21, 2)), 20).any())
        queue = engine.EntryQueueHook()
        bars = {'high': np.array([[11., 12.]]), 'low': np.array([[10., 11.]])}
        sorted_names = lambda names, d, competing: names
        self.assertEqual(list(queue.reserve(1, bars, {1: {0: 'A', 1: 'A'}}, {}, sorted_names, {}, 1., 0.,
                                            account_rules('L1'), None)), [0, 1])
        self.assertEqual(queue.reserve(1, bars, {1: {0: 'A', 1: 'A'}}, {}, sorted_names, {}, 1., .99,
                                       account_rules('L1'), None), {})

    def test_manager_weak_close_and_proof_config(self):
        class Features:
            cloc = np.array([[.40]])
        panel = dict(close=np.array([[9.]]), e9=np.array([[9.]]), e21=np.array([[9.]]))
        q = engine.Pos(0, 1, 'daily_signal_open', 0, 10., 8., 8., 1., 1.)
        cfg = engine.ManagerHook('C-uw')
        self.assertEqual(cfg.decision(q, 0, panel, Features(), False, True), ('weak_close', 1.))
        self.assertIsNone(replace(cfg, weak_close='off').decision(q, 0, panel, Features(), False, True))
        self.assertEqual(cfg.proof_targets, (.25,))

    def test_spec_and_fixed_archive_inventory(self):
        self.assertEqual(spec._candidate({'name': 'proof', 'manager': {'proof_targets': [.25, .30]}})
                         .manager.proof_targets, (.25, .30))
        with self.assertRaises(ValueError):
            spec._candidate({'name': '../bad'})
        with self.assertRaises(ValueError):
            spec._candidate({'name': 'bad', 'manager': {'proof_targets': [.30, .25]}})
        selected = list(cases())
        self.assertEqual(sum(c.suite == 'V3' for c in selected), 104)
        self.assertEqual(sum(c.suite == 'V4' for c in selected), 36)
        self.assertEqual(len({c.key for c in selected}), 140)

    def test_fast_indicators_are_exact_across_families(self):
        n = 90
        rng = np.random.default_rng(19)
        close = 10 + np.exp(np.cumsum(rng.normal(0, .03, n)))
        days = [str(date(2024, 1, 1) + timedelta(days=d)) for d in range(n)]
        volume = rng.integers(1000, 100000, n)
        arrays = dict(o=close*.99, h=close*1.01, l=close*.97, c=close, v=volume, t=volume*close,
                      raw_c=close, days=days)
        names = ('beta60', 'adr20_pct', 'weekly_rsi14', 'chan_weekly_buy', 'avwap_base_low_adr',
                 'smc_bos', 'chip_profit_share', 'nr7', 'base_length')
        with np.errstate(all='ignore'):
            old = standard.per_stock(arrays, close)
            calendar = fast.prepare_calendar(days)
            for subset in (None, names):
                new = fast.per_stock(arrays, close, names=subset, calendar_ctx=calendar)
                for name, value in new.items():
                    np.testing.assert_array_equal(value, old[name])
            panel = np.stack((close, close * .9, close * 1.1))
            old = standard.cross_section(panel, panel*1.01, panel*.97)
            new = fast.cross_section(panel, panel*1.01, panel*.97, names=('theme_peers_scope', 'theme_peer_ret1'))
            for name, value in new.items():
                np.testing.assert_array_equal(value, old[name])


if __name__ == '__main__':
    unittest.main()
