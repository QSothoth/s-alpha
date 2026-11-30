import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import heavy_compute_lock as hcl

GUARD_SCRIPT = Path('/usr/local/sbin/vps-resource-guard.py')


class HeavyComputeLockTests(unittest.TestCase):
    def test_exclusive_lock_fixed_inode_and_reentrancy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / 'heavy.lock'
            with hcl.heavy_compute_lock(label='outer', lock_path=lock_file, min_mem_avail_mb=0, nice_inc=0) as p:
                self.assertEqual(p, lock_file)
                ino_before = lock_file.stat().st_ino
                self.assertEqual(lock_file.stat().st_mode & 0o777, 0o600)
                meta = json.loads(lock_file.read_text(encoding='utf-8'))
                self.assertEqual(meta['pid'], os.getpid())
                self.assertEqual(meta['label'], 'outer')
                with hcl.heavy_compute_lock(label='inner', lock_path=lock_file, timeout_sec=0.2, min_mem_avail_mb=0, nice_inc=0):
                    self.assertEqual(lock_file.stat().st_ino, ino_before)
            self.assertTrue(lock_file.is_file())
            self.assertEqual(lock_file.stat().st_ino, ino_before)
            self.assertEqual(lock_file.read_text(encoding='utf-8'), '')

    def test_timeout_when_held_by_another_fd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / 'heavy.lock'
            fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.write(fd, json.dumps({'pid': 99999, 'label': 'other', 'started_at': 'now'}).encode())
                with patch.dict(os.environ, {'OPEND_HEAVY_LOCK_OWNER_PID': ''}):
                    with self.assertRaisesRegex(TimeoutError, 'held by pid=99999 label=other'):
                        with hcl.heavy_compute_lock(
                            label='waiter', lock_path=lock_file,
                            timeout_sec=0.15, poll_sec=0.05, min_mem_avail_mb=0, nice_inc=0,
                        ):
                            pass
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def test_cli_execvp_holds_lock_until_command_exits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / 'heavy.lock'
            env = {k: v for k, v in os.environ.items() if k != 'OPEND_HEAVY_LOCK_OWNER_PID'}
            proc = subprocess.Popen(
                [sys.executable, str(hcl.__file__), '--lock-path', str(lock_file), '--label', 'cli-test',
                 '--', sys.executable, '-c', 'import time; time.sleep(0.5)'],
                env=env,
            )
            try:
                # Wait briefly for execvp'd process to hold the flock
                locked_by_child = False
                for _ in range(30):
                    if lock_file.is_file() and lock_file.stat().st_size > 0:
                        fd = os.open(str(lock_file), os.O_RDWR)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except BlockingIOError:
                            locked_by_child = True
                            break
                        finally:
                            os.close(fd)
                    import time
                    time.sleep(0.05)
                self.assertTrue(locked_by_child, 'execvp child must hold flock directly')
                self.assertEqual(proc.wait(timeout=5), 0)
                # Lock must be released immediately once child exits
                fd = os.open(str(lock_file), os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def test_worktree_resolution_maps_any_git_worktree_to_main_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            main_repo = base / 'main-repo'
            wt_meta = main_repo / '.git' / 'worktrees' / 'custom-wt'
            wt_meta.mkdir(parents=True)
            (wt_meta / 'commondir').write_text('../..\n', encoding='utf-8')
            wt_dir = base / 'elsewhere' / 'custom-wt'
            wt_dir.mkdir(parents=True)
            (wt_dir / '.git').write_text(f'gitdir: {wt_meta}\n', encoding='utf-8')
            self.assertEqual(hcl.resolve_main_repo_root(wt_dir), main_repo.resolve())

    def test_mem_available_gate_times_out_when_critically_low(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_file = Path(td) / 'heavy.lock'
            with patch.dict(os.environ, {'OPEND_HEAVY_LOCK_OWNER_PID': ''}), \
                 patch.object(hcl, 'read_mem_available_mb', return_value=120.0):
                with self.assertRaisesRegex(TimeoutError, 'MemAvailable'):
                    with hcl.heavy_compute_lock(
                        label='lowmem', lock_path=lock_file,
                        timeout_sec=0.12, poll_sec=0.04, min_mem_avail_mb=480.0, nice_inc=0,
                    ):
                        pass

    def test_blas_env_defaults_applied(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            for k in hcl.BLAS_ENV_KEYS:
                os.environ.pop(k, None)
            hcl.apply_compute_env(nice_inc=0)
            for k in hcl.BLAS_ENV_KEYS:
                self.assertEqual(os.environ.get(k), '1')


@unittest.skipUnless(GUARD_SCRIPT.is_file(), 'host resource guard script not installed')
class VpsResourceGuardLogicTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location('vps_resource_guard', GUARD_SCRIPT)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules['vps_resource_guard'] = mod
        spec.loader.exec_module(mod)
        cls.guard = mod

    def _sample(self, ts: float, **overrides: float) -> object:
        base = dict(
            ts=ts,
            host_cpu_busy_pct=20.0,
            host_iowait_pct=1.0,
            host_steal_pct=0.0,
            paseo_host_cpu_pct=10.0,
            mem_avail_mb=1500.0,
            zram_orig_mb=100.0,
            zram_compr_mb=40.0,
            zram_mem_limit_mb=512.0,
            disk_swap_used_mb=0.0,
            host_cpu_some10=0.0,
            host_cpu_some60=0.0,
            host_mem_some10=0.0,
            host_mem_full10=0.0,
            host_io_some10=0.0,
            host_io_some60=0.0,
            host_io_full10=0.0,
            paseo_mem_mb=900.0,
            paseo_swap_mb=50.0,
            paseo_mem_some10=0.0,
            paseo_mem_full10=0.0,
            paseo_reclaim_delta=0,
            paseo_rbps_mb=0.0,
            paseo_wbps_mb=0.0,
            paseo_iops=0.0,
        )
        base.update(overrides)
        return self.guard.Sample(**base)

    def test_startup_live_tier_detection(self) -> None:
        g = self.guard
        self.assertEqual(g.detect_live_cpu_tier('160000 100000'), 0)
        self.assertEqual(g.detect_live_cpu_tier('100000 100000'), 1)
        self.assertEqual(g.detect_live_cpu_tier('65000 100000'), 2)
        self.assertEqual(g.detect_live_cpu_tier('max 100000'), 0)
        self.assertEqual(g.detect_live_io_tier('254:0 rbps=60000000 wbps=25000000 riops=1000 wiops=500'), 0)
        self.assertEqual(g.detect_live_io_tier('254:0 rbps=20000000 wbps=8000000 riops=250 wiops=120'), 1)

    def test_cpu_governor_tiers_and_hysteresis(self) -> None:
        g = self.guard
        st = g.GovernorState(cpu_tier=0, cpu_tier_since=0.0)
        t = 0.0
        for _ in range(110):
            t += 5.0
            s = self._sample(t, host_cpu_busy_pct=72.0, paseo_host_cpu_pct=60.0)
            st.record(s)
        self.assertEqual(g.evaluate_cpu_tier(st, s), 1)
        st.cpu_tier = 1
        st.cpu_tier_since = t

        for _ in range(310):
            t += 5.0
            s = self._sample(t, host_cpu_busy_pct=55.0, paseo_host_cpu_pct=45.0)
            st.record(s)
        self.assertEqual(g.evaluate_cpu_tier(st, s), 2)
        st.cpu_tier = 2
        st.cpu_tier_since = t

        for _ in range(180):
            t += 5.0
            s = self._sample(t, host_cpu_busy_pct=20.0, paseo_host_cpu_pct=5.0)
            st.record(s)
        self.assertEqual(g.evaluate_cpu_tier(st, s), 1)
        st.cpu_tier = 1
        st.cpu_tier_since = t
        for _ in range(50):
            t += 5.0
            s = self._sample(t, host_cpu_busy_pct=20.0, paseo_host_cpu_pct=5.0)
            st.record(s)
        self.assertEqual(g.evaluate_cpu_tier(st, s), 0)

    def test_thrashing_detects_full_zram_pool_with_stalled_reclaim(self) -> None:
        g = self.guard
        # zram mem_limit saturated (>=90%) + Paseo memory pressure even when reclaim_delta==0
        s = self._sample(10.0, zram_compr_mb=470.0, zram_mem_limit_mb=512.0, paseo_mem_some10=30.0, paseo_reclaim_delta=0)
        self.assertTrue(g.is_thrashing_tick(s))
        # Normal low pressure is not thrashing
        s_ok = self._sample(15.0, zram_compr_mb=200.0, zram_mem_limit_mb=512.0, paseo_mem_some10=2.0, paseo_reclaim_delta=0)
        self.assertFalse(g.is_thrashing_tick(s_ok))

    def test_victim_selection_protects_interactive_terminal_claude_and_kills_heavy_python(self) -> None:
        g = self.guard
        P = g.ProcInfo
        procs = {
            592: P(592, 1, 100, 'node', 'node /opt/paseo-app/node_modules/.bin/paseo daemon run', 30_000, 0),
            990: P(990, 592, 101, 'node', 'Paseo Supervisor', 35_000, 0),
            1001: P(1001, 990, 102, 'node', 'Paseo Daemon', 300_000, 50_000),
            1087: P(1087, 1001, 103, 'node', '/usr/bin/node terminal-worker.mjs', 25_000, 0),
            2000: P(2000, 1087, 104, 'bash', '-bash', 5_000, 0),
            2001: P(2001, 2000, 105, 'claude', 'claude --resume', 450_000, 50_000),
            2002: P(2002, 2001, 106, 'bash', '/bin/bash -c python run.py', 5_000, 0),
            2003: P(2003, 2002, 107, 'python', '/opt/opend-us-options/.venv/bin/python optimize_signals.py', 1_100_000, 400_000),
        }
        victim = g.select_thrashing_victim(procs, main_pid=592)
        self.assertIsNotNone(victim)
        self.assertEqual(victim.pid, 2003)

        # Even if python exits, interactive `claude --resume` in terminal must NEVER be killed
        del procs[2003]
        self.assertIsNone(g.select_thrashing_victim(procs, main_pid=592))


if __name__ == '__main__':
    unittest.main()
