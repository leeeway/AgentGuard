"""Content-addressed snapshot objects; manifests remain backward compatible."""
import base64
from collections import Counter
import copy
import hashlib
import io
import json
import os
import re
import stat
import uuid

from . import validation
from .validation import BLOCK_FIELDS, BLOCK_SIZE


def directory(root):
    from .core import store
    path = store(root) / 'objects'
    if path.is_symlink():
        raise ValueError('Object directory must not be a symbolic link')
    if path.exists() and not path.is_dir():
        raise ValueError('Object storage must be a directory')
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(payload):
    """Hash a JSON report or plan using a deterministic representation."""
    return digest(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('ascii'))


def digest_stream(stream, *, max_bytes=None):
    """Return the digest and size of a stream or its bounded prefix."""
    checksum = hashlib.sha256()
    size = 0
    chunk_size = 1024 * 1024
    while max_bytes is None or size < max_bytes:
        read_size = chunk_size if max_bytes is None else min(chunk_size, max_bytes - size)
        chunk = stream.read(read_size)
        if not chunk:
            break
        checksum.update(chunk)
        size += len(chunk)
    return checksum.hexdigest(), size


def object_path(folder, name):
    if not isinstance(name, str) or not re.fullmatch(r'[0-9a-f]{64}', name):
        raise ValueError('Invalid snapshot object identifier')
    path = folder / name
    if path.is_symlink() or not path.is_file():
        raise ValueError('Missing or unsafe snapshot object: ' + name)
    return path


def read(root, name):
    data = object_path(directory(root), name).read_bytes()
    if digest(data) != name:
        raise ValueError('Snapshot object checksum mismatch: ' + name)
    return data


def file_bytes(root, entry):
    if 'data' in entry:
        return base64.b64decode(entry['data'], validate=True)
    if 'blocks' in entry:
        return b''.join(read_blocks(root, entry))
    return read(root, entry['object'])


def read_blocks(root, entry):
    """Yield checked blocks in order, verifying the whole file before the last yield."""
    folder = directory(root)
    checksum = hashlib.sha256()
    remaining = entry['size']
    for name in entry['blocks']:
        path = object_path(folder, name)
        size = min(BLOCK_SIZE, remaining)
        with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('Missing or unsafe snapshot object: ' + name)
            data = stream.read(size)
            if len(data) != size or stream.read(1) or digest(data) != name:
                raise ValueError('Snapshot block checksum mismatch: ' + name)
        checksum.update(data)
        remaining -= size
        if not remaining and checksum.hexdigest() != entry['object']:
            raise ValueError('Snapshot file checksum mismatch: ' + entry['object'])
        yield data


def write_blocks(root, stream, size, *, defer_verification=False):
    """Store fixed-size content objects without staging a second whole-file copy."""
    checksum = hashlib.sha256()
    blocks = []
    remaining = size
    while remaining:
        length = min(BLOCK_SIZE, remaining)
        data = stream.read(length)
        if len(data) != length:
            raise ValueError('File changed during snapshot')
        checksum.update(data)
        blocks.append(write(root, data, defer_verification=defer_verification))
        remaining -= length
    if stream.read(1):
        raise ValueError('File changed during snapshot')
    name = checksum.hexdigest()
    return {'object': name, 'blocks': blocks, 'size': size,
            'block_map_hash': validation.block_map_hash(name, size, blocks)}


def write(root, data, *, defer_verification=False):
    """Store bytes. Only defer existing-object checks for a verified batch save."""
    name = digest(data)
    folder = directory(root)
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / name
    if path.exists() or path.is_symlink():
        if not defer_verification:
            verify_object(folder, name)
        return name
    temporary = folder / (uuid.uuid4().hex + '.tmp')
    try:
        with open(temporary, 'xb', opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return name


def packed_version(record):
    if len(validation.checkpoints(record)) > 1:
        return 6
    # Older clients would treat a workspace at the checkpoint as fully applied.
    if record.get('at_checkpoint'):
        return 5
    return content_version(record)


def content_version(record):
    if any('blocks' in entry for entry in _file_entries(record)):
        return 4
    # Older collectors would miss content referenced only by the checkpoint.
    return 3 if 'before_verification' in record else 2


def pack(root, record):
    result = copy.deepcopy(record)
    for entry in _file_entries(result):
        data = base64.b64decode(entry.pop('data'), validate=True)
        if record.get('format_version') == 4 and len(data) > BLOCK_SIZE:
            entry.update(write_blocks(root, io.BytesIO(data), len(data)))
        else:
            entry['object'] = write(root, data)
    result['format_version'] = packed_version(result)
    return result


def format_version(record):
    if not isinstance(record, dict):
        raise ValueError('Snapshot record must be an object')
    version = record.get('format_version', 1)
    if type(version) is not int or version not in (1, 2, 3, 4, 5, 6):
        raise ValueError('Unsupported snapshot format version')
    if (version == 6) != (len(validation.checkpoints(record)) > 1):
        raise ValueError('Snapshot format does not match the verification checkpoint sequence')
    if version == 6:
        return version
    if (version == 5) != bool(record.get('at_checkpoint')):
        raise ValueError('Snapshot format does not match the checkpoint restore state')
    if version != 4 and (version in (3, 5)) != ('before_verification' in record):
        raise ValueError('Snapshot format does not match the verification checkpoint')
    return version


def unpack(root, record):
    version = format_version(record)
    validation.record(record, object_refs=version >= 2)
    result = copy.deepcopy(record)
    if version in (5, 6):
        # Keep the original storage policy when repacking after a move or pin.
        result['format_version'] = content_version(record)
    if version >= 2:
        for entry in _file_entries(result):
            entry['data'] = base64.b64encode(file_bytes(root, entry)).decode('ascii')
            for key in ('object', *BLOCK_FIELDS):
                entry.pop(key, None)
    return result


def _file_entries(record):
    return (
        entry
        for field in validation.snapshot_fields(record)
        for entry in record.get(field, {}).values()
        if entry['kind'] == 'file'
    )


def entry_objects(entry):
    """Return physical IDs. A chunked file's whole digest is a logical ID."""
    return entry['blocks'] if 'blocks' in entry else (entry['object'],)


def object_names(history):
    """Yield content-object IDs referenced by validated manifests."""
    for record in history:
        if format_version(record) >= 2:
            for entry in _file_entries(record):
                yield from entry_objects(entry)


def verify_object(folder, name):
    path = object_path(folder, name)
    with path.open('rb') as stream:
        checksum, _ = digest_stream(stream)
    if checksum != name:
        raise ValueError('Snapshot object checksum mismatch: ' + name)


def check_references(root, manifests, *, verify=False):
    """Check each distinct object once, streaming bytes when verifying hashes."""
    names = set(object_names(manifests))
    if not names:
        return names
    folder = directory(root)
    for name in sorted(names):
        if verify:
            verify_object(folder, name)
        else:
            object_path(folder, name)
    return names


def _legacy_contents(history):
    for record in history:
        if format_version(record) == 1:
            for entry in _file_entries(record):
                yield base64.b64decode(entry['data'], validate=True)


def _object_paths(root):
    folder = directory(root)
    if folder.exists():
        for path in sorted(folder.iterdir()):
            if re.fullmatch(r'[0-9a-f]{64}', path.name):
                yield path


def _object_size(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Unsafe snapshot object encountered: ' + path.name)
    return info.st_size


def storage_usage(root):
    """Report snapshot sizes from manifests and object metadata."""
    from .core import records, snapshot_directory

    history = records(root, contents=False)
    snapshots = snapshot_directory(root)
    manifest_bytes = sum((snapshots / (record['id'] + '.json')).stat().st_size for record in history)
    references = Counter(object_names(history))
    legacy_names = set()
    logical_bytes = 0
    for data in _legacy_contents(history):
        legacy_names.add(digest(data))
        logical_bytes += len(data)

    retained = {'count': 0, 'bytes': 0}
    reclaimable = {'count': 0, 'bytes': 0}
    for path in _object_paths(root):
        size = _object_size(path)
        copies = references[path.name]
        logical_bytes += copies * size
        bucket = retained if copies or path.name in legacy_names else reclaimable
        bucket['count'] += 1
        bucket['bytes'] += size

    return {
        'snapshots': {'count': len(history), 'bytes': manifest_bytes, 'logical_file_bytes': logical_bytes},
        'objects': {'retained': retained, 'reclaimable': reclaimable},
        'total_bytes': manifest_bytes + retained['bytes'] + reclaimable['bytes'],
    }


def collect(root, dry_run=True):
    """Collect unreferenced objects and return their count and total size."""
    report = collect_report(root, dry_run=dry_run)
    return len(report['candidates']), report['candidate_bytes']


def collect_report(root, dry_run=True, *, expect_fingerprint=None):
    """Plan or apply object collection while the caller holds the workspace lock."""
    from .core import records
    history = records(root, contents=False)
    referenced = check_references(root, history, verify=True)
    referenced.update(digest(data) for data in _legacy_contents(history))
    candidates = [(path, _object_size(path)) for path in _object_paths(root) if path.name not in referenced]
    entries = [{'object': path.name, 'bytes': size} for path, size in candidates]
    report = {'candidates': entries, 'candidate_bytes': sum(size for _, size in candidates),
              'dry_run': dry_run, 'removed_count': 0 if dry_run else len(candidates)}
    if dry_run or expect_fingerprint is not None:
        current = fingerprint({'operation': 'gc', 'candidates': entries})
        if expect_fingerprint is not None and current != expect_fingerprint:
            raise ValueError('GC fingerprint changed. Run gc --dry-run --json to preview again.')
        if dry_run:
            report['fingerprint'] = current
    if not dry_run:
        for path, _ in candidates:
            path.unlink()
    return report
