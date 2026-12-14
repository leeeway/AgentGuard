import base64
from collections import Counter
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from click.testing import CliRunner
from agentguard.cli import main
from agentguard import audit, core, objects


class Doctor(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.context = self.runner.isolated_filesystem()
        self.context.__enter__()

    def tearDown(self):
        self.context.__exit__(None, None, None)

    def report(self, *options):
        response = self.runner.invoke(main, ['doctor', '--json', *options])
        return response.exit_code, json.loads(response.output)

    def test_uninitialized_does_not_create_files(self):
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertGreater(report['errors'], 0)
        self.assertFalse(Path('.agentguard').exists())

    def test_clean_workspace(self):
        self.runner.invoke(main, ['init'])
        self.assertEqual(self.report()[0], 0)

    def test_audit_checks_all_logs_and_reports_damage_without_payloads(self):
        self.runner.invoke(main, ['init'])
        root = Path.cwd()
        archived, retained, healthy = ('0' * 20 + '-' + letter * 32 for letter in 'abc')
        core.save(root, {'id': retained, 'before': {}, 'after': {}})
        first = audit.initialize(root, archived)
        audit.append(first, 'python', 'PRIVATE_EVENT', 'allowed', [])
        with first.open('ab') as stream:
            stream.write(b'\xff\n{"secret":"PRIVATE_DATA"}\n')
        audit.append(first, 'node', 'spawn', 'blocked', [1])
        second = audit.initialize(root, retained)
        second.write_bytes(b'[' * 2000 + b']' * 2000 + b'\n{')
        audit.initialize(root, healthy)
        (first.parent / 'unmanaged.jsonl').write_text('invalid')
        before = {p.name: p.read_bytes() for p in first.parent.iterdir()}

        with patch.object(audit, 'inspect_log', side_effect=AssertionError('Unexpected log read')):
            self.assertEqual(self.report()[0], 0)
        code, report = self.report('--audit')
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 2)
        rows = [r for r in report['checks'] if r['code'] == 'audit-integrity']
        self.assertEqual([(r['session'], r['level'], r['valid_events'], r['invalid_events'],
                           r['first_invalid_line']) for r in rows], [
            (archived, 'error', 2, 2, 2),
            (retained, 'error', 0, 2, 1),
            (healthy, 'ok', 0, 0, None),
        ])
        self.assertNotIn('PRIVATE', json.dumps(report))
        text = self.runner.invoke(main, ['doctor', '--audit'])
        self.assertEqual(text.exit_code, 1)
        self.assertIn(archived, text.output)
        self.assertIn('Invalid audit events: 2. First invalid event at line 2.', text.output)
        self.assertNotIn('PRIVATE', text.output)
        self.assertEqual(before, {p.name: p.read_bytes() for p in first.parent.iterdir()})

    def test_audit_scope_deduplicates_sessions_and_accepts_legacy_logs_absence(self):
        self.runner.invoke(main, ['init'])
        root = Path.cwd()
        legacy, selected, unrelated = ('0' * 20 + '-' + letter * 32 for letter in 'abc')
        for session in (legacy, selected):
            core.save(root, {'id': session, 'before': {}, 'after': {}})
        self.assertEqual(self.report('--audit')[0], 0)
        self.assertFalse(audit.directory(root).exists())
        path = audit.initialize(root, selected)
        audit.append(path, 'cli', 'launch', 'allowed', [])
        audit.initialize(root, unrelated).write_text('invalid')
        with patch.object(audit, 'inspect_log', wraps=audit.inspect_log) as inspect:
            code, report = self.report('--audit', '--session', selected, '--session', legacy,
                                       '--session', selected)
        self.assertEqual(code, 0)
        self.assertEqual(inspect.call_count, 2)
        self.assertEqual([(r['code'], r['session'], r.get('valid_events')) for r in report['checks']
                          if r['code'].startswith('audit-')], [
            ('audit-inventory', legacy, None), ('audit-integrity', selected, 1),
        ])
        self.assertFalse(audit.path_for(root, legacy).exists())

    def test_audit_rejects_unsafe_logs_even_when_snapshot_storage_is_broken(self):
        self.runner.invoke(main, ['init'])
        root = Path.cwd()
        link, pipe, folder = ('0' * 20 + '-' + letter * 32 for letter in 'abc')
        Path('.agentguard/snapshots').touch()
        audit.directory(root).mkdir()
        Path('outside').touch()
        audit.path_for(root, link).symlink_to(Path('outside').resolve())
        os.mkfifo(audit.path_for(root, pipe))
        audit.path_for(root, folder).mkdir()
        code, report = self.report('--audit')
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 4)
        self.assertEqual([r['session'] for r in report['checks'] if r['code'] == 'audit-integrity'],
                         [link, pipe, folder])

    def test_audit_directory_link_does_not_prevent_snapshot_checks(self):
        self.runner.invoke(main, ['init'])
        root = Path.cwd()
        session = '0' * 20 + '-' + 'a' * 32
        core.save(root, {'id': session, 'before': {}, 'after': {}})
        Path('outside').mkdir()
        audit.directory(root).symlink_to(Path('outside').resolve(), target_is_directory=True)
        code, report = self.report('--audit')
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 1)
        self.assertIn(('audit-storage', 'error'), [(r['code'], r['level']) for r in report['checks']])
        self.assertIn(('snapshot-integrity', 'ok'), [(r['code'], r['level']) for r in report['checks']])

    def test_lock_and_empty_policy_warn_without_repair(self):
        self.runner.invoke(main, ['init'])
        Path('.agentguard/config.toml').write_text('')
        Path('.agentguard/session.lock').touch()
        code, report = self.report()
        self.assertEqual(code, 3)
        self.assertEqual(report['warnings'], 2)
        self.assertTrue(Path('.agentguard/session.lock').exists())

    def test_reports_multiple_corrupt_records_and_valid_session(self):
        self.runner.invoke(main, ['init'])
        self.runner.invoke(main, ['run', '--', sys.executable, '-c', 'pass'])
        folder = Path('.agentguard/snapshots')
        (folder / 'broken-one.json').write_text('{')
        (folder / 'broken-two.json').write_text('[]')
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 2)
        self.assertTrue(any(c['code'] == 'snapshot-integrity' and c['level'] == 'ok' for c in report['checks']))
        self.assertEqual(before, {p.name: p.read_bytes() for p in folder.iterdir()})

    def test_incomplete_session_is_warning(self):
        self.runner.invoke(main, ['init'])
        core.save(Path.cwd(), {'id': '0' * 20 + '-' + 'a' * 32, 'before': {}})
        code, report = self.report()
        self.assertEqual(code, 3)
        self.assertTrue(any(c['code'] == 'incomplete-session' for c in report['checks']))

    def test_session_scope_checks_selected_objects_and_reports_missing_sessions(self):
        self.runner.invoke(main, ['init'])
        root = Path.cwd()
        healthy, damaged, missing = ('0' * 20 + '-' + letter * 32 for letter in 'abc')
        for session, data in ((healthy, b'healthy'), (damaged, b'damaged')):
            entry = {'kind': 'file', 'mode': 0o644, 'data': base64.b64encode(data).decode('ascii')}
            core.save(root, {'id': session, 'before': {}, 'after': {'file': entry}})
        folder = objects.directory(root)
        (folder / objects.digest(b'damaged')).write_bytes(b'corrupt')

        with patch.object(objects, 'verify_object', wraps=objects.verify_object) as verify:
            code, report = self.report('--session', healthy, '--session', healthy)
        self.assertEqual(code, 0)
        verify.assert_called_once_with(folder, objects.digest(b'healthy'))
        self.assertTrue({'configuration', 'workspace-lock', 'object-storage'} <= {row['code'] for row in report['checks']})

        code, report = self.report('--session', healthy, '--session', missing, '--session', damaged)
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 2)
        self.assertEqual([(row['code'], row['level'], row['session']) for row in report['checks'] if 'session' in row], [
            ('snapshot-integrity', 'ok', healthy),
            ('snapshot-integrity', 'error', damaged + '.json'),
            ('snapshot-not-found', 'error', missing),
        ])
        invalid = self.runner.invoke(main, ['doctor', '--session', '../config'])
        self.assertEqual(invalid.exit_code, 1, invalid.output)
        self.assertIn('Invalid snapshot identifier', invalid.output)

    def test_checksum_error_without_disclosing_contents(self):
        self.runner.invoke(main, ['init'])
        Path('secret').write_text('PRIVATE_VALUE')
        self.runner.invoke(main, ['run', '--', sys.executable, '-c', 'pass'])
        (Path('.agentguard/objects') / objects.digest(b'PRIVATE_VALUE')).write_bytes(b'CORRUPT_VALUE')
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertNotIn('PRIVATE_VALUE', json.dumps(report))
        self.assertNotIn('CORRUPT_VALUE', json.dumps(report))

    def test_checks_each_shared_object_once_and_lists_all_issues_by_session(self):
        self.runner.invoke(main, ['init'])
        root = Path.cwd()
        shared_data = b'a' * (2 * 1024 * 1024)
        missing_data = b'missing object'

        def file_entry(data):
            return {'kind': 'file', 'mode': 0o644, 'data': base64.b64encode(data).decode('ascii')}

        first, second, legacy = ('0' * 20 + '-' + suffix * 32 for suffix in 'abc')
        shared_entry = file_entry(shared_data)
        multiline_path = 'two\nlines'
        core.save(root, {'id': first, 'before': {'shared': shared_entry},
                         'after': {'shared': shared_entry.copy(), multiline_path: shared_entry.copy()}})
        core.save(root, {'id': second, 'before': {}, 'after': {},
                         'before_verification': {'shared': shared_entry, 'missing': file_entry(missing_data)}})
        legacy_path = core.snapshot_directory(root) / (legacy + '.json')
        legacy_path.write_text(json.dumps({'id': legacy, 'before': {}, 'after': {'old': file_entry(b'legacy')}}))
        self.assertEqual(self.report()[0], 0)

        shared_id = objects.digest(shared_data)
        missing_id = objects.digest(missing_data)
        folder = objects.directory(root)
        (folder / shared_id).write_bytes(b'b' * len(shared_data))
        (folder / missing_id).unlink()
        with patch.object(objects, 'read', side_effect=AssertionError('Unexpected whole-object read')), \
                patch.object(objects, 'verify_object', wraps=objects.verify_object) as verify, \
                patch.object(objects, 'digest_stream', wraps=objects.digest_stream) as stream:
            code, report = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 2)
        self.assertEqual(Counter(call.args[1] for call in verify.call_args_list), {shared_id: 1, missing_id: 1})
        self.assertEqual(stream.call_count, 1)
        integrity = {row['session']: row for row in report['checks'] if row['code'] == 'snapshot-integrity'}
        self.assertEqual(integrity[legacy]['level'], 'ok')
        bad_hash, = integrity[first + '.json']['object_issues']
        self.assertEqual(bad_hash['object'], shared_id)
        self.assertIn('checksum mismatch', bad_hash['message'])
        self.assertEqual(bad_hash['references'], [
            {'snapshot': 'before', 'path': 'shared'},
            {'snapshot': 'after', 'path': 'shared'},
            {'snapshot': 'after', 'path': multiline_path},
        ])
        issues = {issue['object']: issue for issue in integrity[second + '.json']['object_issues']}
        self.assertEqual(set(issues), {shared_id, missing_id})
        self.assertEqual(issues[shared_id]['message'], bad_hash['message'])
        self.assertEqual(issues[shared_id]['references'], [{'snapshot': 'before-verification', 'path': 'shared'}])
        self.assertIn('Missing or unsafe', issues[missing_id]['message'])
        self.assertEqual(issues[missing_id]['references'], [{'snapshot': 'before-verification', 'path': 'missing'}])

        text = self.runner.invoke(main, ['doctor', '--session', first])
        self.assertEqual(text.exit_code, 1, text.output)
        self.assertIn(f'after {json.dumps(multiline_path)} ({shared_id})', text.output)
        self.assertNotIn(multiline_path, text.output)

    def test_storage_file_instead_of_directory(self):
        self.runner.invoke(main, ['init'])
        Path('.agentguard/snapshots').touch()
        Path('.agentguard/objects').touch()
        code, report = self.report()
        self.assertEqual(code, 1)
        self.assertEqual(report['errors'], 2)
