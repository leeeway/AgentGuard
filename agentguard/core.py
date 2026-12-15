"""Local session snapshots. This module is not an operating-system sandbox."""
import base64
import json
import os
from pathlib import Path
import re
import shlex
import stat
import time
import uuid

from . import validation, objects, inventory, privacy, profiles

try:
    import tomllib
except ImportError:
    import tomli as tomllib

DEFAULT_CONFIG = '''[safety]
dangerous_commands = "block"
blocked_patterns = ['\\brm\\b.*(?:-[a-zA-Z]*[rf]|--recursive|--force)', '\\bgit\\s+push\\b.*(?:--force|-f)', '\\bgit\\s+reset\\s+--hard', '\\bmkfs', '\\bdd\\s+if=', '>\\s*/etc/']

[privacy]
protected_files = ['.env*', '**/.env*', '*.pem', '*.key', '~/.ssh', '~/.aws/credentials', '~/.config/gcloud']

[snapshots]
max_history = 30
'''


def store(root):
    path = root / '.agentguard'
    if path.is_symlink():
        raise ValueError('.agentguard must not be a symbolic link')
    return path


def initialize(root):
    directory = store(root)
    directory.mkdir(mode=0o700, exist_ok=True)
    config = directory / 'config.toml'
    if not config.exists():
        config.write_text(DEFAULT_CONFIG)


def config(root):
    path = store(root) / 'config.toml'
    if not path.is_file():
        raise ValueError('Run agentguard init in this directory first.')
    with path.open('rb') as stream:
        data = tomllib.load(stream)
    for section in ('safety', 'snapshots', 'privacy', 'audit'):
        if not isinstance(data.get(section, {}), dict):
            raise ValueError(f'{section} must be a TOML table')
    safety = data.get('safety', {})
    if safety.get('dangerous_commands', 'block') not in ('block', 'ask', 'warn'):
        raise ValueError('Invalid dangerous_commands mode')
    patterns = safety.get('blocked_patterns', [])
    if not isinstance(patterns, list) or any(not isinstance(p, str) for p in patterns):
        raise ValueError('safety.blocked_patterns must be an array of strings')
    for index, pattern in enumerate(patterns, 1):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f'Invalid safety rule {index}: {exc.msg}') from exc
    maximum = data.get('snapshots', {}).get('max_history', 30)
    if type(maximum) is not int or maximum < 1:
        raise ValueError('max_history must be a positive integer')
    for key in ('incremental', 'block_dedup'):
        if type(data.get('snapshots', {}).get(key, False)) is not bool:
            raise ValueError(f'snapshots.{key} must be a boolean')
    for key in ('max_file_bytes', 'max_total_bytes'):
        limit = data.get('snapshots', {}).get(key)
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError(f'snapshots.{key} must be a positive integer')
    archived = data.get('audit', {}).get('max_archived_sessions')
    if archived is not None and (type(archived) is not int or archived < 0):
        raise ValueError('audit.max_archived_sessions must be a nonnegative integer')
    validation.exclusions(data.get('snapshots', {}).get('exclude', []))
    privacy.validate(data.get('privacy', {}).get('protected_files', privacy.DEFAULT_PROTECTED))
    profiles.validate(data.get('profiles', {}))
    return data


def evaluate(command, settings):
    """Explain launch checks without executing the command or exposing arguments."""
    safety = settings.get('safety', {})
    mode = safety.get('dangerous_commands', 'block')
    patterns = safety.get('blocked_patterns', [])
    rendered = shlex.join(command) + '\n' + ' '.join(command)
    matched = [index for index, pattern in enumerate(patterns, 1) if re.search(pattern, rendered)]
    decision = {'block': 'blocked', 'ask': 'confirmation-required', 'warn': 'warning'}[mode] if matched else 'allowed'
    return {'decision': decision, 'mode': mode, 'matched_rules': matched,
            'rule_count': len(patterns), 'scope': 'launch-command'}


def dangerous(command, settings):
    return bool(evaluate(command, settings)['matched_rules'])


def capture(root, settings=None, *, paths=None, subtrees=(), contents=True, store_file=None):
    """Capture live entries as inline bytes, digests, or session object references."""
    limits = (settings or {}).get('snapshots', {})
    result = {}
    total = 0
    for path, info in inventory.entries(root, limits.get('exclude', []), paths=paths, subtrees=subtrees):
        key = path.relative_to(root).as_posix()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            result[key] = {'kind': 'link', 'target': os.readlink(path)}
        elif stat.S_ISDIR(info.st_mode):
            result[key] = {'kind': 'dir', 'mode': mode}
        elif stat.S_ISREG(info.st_mode):
            available = []
            if 'max_file_bytes' in limits:
                available.append(limits['max_file_bytes'])
            if 'max_total_bytes' in limits:
                available.append(limits['max_total_bytes'] - total)
            cap = min(available) if available else None
            if cap is not None and info.st_size > cap:
                raise ValueError(f'Snapshot byte budget exceeded at {json.dumps(key)}')
            if store_file is not None:
                # The session scanner only accepts stable files of exactly this size.
                result[key] = {'kind': 'file', 'mode': mode, **store_file(key, path, info)}
                total += info.st_size
                continue
            # Bound the read too, in case a file grows after lstat.
            entry = {'kind': 'file', 'mode': mode}
            read_limit = None if cap is None else cap + 1
            with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as stream:
                if contents:
                    content = stream.read() if read_limit is None else stream.read(read_limit)
                    size = len(content)
                else:
                    entry['object'], size = objects.digest_stream(stream, max_bytes=read_limit)
            if cap is not None and size > cap:
                raise ValueError(f'Snapshot byte budget exceeded at {json.dumps(key)}')
            total += size
            if contents:
                entry['data'] = base64.b64encode(content).decode('ascii')
            result[key] = entry
        else:
            raise ValueError(f'Unsupported special file: {json.dumps(key)}')
    return result


def snapshot_directory(root):
    directory = store(root) / 'snapshots'
    if directory.is_symlink():
        raise ValueError('Snapshot directory must not be a symbolic link')
    if directory.exists() and not directory.is_dir():
        raise ValueError('Snapshot storage must be a directory')
    return directory


def save(root, record, *, object_refs=False):
    if object_refs:
        record['format_version'] = objects.packed_version(record)
    validation.record(record, object_refs=object_refs)
    directory = snapshot_directory(root)
    directory.mkdir(mode=0o700, exist_ok=True)
    if object_refs:
        # The child may have changed even an object used only by an earlier phase.
        objects.check_references(root, [record], verify=True)
        packed = record
    else:
        packed = objects.pack(root, record)
    path = directory / (record['id'] + '.json')
    temporary = directory / (uuid.uuid4().hex + '.tmp')
    try:
        with open(temporary, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            json.dump(packed, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def load_record(root, path, *, contents=True):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Snapshot record must be a regular file')
    try:
        record = json.loads(path.read_text())
        if contents:
            record = objects.unpack(root, record)
            validation.record(record)
        else:
            validation.record(record, object_refs=objects.format_version(record) >= 2)
        if path.stem != record['id']:
            raise ValueError('Snapshot filename does not match its identifier')
    except ValueError as exc:
        raise ValueError(f'Invalid snapshot {path.name}: {exc}') from exc
    return record


def records(root, *, contents=True, check_objects=True):
    """Load history, optionally deferring object checks for manifest-only selection."""
    history = [
        load_record(root, path, contents=contents)
        for path in sorted(snapshot_directory(root).glob('*.json'))
    ]
    if not contents and check_objects:
        objects.check_references(root, history)
    return history


def load_session_manifest(root, session=None):
    directory = snapshot_directory(root)
    if session is None:
        path = max(directory.glob('*.json'), default=None)
        if path is None:
            raise ValueError('No recorded sessions.')
    else:
        validation.session_id(session)
        path = directory / (session + '.json')
        if not path.is_symlink() and not path.exists():
            raise ValueError('Session not found: ' + session)
    return load_record(root, path, contents=False)


def changes(before, after):
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


class RestoreConflict(ValueError):
    def __init__(self, operation, paths, conflicts):
        self.paths = paths
        self.conflicts = sorted(set(conflicts))
        super().__init__(operation + ' refused: files changed since the recorded state: ' + ', '.join(self.conflicts))


def step_transition(record, operation, *, step=True):
    """Move one boundary or go directly to the requested session endpoint."""
    if 'after' not in record or 'before_verification' not in record or 'recovered_at' in record:
        raise ValueError('Step restore requires a completed session with a verification checkpoint and no recovery.')
    if record.get('restored_paths') and not record.get('undone'):
        raise ValueError('Finish the partial undo or redo before using --step.')
    fields = validation.snapshot_fields(record)
    current = validation.active_checkpoint(record) or ('before' if record.get('undone') else 'after')
    position = fields.index(current)
    if operation == 'undo':
        if position == 0:
            raise ValueError('Session is already undone.')
        return current, fields[position - 1] if step else 'before'
    if current == 'after':
        raise ValueError('Session has no undone step to redo.')
    return current, fields[position + 1] if step else 'after'


def _move_step(root, record, operation, dry_run, paths, step):
    if paths:
        raise ValueError('Cannot select individual paths at a verification checkpoint.')
    source, target = step_transition(record, operation, step=step)
    touched = changes(record[source], record[target])
    _apply_restore(root, record[target], record[source], touched, dry_run, operation.title(),
                   excludes=record.get('snapshot_excludes', []), selective=False)
    if not dry_run:
        if target in ('before', 'after'):
            record.pop('at_checkpoint', None)
        else:
            record['at_checkpoint'] = True if target == 'before_verification' else target
        record['undone'] = target == 'before'
        # A checkpoint can contain paths absent from both session endpoints.
        record['restored_paths'] = changes(record['before'], record['after']) if record['undone'] else []
        if operation == 'undo':
            record['last_undo_ns'] = time.time_ns()
        else:
            record['redo_count'] = record.get('redo_count', 0) + 1
        save(root, record)
    return touched


def restore(root, record, dry_run=False, paths=(), *, step=False):
    validation.record(record)
    if step or record.get('at_checkpoint'):
        return _move_step(root, record, 'undo', dry_run, paths, step)
    if 'after' not in record:
        raise ValueError('Session is incomplete; automatic undo cannot safely check for later edits.')
    before, after = record['before'], record['after']
    original_changes = changes(before, after)
    restored = set(undone_paths(record))
    expected = _expected_state(record)
    remaining = [key for key in original_changes if key not in restored]
    touched = _select_paths(before, expected, remaining, paths, 'undo')
    _apply_restore(root, before, expected, touched, dry_run, 'Undo',
                   excludes=record.get('snapshot_excludes', []), selective=bool(paths))
    if dry_run:
        return touched
    record['restored_paths'] = sorted(restored | set(touched))
    record['undone'] = len(record['restored_paths']) == len(original_changes)
    record['last_undo_ns'] = time.time_ns()
    save(root, record)
    return touched


def undone_paths(record):
    if 'after' not in record:
        return []
    if record.get('undone'):
        # Legacy undone records did not enumerate restored_paths.
        return changes(record['before'], record['after'])
    if record.get('at_checkpoint'):
        return changes(record[validation.active_checkpoint(record)], record['after'])
    return sorted(record.get('restored_paths', []))


def reapply(root, record, dry_run=False, paths=(), *, step=False):
    validation.record(record)
    if step or record.get('at_checkpoint'):
        return _move_step(root, record, 'redo', dry_run, paths, step)
    if 'after' not in record:
        raise ValueError('Session is incomplete; no final snapshot is available for redo.')
    available = undone_paths(record)
    if not available:
        raise ValueError('Session has no undone paths to redo.')
    expected = _expected_state(record)
    target = record['after']
    touched = _select_paths(target, expected, available, paths, 'redo')
    _apply_restore(root, target, expected, touched, dry_run, 'Redo',
                   excludes=record.get('snapshot_excludes', []), selective=bool(paths))
    if not dry_run:
        record['restored_paths'] = sorted(set(available) - set(touched))
        record['undone'] = False
        record['redo_count'] = record.get('redo_count', 0) + 1
        save(root, record)
    return touched


def _expected_state(record):
    # Restored paths use before; untouched/reapplied paths use after. This also
    # handles parents that were restored while individual children were redone.
    expected = dict(record['after'])
    for key in undone_paths(record):
        entry = record['before'].get(key)
        if entry is None:
            expected.pop(key, None)
        else:
            expected[key] = entry
    return expected


def _select_paths(before, after, remaining, paths, operation):
    if not paths:
        return remaining
    eligible = set(remaining)
    touched = sorted(set(paths))
    for key in touched:
        if key not in eligible:
            raise ValueError(('Path is unchanged or already restored: ' if operation == 'undo' else 'Path has not been undone: ') + json.dumps(key))
        if any(entry.get(key, {}).get('kind') == 'dir' for entry in (before, after)):
            raise ValueError(f'Selective {operation} supports files and links; use full {operation} for directory changes.')
    return touched


def _apply_restore(root, before, after, touched, dry_run, operation, *, excludes, selective):
    current = capture(root, {'snapshots': {'exclude': excludes}}, paths=touched)
    conflicts = [k for k in touched if current.get(k) != after.get(k)]
    ancestors = {parent.as_posix() for key in touched for parent in Path(key).parents}
    ancestors.discard('.')
    for ancestor in ancestors:
        if selective and current.get(ancestor, {}).get('kind') != 'dir':
            name = operation.lower()
            raise ValueError(f'Selective {name} requires existing parent directories; use full {name}.')
        if current.get(ancestor) != after.get(ancestor):
            conflicts.append(ancestor)

    # Check direct children of each directory scheduled for removal, including
    # content outside the snapshot scope. An unscheduled subtree blocks its parent.
    scheduled = set(touched)
    for key in touched:
        if (after.get(key, {}).get('kind') == 'dir'
                and before.get(key, {}).get('kind') != 'dir'
                and current.get(key, {}).get('kind') == 'dir'):
            for child in (root / key).iterdir():
                name = child.relative_to(root).as_posix()
                if name not in scheduled:
                    conflicts.append(name)
    if conflicts:
        raise RestoreConflict(operation, touched, conflicts)
    if dry_run:
        return touched
    # Make affected existing directories traversable until restoration finishes.
    for key in touched:
        if current.get(key, {}).get('kind') == 'dir':
            (root / key).chmod(current[key]['mode'] | 0o700)
    for key in sorted(touched, key=lambda k: (k.count('/'), k), reverse=True):
        path = root / key
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            # Keep directories when only their permissions changed.
            if before.get(key, {}).get('kind') != 'dir':
                path.rmdir()
    for key in sorted(touched, key=lambda k: (k.count('/'), k)):
        entry = before.get(key)
        if entry is None:
            continue
        path = root / key
        if entry['kind'] == 'dir':
            path.mkdir(mode=0o700, exist_ok=True)
        elif entry['kind'] == 'link':
            path.symlink_to(entry['target'])
        else:
            path.write_bytes(base64.b64decode(entry['data']))
        if entry['kind'] == 'file':
            path.chmod(entry['mode'])
    # Apply restrictive directory modes after restoring all children.
    for key in sorted(touched, key=lambda k: k.count('/'), reverse=True):
        if before.get(key, {}).get('kind') == 'dir':
            (root / key).chmod(before[key]['mode'])
