"""Validate snapshot structure completely before changing workspace files."""
import base64
import binascii
import hashlib
from pathlib import PurePosixPath
import re
import math

from .profiles import valid_name

BLOCK_SIZE = 1024 * 1024
BLOCK_FIELDS = ('blocks', 'size', 'block_map_hash')


def checkpoints(record):
    """Return the saved boundaries in numeric order, including the Agent result."""
    fields = {key for key in record if key.startswith('after_verification_')}
    numbered = tuple(f'after_verification_{i}' for i in range(1, len(fields) + 1))
    if fields != set(numbered) or (numbered and 'before_verification' not in record):
        raise ValueError('Invalid verification checkpoint sequence')
    return ('before_verification', *numbered) if 'before_verification' in record else ()


def snapshot_fields(record):
    return ('before', *checkpoints(record), 'after')


def active_checkpoint(record):
    current = record.get('at_checkpoint')
    return 'before_verification' if current is True else current


def block_map_hash(name, size, blocks):
    """Bind the ordered, fixed-width block IDs to the file digest and length."""
    return hashlib.sha256(f"{name}:{size}:{''.join(blocks)}".encode('ascii')).hexdigest()


def _validate_blocks(entry):
    blocks = entry.get('blocks')
    size = entry.get('size')
    if (type(size) is not int or size <= BLOCK_SIZE or not isinstance(blocks, list)
            or len(blocks) != (size + BLOCK_SIZE - 1) // BLOCK_SIZE
            or any(not isinstance(b, str) or not re.fullmatch(r'[0-9a-f]{64}', b) for b in blocks)
            or entry.get('block_map_hash') != block_map_hash(entry['object'], size, blocks)):
        raise ValueError('Invalid snapshot block map')


def session_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{20}-[0-9a-f]{32}', value):
        raise ValueError('Invalid snapshot identifier')


def valid_snapshot_path(path):
    return (isinstance(path, str) and bool(path) and '\x00' not in path
            and all(part not in ('', '.', '..', '.git', '.agentguard') for part in path.split('/')))


def manifest(value, *, object_refs=False, block_refs=False):
    if not isinstance(value, dict):
        raise ValueError('Snapshot manifest must be an object')
    for path, entry in value.items():
        if not valid_snapshot_path(path):
            raise ValueError('Unsafe path in snapshot')
        if not isinstance(entry, dict) or entry.get('kind') not in ('file', 'dir', 'link'):
            raise ValueError('Invalid snapshot entry kind')
        if entry['kind'] == 'link':
            if not isinstance(entry.get('target'), str) or not entry['target'] or '\x00' in entry['target']:
                raise ValueError('Invalid snapshot link target')
        else:
            mode = entry.get('mode')
            if type(mode) is not int or not 0 <= mode <= 0o7777:
                raise ValueError('Invalid snapshot file mode')
        if entry['kind'] == 'file' and object_refs:
            name = entry.get('object')
            if 'data' in entry or not isinstance(name, str) or not re.fullmatch(r'[0-9a-f]{64}', name):
                raise ValueError('Snapshot file must reference a valid content object')
        elif entry['kind'] == 'file':
            try:
                if not isinstance(entry.get('data'), str):
                    raise ValueError('Missing file content')
                base64.b64decode(entry['data'], validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ValueError('Invalid snapshot file content') from exc
        if 'blocks' in entry or 'block_map_hash' in entry or (block_refs and 'size' in entry):
            if entry['kind'] != 'file' or not block_refs:
                raise ValueError('Unexpected snapshot block map')
            _validate_blocks(entry)
        for parent in PurePosixPath(path).parents:
            if str(parent) != '.':
                ancestor = value.get(str(parent))
                if not isinstance(ancestor, dict) or ancestor.get('kind') != 'dir':
                    raise ValueError('Snapshot parent must be a recorded directory')


def exclusions(value):
    if not isinstance(value, list) or any(
        not isinstance(pattern, str) or not pattern or '\x00' in pattern
        or pattern.startswith(('/', '~')) or '\\' in pattern
        or any(part in ('', '.', '..') for part in pattern.split('/'))
        for pattern in value
    ):
        raise ValueError('Snapshot exclusions must be workspace-relative glob strings without empty, dot or parent components')


def record(value, *, object_refs=False):
    if not isinstance(value, dict):
        raise ValueError('Snapshot record must be an object')
    exclusions(value.get('snapshot_excludes', []))
    fields = snapshot_fields(value)
    block_refs = object_refs and value.get('format_version') in (4, 5, 6)
    manifest(value.get('before'), object_refs=object_refs, block_refs=block_refs)
    for field in fields[1:]:
        if field in value:
            manifest(value[field], object_refs=object_refs, block_refs=block_refs)
    scans = value.get('incremental_scans', {})
    if not isinstance(scans, dict):
        raise ValueError('Invalid incremental scan metadata')
    for field, counts in scans.items():
        if (field not in fields or field not in value or not isinstance(counts, dict)
                or set(counts) != {'read_files', 'read_bytes', 'reused_files', 'reused_bytes'}
                or any(type(n) is not int or n < 0 for n in counts.values())):
            raise ValueError('Invalid incremental scan metadata')
    session_id(value.get('id'))
    if value.get('profile') is not None and not valid_name(value['profile']):
        raise ValueError('Invalid run profile name')
    if 'last_undo_ns' in value and (type(value['last_undo_ns']) is not int or value['last_undo_ns'] <= 0):
        raise ValueError('Invalid undo timestamp')
    if 'redo_count' in value and (type(value['redo_count']) is not int or value['redo_count'] < 0):
        raise ValueError('Invalid session redo count')
    if 'pinned' in value and type(value['pinned']) is not bool:
        raise ValueError('Invalid session pin state')
    if 'file_protection' in value and type(value['file_protection']) is not bool:
        raise ValueError('Invalid file protection state')
    if 'undone' in value and type(value['undone']) is not bool:
        raise ValueError('Invalid snapshot undo state')
    if 'at_checkpoint' in value:
        cursor = value['at_checkpoint']
        if ((cursor is not True and cursor not in fields[2:-1])
                or 'before_verification' not in value or 'after' not in value or 'recovered_at' in value
                or value.get('undone') or value.get('restored_paths')):
            raise ValueError('Invalid checkpoint restore state')
    if 'restored_paths' in value:
        restored = value['restored_paths']
        if (not isinstance(restored, list) or any(not isinstance(p, str) for p in restored)
                or len(restored) != len(set(restored)) or 'after' not in value
                or any(p not in value['before'] and p not in value['after']
                       or value['before'].get(p) == value['after'].get(p) for p in restored)):
            raise ValueError('Invalid restored paths in snapshot')
    if 'exit_code' in value and type(value['exit_code']) is not int:
        raise ValueError('Invalid snapshot exit code')
    if 'command_exit_code' in value and type(value['command_exit_code']) is not int:
        raise ValueError('Invalid command exit code')
    if 'verification' in value or len(fields) > 3:
        if 'verification' not in value:
            raise ValueError('Missing verification metadata')
        check = value['verification']
        if (not isinstance(check, dict) or type(check.get('requested')) is not int
                or check['requested'] < 0 or not isinstance(check.get('exit_codes'), list)
                or len(check['exit_codes']) > check['requested']
                or any(type(code) is not int for code in check['exit_codes'])
                or check.get('state') not in ('disabled', 'pending', 'skipped', 'passed', 'failed')):
            raise ValueError('Invalid verification metadata')
        if len(fields) > 3:
            # Each intermediate snapshot follows a successful command. The
            # final command's result lives in "after", never in a second copy.
            intermediate = len(fields) - 3
            codes = check['exit_codes']
            finished = check['state'] in ('passed', 'failed')
            if (check['requested'] <= intermediate or any(codes[:intermediate])
                    or len(codes) != intermediate + int(finished)
                    or (finished and 'after' not in value)
                    or (not finished and check['state'] != 'pending')
                    or (check['state'] == 'passed' and (codes[-1] or len(codes) != check['requested']))
                    or (check['state'] == 'failed' and not codes[-1])):
                raise ValueError('Invalid verification checkpoint sequence')
        timeout = check.get('timeout_seconds')
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError('Invalid verification timeout')
        timed_out = check.get('timed_out', [])
        if (not isinstance(timed_out, list) or any(type(i) is not int or i < 1
                or i > len(check['exit_codes']) or check['exit_codes'][i - 1] != 124 for i in timed_out)):
            raise ValueError('Invalid verification timeout results')
    if 'hooks' in value and (not isinstance(value['hooks'], list) or any(h not in ('python', 'node') for h in value['hooks'])):
        raise ValueError('Invalid snapshot hooks')
    if value.get('automatic_rollback', 'disabled') not in ('disabled', 'pending', 'not-needed', 'restored', 'failed', 'not-started'):
        raise ValueError('Invalid automatic rollback state')
    if 'recovered_at' in value and 'after' not in value:
        raise ValueError('Recovered sessions require a final snapshot')
    for field in ('started_at', 'finished_at', 'recovered_at'):
        if field in value and not isinstance(value[field], str):
            raise ValueError('Invalid snapshot timestamp')
