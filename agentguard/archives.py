"""Export validated snapshot entries as standalone tar archives."""
import io
import json
import os
from pathlib import Path, PurePosixPath
import tarfile
from tempfile import NamedTemporaryFile

from . import objects


def export_snapshot(root, manifest, destination, *, directories=()):
    paths = _archive_paths(manifest, directories)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError('Archive destination already exists: ' + json.dumps(str(destination)))
    output = NamedTemporaryFile(mode='wb', dir=destination.parent, prefix='.agentguard-export-', delete=False)
    temporary = Path(output.name)
    try:
        with output:
            with tarfile.open(fileobj=output, mode='w', format=tarfile.PAX_FORMAT) as archive:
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
    else:
        data = objects.file_bytes(root, entry)
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
