"""Capture run phases under the workspace lock. The index lives for one run."""
from contextlib import contextmanager
import json
import os

from . import core, objects


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _stable_file(path, key, info):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    def check(current):
        if _signature(current) != _signature(info):
            raise ValueError(f'File changed during snapshot: {json.dumps(key)}')

    with open(path, 'rb', opener=opener) as stream:
        check(os.fstat(stream.fileno()))
        yield stream
        check(os.fstat(stream.fileno()))
    check(path.lstat())


def _read_file(path, key, info):
    with _stable_file(path, key, info) as stream:
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise ValueError(f'File changed during snapshot: {json.dumps(key)}')
    return data


class SessionSnapshots:
    def __init__(self, root, settings, incremental):
        self.root = root
        self.settings = settings
        self.incremental = incremental
        self.block_dedup = settings.get('snapshots', {}).get('block_dedup', True)
        self.previous = {}
        self.saved = None

    def save_phase(self, record, field):
        if not self.incremental:
            record[field] = core.capture(self.root, self.settings)
            core.save(self.root, record)
            return

        current = {}
        stats = dict(read_files=0, read_bytes=0, reused_files=0, reused_bytes=0)

        def store_file(key, path, info):
            signature = _signature(info)
            cached = self.previous.get(key)
            # A change in the same filesystem clock tick as the previous
            # manifest could be invisible. Re-read these files conservatively.
            if (cached and cached[0] == signature and info.st_ino
                    and info.st_dev == self.saved.st_dev
                    and info.st_ctime_ns < self.saved.st_mtime_ns):
                reference = cached[1]
                stats['reused_files'] += 1
                stats['reused_bytes'] += info.st_size
            else:
                # save() verifies all distinct objects together before publishing.
                if self.block_dedup and info.st_size > objects.BLOCK_SIZE:
                    with _stable_file(path, key, info) as stream:
                        reference = objects.write_blocks(self.root, stream, info.st_size, defer_verification=True)
                else:
                    data = _read_file(path, key, info)
                    reference = {'object': objects.write(self.root, data, defer_verification=True)}
                stats['read_files'] += 1
                stats['read_bytes'] += info.st_size
            current[key] = (signature, reference)
            return reference

        record[field] = core.capture(self.root, self.settings, store_file=store_file)
        record.setdefault('incremental_scans', {})[field] = stats
        path = core.save(self.root, record, object_refs=True)
        self.saved = path.stat()
        self.previous = current
