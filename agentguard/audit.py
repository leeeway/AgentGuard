"""Append-only cooperative decision logs. Command arguments are never accepted."""
from collections import deque
from datetime import datetime, timezone
import json
import os
import re
import stat


SOURCES = ('cli', 'python', 'node')
DECISIONS = ('allowed', 'warning', 'blocked', 'confirmed')
SESSION_ID_PATTERN = r'[0-9]{20}-[0-9a-f]{32}'
SESSION_LOG = re.compile(SESSION_ID_PATTERN + r'\.jsonl')


def directory(root):
    from .core import store
    path = store(root) / 'audit'
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ValueError('Audit storage must be a directory, not a symbolic link')
    return path


def path_for(root, session):
    if not re.fullmatch(SESSION_ID_PATTERN, session):
        raise ValueError('Invalid audit session identifier')
    return directory(root) / (session + '.jsonl')


def initialize(root, session):
    path = path_for(root, session)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    return path


def append(path, source, event, decision, rules):
    row = {'timestamp': datetime.now(timezone.utc).isoformat(), 'pid': os.getpid(),
           'source': source, 'event': event, 'decision': decision, 'rules': rules}
    data = (json.dumps(row, separators=(',', ':')) + '\n').encode()
    fd = os.open(path, os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW)
    try:
        if os.write(fd, data) != len(data):
            raise OSError('Incomplete audit write')
    finally:
        os.close(fd)


def read(root, session, limit, *, sources=(), events=(), decisions=()):
    path = path_for(root, session)
    return list(deque(_matching_rows(path, sources, events, decisions), maxlen=limit))


def read_all(root, limit, *, sources=(), events=(), decisions=()):
    """Read matching events in session ID order, retaining only the last limit rows."""
    rows = deque(maxlen=limit)
    for path in log_paths(root):
        rows.extend({'session': path.stem, **row}
                    for row in _matching_rows(path, sources, events, decisions))
    return list(rows)


def log_paths(root):
    """List managed logs, including those without a retained snapshot."""
    folder = directory(root)
    try:
        return sorted(path for path in folder.iterdir() if SESSION_LOG.fullmatch(path.name))
    except FileNotFoundError:
        return []


def _matching_rows(path, sources, events, decisions):
    for index, row in enumerate(_rows(path, missing_ok=True), 1):
        if row is None:
            raise ValueError(f'Invalid audit event at line {index} in session {path.stem}')
        if ((not sources or row['source'] in sources)
                and (not events or row['event'] in events)
                and (not decisions or row['decision'] in decisions)):
            yield row


def inspect_log(path):
    """Count valid and invalid events without retaining event contents."""
    valid = invalid = 0
    first_invalid = None
    for index, row in enumerate(_rows(path), 1):
        if row is None:
            invalid += 1
            if first_invalid is None:
                first_invalid = index
        else:
            valid += 1
    return {'valid_events': valid, 'invalid_events': invalid, 'first_invalid_line': first_invalid}


def _rows(path, *, missing_ok=False):
    """Yield one validated event or None per line, preserving line numbers."""
    try:
        stream = open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK))
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    with stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Audit session logs must be regular files: ' + path.stem)
        for line in stream:
            try:
                row = json.loads(line.decode('utf-8'))
                if (not isinstance(row, dict) or set(row) != {'timestamp', 'pid', 'source', 'event', 'decision', 'rules'}
                        or row['source'] not in SOURCES
                        or row['decision'] not in DECISIONS
                        or type(row['pid']) is not int or not isinstance(row['rules'], list)
                        or any(type(rule) is not int or rule < 1 for rule in row['rules'])
                        or not isinstance(row['event'], str) or not isinstance(row['timestamp'], str)):
                    raise ValueError('Invalid event')
            except (ValueError, RecursionError):
                row = None
            yield row


def prune(root, keep_archived=30, dry_run=False, *, expect_fingerprint=None):
    """Keep all snapshot-linked logs and the newest N archived session logs.

    Caller must hold the workspace lock. Log payloads are never read here.
    """
    from .core import records
    from .objects import check_references, fingerprint
    if type(keep_archived) is not int or keep_archived < 0:
        raise ValueError('Audit archive retention must be a nonnegative integer')
    # Invalid snapshots must not turn linked logs into deletion candidates.
    history = records(root, contents=False)
    referenced = {record['id'] for record in history}
    folder = directory(root)
    linked, archived = [], []
    ignored = 0
    if folder.exists():
        for path in sorted(folder.iterdir()):
            if not SESSION_LOG.fullmatch(path.name):
                ignored += 1
                continue
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Audit session logs must be regular files, not links or directories')
            item = {'session': path.stem, 'bytes': info.st_size}
            (linked if path.stem in referenced else archived).append(item)
    candidates = archived[:-keep_archived] if keep_archived else archived
    retained = archived[-keep_archived:] if keep_archived else []
    report = {'keep_archived': keep_archived, 'candidates': candidates,
              'snapshot_linked': linked, 'retained_archived': retained}
    if dry_run or expect_fingerprint is not None:
        current = fingerprint({'operation': 'audit-prune', **report})
        if expect_fingerprint is not None and current != expect_fingerprint:
            raise ValueError('Audit prune fingerprint changed. Run audit-prune --dry-run --json to preview again.')
        if dry_run:
            report['fingerprint'] = current
    if candidates and not dry_run:
        check_references(root, history, verify=True)
        for item in candidates:
            (folder / (item['session'] + '.jsonl')).unlink()
    return dict(report, dry_run=dry_run, candidate_bytes=sum(item['bytes'] for item in candidates),
                ignored_entries=ignored, removed_count=0 if dry_run else len(candidates))
