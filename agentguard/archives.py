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


def export_snapshot(root, manifest, destination, *, directories=(), compress=False):
    paths = _archive_paths(manifest, directories)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Archive destination already exists: ' + json.dumps(str(destination)))
    output = NamedTemporaryFile(mode='wb', dir=destination.parent, prefix='.agentguard-export-', delete=False)
    temporary = Path(output.name)
    try:
        with output:
            writer = gzip.GzipFile(fileobj=output, mode='wb', filename='', mtime=0) if compress else nullcontext(output)
            with writer as stream, tarfile.open(fileobj=stream, mode='w', format=tarfile.PAX_FORMAT) as archive:
                for path in paths:
                    _add_entry(archive, root, path, manifest[path])
            output.flush()
            os.fsync(output.fileno())
        # Publish only the finished archive and leave any existing destination alone.
        os.link(temporary, destination)
    finally:
        temporary.unlink()
    return len(paths)


def _archive_paths(manifest, directories):
    if not directories:
        return sorted(manifest)
    selected = set(directories)
    ancestors = set()
    for path in directories:
        if manifest.get(path, {}).get('kind') != 'dir':
            raise ValueError('Directory is absent from the selected snapshot: ' + json.dumps(path))
        ancestors.update(parent.as_posix() for parent in PurePosixPath(path).parents)
    prefixes = tuple(path + '/' for path in selected)
    return sorted(path for path in manifest if path in selected or path in ancestors or path.startswith(prefixes))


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
