import base64
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile
import unittest
from unittest.mock import patch

from click.testing import CliRunner
from agentguard.cli import main
from agentguard import core, objects


class Inspection(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.context = self.runner.isolated_filesystem()
        self.context.__enter__()
        self.runner.invoke(main, ['init'])

    def tearDown(self):
        self.context.__exit__(None, None, None)

    def run_script(self, script, code=0):
        result = self.runner.invoke(main, ['run', '--', sys.executable, '-c', script])
        self.assertEqual(result.exit_code, code, result.output)

    def test_history_metadata_and_undone_state(self):
        self.run_script("from pathlib import Path; Path('a').write_text('secret'); raise SystemExit(7)", 7)
        result = self.runner.invoke(main, ['history', '--json'])
        row = json.loads(result.output)[0]
        self.assertEqual(row['exit_code'], 7)
        self.assertEqual(row['changed_paths'], 1)
        self.assertTrue(row['started_at'])
        self.assertTrue(row['finished_at'])
        self.assertNotIn('secret', result.output)
        self.runner.invoke(main, ['undo'])
        self.assertEqual(json.loads(self.runner.invoke(main, ['history', '--json']).output)[0]['state'], 'undone')

    def test_history_filters_before_limit_and_keeps_undone_sessions(self):
        Path('src/nested').mkdir(parents=True)
        self.run_script("from pathlib import Path; Path('src/nested/a').touch(); Path('exact').touch()")
        first = core.load_session_manifest(Path.cwd())['id']
        undone = self.runner.invoke(main, ['undo'])
        self.assertEqual(undone.exit_code, 0, undone.output)
        self.run_script("from pathlib import Path; Path('src-extra').mkdir(); Path('src-extra/a').touch()")

        with patch.object(objects, 'read', side_effect=AssertionError('Unexpected object read')):
            result = self.runner.invoke(main, ['history', '--json', '--limit', '1', '--path', 'exact',
                                               '--under', 'src', '--under', 'src/nested'])
        self.assertEqual(result.exit_code, 0, result.output)
        [row] = json.loads(result.output)
        self.assertEqual(row['id'], first)
        self.assertEqual(row['state'], 'undone')
        self.assertEqual(row['matched_paths'], ['exact', 'src/nested/a'])
        self.assertEqual(row['matched_phase'], 'session')
        exact_dir = self.runner.invoke(main, ['history', '--json', '--path', 'src'])
        self.assertEqual(exact_dir.exit_code, 0, exact_dir.output)
        self.assertEqual(json.loads(exact_dir.output), [])
        invalid = self.runner.invoke(main, ['history', '--under', '../src'])
        self.assertEqual(invalid.exit_code, 1, invalid.output)
        self.assertIn('workspace-relative path', invalid.output)

    def test_history_combines_state_profile_and_failure_filters_with_path_filters(self):
        root = Path.cwd()
        config = root / '.agentguard/config.toml'
        config.write_text('[profiles.ci]\n[profiles.other]\n')
        Path('src').mkdir()
        script = "from pathlib import Path; Path('src/file').write_text('recorded'); raise SystemExit(7)"
        result = self.runner.invoke(main, ['run', '--profile', 'ci', '--', sys.executable, '-c', script])
        self.assertEqual(result.exit_code, 7, result.output)
        failed = core.load_session_manifest(root)['id']
        undone = self.runner.invoke(main, ['undo'])
        self.assertEqual(undone.exit_code, 0, undone.output)

        result = self.runner.invoke(main, ['run', '--profile', 'ci', '--', sys.executable, '-c', 'pass'])
        self.assertEqual(result.exit_code, 0, result.output)
        result = self.runner.invoke(main, ['run', '--profile', 'other', '--', sys.executable, '-c', script])
        self.assertEqual(result.exit_code, 7, result.output)
        other = core.load_session_manifest(root)['id']
        incomplete = '9' * 20 + '-' + 'a' * 32
        core.save(root, {'id': incomplete, 'before': {}, 'profile': 'ci'})
        config.write_text('')

        def rows(*options):
            result = self.runner.invoke(main, ['history', '--json', *options])
            self.assertEqual(result.exit_code, 0, result.output)
            return json.loads(result.output)

        with patch.object(objects, 'read', side_effect=AssertionError('Unexpected object read')):
            [match] = rows('--failed', '--profile', 'ci', '--state', 'undone', '--under', 'src', '--limit', '1')
            self.assertEqual(match['id'], failed)
            self.assertEqual(match['matched_paths'], ['src/file'])
            self.assertEqual([r['id'] for r in rows('--state', 'incomplete', '--state', 'undone')],
                             [incomplete, failed])
            self.assertEqual([r['id'] for r in rows('--failed', '--profile', 'ci', '--profile', 'other')],
                             [other, failed])
            self.assertEqual(rows('--failed', '--state', 'incomplete'), [])

    def test_diff_contents_are_opt_in_and_use_recorded_data(self):
        Path('a').write_text('before\n')
        self.run_script("from pathlib import Path; Path('a').write_text('SECRET_AFTER\\n')")
        Path('a').write_text('human later')
        summary = self.runner.invoke(main, ['diff'])
        self.assertIn('modified: "a"', summary.output)
        self.assertNotIn('SECRET_AFTER', summary.output)
        diff = self.runner.invoke(main, ['diff', '--contents'])
        self.assertIn('-before', diff.output)
        self.assertIn('+SECRET_AFTER', diff.output)
        self.assertNotIn('human later', diff.output)

    def test_session_selection_and_path_filter(self):
        self.run_script("from pathlib import Path; Path('a').write_text('one'); "
                        "Path('a').chmod(0o640); Path('b').write_text('two')")
        first = core.records(Path.cwd())[0]['id']
        self.run_script("from pathlib import Path; Path('a').chmod(0o600); Path('c').touch()")
        result = self.runner.invoke(main, ['diff', '--session', first, '--path', 'a'])
        self.assertEqual(result.output, 'added: "a"\n')
        result = self.runner.invoke(main, ['diff', '--json', '--session', first, '--path', 'a'])
        self.assertEqual(json.loads(result.output), {
            'session': first,
            'phase': 'session',
            'changes': [{'path': 'a', 'change': 'added', 'before': None,
                         'after': {'kind': 'file', 'mode': 0o640}}],
        })
        self.assertNotEqual(self.runner.invoke(main, ['diff', '--session', 'missing']).exit_code, 0)
        self.assertNotEqual(self.runner.invoke(main, ['diff', '--path', 'missing']).exit_code, 0)
        self.assertEqual(len(json.loads(self.runner.invoke(main, ['history', '--json', '--limit', '1']).output)), 1)

    def test_compare_reads_only_selected_snapshots_and_changed_contents(self):
        self.run_script("from pathlib import Path; Path('a').write_text('first'); Path('b').write_text('old')")
        Path('a').write_text('between runs')
        Path('b').write_text('also changed')
        self.run_script("from pathlib import Path; Path('a').write_text('latest')")
        root = Path.cwd()
        first, second = core.records(root, contents=False)
        Path('a').write_text('live edit')
        (core.snapshot_directory(root) / ('9' * 20 + '-' + 'b' * 32 + '.json')).write_text('invalid')
        args = ['compare', first['id'], second['id'], '--to-snapshot', 'before', '--path', 'a', '--json']
        with patch.object(objects, 'read', wraps=objects.read) as read:
            summary = self.runner.invoke(main, args)
            self.assertEqual(summary.exit_code, 0, summary.output)
            read.assert_not_called()
            detail = self.runner.invoke(main, [*args, '--contents'])
            self.assertEqual(detail.exit_code, 0, detail.output)
            self.assertEqual([call.args[1] for call in read.call_args_list],
                             [objects.digest(b'first'), objects.digest(b'between runs')])
        report = json.loads(summary.output)
        self.assertEqual(report['from'], {'session': first['id'], 'snapshot': 'after', 'snapshot_excludes': []})
        self.assertEqual(report['to'], {'session': second['id'], 'snapshot': 'before', 'snapshot_excludes': []})
        self.assertEqual([(row['path'], row['change']) for row in report['changes']], [('a', 'modified')])
        self.assertNotIn('patch', report['changes'][0])
        self.assertIn('+between runs', json.loads(detail.output)['changes'][0]['patch'])
        self.assertEqual(Path('a').read_text(), 'live edit')

    def test_compare_recognizes_identical_legacy_and_object_file_contents(self):
        Path('same').write_bytes(b'unchanged')
        Path('same').chmod(0o644)
        Path('mode').write_bytes(b'unchanged')
        Path('mode').chmod(0o600)
        legacy_id = '0' * 20 + '-' + 'a' * 32
        legacy_file = {'kind': 'file', 'mode': 0o644, 'data': base64.b64encode(b'unchanged').decode()}
        legacy = {'id': legacy_id, 'before': {}, 'after': {'same': legacy_file, 'mode': legacy_file}}
        folder = core.snapshot_directory(Path.cwd())
        folder.mkdir()
        (folder / (legacy_id + '.json')).write_text(json.dumps(legacy))
        self.run_script('pass')
        latest = core.records(Path.cwd(), contents=False)[-1]['id']
        result = self.runner.invoke(main, ['compare', legacy_id, latest])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output, 'modified: "mode"\n')

    def test_saved_diffs_scope_directory_changes_before_reporting_exit_status(self):
        self.run_script("""from pathlib import Path
for directory in ('src/nested', 'src-extra'):
    Path(directory).mkdir(parents=True)
for path in ('src/nested/file', 'src-extra/file', 'exact'):
    Path(path).write_text(path)
""")
        session = core.load_session_manifest(Path.cwd())['id']
        commands = (['diff'], ['compare', session, session, '--from-snapshot', 'before'])
        for command in commands:
            with self.subTest(command=command):
                args = [*command, '--json', '--exit-code']
                with patch.object(objects, 'read', wraps=objects.read) as read:
                    result = self.runner.invoke(main, [*args, '--under', 'src', '--under', 'src/nested',
                                                       '--path', 'exact', '--contents'])
                self.assertEqual(result.exit_code, 3, result.output)
                self.assertEqual([row['path'] for row in json.loads(result.output)['changes']],
                                 ['exact', 'src', 'src/nested', 'src/nested/file'])
                self.assertEqual([call.args[1] for call in read.call_args_list],
                                 [objects.digest(b'exact'), objects.digest(b'src/nested/file')])

                clean = self.runner.invoke(main, [*args, '--under', 'missing'])
                self.assertEqual(clean.exit_code, 0, clean.output)
                self.assertEqual(json.loads(clean.output)['changes'], [])

                invalid = self.runner.invoke(main, [*args, '--under', '../src'])
                self.assertEqual(invalid.exit_code, 1, invalid.output)
                self.assertIn('workspace-relative path', invalid.output)

                missing = self.runner.invoke(main, [*args, '--under', 'src', '--path', 'missing'])
                self.assertEqual(missing.exit_code, 1, missing.output)
                self.assertIn('Path has no recorded changes', missing.output)

    def test_drift_reports_live_changes_without_saving_or_opening_objects(self):
        Path('a').write_text('old')
        Path('b').touch()
        Path('link').symlink_to('a')
        self.run_script('pass')
        root = Path.cwd()
        manifest = next(core.snapshot_directory(root).glob('*.json'))
        original = manifest.read_bytes()
        object_names = sorted(objects.directory(root).iterdir())
        Path('a').write_text('new')
        Path('b').unlink()
        Path('c').touch()
        Path('link').unlink()
        Path('link').symlink_to('missing')

        with patch.object(objects, 'read', side_effect=AssertionError('Unexpected object read')):
            result = self.runner.invoke(main, ['drift', '--json', '--exit-code'])
        self.assertEqual(result.exit_code, 3, result.output)
        report = json.loads(result.output)
        self.assertEqual(report['session'], manifest.stem)
        self.assertEqual(report['snapshot'], 'after')
        self.assertEqual([(change['path'], change['change']) for change in report['changes']],
                         [('a', 'modified'), ('b', 'deleted'), ('c', 'added'), ('link', 'modified')])
        self.assertNotIn('patch', result.output)
        self.assertNotIn('missing', result.output)
        self.assertEqual(list(core.snapshot_directory(root).glob('*.json')), [manifest])
        self.assertEqual(manifest.read_bytes(), original)
        self.assertEqual(sorted(objects.directory(root).iterdir()), object_names)

    def test_drift_uses_original_exclusions_current_budget_and_exact_paths(self):
        config = Path('.agentguard/config.toml')
        config.write_text('[snapshots]\nexclude = ["cache"]\n')
        Path('a').write_text('start')
        self.run_script("from pathlib import Path; Path('a').write_text('agent')")
        record = core.load_session_manifest(Path.cwd())
        config.write_text('[snapshots]\nexclude = ["a"]\nmax_file_bytes = 8\n')
        Path('cache').write_bytes(b'x' * 100)
        Path('other').write_bytes(b'x' * 100)

        args = ['drift', '--json', '--exit-code', '--path', 'a', '--path', 'cache']
        clean = self.runner.invoke(main, args)
        self.assertEqual(clean.exit_code, 0, clean.output)
        self.assertEqual(json.loads(clean.output)['changes'], [])
        preview = self.runner.invoke(main, [*args, '--session', record['id'], '--snapshot', 'before', '--contents'])
        self.assertEqual(preview.exit_code, 3, preview.output)
        report = json.loads(preview.output)
        self.assertEqual(report['snapshot_excludes'], ['cache'])
        [change] = report['changes']
        self.assertEqual(change['path'], 'a')
        self.assertIn('-start', change['patch'])
        self.assertIn('+agent', change['patch'])
        invalid = self.runner.invoke(main, ['drift', '--path', './a'])
        self.assertEqual(invalid.exit_code, 1, invalid.output)
        self.assertIn('exact workspace-relative path', invalid.output)
        over_budget = self.runner.invoke(main, ['drift', '--exit-code'])
        self.assertEqual(over_budget.exit_code, 1, over_budget.output)
        self.assertIn('budget exceeded', over_budget.output)

    def test_drift_directory_scope_combines_with_exact_paths_and_exclusions(self):
        config = Path('.agentguard/config.toml')
        config.write_text('[snapshots]\nexclude = ["src/cache"]\n')
        for directory in ('src/nested', 'src/cache', 'src-extra'):
            Path(directory).mkdir(parents=True)
        for path in ('src/nested/old', 'src/cache/ignore', 'src-extra/skip', 'exact'):
            Path(path).write_text('before')
        self.run_script('pass')
        Path('src/nested/old').unlink()
        Path('src/nested/new').write_text('added')
        for path in ('src/cache/ignore', 'src-extra/skip', 'exact'):
            Path(path).write_text('changed')

        original_iterdir = Path.iterdir

        def iterdir(path):
            self.assertNotIn(path.name, {'src-extra', 'cache'})
            return original_iterdir(path)

        with patch.object(Path, 'iterdir', iterdir):
            result = self.runner.invoke(main, ['drift', '--under', 'src', '--under', 'src/nested',
                                               '--path', 'exact', '--json'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual([(row['path'], row['change']) for row in json.loads(result.output)['changes']],
                         [('exact', 'modified'), ('src/nested/new', 'added'), ('src/nested/old', 'deleted')])

    def test_show_emits_exact_bytes_from_selected_session(self):
        Path('asset').write_bytes(b'original')
        Path('other').write_bytes(b'unrelated object')
        payload = b'\x00\xff\r\nno final newline'
        self.run_script(f"from pathlib import Path; Path('asset').write_bytes({payload!r})")
        root = Path.cwd()
        first = core.records(root, contents=False)[0]['id']
        (objects.directory(root) / objects.digest(b'unrelated object')).unlink()
        Path('asset').write_bytes(b'later edit')

        latest = self.runner.invoke(main, ['show', '--', 'asset'])
        self.assertEqual(latest.exit_code, 0, latest.output)
        self.assertEqual(latest.stdout_bytes, payload)
        later = core.snapshot_directory(root) / ('9' * 20 + '-' + 'a' * 32 + '.json')
        later.write_text('unreadable manifest')
        result = self.runner.invoke(main, ['show', '--session', first, '--snapshot', 'before', '--', 'asset'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout_bytes, b'original')
        self.assertEqual(Path('asset').read_bytes(), b'later edit')

    def test_export_archives_saved_subtree_with_binary_modes_and_links(self):
        Path('src/nested/empty').mkdir(parents=True)
        Path('src/nested/asset').write_bytes(b'\x00\xff\r\n')
        Path('src/nested/asset').chmod(0o751)
        Path('src/nested/link').symlink_to('asset')
        Path('src/other').touch()
        self.run_script('pass')
        Path('src/nested/asset').write_bytes(b'live edit')
        result = self.runner.invoke(main, ['export', 'snapshot.tar', '--under', 'src/nested',
                                           '--under', 'src/nested/empty'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(stat.S_IMODE(Path('snapshot.tar').stat().st_mode), 0o600)
        with tarfile.open('snapshot.tar') as archive:
            self.assertEqual(archive.getnames(), [
                'src', 'src/nested', 'src/nested/asset', 'src/nested/empty', 'src/nested/link',
            ])
            self.assertTrue(archive.getmember('src/nested/empty').isdir())
            self.assertEqual(archive.getmember('src/nested/asset').mode, 0o751)
            self.assertEqual(archive.getmember('src/nested/link').linkname, 'asset')
            with archive.extractfile('src/nested/asset') as saved:
                self.assertEqual(saved.read(), b'\x00\xff\r\n')
        self.assertEqual(Path('src/nested/asset').read_bytes(), b'live edit')
        self.assertFalse(list(Path('.').glob('.agentguard-export-*')))

    def test_export_preview_matches_the_archive_and_combines_scopes(self):
        Path('docs').mkdir()
        Path('src').mkdir()
        Path('docs/keep.txt').write_bytes(b'abc')
        Path('docs/unselected.txt').write_bytes(b'secret')
        Path('src/code.py').write_bytes(b'12345')
        self.run_script('pass')
        args = ['export', '--gzip', '--json', '--path', 'docs/keep.txt', '--under', 'src', '--path', 'src/code.py']

        with patch.object(objects, 'read', side_effect=AssertionError('Unexpected object read')), \
                patch('agentguard.archives.open', side_effect=AssertionError('Unexpected stream open'), create=True):
            preview = self.runner.invoke(main, [*args, '--dry-run'])
        self.assertEqual(preview.exit_code, 0, preview.output)
        plan = json.loads(preview.output)
        self.assertTrue(plan['dry_run'])
        self.assertIsNone(plan['destination'])
        self.assertEqual(plan['entry_count'], 4)
        self.assertEqual(plan['file_bytes'], 8)
        self.assertEqual(plan['entries'], [
            {'path': 'docs', 'kind': 'dir', 'size_bytes': None},
            {'path': 'docs/keep.txt', 'kind': 'file', 'size_bytes': 3},
            {'path': 'src', 'kind': 'dir', 'size_bytes': None},
            {'path': 'src/code.py', 'kind': 'file', 'size_bytes': 5},
        ])
        self.assertFalse(list(Path('.').glob('.agentguard-export-*')))

        self.assertRegex(plan['fingerprint'], '^[0-9a-f]{64}$')
        exported = self.runner.invoke(main, [*args, 'bundle.tar.gz', '--expect-fingerprint', plan['fingerprint']])
        self.assertEqual(exported.exit_code, 0, exported.output)
        self.assertEqual(json.loads(exported.output), dict(plan, dry_run=False, destination='bundle.tar.gz'))
        with tarfile.open('bundle.tar.gz', mode='r:gz') as archive:
            self.assertEqual(archive.getnames(), [entry['path'] for entry in plan['entries']])

    def test_export_fingerprint_rejects_changed_plan_before_creating_archive(self):
        for name in ('a', 'b'):
            Path(name).write_text('same content')
        self.run_script('pass')
        preview = self.runner.invoke(main, ['export', '--path', 'a', '--dry-run', '--json'])
        self.assertEqual(preview.exit_code, 0, preview.output)
        plan = json.loads(preview.output)
        destination = Path('snapshot.tar')
        args = ['export', str(destination), '--expect-fingerprint', plan['fingerprint']]

        def assert_stale(*options):
            result = self.runner.invoke(main, [*args, *options])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn('Export fingerprint changed', result.output)
            self.assertFalse(destination.exists())
            self.assertFalse(list(Path('.').glob('.agentguard-export-*')))

        assert_stale('--path', 'b')
        assert_stale('--path', 'a', '--snapshot', 'before')
        assert_stale('--path', 'a', '--gzip')
        self.run_script('pass')
        assert_stale('--path', 'a')

        result = self.runner.invoke(main, [*args, '--path', 'a', '--session', plan['session']])
        self.assertEqual(result.exit_code, 0, result.output)
        with tarfile.open(destination) as archive:
            self.assertEqual(archive.getnames(), ['a'])

    def test_gzip_export_reads_objects_in_chunks_and_preserves_the_archive(self):
        payload = b'\x00\xffrepeated data\n' * 100_000
        Path('asset').write_bytes(payload)
        self.run_script('pass')
        sizes = []

        def open_object(*args, **kwargs):
            stream = open(*args, **kwargs)
            original_read = stream.read

            def read(size=-1):
                self.assertGreater(size, 0)
                self.assertLessEqual(size, 1024 * 1024)
                sizes.append(size)
                return original_read(size)

            stream.read = read
            return stream

        with patch('agentguard.archives.open', side_effect=open_object, create=True):
            for destination in ('first.tar.gz', 'second.tar.gz'):
                result = self.runner.invoke(main, ['export', '--gzip', destination])
                self.assertEqual(result.exit_code, 0, result.output)
        self.assertGreater(len(sizes), 2)
        first = Path('first.tar.gz')
        self.assertLess(first.stat().st_size, len(payload))
        self.assertEqual(first.read_bytes(), Path('second.tar.gz').read_bytes())
        with tarfile.open(first, mode='r:gz') as archive, archive.extractfile('asset') as saved:
            self.assertEqual(saved.read(), payload)
        verified = self.runner.invoke(main, ['verify-export', str(first)])
        self.assertEqual(verified.exit_code, 0, verified.output)

    def test_verify_export_checks_both_formats_from_the_selected_manifest_only(self):
        Path('src').mkdir()
        Path('src/asset').write_bytes(b'\x00\xfforiginal')
        Path('src/link').symlink_to('asset')
        Path('other').touch()
        self.run_script("from pathlib import Path; Path('src/asset').write_text('agent')")
        root = Path.cwd()
        session = core.load_session_manifest(root)['id']
        scope = ['--session', session, '--snapshot', 'before', '--under', 'src']
        for output, flags in (('bundle.tar', []), ('bundle.tar.gz', ['--gzip'])):
            exported = self.runner.invoke(main, ['export', output, *scope, *flags])
            self.assertEqual(exported.exit_code, 0, exported.output)
        (objects.directory(root) / objects.digest(b'\x00\xfforiginal')).unlink()

        for output in ('bundle.tar', 'bundle.tar.gz'):
            result = self.runner.invoke(main, ['verify-export', output, '--json', *scope])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(json.loads(result.output), {
                'session': session, 'snapshot': 'before', 'matches': True,
                'expected_entries': 3, 'archive_entries': 3, 'issues': [],
            })
        self.assertEqual(Path('src/asset').read_text(), 'agent')

    def test_verify_export_reports_content_metadata_and_entry_mismatches(self):
        Path('file').write_bytes(b'right')
        Path('file').chmod(0o644)
        Path('missing').touch()
        Path('link').symlink_to('file')
        self.run_script('pass')
        with tarfile.open('different.tar', mode='w') as archive:
            member = tarfile.TarInfo('file')
            member.mode = 0o600
            member.size = 5
            archive.addfile(member, io.BytesIO(b'wrong'))
            archive.addfile(member, io.BytesIO(b'right'))
            link = tarfile.TarInfo('link')
            link.type = tarfile.SYMTYPE
            link.mode = 0o777
            link.linkname = 'other'
            archive.addfile(link)
            archive.addfile(tarfile.TarInfo('unexpected'))
        result = self.runner.invoke(main, ['verify-export', 'different.tar', '--json'])
        self.assertEqual(result.exit_code, 3, result.output)
        report = json.loads(result.output)
        self.assertFalse(report['matches'])
        self.assertEqual(report['archive_entries'], 4)
        self.assertEqual([(issue['path'], issue['reason']) for issue in report['issues']], [
            ('file', 'mode'), ('file', 'content'), ('file', 'duplicate'),
            ('link', 'link-target'), ('unexpected', 'unexpected'), ('missing', 'missing'),
        ])

    def test_verify_export_rejects_missing_tar_end_and_truncated_gzip(self):
        Path('asset').write_bytes(b'data')
        self.run_script('pass')
        for path, options, cutoff in (
            ('short.tar', [], 1024),
            ('one-end-block.tar', [], 1536),
            ('short.tar.gz', ['--gzip'], -4),
        ):
            with self.subTest(path=path):
                result = self.runner.invoke(main, ['export', path, *options])
                self.assertEqual(result.exit_code, 0, result.output)
                archive = Path(path)
                archive.write_bytes(archive.read_bytes()[:cutoff])
                result = self.runner.invoke(main, ['verify-export', path])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn('Could not read archive', result.output)

    def test_export_never_publishes_a_partial_archive_or_replaces_existing_file(self):
        Path('a').write_bytes(b'healthy')
        Path('z').write_bytes(b'recorded')
        self.run_script('pass')
        destination = Path('snapshot.tar')
        destination.write_bytes(b'existing')
        result = self.runner.invoke(main, ['export', str(destination)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('destination already exists', result.output)
        self.assertEqual(destination.read_bytes(), b'existing')

        result = self.runner.invoke(main, ['export', 'bad-scope.tar', '--under', 'a'])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertFalse(Path('bad-scope.tar').exists())
        result = self.runner.invoke(main, ['export', 'bad-scope.tar', '--path', 'missing'])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn('Path is absent', result.output)
        self.assertFalse(Path('bad-scope.tar').exists())

        link = os.link

        def occupy_destination(source, target):
            Path(target).write_bytes(b'created during export')
            link(source, target)

        with patch('agentguard.archives.os.link', side_effect=occupy_destination):
            result = self.runner.invoke(main, ['export', 'raced.tar'])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(Path('raced.tar').read_bytes(), b'created during export')

        preview = self.runner.invoke(main, ['export', '--dry-run', '--json'])
        self.assertEqual(preview.exit_code, 0, preview.output)
        fingerprint = json.loads(preview.output)['fingerprint']
        (objects.directory(Path.cwd()) / objects.digest(b'recorded')).write_bytes(b'corrupt')
        for flags in ([], ['--gzip'], ['--expect-fingerprint', fingerprint]):
            result = self.runner.invoke(main, ['export', 'missing.tar', *flags])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn('checksum mismatch', result.output)
            self.assertFalse(Path('missing.tar').exists())
        self.assertFalse(list(Path('.').glob('.agentguard-export-*')))

    def test_show_requires_a_recorded_regular_file_and_valid_session_id(self):
        Path('link').symlink_to('target')
        Path('folder').mkdir()
        self.run_script("from pathlib import Path; Path('target').write_bytes(b'')")
        result = self.runner.invoke(main, ['show', 'target'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout_bytes, b'')
        Path('later').touch()

        for args, error in (
            (['link'], 'not a regular file'),
            (['folder'], 'not a regular file'),
            (['later'], 'absent from the selected snapshot'),
            (['--session', '../config', 'target'], 'Invalid snapshot identifier'),
        ):
            with self.subTest(args=args):
                result = self.runner.invoke(main, ['show', *args])
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn(error, result.output)

    def test_summary_commands_and_prune_previews_never_open_content_objects(self):
        self.run_script("from pathlib import Path; Path('a').write_text('recorded')")
        original_open = Path.open

        def open_metadata_only(path, *args, **kwargs):
            if path.parent.name == 'objects':
                raise AssertionError('Unexpected content read')
            return original_open(path, *args, **kwargs)

        commands = [
            ['history', '--json'], ['status'], ['status', '--json'], ['diff'], ['diff', '--json'], ['audit', '--json'],
            ['prune', '--dry-run'], ['audit-prune', '--dry-run'],
        ]
        with patch.object(Path, 'open', open_metadata_only):
            for command in commands:
                with self.subTest(command=command):
                    result = self.runner.invoke(main, command)
                    self.assertEqual(result.exit_code, 0, result.output)

    def test_content_diff_reads_only_the_selected_paths(self):
        self.run_script("from pathlib import Path; Path('a').write_text('old'); Path('b').write_text('older history')")
        self.run_script("from pathlib import Path; Path('a').write_text('new'); Path('b').write_text('unselected')")
        with patch.object(objects, 'read', wraps=objects.read) as read:
            result = self.runner.invoke(main, ['diff', '--contents', '--path', 'a'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('+new', result.output)
        self.assertEqual([call.args[1] for call in read.call_args_list],
                         [objects.digest(b'old'), objects.digest(b'new')])

    def test_content_diff_reports_checksum_failure_on_selected_path(self):
        self.run_script("from pathlib import Path; Path('a').write_text('recorded')")
        (Path('.agentguard/objects') / objects.digest(b'recorded')).write_bytes(b'changed')
        self.assertEqual(self.runner.invoke(main, ['diff']).output, 'added: "a"\n')
        for command in (['diff', '--contents'], ['show', 'a']):
            result = self.runner.invoke(main, command)
            self.assertEqual(result.exit_code, 1)
            self.assertIn('checksum mismatch', result.output)

    def test_binary_and_terminal_controls(self):
        self.run_script("from pathlib import Path; Path('binary').write_bytes(b'\\x00abc'); Path('text').write_text('\\x1b[31mred')")
        result = self.runner.invoke(main, ['diff', '--contents'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('Binary content omitted', result.output)
        self.assertNotIn('\x1b', result.output)
        self.assertIn('No newline at end of file', result.output)

    def test_json_content_is_opt_in_and_handles_binary_and_link_entries(self):
        self.run_script("""from pathlib import Path
Path('link').symlink_to('PRIVATE_TARGET')
Path('text').write_text('PRIVATE_CONTENT')
Path('binary').write_bytes(bytes([0]))
""")
        result = self.runner.invoke(main, ['diff', '--json'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn('PRIVATE_', result.output)
        self.assertNotIn('patch', result.output)

        result = self.runner.invoke(main, ['diff', '--json', '--contents'])
        self.assertEqual(result.exit_code, 0, result.output)
        binary, link, text = json.loads(result.output)['changes']
        self.assertEqual(binary['path'], 'binary')
        self.assertIsNone(binary['patch'])
        self.assertEqual(link['after'], {'kind': 'link', 'target': 'PRIVATE_TARGET'})
        self.assertNotIn('patch', link)
        self.assertIn('+PRIVATE_CONTENT', text['patch'])

    def test_legacy_and_incomplete_sessions(self):
        record = {'id': '00000000000000000001-' + 'a' * 32, 'before': {}}
        core.save(Path.cwd(), record)
        row = json.loads(self.runner.invoke(main, ['history', '--json']).output)[0]
        self.assertEqual(row['state'], 'incomplete')
        self.assertIsNone(row['exit_code'])
        status = self.runner.invoke(main, ['status', '--json'])
        self.assertEqual(status.exit_code, 0, status.output)
        self.assertEqual(json.loads(status.output), {
            'session_count': 1, 'session': {'id': record['id'], 'state': 'incomplete'}, 'changes': [],
        })
        self.assertNotEqual(self.runner.invoke(main, ['diff']).exit_code, 0)
        compare = self.runner.invoke(main, ['compare', record['id'], record['id'], '--from-snapshot', 'before'])
        self.assertEqual(compare.exit_code, 1, compare.output)
        self.assertIn('after snapshot is unavailable', compare.output)

    def test_empty_history(self):
        self.assertEqual(self.runner.invoke(main, ['history', '--json']).output, '[]\n')
        self.assertEqual(json.loads(self.runner.invoke(main, ['status', '--json']).output),
                         {'session_count': 0, 'session': None, 'changes': []})
        self.assertNotEqual(self.runner.invoke(main, ['diff']).exit_code, 0)
