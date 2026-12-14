import io
import json
from pathlib import Path
import shlex
import sys
import tarfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard import core, objects, snapshots, validation
from agentguard.cli import main


SIZE = objects.BLOCK_SIZE
EDIT = "with open('asset', 'r+b') as f:\n    f.seek(%d)\n    f.write(b'!')" % SIZE


class BlockSnapshots(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        workspace = self.runner.isolated_filesystem()
        workspace.__enter__()
        self.addCleanup(workspace.__exit__, None, None, None)
        self.root = Path.cwd()
        self.asset = self.root / 'asset'
        self.config = self.root / '.agentguard/config.toml'
        self.invoke('init')
        self.original = b'a' * SIZE + b'b' * SIZE + b'a' * SIZE + b'tail'
        self.asset.write_bytes(self.original)

    def invoke(self, *args, code=0):
        result = self.runner.invoke(main, list(args))
        self.assertEqual(result.exit_code, code, result.output[:500])
        return result

    def execute(self, script=EDIT, *flags, code=0):
        return self.invoke('run', '--incremental', *flags, '--', sys.executable, '-c', script, code=code)

    def test_local_edit_reuses_blocks_and_preserves_layout_after_restore(self):
        with patch.object(snapshots, '_read_file', side_effect=AssertionError('whole file read')):
            self.execute()
        saved = core.load_session_manifest(self.root)
        self.assertEqual(saved['format_version'], 4)
        before, after = (saved[key]['asset'] for key in ('before', 'after'))
        self.assertEqual(before['blocks'][0], before['blocks'][2])
        self.assertEqual([i for i, pair in enumerate(zip(before['blocks'], after['blocks']))
                          if pair[0] != pair[1]], [1])
        self.assertEqual(before['object'], objects.digest(self.original))
        edited = self.asset.read_bytes()
        self.assertEqual(after['object'], objects.digest(edited))
        self.assertFalse((objects.directory(self.root) / after['object']).exists())
        usage = json.loads(self.invoke('storage', '--json').output)
        self.assertEqual(usage['objects']['retained'], {'count': 4, 'bytes': 3 * SIZE + 4})
        self.assertEqual(usage['snapshots']['logical_file_bytes'], len(self.original) * 2)
        self.assertEqual(self.invoke('show', 'asset').stdout_bytes, edited)
        self.assertEqual(self.invoke('show', '--snapshot', 'before', 'asset').stdout_bytes, self.original)
        self.invoke('drift', '--exit-code')
        self.invoke('pin')
        self.invoke('undo')
        self.assertEqual(self.asset.read_bytes(), self.original)
        self.invoke('redo')
        self.assertEqual(self.asset.read_bytes(), edited)
        self.assertEqual(core.load_session_manifest(self.root)['after']['asset'], after)
        self.assertEqual(json.loads(self.invoke('storage', '--json').output)['objects'], usage['objects'])

    def test_streaming_export_and_mixed_format_comparison(self):
        self.execute('pass')
        first = core.load_session_manifest(self.root)
        self.config.write_text('[snapshots]\nblock_dedup = false\n')
        self.execute('pass')
        second = core.load_session_manifest(self.root)
        self.assertEqual(second['format_version'], 2)
        self.invoke('compare', first['id'], second['id'], '--exit-code')
        with patch.object(objects, 'file_bytes', side_effect=AssertionError('whole file read')):
            plan = json.loads(self.invoke('export', '--session', first['id'], '--dry-run', '--json',
                                          '--gzip').output)
            self.assertEqual(plan['file_bytes'], len(self.original))
            self.invoke('export', '--session', first['id'], '--gzip', '--expect-fingerprint',
                        plan['fingerprint'], 'snapshot.tgz')
            self.invoke('verify-export', '--session', first['id'], 'snapshot.tgz')
        with tarfile.open('snapshot.tgz') as archive, archive.extractfile('asset') as stream:
            self.assertEqual(stream.read(), self.original)
        self.config.write_text('[snapshots]\nblock_dedup = 1\n')
        self.assertIn('must be a boolean', self.execute('pass', code=1).output)

    def test_gc_prunes_only_unreferenced_blocks_and_keeps_checkpoint(self):
        self.config.write_text(self.config.read_text().replace('max_history = 30', 'max_history = 1'))
        self.execute()
        old = core.load_session_manifest(self.root)['before']['asset']['blocks'][1]
        check = shlex.join([sys.executable, '-c', "open('asset', 'r+b').write(b'c')"])
        self.execute("open('asset','r+b').write(b'd')", '--verify-checkpoint', '--verify', check)
        record = core.load_session_manifest(self.root)
        self.assertEqual(record['format_version'], 4)
        checkpoint = record['before_verification']['asset']
        report = json.loads(self.invoke('gc', '--json').output)
        self.assertEqual(report['candidates'], [{'object': old, 'bytes': SIZE}])
        self.assertEqual(objects.file_bytes(self.root, checkpoint)[:1], b'd')
        self.invoke('doctor')
        self.invoke('undo')
        self.assertEqual(self.asset.read_bytes()[SIZE:SIZE+1], b'!')

    def test_corrupt_shared_block_is_diagnosed_and_stops_restore_export_and_gc(self):
        self.execute()
        record = core.load_session_manifest(self.root)
        shared = record['before']['asset']['blocks'][0]
        path = objects.directory(self.root) / shared
        path.write_bytes(b'z' * SIZE)
        orphan = objects.write(self.root, b'unused')
        current = self.asset.read_bytes()
        report = json.loads(self.invoke('doctor', '--json', code=1).output)
        issue, = next(check['object_issues'] for check in report['checks'] if 'object_issues' in check)
        self.assertEqual(issue['object'], shared)
        self.assertEqual(issue['references'], [{'snapshot': field, 'path': 'asset'} for field in ('before', 'after')])
        for command in [('undo',), ('export', 'bad.tar'), ('gc',)]:
            self.assertIn('checksum mismatch', self.invoke(*command, code=1).output)
        self.assertFalse(Path('bad.tar').exists())
        self.assertEqual(self.asset.read_bytes(), current)
        self.assertTrue((objects.directory(self.root) / orphan).exists())
        path.unlink()
        self.invoke('history', code=1)
        path.symlink_to(self.asset)
        self.invoke('show', 'asset', code=1)
        self.invoke('gc', code=1)

    def test_block_map_rejects_malformed_reordered_and_wrong_digest(self):
        self.execute()
        record = core.load_session_manifest(self.root)
        path = core.snapshot_directory(self.root) / (record['id'] + '.json')
        entry = record['after']['asset']
        original = entry.copy()
        for updates in ({'blocks': []}, {'size': -1}, {'blocks': entry['blocks'][::-1]},
                        {'blocks': ['../unsafe'] * 4}, {'object': '0' * 64}):
            with self.subTest(updates=updates):
                entry.update(original)
                entry.update(updates)
                path.write_text(json.dumps(record))
                self.assertIn('Invalid snapshot block map', self.invoke('gc', code=1).output)
        entry['block_map_hash'] = validation.block_map_hash(entry['object'], entry['size'], entry['blocks'])
        path.write_text(json.dumps(record))
        self.assertIn('file checksum mismatch', self.invoke('export', 'bad.tar', code=1).output)
        self.assertFalse(Path('bad.tar').exists())
        record['format_version'] = 2
        path.write_text(json.dumps(record))
        self.invoke('undo', code=1)

    def test_boundary_transition_and_automatic_rollback(self):
        self.asset.write_bytes(b'x' * SIZE)
        self.execute("open('asset','ab').write(b'!'); raise SystemExit(7)", '--rollback-on-failure', code=7)
        record = core.load_session_manifest(self.root)
        self.assertEqual(record['automatic_rollback'], 'restored')
        self.assertEqual(self.asset.stat().st_size, SIZE)
        self.assertEqual(record['before']['asset']['object'], record['after']['asset']['blocks'][0])
        self.invoke('redo')
        self.assertEqual(self.asset.read_bytes(), b'x' * SIZE + b'!')

    def test_budget_and_recovery_preserve_block_storage(self):
        self.config.write_text(f'[snapshots]\nmax_total_bytes = {len(self.original)}\n')
        self.assertIn('budget exceeded', self.execute("open('asset','ab').write(b'!')", code=1).output)
        self.config.write_text('')
        self.invoke('recover')
        record = core.load_session_manifest(self.root)
        self.assertEqual(record['format_version'], 4)
        self.assertEqual(record['after']['asset']['blocks'][-1], objects.digest(b'tail!'))
        self.invoke('undo')
        self.assertEqual(self.asset.read_bytes(), self.original)

    def test_bounded_reads_detect_growth_and_truncation(self):
        for size in (len(self.original) - 1, len(self.original) + 1):
            stream = io.BytesIO(self.original)
            with patch.object(stream, 'read', wraps=stream.read) as read:
                with self.assertRaisesRegex(ValueError, 'changed during snapshot'):
                    objects.write_blocks(self.root, stream, size)
            self.assertLessEqual(max(call.args[0] for call in read.call_args_list), SIZE)
