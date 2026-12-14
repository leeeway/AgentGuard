"""Export and verify tar archives against validated snapshot manifests."""
from contextlib import nullcontext
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import stat
import tarfile
from tempfile import NamedTemporaryFile
import zlib

from . import objects

MEMBER_TYPES = {
    'file': (tarfile.REGTYPE, tarfile.AREGTYPE),
    'dir': (tarfile.DIRTYPE,),
    'link': (tarfile.SYMTYPE,),
}


def export_snapshot(root, entries, destination, *, compress=False):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Archive destination already exists: ' + json.dumps(str(destination)))
    output = NamedTemporaryFile(mode='wb', dir=destination.parent, prefix='.agentguard-export-', delete=False)
    temporary = Path(output.name)
    try:
        with output:
            writer = gzip.GzipFile(fileobj=output, mode='wb', filename='', mtime=0) if compress else nullcontext(output)
            with writer as stream, tarfile.open(fileobj=stream, mode='w', format=tarfile.PAX_FORMAT) as archive:
                for path, entry in sorted(entries.items()):
                    _add_entry(archive, root, path, entry)
            output.flush()
            os.fsync(output.fileno())
        # Publish only the finished archive and leave any existing destination alone.
        os.link(temporary, destination)
    finally:
        temporary.unlink()
    return len(entries)


def select_entries(manifest, *, paths=(), directories=()):
    if not (paths or directories):
        return manifest
    for path in paths:
        if path not in manifest:
            raise ValueError('Path is absent from the selected snapshot: ' + json.dumps(path))
    for path in directories:
        if manifest.get(path, {}).get('kind') != 'dir':
            raise ValueError('Directory is absent from the selected snapshot: ' + json.dumps(path))
    selected = set(paths) | set(directories)
    ancestors = {parent.as_posix() for path in selected for parent in PurePosixPath(path).parents}
    selected.update(ancestors)
    prefixes = tuple(path + '/' for path in directories)
    return {path: entry for path, entry in manifest.items() if path in selected or path.startswith(prefixes)}


def describe_entries(root, entries):
    rows = []
    total_bytes = 0
    sizes = {}
    for path, entry in sorted(entries.items()):
        size = None
        if entry['kind'] == 'file':
            if 'data' in entry:
                size = len(objects.file_bytes(root, entry))
            else:
                size = 0
                for name in objects.entry_objects(entry):
                    if name not in sizes:
                        sizes[name] = objects.object_path(objects.directory(root), name).stat().st_size
                    size += sizes[name]
                if 'blocks' in entry and size != entry['size']:
                    raise ValueError('Snapshot block size mismatch: ' + entry['object'])
            total_bytes += size
        rows.append({'path': path, 'kind': entry['kind'], 'size_bytes': size})
    return {'entry_count': len(rows), 'file_bytes': total_bytes, 'entries': rows}


def verify_export(root, entries, source):
    if not source.is_file():
        raise ValueError('Archive source must be a regular file.')
    issues = []
    seen = set()
    archive_entries = 0
    try:
        with source.open('rb') as raw:
            reader = gzip.GzipFile(fileobj=raw) if raw.peek(2)[:2] == b'\x1f\x8b' else nullcontext(raw)
            with reader as stream, tarfile.open(fileobj=stream, mode='r:', tarinfo=_StrictTarInfo) as archive:
                for member in archive:
                    archive_entries += 1
                    if member.size < 0:
                        raise tarfile.ReadError('Archive member has a negative size.')
                    path = member.name
                    if path in seen:
                        issues.append({'path': path, 'reason': 'duplicate'})
                        continue
                    seen.add(path)
                    if path not in entries:
                        issues.append({'path': path, 'reason': 'unexpected'})
                        continue
                    for reason in _member_issues(archive, root, member, entries[path]):
                        issues.append({'path': path, 'reason': reason})
                _verify_end(stream)
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ValueError(f'Could not read archive: {exc}') from exc
    issues.extend({'path': path, 'reason': 'missing'} for path in sorted(entries.keys() - seen))
    return {'matches': not issues, 'expected_entries': len(entries), 'archive_entries': archive_entries, 'issues': issues}


def _member_issues(archive, root, member, entry):
    kind = entry['kind']
    if member.type not in MEMBER_TYPES[kind] or member.sparse is not None:
        yield 'type'
        return
    if member.mode != _archive_mode(entry):
        yield 'mode'
    if kind == 'file':
        expected = objects.digest(objects.file_bytes(root, entry)) if 'data' in entry else entry['object']
        with archive.extractfile(member) as file:
            actual, _ = objects.digest_stream(file)
        if actual != expected:
            yield 'content'
    else:
        if member.size:
            yield 'size'
        if kind == 'link' and member.linkname != entry['target']:
            yield 'link-target'


class _StrictTarInfo(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buf, encoding, errors):
        # TarFile can otherwise treat an invalid header after a member as EOF.
        try:
            return super().frombuf(buf, encoding, errors)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as exc:
            raise tarfile.ReadError(str(exc)) from exc


def _verify_end(stream):
    # The strict parser has consumed the first zero block.
    trailing_bytes = 0
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        if chunk.count(0) != len(chunk):
            raise tarfile.ReadError('Archive has invalid data after its last member.')
        trailing_bytes += len(chunk)
    if trailing_bytes < tarfile.BLOCKSIZE or trailing_bytes % tarfile.BLOCKSIZE:
        raise tarfile.ReadError('Archive end marker is missing or incomplete.')


def _archive_mode(entry):
    return entry.get('mode', 0o777) & 0o777


def _add_entry(archive, root, path, entry):
    member = tarfile.TarInfo(path)
    member.mode = _archive_mode(entry)
    if entry['kind'] == 'dir':
        member.type = tarfile.DIRTYPE
        archive.addfile(member)
    elif entry['kind'] == 'link':
        member.type = tarfile.SYMTYPE
        member.linkname = entry['target']
        archive.addfile(member)
    elif 'data' in entry:
        data = objects.file_bytes(root, entry)
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    elif 'blocks' in entry:
        member.size = entry['size']
        with io.BufferedReader(_BlockReader(objects.read_blocks(root, entry))) as reader:
            archive.addfile(member, reader)
    else:
        _add_object(archive, member, root, entry['object'])


class _BlockReader(io.RawIOBase):
    """Adapt a sequence of verified blocks to tarfile's fixed-size reads."""
    def __init__(self, blocks):
        self.blocks = blocks
        self.pending = memoryview(b'')

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.pending:
            self.pending = memoryview(next(self.blocks, b''))
        n = min(len(buffer), len(self.pending))
        buffer[:n] = self.pending[:n]
        self.pending = self.pending[n:]
        return n


def _add_object(archive, member, root, name):
    path = objects.object_path(objects.directory(root), name)
    with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Missing or unsafe snapshot object: ' + name)
        member.size = info.st_size
        reader = _HashingReader(stream)
        archive.addfile(member, reader)
        if reader.checksum.hexdigest() != name or stream.read(1):
            raise ValueError('Snapshot object checksum mismatch: ' + name)


class _HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.checksum = hashlib.sha256()

    def read(self, size):
        data = self.stream.read(size)
        self.checksum.update(data)
        return data
