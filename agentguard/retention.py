"""Snapshot retention shared by automatic and explicit pruning."""


def reasons(record):
    protected = []
    if record.get('pinned', False):
        protected.append('pinned')
    if 'after' not in record:
        protected.append('incomplete')
    if not record.get('undone', False):
        if record.get('at_checkpoint'):
            protected.append('at-checkpoint')
        if record.get('restored_paths'):
            protected.append('partially-restored')
        if record.get('automatic_rollback') in ('pending', 'failed'):
            protected.append('unfinished-recovery')
    return protected


def prune(root, maximum, dry_run=False, *, expect_fingerprint=None):
    """Plan or perform history pruning while the caller holds the workspace lock."""
    from .core import records, snapshot_directory
    from .objects import check_references, fingerprint
    if type(maximum) is not int or maximum < 1:
        raise ValueError('max_history must be a positive integer')
    history = records(root, contents=False)
    protected = []
    regular = []
    for record in history:
        keep = reasons(record)
        if keep:
            protected.append({'id': record['id'], 'reasons': keep})
        else:
            regular.append(record['id'])
    candidates = regular[:-maximum]
    report = {'max_history': maximum, 'total_sessions': len(history), 'candidates': candidates,
              'protected': protected, 'kept_regular': regular[-maximum:]}
    if dry_run or expect_fingerprint is not None:
        current = fingerprint({'operation': 'prune', **report})
        if expect_fingerprint is not None and current != expect_fingerprint:
            raise ValueError('Prune fingerprint changed. Run prune --dry-run --json to preview again.')
        if dry_run:
            report['fingerprint'] = current
    if candidates and not dry_run:
        # Check all referenced contents before removing any recovery data.
        check_references(root, history, verify=True)
        directory = snapshot_directory(root)
        for session in candidates:
            (directory / (session + '.json')).unlink()
    return dict(report, dry_run=dry_run, removed_count=0 if dry_run else len(candidates))
