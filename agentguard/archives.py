"""Export validated snapshot entries as standalone tar archives."""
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

from . import objects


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
                name = entry['object']
                if name not in sizes:
                    sizes[name] = objects.object_path(objects.directory(root), name).stat().st_size
                size = sizes[name]
            total_bytes += size
        rows.append({'path': path, 'kind': entry['kind'], 'size_bytes': size})
    return {'entry_count': len(rows), 'file_bytes': total_bytes, 'entries': rows}


def _add_entry(archive, root, path, entry):
    member = tarfile.TarInfo(path)
    member.mode = entry.get('mode', 0o777) & 0o777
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
    else:
        _add_object(archive, member, root, entry['object'])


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
