import json
from pathlib import Path
import shlex
import sys
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard import core, objects
from agentguard.cli import main


class VerificationSteps(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        workspace = self.runner.isolated_filesystem()
        workspace.__enter__()
        self.addCleanup(workspace.__exit__, None, None, None)
        self.root = Path.cwd()
        self.invoke('init')
        self.source = Path('source')
        self.source.write_text('before')
        self.config = Path('.agentguard/config.toml')

    def invoke(self, *args, code=0):
        result = self.runner.invoke(main, list(args))
        self.assertEqual(result.exit_code, code, result.output[:500])
        return result.output

    def report(self, *args, code=0):
        return json.loads(self.invoke(*args, '--json', code=code))

    def session(self, *checks, flags=(), code=0):
        prefix = 'from pathlib import Path; p = Path("source"); '
        args = ['run', '--verify-checkpoint', *flags]
        for check in checks:
            args.extend(['--verify', shlex.join([sys.executable, '-c', prefix + check])])
        self.invoke(*args, '--', sys.executable, '-c', prefix + "p.write_text('agent')", code=code)
        return core.load_session_manifest(self.root)

    def test_round_trip_preview_status_and_empty_step(self):
        record = self.session("p.write_text('one')", 'pass', "p.write_text('three')")
        self.assertEqual(record['format_version'], 6)
        stages = ['before', 'before-verification', 'after-verification-1', 'after-verification-2', 'after']
        values = ['before', 'agent', 'one', 'one', 'three']
        self.assertEqual(self.report('history')[0]['checkpoints'], stages[1:-1])
        with patch('agentguard.cli.subprocess.run') as launch:
            for command, direction, indices in [('undo', -1, range(4, 0, -1)), ('redo', 1, range(4))]:
                for i in indices:
                    target = i + direction
                    preview = self.report(command, '--step', '--dry-run')
                    self.assertEqual((preview['from_snapshot'], preview['to_snapshot']), (stages[i], stages[target]))
                    self.assertEqual(preview['paths'], [] if values[i] == values[target] else ['source'])
                    self.assertEqual(self.source.read_text(), values[i])
                    self.invoke(command, '--step', '--expect-fingerprint', preview['fingerprint'])
                    self.assertEqual(self.source.read_text(), values[target])
                    row = self.report('history')[0]
                    self.assertEqual(row['active_checkpoint'], stages[target] if 0 < target < 4 else None)
            launch.assert_not_called()
        self.assertEqual(core.load_session_manifest(self.root)['verification'], record['verification'])

    def test_intermediate_only_changes_inspection_and_full_restore(self):
        record = self.session("Path('created').write_text('one')", "Path('created').unlink()", "p.write_text('last')")
        session = record['id']
        self.assertEqual(self.invoke('diff', '--phase', 'verification-2'), 'deleted: "created"\n')
        self.assertEqual(self.invoke('diff', '--phase', 'verification'), 'modified: "source"\n')
        self.assertEqual(self.invoke('show', '--snapshot', 'after-verification-1', 'created'), 'one')
        self.assertEqual(self.invoke('show', '--snapshot', 'after-verification-3', 'source'), 'last')
        self.assertEqual(self.report('history', '--phase', 'verification-1')[0]['matched_paths'], ['created'])
        self.assertEqual(self.invoke('compare', session, session, '--from-snapshot', 'after-verification-1',
                                     '--to-snapshot', 'after-verification-2'), 'deleted: "created"\n')
        self.invoke('undo', '--step')
        self.invoke('undo', '--step')
        self.assertEqual([r['path'] for r in self.report('status')['changes']], ['created', 'source'])
        self.assertEqual(self.report('history')[0]['remaining_paths'], 2)
        self.invoke('drift', '--snapshot', 'after-verification-1', '--exit-code')
        self.assertEqual(self.report('undo')['to_snapshot'], 'before')
        self.assertEqual(self.source.read_text(), 'before')
        self.assertFalse(Path('created').exists())
        self.invoke('redo', '--step')
        self.assertEqual(self.report('redo')['to_snapshot'], 'after')
        self.assertEqual(self.source.read_text(), 'last')

    def test_failure_stops_sequence_and_automatic_rollback_can_be_redone(self):
        record = self.session("p.write_text('one')", "p.write_text('failed'); raise SystemExit(7)",
                              "Path('skipped').touch()", flags=('--rollback-on-failure', '--incremental'), code=7)
        self.assertEqual(record['verification']['exit_codes'], [0, 7])
        self.assertEqual(record['automatic_rollback'], 'restored')
        self.assertNotIn('after_verification_2', record)
        self.assertFalse(Path('skipped').exists())
        self.invoke('diff', '--phase', 'verification-3', code=1)
        self.invoke('diff', '--phase', 'verification-0', code=2)
        self.invoke('show', '--snapshot', 'after-verification-3', 'source', code=1)
        for value in ('agent', 'one', 'failed'):
            self.invoke('redo', '--step')
            self.assertEqual(self.source.read_text(), value)
        self.invoke('undo', '--step')
        self.assertEqual(self.source.read_text(), 'one')

    def test_profile_keeps_double_digit_checkpoints_in_command_order(self):
        checks = [shlex.join([sys.executable, '-c', f"open('source', 'w').write('{i}')"])
                  for i in range(1, 12)]
        with self.config.open('a') as stream:
            stream.write('\n[profiles.many]\nverify_checkpoint = true\nverify = ' + json.dumps(checks))
        self.invoke('run', '--profile', 'many', '--', sys.executable, '-c', 'pass')
        self.assertEqual(self.report('undo', '--step')['to_snapshot'], 'after-verification-10')
        self.assertEqual(self.source.read_text(), '10')
        self.assertEqual(self.report('undo', '--step')['to_snapshot'], 'after-verification-9')
        self.assertEqual(self.source.read_text(), '9')

    def test_budget_failure_before_third_command_retains_last_safe_checkpoint(self):
        with self.config.open('a') as stream:
            stream.write('\nmax_file_bytes = 8\n')
        record = self.session("p.write_text('one')", "p.write_text('over the limit')",
                              "Path('skipped').touch()", code=1)
        self.assertNotIn('after', record)
        self.assertFalse(Path('skipped').exists())
        self.assertEqual(self.invoke('show', '--snapshot', 'after-verification-1', 'source'), 'one')
        self.assertEqual(record['verification']['exit_codes'], [0])
        self.invoke('undo', '--step', code=1)
        self.config.write_text('')
        self.invoke('recover')
        self.invoke('undo', '--step', code=1)
        self.invoke('diff', '--phase', 'verification-2', code=1)
        self.invoke('undo')
        self.assertEqual(self.source.read_text(), 'before')

    def test_block_checkpoint_survives_gc_export_and_reports_corruption(self):
        record = self.session("p.write_bytes(b'x' * 1048577)", "p.write_text('last')", flags=('--incremental',))
        first = record['after_verification_1']['source']
        self.assertIn('after_verification_1', record['incremental_scans'])
        self.invoke('gc')
        self.invoke('export', '--snapshot', 'after-verification-1', 'snapshot.tar')
        self.invoke('verify-export', '--snapshot', 'after-verification-1', 'snapshot.tar')
        self.invoke('undo', '--step')
        self.assertEqual(self.source.stat().st_size, 1048577)
        self.invoke('pin')
        self.invoke('redo', '--step')
        self.assertEqual(core.load_session_manifest(self.root)['after_verification_1']['source'], first)
        (objects.directory(self.root) / first['blocks'][0]).unlink()
        report = self.report('doctor', code=1)
        issue, = next(r['object_issues'] for r in report['checks'] if 'object_issues' in r)
        self.assertEqual(issue['references'], [{'snapshot': 'after-verification-1', 'path': 'source'}])
        self.invoke('gc', code=1)
        self.invoke('undo', '--step', code=1)
        self.assertEqual(self.source.read_text(), 'last')

    def test_stale_plan_and_conflict_leave_all_files_intact(self):
        record = self.session("p.write_text('one')", "p.write_text('two'); Path('artifact').touch()")
        path = core.snapshot_directory(self.root) / (record['id'] + '.json')
        preview = self.report('undo', '--step', '--dry-run')
        args = ['undo', '--step', '--expect-fingerprint', preview['fingerprint']]
        record['after_verification_1']['source']['object'] = objects.write(self.root, b'new')
        path.write_text(json.dumps(record))
        self.assertIn('fingerprint changed', self.invoke(*args, code=1))
        self.source.write_text('human')
        self.assertEqual(self.report('undo', '--step', code=1)['conflicts'], ['source'])
        self.assertTrue(Path('artifact').exists())
        self.assertEqual(core.load_session_manifest(self.root), record)

    def test_malformed_sequence_and_legacy_aggregate_checkpoints(self):
        record = self.session("p.write_text('one')", "p.write_text('two')", "p.write_text('three')")
        path = core.snapshot_directory(self.root) / (record['id'] + '.json')
        for update in ({'at_checkpoint': 'after_verification_3'}, {'format_version': 3},
                       {'after_verification_0': {}}, {'after_verification_2': []}):
            path.write_text(json.dumps(dict(record, **update)))
            self.invoke('gc', code=1)
        del record['after_verification_1']
        path.write_text(json.dumps(record))
        self.invoke('undo', '--step', code=1)
        del record['after_verification_2']
        record['format_version'] = 3
        path.write_text(json.dumps(record))
        self.invoke('diff', '--phase', 'verification-1', code=1)
        self.assertEqual(self.report('undo', '--step')['to_snapshot'], 'before-verification')
        self.assertEqual(self.source.read_text(), 'agent')
