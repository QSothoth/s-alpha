"""Unit tests for scripts/colab_rep.py (offline Colab compute bridge & parallel named sessions)."""
from __future__ import annotations

from pathlib import Path
import unittest

from scripts import colab_rep as C


class ColabRepTests(unittest.TestCase):
    def test_excludes_secrets_and_heavy_local_dirs(self):
        for required in ('/.git/', '/data/', '/.venv/', '/.env', '/.env.local', '/.claude/worktrees/', '*.key', '*.pem'):
            self.assertIn(required, C.RSYNC_EXCLUDES)
        self.assertNotIn('/.claude/', C.RSYNC_EXCLUDES)
        self.assertNotIn('/reports/', C.RSYNC_EXCLUDES)

    def test_validate_pull_path_allows_study_outputs(self):
        self.assertEqual(
            C.validate_pull_path('studies/trader_replication/reports/summary.json').as_posix(),
            'studies/trader_replication/reports/summary.json',
        )
        self.assertEqual(
            C.validate_pull_path('studies/martin_luk/reports/').as_posix(),
            'studies/martin_luk/reports',
        )

    def test_validate_pull_path_rejects_traversal_and_restricted_paths(self):
        for bad in (
            '',
            '/etc/passwd',
            '../outside',
            'studies/../../etc/passwd',
            '.git/config',
            '.env',
            '.env.local',
            '.venv/bin/python',
            '.claude/settings.local.json',
        ):
            with self.assertRaises(ValueError, msg=bad):
                C.validate_pull_path(bad)

    def test_parse_sessions_output_handles_named_and_orphaned_lines(self):
        sample = (
            '[colab] Pruned 1 stale local session(s).\n'
            '[trader-rep] m-hm-usc1f0-abc | Hardware: CPU | Shape: High-RAM | Variant: DEFAULT\n'
            '[gpu-box] gpu-t4-s-usw4b1-xyz | Hardware: T4 | Shape: Standard | Variant: GPU | Status: IDLE\n'
            '[?] m-s-orphan-999 | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n'
        )
        parsed = C.parse_sessions_output(sample)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], C.ActiveSession('trader-rep', 'm-hm-usc1f0-abc', 'CPU', 'High-RAM', 'DEFAULT'))
        self.assertEqual(parsed[1], C.ActiveSession('gpu-box', 'gpu-t4-s-usw4b1-xyz', 'T4', 'Standard', 'GPU'))
        self.assertEqual(parsed[2].name, '?')

    def test_select_session_action_reuses_exact_same_name_and_allows_parallel_names(self):
        active = [C.ActiveSession('trader-rep', 'm-hm-1', 'CPU', 'High-RAM', 'DEFAULT')]
        # Exact same session name with matching hardware reuses it.
        name, should_create = C.select_session_action('trader-rep', active, gpu='none', high_mem=True)
        self.assertEqual((name, should_create), ('trader-rep', False))

        # Different session name opens a new independent VM (never hijacks another task's VM).
        name, should_create = C.select_session_action('exp-2', active, gpu='none', high_mem=True)
        self.assertEqual((name, should_create), ('exp-2', True))

        # Different hardware class under a new name is allowed by default without --allow-extra.
        name, should_create = C.select_session_action('rep-gpu', active, gpu='T4')
        self.assertEqual((name, should_create), ('rep-gpu', True))

        gpu_active = [C.ActiveSession('rep-gpu', 'gpu-t4-1', 'T4', 'Standard', 'GPU')]
        name, should_create = C.select_session_action('rep-gpu', gpu_active, gpu='auto')
        self.assertEqual((name, should_create), ('rep-gpu', False))

    def test_select_session_action_rejects_same_name_hardware_mismatch(self):
        active = [C.ActiveSession('trader-rep', 'm-hm-1', 'CPU', 'High-RAM', 'DEFAULT')]
        with self.assertRaises(RuntimeError) as ctx:
            C.select_session_action('trader-rep', active, gpu='T4')
        self.assertIn('does not match requested', str(ctx.exception))

    def test_colab_experiments_skill_structure_and_links(self):
        root = Path(__file__).resolve().parents[2]
        skill = root / 'skills' / 'colab-experiments' / 'SKILL.md'
        self.assertTrue(skill.is_file(), f'missing {skill}')
        raw = skill.read_text(encoding='utf-8')
        self.assertLess(len(raw.encode('utf-8')), 24_000)
        self.assertTrue(raw.startswith('---\n'))
        self.assertIn('\nname: colab-experiments\n', raw)
        self.assertIn('\ndescription:', raw)
        self.assertIn('scripts/colab_rep.py', raw)
        self.assertNotIn('/root/', raw)
        self.assertNotIn('@gmail.com', raw)
        root_agents = (root / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('(skills/colab-experiments/SKILL.md)', root_agents)
        self.assertIn('scripts/colab_rep.py', root_agents)
        self.assertIn('scripts/heavy_compute_lock.py', root_agents)
        studies_agents = (root / 'studies' / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('colab-experiments', studies_agents)
        self.assertIn('scripts/colab_rep.py', studies_agents)

    def test_parser_supports_repo_gpu_rclone_allow_extra_and_sealed_holdout(self):
        parser = C.build_parser()
        args = parser.parse_args([
            'run',
            '--repo', '.claude/worktrees/rep-v10',
            '--gpu', 'T4',
            '--allow-extra',
            '--data-source', 'rclone',
            '--stop',
            '--pull', 'studies/martin_luk/reports/',
            '--', 'python3', '-V',
        ])
        self.assertEqual(args.action, 'run')
        self.assertEqual(args.repo, '.claude/worktrees/rep-v10')
        self.assertEqual(args.gpu, 'T4')
        self.assertTrue(args.allow_extra)
        self.assertEqual(args.data_source, 'rclone')
        self.assertTrue(args.sealed_holdout)
        self.assertTrue(args.stop)
        self.assertEqual(args.pull, ['studies/martin_luk/reports/'])
        self.assertEqual(args.cmd, ['--', 'python3', '-V'])


if __name__ == '__main__':
    unittest.main()
