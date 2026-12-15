import json
from pathlib import Path
import shlex
import sys
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard import core, objects
from agentguard.cli import main


class StepRestore(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        workspace = self.runner.isolated_filesystem()
        workspace.__enter__()
        self.addCleanup(workspace.__exit__, None, None, None)
        self.root = Path.cwd()
        self.invoke('init')
        Path('source').write_text('original')

    def invoke(self, *args, code=0):
        result = self.runner.invoke(main, list(args))
        self.assertEqual(result.exit_code, code, result.output)
        return result.output

    def report(self, *args, code=0):
        return json.loads(self.invoke(*args, '--json', code=code))

    def session(self, agent="Path('source').write_text('agent')",
                verify="Path('source').write_text('checked'); Path('artifact').touch()",
                flags=(), code=0):
        prefix = 'from pathlib import Path; '
        command = shlex.join([sys.executable, '-c', prefix + verify])
        self.invoke('run', *flags, '--verify-checkpoint', '--verify', command,
                    '--', sys.executable, '-c', prefix + agent, code=code)
        return core.load_session_manifest(self.root)

    def test_round_trip_preserves_history_and_reports_active_phase(self):
        record = self.session()
        preview = self.report('undo', '--step', '--dry-run')
        self.assertEqual(preview['from_snapshot'], 'after')
        self.assertEqual(preview['to_snapshot'], 'before-verification')
        self.assertEqual(preview['paths'], ['artifact', 'source'])
        self.assertEqual(core.load_session_manifest(self.root), record)
        self.assertEqual(Path('source').read_text(), 'checked')
        self.invoke('undo', '--step', '--session', record['id'], '--expect-fingerprint', preview['fingerprint'])
        self.assertEqual(Path('source').read_text(), 'agent')
        self.assertFalse(Path('artifact').exists())
        row, = self.report('history', '--state', 'at-checkpoint')
        self.assertEqual(row['remaining_paths'], 1)
        self.assertEqual(row['redo_paths'], ['artifact', 'source'])
        self.assertIn('at-checkpoint', row['retention_reasons'])
        status = self.report('status')
        self.assertEqual(status['session']['state'], 'at-checkpoint')
        self.assertEqual([c['path'] for c in status['changes']], ['source'])
        self.assertIn('artifact', self.invoke('diff'))
        self.assertEqual(self.report('undo', '--step')['to_snapshot'], 'before')
        self.assertEqual(Path('source').read_text(), 'original')
        self.assertEqual(self.report('history')[0]['state'], 'undone')
        with patch('agentguard.cli.subprocess.run') as launch:
            plan = self.report('redo', '--step', '--dry-run')
            self.assertEqual(plan['paths'], ['source'])
            self.invoke('redo', '--step', '--expect-fingerprint', plan['fingerprint'])
            self.assertEqual(Path('source').read_text(), 'agent')
            self.assertEqual(self.report('redo', '--step')['to_snapshot'], 'after')
            launch.assert_not_called()
        self.assertEqual(Path('source').read_text(), 'checked')
        self.assertTrue(Path('artifact').exists())
        final = core.load_session_manifest(self.root)
        for key in ('before', 'after', 'before_verification', 'verification', 'exit_code', 'format_version'):
            self.assertEqual(final[key], record[key])
        self.assertEqual(final['redo_count'], 2)

    def test_zero_net_change_and_checkpoint_only_directory(self):
        self.session("Path('d').mkdir(); Path('d/out').write_text('only here')",
                     "Path('d/out').unlink(); Path('d').rmdir()")
        self.assertEqual(self.report('diff')['changes'], [])
        self.invoke('undo', '--step')
        self.assertEqual(Path('d/out').read_text(), 'only here')
        self.assertEqual(self.report('history')[0]['remaining_paths'], 2)
        Path('d/extra').touch()
        conflict = self.report('undo', code=1)
        self.assertEqual(conflict['conflicts'], ['d/extra'])
        self.assertEqual(conflict['from_snapshot'], 'before-verification')
        self.assertTrue(Path('d/out').is_file())
        Path('d/extra').unlink()
        self.invoke('undo')
        self.assertFalse(Path('d').exists())
        self.invoke('redo', '--step')
        self.assertEqual(Path('d/out').read_text(), 'only here')
        self.invoke('redo')
        self.assertFalse(Path('d').exists())

    def test_conflicts_and_fingerprints_guard_phase_and_checkpoint(self):
        record = self.session()
        plan = self.report('undo', '--step', '--dry-run')
        args = ['--expect-fingerprint', plan['fingerprint']]
        self.assertIn('fingerprint changed', self.invoke('undo', *args, code=1))
        Path('source').write_text('human')
        conflict = self.report('undo', '--step', *args, code=1)
        self.assertEqual(conflict['conflicts'], ['source'])
        self.assertTrue(Path('artifact').exists())
        self.assertEqual(core.load_session_manifest(self.root), record)
        Path('source').write_text('checked')
        path = core.snapshot_directory(self.root) / (record['id'] + '.json')
        record['before_verification']['source']['object'] = objects.write(self.root, b'new checkpoint')
        path.write_text(json.dumps(record))
        self.assertIn('fingerprint changed', self.invoke('undo', '--step', *args, code=1))
        self.invoke('undo', '--step')
        self.assertEqual(Path('source').read_text(), 'new checkpoint')
        Path('source').write_text('edited after step')
        for command in ('undo', 'redo'):
            self.assertEqual(self.report(command, '--step', code=1)['conflicts'], ['source'])
        self.assertFalse(Path('artifact').exists())

    def test_partial_state_and_incompatible_options_are_rejected(self):
        self.session()
        self.invoke('undo', '--step', '--all', code=2)
        for command in ('undo', 'redo'):
            self.invoke(command, '--step', '--path', 'source', code=2)
        self.invoke('undo', '--path', 'source')
        for command in ('undo', 'redo'):
            self.assertIn('partial', self.invoke(command, '--step', code=1))
        self.invoke('redo')
        self.invoke('undo', '--step')
        for command in ('undo', 'redo'):
            self.invoke(command, '--path', 'source', code=2)
        self.assertEqual(Path('source').read_text(), 'agent')

    def test_no_checkpoint_and_recovered_sessions_are_rejected(self):
        self.invoke('run', '--', sys.executable, '-c', 'pass')
        self.assertIn('verification checkpoint', self.invoke('undo', '--step', code=1))
        record = self.session()
        record['recovered_at'] = record['finished_at']
        (core.snapshot_directory(self.root) / (record['id'] + '.json')).write_text(json.dumps(record))
        self.assertIn('recovery', self.invoke('undo', '--step', code=1))
        self.assertEqual(Path('source').read_text(), 'checked')

    def test_empty_verification_step_still_has_a_redo_destination(self):
        self.session(verify='pass')
        self.assertEqual(self.report('undo', '--step')['paths'], [])
        self.assertEqual(self.report('history')[0]['state'], 'at-checkpoint')
        self.assertEqual(self.report('redo')['to_snapshot'], 'after')
        self.assertEqual(self.report('history')[0]['state'], 'complete')

    def test_checkpoint_is_retained_and_block_storage_survives_pin_and_gc(self):
        Path('big').write_bytes(b'x' * (objects.BLOCK_SIZE + 1))
        record = self.session("Path('big').write_bytes(b'y' * 1048577)",
                              "Path('big').unlink()", flags=('--incremental',))
        self.assertEqual(record['format_version'], 4)
        self.invoke('undo', '--step')
        self.assertEqual(core.load_session_manifest(self.root)['format_version'], 5)
        self.invoke('pin')
        self.invoke('unpin')
        self.invoke('run', '--', sys.executable, '-c', 'pass')
        self.invoke('run', '--', sys.executable, '-c', 'pass')
        config = Path('.agentguard/config.toml')
        config.write_text(config.read_text().replace('max_history = 30', 'max_history = 1'))
        report = self.report('prune')
        self.assertEqual(report['removed_count'], 1)
        self.assertIn({'id': record['id'], 'reasons': ['at-checkpoint']}, report['protected'])
        self.invoke('gc')
        self.invoke('doctor')
        self.invoke('redo', '--session', record['id'])
        saved = core.load_session_manifest(self.root, record['id'])
        self.assertEqual(saved['format_version'], 4)
        self.assertEqual(saved['before_verification'], record['before_verification'])
        self.assertFalse(Path('big').exists())

    def test_inconsistent_checkpoint_metadata_fails_closed(self):
        self.session()
        self.invoke('undo', '--step')
        record = core.load_session_manifest(self.root)
        path = core.snapshot_directory(self.root) / (record['id'] + '.json')
        for update in ({'undone': True}, {'restored_paths': ['source']}, {'at_checkpoint': False},
                       {'format_version': 3}, {'recovered_at': 'later'}):
            with self.subTest(update=update):
                path.write_text(json.dumps(dict(record, **update)))
                self.invoke('redo', '--step', code=1)
                self.assertEqual(Path('source').read_text(), 'agent')
