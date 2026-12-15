"""Read-only session inspection without exposing file contents by default."""
import base64
import difflib
import json

from . import core, objects, retention, validation


SESSION_STATES = ('complete', 'incomplete', 'partially-undone', 'at-checkpoint', 'undone')


def _session_state(record):
    if record.get('undone'):
        return 'undone'
    if 'after' not in record:
        return 'incomplete'
    if record.get('at_checkpoint'):
        return 'at-checkpoint'
    return 'partially-undone' if record.get('restored_paths') else 'complete'


def summary(record):
    complete = 'after' in record
    restored = record.get('restored_paths', [])
    checkpoint = validation.active_checkpoint(record)
    active = checkpoint or 'after'
    remaining = [p for p in core.changes(record['before'], record[active]) if p not in restored] if complete else None
    return {
        'id': record['id'],
        'profile': record.get('profile'),
        'pinned': record.get('pinned', False),
        'retention_reasons': retention.reasons(record),
        'state': _session_state(record),
        'redo_paths': core.undone_paths(record),
        'redo_count': record.get('redo_count', 0),
        'restored_paths': record.get('restored_paths', []),
        'remaining_paths': (0 if record.get('undone') else len(remaining)) if complete else None,
        'started_at': record.get('started_at'),
        'finished_at': record.get('finished_at'),
        'recovered_at': record.get('recovered_at'),
        'exit_code': record.get('exit_code'),
        'command_exit_code': record.get('command_exit_code', record.get('exit_code')),
        'verification': record.get('verification', {'requested': 0, 'exit_codes': [], 'state': 'disabled'}),
        'verification_checkpoint': 'before_verification' in record,
        'checkpoints': [field.replace('_', '-') for field in validation.checkpoints(record)],
        'active_checkpoint': checkpoint.replace('_', '-') if checkpoint else None,
        'hooks': record.get('hooks', []),
        'file_protection': record.get('file_protection', False),
        'snapshot_excludes': record.get('snapshot_excludes', []),
        'incremental_scans': record.get('incremental_scans', {}),
        'automatic_rollback': record.get('automatic_rollback', 'disabled'),
        'changed_paths': len(core.changes(record['before'], record['after'])) if complete else None,
    }


def status_report(history):
    record = next((record for record in reversed(history) if not record.get('undone')), None)
    report = {'session_count': len(history), 'session': None, 'changes': []}
    if record is not None:
        report['session'] = {'id': record['id'], 'state': _session_state(record)}
        if 'after' in record:
            restored = set(record.get('restored_paths', []))
            active = validation.active_checkpoint(record) or 'after'
            before, current = record['before'], record[active]
            remaining = [path for path in core.changes(before, current) if path not in restored]
            report['changes'] = _change_rows(before, current, remaining, False, (), None)
    return report


def history_rows(history, *, phase=None, paths=(), subtrees=(), states=(), profile_names=(), failed=False):
    filter_changes = phase is not None or bool(paths or subtrees)
    phase = phase or 'session'
    matches = _path_filter(paths, subtrees)
    for record in history:
        if states and _session_state(record) not in states:
            continue
        if profile_names and record.get('profile') not in profile_names:
            continue
        if failed and record.get('exit_code') in (None, 0):
            continue
        if not filter_changes:
            yield summary(record)
            continue
        try:
            before, after = _phase_manifests(record, phase)
        except ValueError:
            continue
        matched = [path for path in core.changes(before, after) if matches(path)]
        if matched:
            row = summary(record)
            row['matched_phase'] = phase
            row['matched_paths'] = matched
            yield row


def select(history, session=None):
    if session is not None:
        matches = [record for record in history if record['id'] == session]
        if not matches:
            raise ValueError('Session not found: ' + session)
        return matches[0]
    if not history:
        raise ValueError('No recorded sessions.')
    return history[-1]


def _verification_pair(record, number):
    checkpoints = validation.checkpoints(record)
    check = record.get('verification', {})
    if 1 <= number < len(checkpoints):
        return checkpoints[number - 1], checkpoints[number]
    if (number == len(checkpoints) and number > 0 and 'after' in record
            and 'recovered_at' not in record and check.get('state') in ('passed', 'failed')
            and len(check['exit_codes']) == number):
        return checkpoints[-1], 'after'
    raise ValueError(f'No independent snapshot available for verification {number}.')


def snapshot_manifest(record, snapshot):
    if snapshot.startswith('after-verification-'):
        _, field = _verification_pair(record, int(snapshot.rsplit('-', 1)[1]))
        return record[field]
    field = snapshot.replace('-', '_')
    if field not in ('before', 'before_verification', 'after') or field not in record:
        raise ValueError(f"The {snapshot} snapshot is unavailable for session {record['id']}.")
    return record[field]


def snapshot_file(root, session, snapshot, path):
    record = core.load_session_manifest(root, session)
    entry = snapshot_manifest(record, snapshot).get(path)
    if entry is None:
        raise ValueError('File is absent from the selected snapshot: ' + json.dumps(path))
    if entry['kind'] != 'file':
        raise ValueError('Snapshot entry is not a regular file: ' + json.dumps(path))
    return objects.file_bytes(root, entry)


def _phase_manifests(record, phase):
    if phase.startswith('verification-'):
        start, end = _verification_pair(record, int(phase.split('-')[1]))
        return record[start], record[end]
    if phase != 'session' and 'before_verification' not in record:
        raise ValueError('No verification checkpoint available for this session.')
    if phase != 'agent' and 'after' not in record:
        raise ValueError('Session is incomplete; no final diff is available.')
    if phase == 'verification' and 'recovered_at' in record:
        raise ValueError('Verification diff is unavailable after recovery. Use the session diff.')
    start = 'before_verification' if phase == 'verification' else 'before'
    end = 'before_verification' if phase == 'agent' else 'after'
    return record[start], record[end]


def diff_report(record, contents=False, paths=(), *, root=None, phase='session', subtrees=()):
    before, after = _phase_manifests(record, phase)
    rows = _change_rows(before, after, core.changes(before, after), contents, paths, root, subtrees=subtrees)
    return {'session': record['id'], 'phase': phase, 'changes': rows}


def compare_report(source, target, *, from_snapshot, to_snapshot, root, contents=False, paths=(), subtrees=()):
    before = snapshot_manifest(source, from_snapshot)
    after = snapshot_manifest(target, to_snapshot)
    return {
        'from': {'session': source['id'], 'snapshot': from_snapshot,
                 'snapshot_excludes': source.get('snapshot_excludes', [])},
        'to': {'session': target['id'], 'snapshot': to_snapshot,
               'snapshot_excludes': target.get('snapshot_excludes', [])},
        'changes': _comparison_rows(before, after, contents, paths, root, subtrees=subtrees),
    }


def _path_filter(paths, subtrees):
    for path in (*paths, *subtrees):
        if not validation.valid_snapshot_path(path):
            raise ValueError('Expected an exact workspace-relative path: ' + json.dumps(path))
    selected = set(paths) | set(subtrees)
    prefixes = tuple(path + '/' for path in subtrees)
    return lambda path: not selected or path in selected or path.startswith(prefixes)


def drift_report(root, record, snapshot, settings, *, contents=False, paths=(), subtrees=()):
    before = snapshot_manifest(record, snapshot)
    matches = _path_filter(paths, subtrees)
    excludes = record.get('snapshot_excludes', [])
    limits = dict(settings.get('snapshots', {}), exclude=excludes)
    current = core.capture(root, {'snapshots': limits}, paths=paths or None, subtrees=subtrees, contents=contents)
    if paths or subtrees:
        before = {path: entry for path, entry in before.items() if matches(path)}
        current = {path: entry for path, entry in current.items() if matches(path)}
    return {
        'session': record['id'], 'snapshot': snapshot, 'snapshot_excludes': excludes,
        'changes': _comparison_rows(before, current, contents, (), root),
    }


def recovery_fingerprint(record, current):
    # Preview keeps digests and recovery keeps file bytes. Use the same identity for both.
    after = {}
    for path, entry in current.items():
        identity = _metadata(entry, contents=True)
        if entry['kind'] == 'file':
            identity['object'] = _file_digest(entry)
        after[path] = identity
    payload = {
        'session': record['id'], 'snapshot_excludes': record.get('snapshot_excludes', []),
        'before': record['before'], 'after': after,
    }
    return objects.fingerprint(payload)


def restore_fingerprint(record, operation, paths, *, transition=None):
    payload = {
        'operation': operation, 'session': record['id'], 'paths': sorted(set(paths)),
        'before': record['before'], 'after': record['after'],
        'snapshot_excludes': record.get('snapshot_excludes', []),
        'undone': record.get('undone', False), 'restored_paths': sorted(record.get('restored_paths', [])),
    }
    if transition:
        payload.update(transition=transition, checkpoints={k: record[k] for k in validation.checkpoints(record)})
    return objects.fingerprint(payload)


def recovery_report(record, current, *, dry_run, fingerprint):
    return {
        'session': record['id'], 'dry_run': dry_run, 'fingerprint': fingerprint,
        'snapshot_excludes': record.get('snapshot_excludes', []),
        'changes': _comparison_rows(record['before'], current, False, (), None),
    }


def _comparison_rows(before, after, contents, paths, root, *, subtrees=()):
    changed = [path for path in core.changes(before, after)
               if not _same_file(before.get(path), after.get(path))]
    return _change_rows(before, after, changed, contents, paths, root, subtrees=subtrees)


def _same_file(old, new):
    if old is None or new is None or old['kind'] != 'file' or new['kind'] != 'file':
        return False
    return old['mode'] == new['mode'] and _file_digest(old) == _file_digest(new)


def _file_digest(entry):
    if 'data' in entry:
        return objects.digest(base64.b64decode(entry['data'], validate=True))
    return entry['object']


def _change_rows(before, after, changed, contents, paths, root, *, subtrees=()):
    changed_paths = set(changed)
    for path in paths:
        if path not in changed_paths:
            raise ValueError('Path has no recorded changes: ' + path)
    matches = _path_filter(paths, subtrees)
    rows = []
    for path in changed:
        if not matches(path):
            continue
        old, new = before.get(path), after.get(path)
        label = 'added' if old is None else 'deleted' if new is None else 'modified'
        row = {'path': path, 'change': label, 'before': _metadata(old, contents), 'after': _metadata(new, contents)}
        if contents and all(entry is None or entry['kind'] == 'file' for entry in (old, new)):
            row['patch'] = _text_patch(path, old, new, root)
        rows.append(row)
    return rows


def _metadata(entry, contents):
    if entry is None:
        return None
    if entry['kind'] != 'link':
        return {'kind': entry['kind'], 'mode': entry['mode']}
    return {'kind': 'link', 'target': entry['target']} if contents else {'kind': 'link'}


def _text_patch(path, old, new, root):
    data = [objects.file_bytes(root, entry) if entry is not None else b'' for entry in (old, new)]
    try:
        texts = [content.decode('utf-8') for content in data]
    except UnicodeError:
        return None
    if any('\x00' in text for text in texts):
        return None
    output = []
    name = json.dumps(path, ensure_ascii=False)
    for line in difflib.unified_diff(
        texts[0].splitlines(keepends=True), texts[1].splitlines(keepends=True),
        fromfile='before/' + name, tofile='after/' + name,
    ):
        # Escape terminal control characters, while preserving tabs/newlines.
        line = ''.join(c if c in '\t\n' or c.isprintable() else ascii(c)[1:-1] for c in line)
        output.append(line)
        if not line.endswith('\n'):
            output.append('\n\\ No newline at end of file\n')
    return ''.join(output)


def format_diff(report, contents=False):
    output = []
    for row in report['changes']:
        name = json.dumps(row['path'], ensure_ascii=False)
        output.append(f"{row['change']}: {name}\n")
        if not contents:
            continue
        for version in ('before', 'after'):
            entry = row[version]
            if entry is None:
                continue
            details = entry['kind']
            if 'mode' in entry:
                details += f" mode={entry['mode']:04o}"
            if 'target' in entry:
                details += ' target=' + json.dumps(entry['target'], ensure_ascii=False)
            output.append(f'  {version}: {details}\n')
        if 'patch' in row:
            output.append(row['patch'] if row['patch'] is not None else '  Binary content omitted.\n')
    return ''.join(output) or 'No changes recorded.\n'
