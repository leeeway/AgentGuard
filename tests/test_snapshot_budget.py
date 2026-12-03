import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard import core, objects
from agentguard.cli import main


class SnapshotBudget(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.context = self.runner.isolated_filesystem()
        self.context.__enter__()
        self.runner.invoke(main, ['init'])

    def tearDown(self):
        self.context.__exit__(None, None, None)

    def limits(self, text):
        Path('.agentguard/config.toml').write_text('[snapshots]\n' + text)

    def test_plan_counts_without_reading_contents(self):
        Path('dir').mkdir()
        Path('dir/a').write_bytes(b'12345')
        Path('link').symlink_to('dir', target_is_directory=True)
        Path('.git').mkdir()
        Path('.git/ignored').write_bytes(b'x' * 100)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('content read')):
            result = self.runner.invoke(main, ['snapshot-plan', '--json'])
        self.assertEqual(result.exit_code, 0, result.output)
        row = json.loads(result.output)
        self.assertEqual((row['files'], row['directories'], row['symlinks'], row['total_bytes']), (1, 1, 1, 5))
        self.assertFalse(Path('.agentguard/snapshots').exists())

    def test_file_limit_blocks_before_execution(self):
        self.limits('max_file_bytes = 4')
        Path('a').write_text('12345')
        plan = self.runner.invoke(main, ['snapshot-plan', '--json'])
        self.assertEqual(plan.exit_code, 3)
        self.assertEqual(json.loads(plan.output)['issues'][0]['reason'], 'max_file_bytes')
        with patch('agentguard.cli.subprocess.run') as run:
            result = self.runner.invoke(main, ['run', '--', 'echo', 'hello'])
        run.assert_not_called()
        self.assertIn('budget exceeded', result.output)
        self.assertFalse(Path('.agentguard/session.lock').exists())

    def test_total_limit_and_exact_boundary(self):
        self.limits('max_total_bytes = 6\nmax_file_bytes = 4')
        Path('a').write_text('123')
        Path('b').write_text('456')
        self.assertEqual(len(core.capture(Path.cwd(), core.config(Path.cwd()))), 2)
        Path('b').write_text('4567')
        self.assertEqual(self.runner.invoke(main, ['snapshot-plan']).exit_code, 3)
        with self.assertRaisesRegex(ValueError, 'budget exceeded'):
            core.capture(Path.cwd(), core.config(Path.cwd()))

    def test_digest_capture_hashes_large_files_with_bounded_reads(self):
        data = b'file content' * 200_000
        Path('a').touch()
        stream = io.BytesIO(data)
        with patch('agentguard.core.open', return_value=stream, create=True), patch.object(stream, 'read', wraps=stream.read) as read:
            result = core.capture(Path.cwd(), contents=False)
        self.assertEqual(result['a']['object'], objects.digest(data))
        self.assertNotIn('data', result['a'])
        self.assertGreaterEqual(read.call_count, 3)
        for call in read.call_args_list:
            self.assertGreater(call.args[0], 0)
            self.assertLessEqual(call.args[0], 1024 * 1024)

    def test_digest_capture_rejects_growth_past_the_budget(self):
        Path('a').write_bytes(b'123')
        settings = {'snapshots': {'max_total_bytes': 3}}
        stream = io.BytesIO(b'123 grew after inventory')
        with patch('agentguard.core.open', return_value=stream, create=True), patch.object(stream, 'read', wraps=stream.read) as read:
            with self.assertRaisesRegex(ValueError, 'Snapshot byte budget exceeded at "a"'):
                core.capture(Path.cwd(), settings, contents=False)
        read.assert_called_once_with(4)

    def test_recover_incomplete_snapshot_after_post_run_limit(self):
        self.limits('max_total_bytes = 4\nexclude = ["cache"]')
        Path('a').write_text('old')
        source = "from pathlib import Path; Path('a').write_text('12345'); Path('cache').write_text('unsnapshotted'); raise SystemExit(7)"
        result = self.runner.invoke(main, ['run', '--rollback-on-failure', '--', sys.executable, '-c', source])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn('budget exceeded', result.output)
        record = core.records(Path.cwd())[0]
        self.assertNotIn('after', record)
        manifest = Path('.agentguard/snapshots') / (record['id'] + '.json')
        original = manifest.read_bytes()
        blocked = self.runner.invoke(main, ['undo'])
        self.assertNotEqual(blocked.exit_code, 0)
        self.assertIn('recover --dry-run', blocked.output)
        blocked = self.runner.invoke(main, ['recover'])
        self.assertNotEqual(blocked.exit_code, 0)
        self.assertIn('budget exceeded', blocked.output)
        self.assertEqual(manifest.read_bytes(), original)

        self.limits('max_total_bytes = 5\nexclude = ["a"]')
        preview = self.runner.invoke(main, ['recover', '--dry-run'])
        self.assertEqual(preview.exit_code, 0, preview.output)
        self.assertIn('modified: "a"', preview.output)
        self.assertNotIn('cache', preview.output)
        self.assertNotIn('12345', preview.output)
        self.assertEqual(manifest.read_bytes(), original)

        result = self.runner.invoke(main, ['recover', '--session', record['id']])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(Path('a').read_text(), '12345')
        history = json.loads(self.runner.invoke(main, ['history', '--json']).output)[0]
        self.assertEqual(history['id'], record['id'])
        self.assertEqual(history['state'], 'complete')
        self.assertTrue(history['recovered_at'])
        self.assertIsNone(history['finished_at'])
        self.assertIsNone(history['exit_code'])
        self.assertEqual(history['automatic_rollback'], 'pending')

        Path('a').write_text('edit after recovery')
        blocked = self.runner.invoke(main, ['undo'])
        self.assertIn('Undo refused', blocked.output)
        self.assertEqual(Path('a').read_text(), 'edit after recovery')
        Path('a').write_text('12345')
        result = self.runner.invoke(main, ['undo'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(Path('a').read_text(), 'old')
        self.assertEqual(Path('cache').read_text(), 'unsnapshotted')
        report = self.runner.invoke(main, ['doctor', '--json'])
        codes = {check['code'] for check in json.loads(report.output)['checks']}
        self.assertNotIn('incomplete-session', codes)
        self.assertNotIn('unfinished-recovery', codes)

    def test_recover_checks_preview_fingerprint_before_saving(self):
        self.limits('max_file_bytes = 4\nexclude = ["cache"]')
        Path('a').write_text('prev')
        Path('a').chmod(0o640)
        Path('link').symlink_to('a')
        first = "from pathlib import Path; Path('a').write_text('old')"
        result = self.runner.invoke(main, ['run', '--', sys.executable, '-c', first])
        self.assertEqual(result.exit_code, 0, result.output)
        command = "from pathlib import Path; Path('a').write_text('12345')"
        result = self.runner.invoke(main, ['run', '--', sys.executable, '-c', command])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('budget exceeded', result.output)
        root = Path.cwd()
        (objects.directory(root) / objects.digest(b'prev')).unlink()
        record = core.load_session_manifest(root)
        manifest = core.snapshot_directory(root) / (record['id'] + '.json')
        original = manifest.read_bytes()
        self.limits('max_file_bytes = 5')

        preview = self.runner.invoke(main, ['recover', '--dry-run', '--json'])
        self.assertEqual(preview.exit_code, 0, preview.output)
        plan = json.loads(preview.output)
        self.assertEqual(plan['session'], record['id'])
        self.assertTrue(plan['dry_run'])
        self.assertEqual(plan['snapshot_excludes'], ['cache'])
        self.assertEqual([(row['path'], row['change']) for row in plan['changes']], [('a', 'modified')])
        self.assertRegex(plan['fingerprint'], r'^[0-9a-f]{64}$')
        self.assertEqual(manifest.read_bytes(), original)

        args = ['recover', '--session', plan['session'], '--expect-fingerprint', plan['fingerprint'], '--json']
        Path('a').write_text('54321')
        rejected = self.runner.invoke(main, args)
        self.assertEqual(rejected.exit_code, 1, rejected.output)
        self.assertIn('Recovery fingerprint changed', rejected.output)
        self.assertEqual(manifest.read_bytes(), original)
        self.assertFalse((objects.directory(root) / objects.digest(b'54321')).exists())

        Path('a').write_text('12345')
        Path('a').chmod(0o600)
        rejected = self.runner.invoke(main, args)
        self.assertEqual(rejected.exit_code, 1, rejected.output)
        self.assertEqual(manifest.read_bytes(), original)

        Path('a').chmod(0o640)
        Path('link').unlink()
        Path('link').symlink_to('missing')
        rejected = self.runner.invoke(main, args)
        self.assertEqual(rejected.exit_code, 1, rejected.output)
        self.assertEqual(manifest.read_bytes(), original)

        Path('link').unlink()
        Path('link').symlink_to('a')
        Path('cache').write_bytes(b'excluded later edit')
        recovered = self.runner.invoke(main, args)
        self.assertEqual(recovered.exit_code, 0, recovered.output)
        self.assertEqual(json.loads(recovered.output), dict(plan, dry_run=False))
        self.assertEqual(Path('a').read_text(), '12345')
        self.assertIn('after', core.load_session_manifest(root))

    def test_invalid_limits(self):
        for value in ('0', '-1', 'true', '"100"'):
            self.limits('max_total_bytes = ' + value)
            result = self.runner.invoke(main, ['snapshot-plan'])
            self.assertEqual(result.exit_code, 1)
            self.assertIn('positive integer', result.output)
