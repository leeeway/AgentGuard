"""Read-only health checks; never repair, delete locks, or disclose file contents."""
from . import audit, core, objects, locking, validation


def inspect(root, *, sessions=(), check_audit=False):
    for session in sessions:
        validation.session_id(session)
    sessions = sorted(set(sessions))
    checks = []
    def add(code, level, message, action=None, session=None, **details):
        row = {'code': code, 'level': level, 'message': message}
        if action:
            row['action'] = action
        if session:
            row['session'] = session
        row.update(details)
        checks.append(row)

    try:
        folder = core.store(root)
    except (OSError, ValueError) as exc:
        add('workspace-storage', 'error', str(exc), 'Inspect .agentguard without following its link.')
        return result(checks)
    try:
        settings = core.config(root)
        add('configuration', 'ok', 'Configuration is valid.')
        if not settings.get('safety', {}).get('blocked_patterns', []):
            add('empty-policy', 'warning', 'No launch command rules are configured.', 'Configure safety.blocked_patterns if command checks are intended.')
    except (OSError, ValueError) as exc:
        add('configuration', 'error', str(exc), 'Initialize the workspace or correct .agentguard/config.toml.')
    try:
        lock = locking.status(folder)
        state = lock['state']
        if state == 'active':
            add('workspace-lock', 'warning', 'A live operation or direct child holds the kernel workspace lock.',
                'Wait for it to finish; do not remove lock files.', state=state)
        elif state == 'recoverable':
            add('workspace-lock', 'warning', 'The kernel lock is free; a recognized interrupted-session marker remains.',
                'The next run, undo or gc will reclaim this marker. Inspect incomplete sessions separately.', state=state)
        elif state == 'legacy':
            add('workspace-lock', 'warning', 'A legacy or unrecognized session marker remains; ownership cannot be established.',
                'Remove only session.lock after confirming all old sessions and child processes have stopped.', state=state)
        else:
            add('workspace-lock', 'ok', 'Workspace kernel lock is free.', state=state)
    except (OSError, ValueError) as exc:
        add('workspace-lock', 'error', str(exc), 'Inspect lock file paths without deleting an active workspace.lock.')
    if check_audit:
        _inspect_audit(root, sessions, add)
    object_folder = None
    storage_error = None
    try:
        object_folder = objects.directory(root)
        add('object-storage', 'ok', 'Object storage path is valid; referenced contents are checked below.')
    except (OSError, ValueError) as exc:
        storage_error = str(exc)
        add('object-storage', 'error', storage_error, 'Inspect the object storage path; do not run garbage collection until repaired.')
    try:
        snapshot_folder = core.snapshot_directory(root)
        if sessions:
            paths = [snapshot_folder / (session + '.json') for session in sessions]
        else:
            paths = sorted(snapshot_folder.glob('*.json'))
    except (OSError, ValueError) as exc:
        add('snapshot-storage', 'error', str(exc), 'Inspect .agentguard/snapshots.')
        return result(checks)
    object_errors = {}
    repair_action = 'Preserve the record and restore missing or damaged data from a trusted backup.'
    for path in paths:
        try:
            if sessions:
                path.lstat()
            record = core.load_record(root, path, contents=False)
        except FileNotFoundError as exc:
            if sessions:
                add('snapshot-not-found', 'error', 'Requested session is not retained.',
                    'Use agentguard history to list retained sessions.', path.stem)
            else:
                add('snapshot-integrity', 'error', str(exc), repair_action, path.name)
            continue
        except (OSError, ValueError) as exc:
            add('snapshot-integrity', 'error', str(exc), repair_action, path.name)
            continue
        names = sorted(set(objects.object_names([record])))
        if names and object_folder is None:
            add('snapshot-integrity', 'error', storage_error, repair_action, path.name)
            continue

        issues = {}
        for name in names:
            if name not in object_errors:
                try:
                    objects.verify_object(object_folder, name)
                    object_errors[name] = None
                except (OSError, ValueError) as exc:
                    object_errors[name] = str(exc)
            message = object_errors[name]
            if message is not None:
                issues[name] = {'object': name, 'message': message, 'references': []}
        if issues:
            for field in validation.snapshot_fields(record):
                phase = field.replace('_', '-')
                for filename, entry in sorted(record.get(field, {}).items()):
                    if entry['kind'] == 'file':
                        for name in set(objects.entry_objects(entry)) & issues.keys():
                            issues[name]['references'].append({'snapshot': phase, 'path': filename})
            details = list(issues.values())
            message = f'Invalid snapshot {path.name}: ' + ', '.join(issue['message'] for issue in details)
            add('snapshot-integrity', 'error', message, repair_action, path.name, object_issues=details)
            continue
        add('snapshot-integrity', 'ok', 'Manifest and referenced contents validated.', session=record['id'])
        if 'after' not in record:
            add('incomplete-session', 'warning', 'This session has no final snapshot.',
                'Once the command has stopped, use recover --dry-run if this is the latest non-undone session.', record['id'])
        if not record.get('undone') and record.get('automatic_rollback') in ('pending', 'failed'):
            add('unfinished-recovery', 'warning', 'Automatic recovery is not confirmed complete.', 'Inspect the workspace and session diff; if complete, use undo --dry-run before attempting recovery.', record['id'])
    if not paths:
        add('snapshot-inventory', 'ok', 'No recorded sessions.')
    return result(checks)


def _inspect_audit(root, sessions, add):
    try:
        paths = [audit.path_for(root, session) for session in sessions] if sessions else audit.log_paths(root)
    except (OSError, ValueError) as exc:
        add('audit-storage', 'error', str(exc), 'Inspect .agentguard/audit without following links.')
        return
    if not paths:
        add('audit-inventory', 'ok', 'No managed audit logs.')
    for path in paths:
        try:
            counts = audit.inspect_log(path)
        except FileNotFoundError:
            # Older sessions can predate audit logging.
            add('audit-inventory', 'ok', 'No audit log available.', session=path.stem)
        except (OSError, ValueError):
            add('audit-integrity', 'error', 'Cannot read a regular audit log.',
                'Check the log type and permissions without following links.', path.stem)
        else:
            if counts['invalid_events']:
                message = (f"Invalid audit events: {counts['invalid_events']}. "
                           f"First invalid event at line {counts['first_invalid_line']}.")
                add('audit-integrity', 'error', message,
                    'Preserve the log and compare it with a trusted backup.', path.stem, **counts)
            else:
                add('audit-integrity', 'ok', f"Validated audit events: {counts['valid_events']}.",
                    session=path.stem, **counts)


def result(checks):
    errors = sum(row['level'] == 'error' for row in checks)
    warnings = sum(row['level'] == 'warning' for row in checks)
    return {'status': 'error' if errors else 'warning' if warnings else 'ok',
            'errors': errors, 'warnings': warnings, 'checks': checks}
