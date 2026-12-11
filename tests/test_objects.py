import base64
import json
from pathlib import Path
import sys
import tarfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard import core, objects
from agentguard.cli import main


class ObjectStore(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.context = self.runner.isolated_filesystem()
        self.context.__enter__()
        self.runner.invoke(main, ['init'])

    def tearDown(self):
        self.context.__exit__(None, None, None)

    def run_script(self, code='pass'):
        result = self.runner.invoke(main, ['run', '--', sys.executable, '-c', code])
        self.assertEqual(result.exit_code, 0, result.output)

    def test_identical_files_and_sessions_share_one_object(self):
        Path('a').write_bytes(b'x' * 100000)
        Path('b').write_bytes(b'x' * 100000)
        self.run_script()
        self.run_script()
        files = list(Path('.agentguard/objects').iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_size, 100000)
        for path in Path('.agentguard/snapshots').glob('*.json'):
            record = json.loads(path.read_text())
            self.assertEqual(record['format_version'], 2)
            self.assertNotIn('data', record['before']['a'])
            self.assertLess(path.stat().st_size, 3000)

    def test_legacy_record_loads_and_restores(self):
        record = {'id': '0' * 20 + '-' + 'a' * 32,
                  'before': {'a': {'kind': 'file', 'mode': 0o644, 'data': base64.b64encode(b'legacy').decode()}},
                  'after': {}}
        folder = Path('.agentguard/snapshots')
        folder.mkdir()
        (folder / (record['id'] + '.json')).write_text(json.dumps(record))
        objects.write(Path.cwd(), b'legacy')
        usage = json.loads(self.runner.invoke(main, ['storage', '--json']).output)
        self.assertEqual(usage['snapshots']['logical_file_bytes'], 6)
        self.assertEqual(usage['objects']['retained'], {'count': 1, 'bytes': 6})
        self.assertEqual(usage['objects']['reclaimable'], {'count': 0, 'bytes': 0})
        self.assertEqual(objects.collect(Path.cwd()), (0, 0))
        extracted = self.runner.invoke(main, ['show', '--snapshot', 'before', 'a'])
        self.assertEqual(extracted.exit_code, 0, extracted.output)
        self.assertEqual(extracted.stdout_bytes, b'legacy')
        exported = self.runner.invoke(main, ['export', '--snapshot', 'before', 'legacy.tar'])
        self.assertEqual(exported.exit_code, 0, exported.output)
        with tarfile.open('legacy.tar') as archive, archive.extractfile('a') as saved:
            self.assertEqual(saved.read(), b'legacy')
        verified = self.runner.invoke(main, ['verify-export', '--snapshot', 'before', 'legacy.tar'])
        self.assertEqual(verified.exit_code, 0, verified.output)
        diff = self.runner.invoke(main, ['diff', '--contents'])
        self.assertEqual(diff.exit_code, 0, diff.output)
        self.assertIn('-legacy', diff.output)
        result = self.runner.invoke(main, ['undo'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(Path('a').read_text(), 'legacy')
        self.assertTrue(core.records(Path.cwd())[0]['undone'])

    def test_storage_reports_shared_and_checkpoint_objects_without_reading_them(self):
        def entry(data):
            return {'kind': 'file', 'mode': 0o644, 'data': base64.b64encode(data).decode()}

        shared = entry(b'same')
        record = {
            'id': '0' * 20 + '-' + 'a' * 32,
            'before': {'a': shared, 'b': shared.copy()},
            'before_verification': {'a': entry(b'checkpoint'), 'b': shared.copy()},
            'after': {'a': shared.copy(), 'b': shared.copy()},
        }
        root = Path.cwd()
        core.save(root, record)
        unused = objects.write(root, b'unused')
        object_dir = objects.directory(root)
        (object_dir / 'ignored.tmp').write_bytes(b'temporary')
        manifest = core.snapshot_directory(root) / (record['id'] + '.json')
        manifest_bytes = manifest.stat().st_size
        original_open = Path.open

        def open_metadata_only(path, *args, **kwargs):
            self.assertNotEqual(path.parent, object_dir, 'Storage report opened a content object')
            return original_open(path, *args, **kwargs)

        with patch.object(Path, 'open', open_metadata_only):
            result = self.runner.invoke(main, ['storage', '--json'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output), {
            'snapshots': {'count': 1, 'bytes': manifest_bytes, 'logical_file_bytes': 30},
            'objects': {
                'retained': {'count': 2, 'bytes': 14},
                'reclaimable': {'count': 1, 'bytes': 6},
            },
            'total_bytes': manifest_bytes + 20,
        })
        self.assertEqual(objects.collect(root), (1, 6))
        self.assertTrue((object_dir / unused).exists())

    def test_gc_after_retention_preserves_referenced_content(self):
        config = Path('.agentguard/config.toml')
        config.write_text(config.read_text().replace('max_history = 30', 'max_history = 1'))
        Path('a').write_text('first')
        self.run_script("from pathlib import Path; Path('a').write_text('second')")
        self.run_script("from pathlib import Path; Path('a').write_text('third')")
        self.assertEqual(len(core.records(Path.cwd())), 1)
        self.assertEqual(objects.collect(Path.cwd()), (1, 5))
        result = self.runner.invoke(main, ['gc', '--dry-run'])
        self.assertIn('Would remove 1', result.output)
        self.assertEqual(len(list(Path('.agentguard/objects').iterdir())), 3)
        self.assertEqual(self.runner.invoke(main, ['gc']).exit_code, 0)
        self.assertEqual(len(list(Path('.agentguard/objects').iterdir())), 2)
        self.assertEqual(self.runner.invoke(main, ['undo']).exit_code, 0)
        self.assertEqual(Path('a').read_text(), 'second')

    def test_gc_fingerprint_binds_candidate_ids_and_sizes(self):
        root = Path.cwd()
        folder = objects.directory(root)
        first = objects.write(root, b'first')

        def preview():
            result = self.runner.invoke(main, ['gc', '--dry-run', '--json'])
            self.assertEqual(result.exit_code, 0, result.output)
            return json.loads(result.output)

        initial = preview()
        self.assertEqual(initial['candidates'], [{'object': first, 'bytes': 5}])
        self.assertEqual(initial['candidate_bytes'], 5)
        self.assertEqual(initial['removed_count'], 0)
        self.assertTrue(initial['dry_run'])
        self.assertRegex(initial['fingerprint'], '^[0-9a-f]{64}$')
        self.assertEqual(preview(), initial)

        (folder / first).unlink()
        second = objects.write(root, b'other')
        stale = self.runner.invoke(main, ['gc', '--expect-fingerprint', initial['fingerprint']])
        self.assertEqual(stale.exit_code, 1, stale.output)
        self.assertIn('GC fingerprint changed', stale.output)
        self.assertTrue((folder / second).exists())

        updated = preview()
        self.assertEqual(updated['candidate_bytes'], initial['candidate_bytes'])
        (folder / second).write_bytes(b'other plus')
        stale = self.runner.invoke(main, ['gc', '--expect-fingerprint', updated['fingerprint']])
        self.assertEqual(stale.exit_code, 1, stale.output)
        self.assertTrue((folder / second).exists())

        result = self.runner.invoke(main, ['gc', '--json', '--expect-fingerprint', preview()['fingerprint']])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output), {
            'candidates': [{'object': second, 'bytes': 10}], 'candidate_bytes': 10,
            'dry_run': False, 'removed_count': 1,
        })
        self.assertFalse((folder / second).exists())

    def test_corrupt_object_prevents_undo_and_gc(self):
        Path('a').write_text('before')
        self.run_script("from pathlib import Path; Path('a').write_text('after')")
        unused = objects.write(Path.cwd(), b'unreferenced')
        preview = self.runner.invoke(main, ['gc', '--dry-run', '--json'])
        self.assertEqual(preview.exit_code, 0, preview.output)
        fingerprint = json.loads(preview.output)['fingerprint']
        (Path('.agentguard/objects') / objects.digest(b'before')).write_bytes(b'corrupt')
        for command in (['undo'], ['gc'], ['gc', '--expect-fingerprint', fingerprint]):
            result = self.runner.invoke(main, command)
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn('checksum mismatch', result.output)
        self.assertEqual(Path('a').read_text(), 'after')
        self.assertTrue((Path('.agentguard/objects') / unused).exists())

    def test_missing_and_symlink_objects_fail_closed(self):
        Path('a').write_text('content')
        self.run_script()
        path = Path('.agentguard/objects') / objects.digest(b'content')
        path.unlink()
        self.assertNotEqual(self.runner.invoke(main, ['history']).exit_code, 0)
        self.assertNotEqual(self.runner.invoke(main, ['storage']).exit_code, 0)
        path.symlink_to(Path('a').resolve())
        self.assertNotEqual(self.runner.invoke(main, ['history']).exit_code, 0)
        self.assertNotEqual(self.runner.invoke(main, ['storage']).exit_code, 0)

    def test_gc_respects_session_lock(self):
        name = objects.write(Path.cwd(), b'unused')
        Path('.agentguard/session.lock').touch()
        self.assertNotEqual(self.runner.invoke(main, ['gc']).exit_code, 0)
        self.assertNotEqual(self.runner.invoke(main, ['storage']).exit_code, 0)
        self.assertTrue((Path('.agentguard/objects') / name).exists())
