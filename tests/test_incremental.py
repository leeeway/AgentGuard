import json
from pathlib import Path
import shlex
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard import core, objects, snapshots, validation
from agentguard.cli import main


class IncrementalSnapshots(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        workspace = self.runner.isolated_filesystem()
        workspace.__enter__()
        self.addCleanup(workspace.__exit__, None, None, None)
        self.root = Path.cwd()
        self.invoke('init')
        self.config = self.root / '.agentguard/config.toml'

    def invoke(self, *args, code=0):
        result = self.runner.invoke(main, list(args))
        self.assertEqual(result.exit_code, code, result.output)
        return result.output

    def execute(self, source, *flags, code=0):
        return self.invoke('run', *flags, '--', sys.executable, '-c', source, code=code)

    def stable_file(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        # Ensure even filesystems with coarse timestamps can reuse this fixture.
        tick = self.root / '.agentguard/tick'
        for _ in range(200):
            tick.touch()
            if tick.stat().st_mtime_ns > path.stat().st_ctime_ns:
                return
            time.sleep(0.01)
        self.fail('Filesystem clock did not advance')

    def test_checkpoint_skips_unchanged_reads_and_preserves_full_manifests(self):
        Path('edit').write_bytes(b'old')
        self.stable_file('large', b'x' * 1024 * 1024)
        verify = shlex.join([sys.executable, '-c', "from pathlib import Path; Path('new').touch()"])
        with patch.object(snapshots, '_read_file', wraps=snapshots._read_file) as read, \
                patch.object(objects, 'pack', side_effect=AssertionError('repacked inline bytes')):
            self.execute("from pathlib import Path; Path('edit').write_text('middle')",
                         '--incremental', '--verify-checkpoint', '--verify', verify)
        self.assertEqual([c.args[1] for c in read.call_args_list].count('large'), 1)
        record = core.load_session_manifest(self.root)
        self.assertEqual(record['format_version'], 3)
        self.assertEqual(record['before_verification']['edit']['object'], objects.digest(b'middle'))
        self.assertEqual(record['after'], core.capture(self.root, contents=False))
        scans = json.loads(self.invoke('history', '--json'))[0]['incremental_scans']
        self.assertEqual(scans['before']['read_files'], 2)
        self.assertEqual(scans['before_verification'], {
            'read_files': 1, 'read_bytes': 6, 'reused_files': 1, 'reused_bytes': 1024 * 1024,
        })
        self.assertGreaterEqual(scans['after']['reused_files'], 1)
        self.assertEqual(self.invoke('diff', '--phase', 'verification'), 'added: "new"\n')
        self.invoke('undo')
        self.assertEqual(core.capture(self.root, contents=False), record['before'])
        self.invoke('redo')
        self.assertEqual(core.capture(self.root, contents=False), record['after'])
        self.invoke('doctor')

    def test_same_size_restored_mtime_replacements_modes_and_links(self):
        for name in ('rewrite', 'replace', 'mode', 'removed', 'type'):
            Path(name).write_bytes(b'abc')
        Path('mode').chmod(0o644)
        Path('link').symlink_to('rewrite')
        self.execute("""
import os
from pathlib import Path
for name in ('rewrite', 'replace'):
    p = Path(name)
    info = p.stat()
    if name == 'replace':
        Path('temp').write_bytes(b'xyz')
        Path('temp').replace(p)
    else:
        p.write_bytes(b'xyz')
    os.utime(p, ns=(info.st_atime_ns, info.st_mtime_ns))
Path('mode').chmod(0o600)
Path('removed').unlink()
Path('type').unlink()
Path('type').mkdir()
Path('type/child').touch()
Path('link').unlink()
Path('link').symlink_to('missing')
""", '--incremental')
        record = core.load_session_manifest(self.root)
        self.assertEqual(record['after'], core.capture(self.root, contents=False))
        self.assertEqual(core.changes(record['before'], record['after']),
                         ['link', 'mode', 'removed', 'replace', 'rewrite', 'type', 'type/child'])
        self.invoke('undo')
        self.assertEqual(core.capture(self.root, contents=False), record['before'])

    def test_default_config_override_and_fresh_baseline_per_run(self):
        self.stable_file('source', b'first')
        self.execute('pass')
        self.assertNotIn('incremental_scans', core.load_session_manifest(self.root))
        self.config.write_text('[snapshots]\nincremental = true\n')
        for _ in range(2):
            self.execute('pass')
            scans = core.load_session_manifest(self.root)['incremental_scans']
            self.assertEqual(scans['before']['read_files'], 1)
            self.assertEqual(scans['after']['reused_files'], 1)
        self.execute('pass', '--no-incremental')
        self.assertNotIn('incremental_scans', core.load_session_manifest(self.root))
        self.config.write_text('[snapshots]\nincremental = 1\n')
        self.assertIn('must be a boolean', self.execute('pass', code=1))

    def test_reuse_counts_against_budget_and_preserves_incomplete_baseline(self):
        self.config.write_text('[snapshots]\nexclude = ["ignored"]\nmax_total_bytes = 4\n')
        Path('ignored').write_bytes(b'ignored')
        self.stable_file('a', b'1234')
        result = self.execute("from pathlib import Path; Path('z').write_bytes(b'1')", '--incremental', code=1)
        self.assertIn('budget exceeded', result)
        record = core.load_session_manifest(self.root)
        self.assertEqual(list(record['before']), ['a'])
        self.assertNotIn('after', record)
        self.config.write_text('[snapshots]\nmax_total_bytes = 5\n')
        self.invoke('recover')
        self.invoke('undo')
        self.assertFalse(Path('z').exists())
        self.assertTrue(Path('ignored').exists())

    def test_damaged_object_refuses_publication_and_launch(self):
        self.stable_file('a', b'content')
        name = objects.digest(b'content')
        result = self.execute(f"from pathlib import Path; Path('.agentguard/objects/{name}').write_bytes(b'corrupt')",
                              '--incremental', code=1)
        self.assertIn('checksum mismatch', result)
        self.assertNotIn('after', core.load_session_manifest(self.root))
        with patch('agentguard.cli.subprocess.run') as launch:
            self.assertIn('checksum mismatch', self.execute('pass', '--incremental', code=1))
            launch.assert_not_called()

    def test_unstable_file_stops_before_launch(self):
        path = self.root / 'a'
        path.write_bytes(b'original')
        original = snapshots._read_file

        def grow(path, key, info):
            path.write_bytes(b'larger than expected')
            return original(path, key, info)

        with patch.object(snapshots, '_read_file', side_effect=grow), patch('agentguard.cli.subprocess.run') as launch:
            self.assertIn('File changed during snapshot', self.execute('pass', '--incremental', code=1))
            launch.assert_not_called()
        self.assertEqual(core.records(self.root), [])

    def test_file_in_same_clock_tick_as_manifest_is_reread(self):
        path = self.root / 'recent'
        path.write_bytes(b'recent')
        session = snapshots.SessionSnapshots(self.root, {}, True)
        record = {'id': '0' * 20 + '-' + 'a' * 32}
        session.save_phase(record, 'before')
        info = path.stat()
        session.saved = SimpleNamespace(st_dev=info.st_dev, st_mtime_ns=info.st_ctime_ns)
        with patch.object(snapshots, '_read_file', wraps=snapshots._read_file) as read:
            session.save_phase(record, 'after')
        read.assert_called_once()
        self.assertEqual(record['incremental_scans']['after']['reused_files'], 0)

    def test_automatic_rollback_and_invalid_scan_metadata(self):
        Path('a').write_bytes(b'original')
        self.execute("from pathlib import Path; Path('a').unlink(); raise SystemExit(7)",
                     '--incremental', '--rollback-on-failure', code=7)
        self.assertEqual(Path('a').read_bytes(), b'original')
        record = core.load_session_manifest(self.root)
        self.assertEqual(record['automatic_rollback'], 'restored')
        record['incremental_scans']['after']['read_files'] = -1
        with self.assertRaisesRegex(ValueError, 'Invalid incremental scan'):
            validation.record(record, object_refs=True)
