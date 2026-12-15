from datetime import datetime, timezone
from itertools import islice
import json
import math
import re
import shlex
from pathlib import Path
import subprocess
import time
import uuid

import click

from . import archives, core, runtime, inspection, objects, inventory, diagnostics, processes, audit, privacy, profiles, retention
from .locking import workspace_lock
from .snapshots import SessionSnapshots


class NumberedChoice(click.ParamType):
    def __init__(self, choices, prefix):
        self.choices = choices
        self.numbered = re.compile(re.escape(prefix) + r'[1-9][0-9]{0,8}')
        self.name = '[' + '|'.join((*choices, prefix + 'N')) + ']'

    def get_metavar(self, param, ctx=None):
        return self.name

    def convert(self, value, param, ctx):
        if value in self.choices or self.numbered.fullmatch(value):
            return value
        self.fail(f'Expected {self.name} with a positive command number.', param, ctx)


SNAPSHOT = NumberedChoice(('before', 'before-verification', 'after'), 'after-verification-')
PHASE = NumberedChoice(('session', 'agent', 'verification'), 'verification-')


class GuardGroup(click.Group):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (OSError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=GuardGroup)
@click.version_option(version='0.1.0', prog_name='agentguard')
def main():
    """Local command checks and session rollback for coding agents."""


@main.command()
def init():
    """Initialize the current workspace without overwriting configuration."""
    core.initialize(Path.cwd())
    click.echo('Initialized .agentguard/config.toml')


@main.command(context_settings={'ignore_unknown_options': True})
@click.option('--profile', help='Use named run settings from profiles in config.toml.')
@click.option('--incremental/--no-incremental', default=None,
              help='Reuse unchanged files and deduplicate large files in 1 MiB blocks. Overrides snapshots.incremental.')
@click.option('--python-hooks/--no-python-hooks', default=None, help='Inject cooperative subprocess checks into Python interpreters.')
@click.option('--protect-files/--no-protect-files', default=None, help='Block protected paths in enabled Python/Node.js hooks.')
@click.option('--node-hooks/--no-node-hooks', default=None, help='Inject cooperative child_process checks into Node.js.')
@click.option('--rollback-on-failure/--no-rollback-on-failure', default=None, help='Restore this session when the command exits nonzero.')
@click.option('--no-verify', is_flag=True, help='Disable profile verification, its timeout, and its checkpoint for this run.')
@click.option('--verify', multiple=True, help='Validation command after success; repeat to run checks in order.')
@click.option('--verify-checkpoint/--no-verify-checkpoint', default=None,
              help='Save a workspace snapshot before each verification command.')
@click.option('--verify-timeout', type=click.FloatRange(min=0, min_open=True), help='Maximum seconds per verification command (noninteractive).')
@click.argument('command', nargs=-1, type=click.UNPROCESSED, required=True)
def run(command, incremental, python_hooks, node_hooks, rollback_on_failure, verify, verify_timeout,
        protect_files, profile, no_verify, verify_checkpoint):
    """Check a launch command, snapshot the workspace, and execute it."""
    if no_verify and (verify or verify_timeout is not None or verify_checkpoint):
        raise click.UsageError('--no-verify cannot be combined with --verify, --verify-timeout, or --verify-checkpoint.')
    root = Path.cwd()
    settings = core.config(root)
    if incremental is None:
        incremental = settings.get('snapshots', {}).get('incremental', False)
    selected = profiles.resolve(settings, profile, {
        'python_hooks': python_hooks, 'node_hooks': node_hooks,
        'protect_files': protect_files, 'rollback_on_failure': rollback_on_failure,
        'verify': list(verify) if verify else None, 'verify_timeout': verify_timeout,
        'verify_checkpoint': verify_checkpoint,
    })
    python_hooks = selected['python_hooks']
    node_hooks = selected['node_hooks']
    protect_files = selected['protect_files']
    rollback_on_failure = selected['rollback_on_failure']
    verify = [] if no_verify else selected['verify']
    verify_timeout = None if no_verify else selected['verify_timeout']
    verify_checkpoint = not no_verify and selected['verify_checkpoint']
    if verify_checkpoint and not verify:
        raise click.UsageError('--verify-checkpoint requires at least one verification command.')
    if protect_files and not (python_hooks or node_hooks):
        raise click.UsageError('--protect-files requires --python-hooks or --node-hooks.')
    if verify_timeout is not None and (not math.isfinite(verify_timeout) or not verify):
        raise click.UsageError('--verify-timeout requires --verify and a finite positive duration.')
    if protect_files and not settings.get('privacy', {}).get('protected_files', privacy.DEFAULT_PROTECTED):
        raise click.ClickException('--protect-files requires at least one privacy.protected_files rule.')
    directory = core.store(root)
    # Exclusive lock prevents concurrent sessions and undo in this workspace.
    with workspace_lock(directory) as lock_fd:
        validators = []
        for index, text in enumerate(verify, 1):
            try:
                parsed = shlex.split(text)
            except ValueError as exc:
                raise click.ClickException(f'Invalid quoting in verification command {index}.') from exc
            if not parsed or not parsed[0]:
                raise click.ClickException(f'Verification command {index} must not be empty.')
            validators.append(parsed)
        # Check all launch commands before allowing the agent to modify files.
        for label, argv in [('Launch command', command)] + [
            (f'Verification command {i}', argv) for i, argv in enumerate(validators, 1)
        ]:
            evaluation = core.evaluate(argv, settings)
            if evaluation['matched_rules']:
                mode = evaluation['mode']
                rules = ', '.join(map(str, evaluation['matched_rules']))
                if mode == 'block':
                    raise click.ClickException(f'{label} blocked by safety rules: {rules}.')
                if mode == 'ask' and not click.confirm(f'{label} matches safety rules. Continue?', default=False):
                    raise click.ClickException('Launch cancelled.')
                click.echo(f'Warning: {label} matches safety rules.', err=True)
        click.echo('Session snapshots enabled. ' + ('Protected-file access checks enabled for selected runtime hooks.' if protect_files else 'Protected-file blocking is disabled.'), err=True)
        record = {
            'id': f'{time.time_ns():020d}-{uuid.uuid4().hex}',
            'started_at': datetime.now(timezone.utc).isoformat(),
            'profile': profile,
            'file_protection': protect_files,
            'hooks': [name for name, enabled in [('python', python_hooks), ('node', node_hooks)] if enabled],
            'automatic_rollback': 'pending' if rollback_on_failure else 'disabled',
            'verification': {'requested': len(validators), 'exit_codes': [], 'state': 'pending' if validators else 'disabled'},
            'snapshot_excludes': list(settings.get('snapshots', {}).get('exclude', [])),
        }
        if verify_timeout is not None:
            record['verification']['timeout_seconds'] = verify_timeout
            record['verification']['timed_out'] = []
        snapshots = SessionSnapshots(root, settings, incremental)
        snapshots.save_phase(record, 'before')
        audit_path = audit.initialize(root, record['id'])
        decision = core.evaluate(command, settings)
        audit.append(audit_path, 'cli', 'launch', 'confirmed' if decision['decision'] == 'confirmation-required' else decision['decision'], decision['matched_rules'])
        env = runtime.environment(settings, python_hooks, node_hooks, audit_path=audit_path, protected_root=root if protect_files else None)
        capture_final = True
        try:
            result = subprocess.run(command, check=False, env=env, pass_fds=(lock_fd,))
            code = result.returncode
            record['command_exit_code'] = code
            if code != 0 and validators:
                record['verification']['state'] = 'skipped'
            if code == 0 and validators:
                for index, argv in enumerate(validators, 1):
                    if verify_checkpoint:
                        capture_final = False
                        field = 'before_verification' if index == 1 else f'after_verification_{index - 1}'
                        try:
                            snapshots.save_phase(record, field)
                        except (OSError, ValueError) as exc:
                            raise click.ClickException(f'Could not save verification checkpoint before command {index}: {exc}') from exc
                    click.echo(f'Running verification {index}/{len(validators)}.', err=True)
                    decision = core.evaluate(argv, settings)
                    audit.append(audit_path, 'cli', f'verification.{index}', 'confirmed' if decision['decision'] == 'confirmation-required' else decision['decision'], decision['matched_rules'])
                    capture_final = True
                    try:
                        code, timed_out = processes.verify(argv, env, verify_timeout, lock_fd=lock_fd)
                        if timed_out:
                            record['verification']['timed_out'].append(index)
                            click.echo(f'Verification command {index} timed out; process group stopped.', err=True)
                    except OSError:
                        code = 127
                        click.echo(f'Verification command {index} could not be started.', err=True)
                    record['verification']['exit_codes'].append(code)
                    if code != 0:
                        break
                record['verification']['state'] = 'passed' if code == 0 else 'failed'
            record['exit_code'] = code
            if rollback_on_failure and code == 0:
                record['automatic_rollback'] = 'not-needed'
        except OSError:
            if rollback_on_failure:
                record['automatic_rollback'] = 'not-started'
            raise
        finally:
            if capture_final:
                record['finished_at'] = datetime.now(timezone.utc).isoformat()
                snapshots.save_phase(record, 'after')
        if rollback_on_failure and code != 0:
            if incremental:
                record = objects.unpack(root, record)
            try:
                core.restore(root, record)
            except (OSError, ValueError) as exc:
                record['automatic_rollback'] = 'failed'
                core.save(root, record)
                raise click.ClickException(
                    f'Command exited {code}; automatic rollback failed: {exc}. '
                    'Inspect history and workspace before retrying undo.'
                ) from exc
            record['automatic_rollback'] = 'restored'
            core.save(root, record)
            click.echo(f'Command exited {code}; session changes restored.', err=True)
        retention.prune(root, settings.get('snapshots', {}).get('max_history', 30))
        archived = settings.get('audit', {}).get('max_archived_sessions')
        if archived is not None:
            try:
                audit.prune(root, archived)
            except (OSError, ValueError) as exc:
                raise click.ClickException(f'Command exited {code}; audit retention failed: {exc}') from exc
    raise click.exceptions.Exit(code if code >= 0 else 128 - code)


@main.command('recover')
@click.option('--session', help='Require the latest non-undone session to match this exact ID.')
@click.option('--dry-run', is_flag=True, help='Preview changed paths without saving a final snapshot.')
@click.option('--json', 'as_json', is_flag=True, help='Emit changes and a recovery fingerprint as JSON.')
@click.option('--expect-fingerprint', help='Require the current recovery fingerprint to match a preview.')
def recover_command(session, dry_run, as_json, expect_fingerprint):
    """Save the current workspace as the final snapshot of an interrupted session."""
    root = Path.cwd()
    settings = core.config(root)
    with workspace_lock(core.store(root)):
        history = core.records(root, contents=False, check_objects=False)
        latest = next((record for record in reversed(history) if not record.get('undone')), None)
        if latest is None or 'after' in latest:
            raise click.ClickException('The latest non-undone session must be incomplete to recover it.')
        if session is not None and session != latest['id']:
            raise click.ClickException('The requested session is not the latest non-undone session.')

        # Recovery captures the same scope as the original run, with today's budget.
        if dry_run:
            objects.check_references(root, [latest], verify=True)
            record = latest
        else:
            record = objects.unpack(root, latest)
        limits = dict(settings.get('snapshots', {}), exclude=latest.get('snapshot_excludes', []))
        current = core.capture(root, {'snapshots': limits}, contents=not dry_run)

        fingerprint = None
        if as_json or expect_fingerprint is not None:
            fingerprint = inspection.recovery_fingerprint(latest, current)
        if expect_fingerprint is not None and fingerprint != expect_fingerprint:
            raise click.ClickException('Recovery fingerprint changed. Run recover --dry-run --json to preview again.')
        if dry_run or as_json:
            report = inspection.recovery_report(latest, current, dry_run=dry_run, fingerprint=fingerprint)
        if not dry_run:
            record['after'] = current
            record['recovered_at'] = datetime.now(timezone.utc).isoformat()
            core.save(root, record)
    if as_json:
        click.echo(json.dumps(report))
    elif dry_run:
        click.echo(f"Recovery preview for session {record['id']}")
        click.echo(inspection.format_diff(report), nl=False)
    else:
        click.echo(f"Saved the current workspace as the final snapshot for session {record['id']}.")
        click.echo('Use agentguard undo --dry-run to review the rollback.')


def _emit_restore_report(operation, record, dry_run, paths, conflicts=(), *, fingerprint=None, transition=None):
    report = {
        'operation': operation, 'session': record['id'] if record else None,
        'dry_run': dry_run, 'paths': paths, 'conflicts': list(conflicts),
    }
    if fingerprint is not None:
        report['fingerprint'] = fingerprint
    if transition:
        report['from_snapshot'], report['to_snapshot'] = (field.replace('_', '-') for field in transition)
    click.echo(json.dumps(report))


def _restore_session(apply, operation, root, record, dry_run, paths, as_json, *, expect_fingerprint, step):
    transition = None
    if record is not None and (step or record.get('at_checkpoint')):
        if paths:
            raise click.UsageError('Cannot use --path at a verification checkpoint. Finish undo or redo first.')
        transition = core.step_transition(record, operation, step=step)
    fingerprint = None
    needs_fingerprint = expect_fingerprint is not None or (dry_run and as_json)
    if needs_fingerprint and record is not None and 'after' in record:
        fingerprint = inspection.restore_fingerprint(record, operation, paths, transition=transition)
    if expect_fingerprint is not None and fingerprint != expect_fingerprint:
        raise click.ClickException(f'Restore fingerprint changed. Run {operation} --dry-run --json to preview again.')

    touched = []
    try:
        if record is not None:
            loaded = objects.unpack(root, record)
            touched = apply(root, loaded, dry_run=dry_run, paths=paths, step=step)
    except core.RestoreConflict as exc:
        if not as_json:
            raise
        _emit_restore_report(operation, record, dry_run, exc.paths, exc.conflicts, transition=transition)
        raise click.exceptions.Exit(1) from exc
    if as_json:
        _emit_restore_report(operation, record, dry_run, touched, fingerprint=fingerprint if dry_run else None,
                             transition=transition)
    elif transition:
        source, target = (field.replace('_', '-') for field in transition)
        click.echo(f"{operation.title()} {'preview ' if dry_run else ''}{source} -> {target}")
    return touched


@main.command()
@click.option('--all', 'undo_all', is_flag=True, help='Restore the latest session (currently one snapshot per session).')
@click.option('--step', is_flag=True, help='Move back one phase in a session with a verification checkpoint.')
@click.option('--session', help='Require the latest non-undone session to match this exact ID.')
@click.option('--dry-run', is_flag=True, help='Check conflicts and preview paths without changing files.')
@click.option('--json', 'as_json', is_flag=True, help='Emit the session, paths, and any workspace conflicts as JSON.')
@click.option('--expect-fingerprint', help='Require the undo plan to match a previous JSON preview.')
@click.option('--path', 'paths', multiple=True, help='Restore only this exact relative file/link path; repeatable.')
def undo(undo_all, step, session, dry_run, as_json, paths, expect_fingerprint):
    """Undo the latest session, refusing to overwrite subsequent edits."""
    if undo_all and paths:
        raise click.UsageError('--all and --path cannot be combined.')
    if step and (undo_all or paths):
        raise click.UsageError('--step cannot be combined with --all or --path.')
    root = Path.cwd()
    core.config(root)
    with workspace_lock(core.store(root)):
        history = core.records(root, contents=False, check_objects=False)
        record = next((r for r in reversed(history) if not r.get('undone')), None)
        if session is not None and (record is None or record['id'] != session):
            raise click.ClickException('The requested session is not the latest non-undone session.')
        if record is not None and 'after' not in record:
            raise click.ClickException('The latest session is incomplete. Run agentguard recover --dry-run to inspect it.')
        touched = _restore_session(core.restore, 'undo', root, record, dry_run, paths, as_json,
                                   expect_fingerprint=expect_fingerprint, step=step)
    if as_json:
        return
    if record is None:
        click.echo('No sessions to undo.')
    elif dry_run:
        for path in touched:
            click.echo('would restore: ' + json.dumps(path, ensure_ascii=False))
        click.echo(f'Undo preview: {len(touched)} paths; no files changed.')
    elif not step and not record.get('at_checkpoint'):
        click.echo('Restored selected paths.' if paths else 'Restored the latest session.')


@main.command('redo')
@click.option('--step', is_flag=True, help='Move forward one phase in a session with a verification checkpoint.')
@click.option('--session', help='Full session ID; defaults to the most recently undone session.')
@click.option('--dry-run', is_flag=True, help='Preview redo and check conflicts without changing files.')
@click.option('--json', 'as_json', is_flag=True, help='Emit the session, paths, and any workspace conflicts as JSON.')
@click.option('--expect-fingerprint', help='Require the redo plan to match a previous JSON preview.')
@click.option('--path', 'paths', multiple=True, help='Reapply only this exact relative file/link path; repeatable.')
def redo_command(step, session, dry_run, as_json, paths, expect_fingerprint):
    """Reapply recorded agent results for previously undone paths."""
    if step and paths:
        raise click.UsageError('--step cannot be combined with --path.')
    root = Path.cwd()
    core.config(root)
    with workspace_lock(core.store(root)):
        if session is not None:
            record = core.load_session_manifest(root, session)
        else:
            history = core.records(root, contents=False, check_objects=False)
            # Even identical session endpoints can hide changes at the checkpoint.
            candidates = [record for record in history if record.get('at_checkpoint')
                          or (step and record.get('undone') and 'before_verification' in record)
                          or core.undone_paths(record)]
            record = max(candidates, key=lambda r: r.get('last_undo_ns', 0), default=None)
        touched = _restore_session(core.reapply, 'redo', root, record, dry_run, paths, as_json,
                                   expect_fingerprint=expect_fingerprint, step=step)
    if as_json:
        return
    if record is None:
        click.echo('No sessions to redo.')
    elif dry_run:
        for path in touched:
            click.echo('would reapply: ' + json.dumps(path, ensure_ascii=False))
        click.echo(f'Redo preview: {len(touched)} paths; no workspace files changed.')
    else:
        click.echo(f"Reapplied {len(touched)} paths from session {record['id']}.")


@main.command()
@click.option('--json', 'as_json', is_flag=True, help='Emit the selected session and remaining changes as JSON.')
def status(as_json):
    """Show remaining changes from the latest session that has not been fully undone."""
    root = Path.cwd()
    core.config(root)
    report = inspection.status_report(core.records(root, contents=False))
    if as_json:
        click.echo(json.dumps(report))
        return
    click.echo(f"Sessions: {report['session_count']}")
    click.echo('Protection: launch-command checks; optional Python/Node command hooks; file access checks via --protect-files.')
    if report['session'] and report['session']['state'] == 'incomplete':
        click.echo('Latest session is running or incomplete.')
    elif report['changes']:
        click.echo(inspection.format_diff(report), nl=False)


@main.command('history')
@click.option('--json', 'as_json', is_flag=True, help='Emit machine-readable session metadata.')
@click.option('--limit', type=click.IntRange(min=1), default=20, show_default=True)
@click.option('--state', 'states', type=click.Choice(inspection.SESSION_STATES), multiple=True,
              help='Match this recorded session state; repeatable.')
@click.option('--profile', 'profile_names', multiple=True, help='Match this recorded profile name; repeatable.')
@click.option('--failed', is_flag=True, help='Only show sessions with a recorded nonzero exit code.')
@click.option('--phase', type=PHASE, help='Only show sessions with changes in this phase.')
@click.option('--path', 'paths', multiple=True, help='Match changes to this exact workspace-relative path; repeatable.')
@click.option('--under', 'subtrees', multiple=True, metavar='DIR', help='Match changes in this directory or its descendants; repeatable.')
def history_command(as_json, limit, phase, paths, subtrees, states, profile_names, failed):
    """List recorded sessions, newest first, including undone sessions."""
    root = Path.cwd()
    core.config(root)
    history = core.records(root, contents=False)
    matches = inspection.history_rows(reversed(history), phase=phase, paths=paths, subtrees=subtrees,
                                      states=states, profile_names=profile_names, failed=failed)
    rows = list(islice(matches, limit))
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        filtered = any((phase, paths, subtrees, states, profile_names, failed))
        click.echo('No matching sessions.' if filtered else 'No recorded sessions.')
    for row in rows:
        code = row['exit_code'] if row['exit_code'] is not None else 'unknown'
        changed = row['changed_paths'] if row['changed_paths'] is not None else 'unknown'
        recovered = '  recovered' if row['recovered_at'] else ''
        click.echo(f"{row['id']}  {row['state']}  exit={code}  changed={changed}  recovery={row['automatic_rollback']}  verification={row['verification']['state']}  profile={row['profile'] or '-'}  pinned={row['pinned']}{recovered}")
        if row['active_checkpoint']:
            click.echo('  Active checkpoint: ' + row['active_checkpoint'])
        if 'matched_paths' in row:
            click.echo(f"  {row['matched_phase']}: " + json.dumps(row['matched_paths'], ensure_ascii=False))


@main.command('diff')
@click.option('--session', help='Exact session ID from history; defaults to the latest session.')
@click.option('--phase', type=PHASE, default='session',
              help='Limit the diff to the agent or verification phase when a checkpoint is available.')
@click.option('--json', 'as_json', is_flag=True, help='Emit the selected comparison as JSON.')
@click.option('--contents', is_flag=True, help='Show text contents, which may include secrets.')
@click.option('--path', 'paths', multiple=True, help='Only show this recorded workspace-relative path; repeatable.')
@click.option('--under', 'subtrees', multiple=True, metavar='DIR', help='Show changes in this directory and its descendants; repeatable.')
@click.option('--exit-code', is_flag=True, help='Exit with status 3 when differences are found.')
def diff_command(session, phase, as_json, contents, paths, subtrees, exit_code):
    """Inspect recorded before/after changes without reading current workspace files."""
    root = Path.cwd()
    core.config(root)
    record = inspection.select(core.records(root, contents=False), session)
    report = inspection.diff_report(record, contents, paths, root=root, phase=phase, subtrees=subtrees)
    _emit_diff(report, as_json, contents, exit_code=exit_code)


@main.command('compare')
@click.argument('from_session')
@click.argument('to_session')
@click.option('--from-snapshot', type=SNAPSHOT, default='after', show_default=True)
@click.option('--to-snapshot', type=SNAPSHOT, default='after', show_default=True)
@click.option('--json', 'as_json', is_flag=True, help='Emit the chosen snapshots and their differences as JSON.')
@click.option('--contents', is_flag=True, help='Show text contents, which may include secrets.')
@click.option('--path', 'paths', multiple=True, help='Only show this recorded workspace-relative path; repeatable.')
@click.option('--under', 'subtrees', multiple=True, metavar='DIR', help='Show changes in this directory and its descendants; repeatable.')
@click.option('--exit-code', is_flag=True, help='Exit with status 3 when differences are found.')
def compare_command(from_session, to_session, from_snapshot, to_snapshot, as_json, contents, paths, subtrees, exit_code):
    """Compare saved snapshots by full session ID, without reading workspace files."""
    root = Path.cwd()
    source = core.load_session_manifest(root, from_session)
    target = source if from_session == to_session else core.load_session_manifest(root, to_session)
    report = inspection.compare_report(source, target, from_snapshot=from_snapshot, to_snapshot=to_snapshot,
                                       root=root, contents=contents, paths=paths, subtrees=subtrees)
    _emit_diff(report, as_json, contents, exit_code=exit_code)


@main.command('drift')
@click.option('--session', help='Full session ID; defaults to the latest recorded session.')
@click.option('--snapshot', type=SNAPSHOT, default='after', show_default=True)
@click.option('--json', 'as_json', is_flag=True, help='Emit the baseline and workspace changes as JSON.')
@click.option('--contents', is_flag=True, help='Show text contents, which may include secrets.')
@click.option('--path', 'paths', multiple=True, help='Check only this exact workspace-relative path; repeatable.')
@click.option('--under', 'subtrees', multiple=True, metavar='DIR', help='Check this workspace-relative directory and descendants; repeatable.')
@click.option('--exit-code', is_flag=True, help='Exit with status 3 when differences are found.')
def drift_command(session, snapshot, as_json, contents, paths, subtrees, exit_code):
    """Compare current workspace files with a saved snapshot."""
    root = Path.cwd()
    settings = core.config(root)
    with workspace_lock(core.store(root)):
        record = core.load_session_manifest(root, session)
        report = inspection.drift_report(root, record, snapshot, settings, contents=contents, paths=paths, subtrees=subtrees)
    _emit_diff(report, as_json, contents, exit_code=exit_code)


def _emit_diff(report, as_json, contents, *, exit_code):
    if as_json:
        click.echo(json.dumps(report))
    else:
        click.echo(inspection.format_diff(report, contents), nl=False)
    if exit_code and report['changes']:
        raise click.exceptions.Exit(3)


@main.command('show')
@click.option('--session', help='Full session ID; defaults to the latest recorded session.')
@click.option('--snapshot', type=SNAPSHOT,
              default='after', show_default=True, help='Select the recorded version of the file.')
@click.argument('path')
def show_command(session, snapshot, path):
    """Write the exact bytes of one recorded regular file to stdout."""
    data = inspection.snapshot_file(Path.cwd(), session, snapshot, path)
    click.echo(data, nl=False)


@main.command('export')
@click.argument('destination', type=click.Path(dir_okay=False, path_type=Path), required=False)
@click.option('--session', help='Full session ID; defaults to the latest recorded session.')
@click.option('--snapshot', type=SNAPSHOT, default='after', show_default=True)
@click.option('--under', 'directories', multiple=True, metavar='DIR', help='Export this recorded directory and its descendants; repeatable.')
@click.option('--path', 'paths', multiple=True, help='Export this exact recorded path; repeatable.')
@click.option('--gzip', 'compress', is_flag=True, help='Compress the tar archive with gzip.')
@click.option('--dry-run', is_flag=True, help='List entries and file sizes without creating an archive.')
@click.option('--json', 'as_json', is_flag=True, help='Emit archive entries and metadata as JSON.')
@click.option('--expect-fingerprint', help='Require the export plan to match a previous JSON preview.')
def export_command(destination, session, snapshot, directories, paths, compress, dry_run, as_json, expect_fingerprint):
    """Export a saved snapshot as a tar archive."""
    if destination is None and not dry_run:
        raise click.UsageError('DESTINATION is required unless --dry-run is used.')
    root = Path.cwd()
    core.config(root)
    compression = 'gzip' if compress else 'none'
    with workspace_lock(core.store(root)):
        record = core.load_session_manifest(root, session)
        manifest = inspection.snapshot_manifest(record, snapshot)
        entries = archives.select_entries(manifest, paths=paths, directories=directories)
        plan = {'session': record['id'], 'snapshot': snapshot, 'compression': compression}
        if as_json or expect_fingerprint is not None:
            fingerprint = objects.fingerprint({'operation': 'export', **plan, 'entries': entries})
            if expect_fingerprint is not None and fingerprint != expect_fingerprint:
                raise click.ClickException('Export fingerprint changed. Run export --dry-run --json to preview again.')
            plan['fingerprint'] = fingerprint
        report = archives.describe_entries(root, entries) if dry_run or as_json else None
        if not dry_run:
            count = archives.export_snapshot(root, entries, destination, compress=compress)
    if as_json:
        click.echo(json.dumps({
            **plan, 'dry_run': dry_run,
            'destination': str(destination) if destination is not None else None,
            **report,
        }))
    elif dry_run:
        click.echo(f"Would export {report['entry_count']} snapshot entries ({report['file_bytes']} file bytes).")
        for entry in report['entries']:
            click.echo('  ' + json.dumps(entry['path'], ensure_ascii=False))
    else:
        click.echo(f'Exported {count} snapshot entries to ' + json.dumps(str(destination), ensure_ascii=False))


@main.command('verify-export')
@click.argument('source', type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option('--session', help='Full session ID; defaults to the latest recorded session.')
@click.option('--snapshot', type=SNAPSHOT, default='after', show_default=True)
@click.option('--under', 'directories', multiple=True, metavar='DIR', help='Check this recorded directory and its descendants; repeatable.')
@click.option('--path', 'paths', multiple=True, help='Check this exact recorded path; repeatable.')
@click.option('--json', 'as_json', is_flag=True, help='Emit the verification report as JSON.')
def verify_export_command(source, session, snapshot, directories, paths, as_json):
    """Verify a tar or gzip export against a saved snapshot."""
    root = Path.cwd()
    record = core.load_session_manifest(root, session)
    manifest = inspection.snapshot_manifest(record, snapshot)
    entries = archives.select_entries(manifest, paths=paths, directories=directories)
    report = archives.verify_export(root, entries, source)
    if as_json:
        click.echo(json.dumps({'session': record['id'], 'snapshot': snapshot, **report}))
    elif report['matches']:
        click.echo(f"Verified {report['expected_entries']} archive entries against session {record['id']}.")
    else:
        for issue in report['issues']:
            click.echo(f"{issue['reason']}: " + json.dumps(issue['path'], ensure_ascii=False))
    if not report['matches']:
        raise click.exceptions.Exit(3)


@main.command('storage')
@click.option('--json', 'as_json', is_flag=True, help='Emit snapshot and object sizes as JSON.')
def storage_command(as_json):
    """Report snapshot storage and estimate reclaimable object space."""
    root = Path.cwd()
    core.config(root)
    with workspace_lock(core.store(root)):
        report = objects.storage_usage(root)
    if as_json:
        click.echo(json.dumps(report))
    else:
        snapshots = report['snapshots']
        retained = report['objects']['retained']
        reclaimable = report['objects']['reclaimable']
        click.echo(f"Snapshot manifests: {snapshots['count']} ({snapshots['bytes']} bytes)")
        click.echo(f"Logical file contents in snapshots: {snapshots['logical_file_bytes']} bytes")
        click.echo(f"Retained objects: {retained['count']} ({retained['bytes']} bytes)")
        click.echo(f"Reclaimable objects: {reclaimable['count']} ({reclaimable['bytes']} bytes)")
        click.echo(f"Total snapshot storage: {report['total_bytes']} bytes")


@main.command('gc')
@click.option('--dry-run', is_flag=True, help='Preview unreferenced content without deleting it.')
@click.option('--json', 'as_json', is_flag=True, help='Emit candidate object IDs and sizes as JSON.')
@click.option('--expect-fingerprint', help='Require the object collection plan to match a previous JSON preview.')
def garbage_collect(dry_run, as_json, expect_fingerprint):
    """Remove content objects no longer referenced by retained sessions."""
    root = Path.cwd()
    core.config(root)
    with workspace_lock(core.store(root)):
        report = objects.collect_report(root, dry_run=dry_run, expect_fingerprint=expect_fingerprint)
    if as_json:
        click.echo(json.dumps(report))
    else:
        action = 'Would remove' if dry_run else 'Removed'
        click.echo(f"{action} {len(report['candidates'])} unreferenced objects ({report['candidate_bytes']} bytes).")


@main.command('check', context_settings={'ignore_unknown_options': True})
@click.option('--json', 'as_json', is_flag=True, help='Emit the decision and matching rule numbers as JSON.')
@click.argument('command', nargs=-1, type=click.UNPROCESSED, required=True)
def check_command(as_json, command):
    """Explain launch rules without executing a command or creating a snapshot."""
    result = core.evaluate(command, core.config(Path.cwd()))
    if as_json:
        click.echo(json.dumps(result))
    else:
        rules = ', '.join(map(str, result['matched_rules'])) or 'none'
        click.echo(f"Decision: {result['decision']}; mode: {result['mode']}; matched rules: {rules}")
        click.echo(f"Scope: launch command only; {result['rule_count']} configured rules. Command was not executed.")
    raise click.exceptions.Exit({'blocked': 3, 'confirmation-required': 4}.get(result['decision'], 0))


@main.command('snapshot-plan')
@click.option('--json', 'as_json', is_flag=True, help='Emit inventory and budget violations as JSON.')
def snapshot_plan(as_json):
    """Estimate snapshot input size without reading file contents or writing a snapshot."""
    root = Path.cwd()
    result = inventory.plan(root, core.config(root))
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False))
    else:
        click.echo(f"Files: {result['files']}; directories: {result['directories']}; symlinks: {result['symlinks']}")
        click.echo(f"Input bytes: {result['total_bytes']}; ready: {result['ready']}")
        if result['largest_file']:
            click.echo('Largest file: ' + json.dumps(result['largest_file'], ensure_ascii=False))
        for issue in result['issues']:
            click.echo('Issue: ' + json.dumps(issue, ensure_ascii=False))
    raise click.exceptions.Exit(0 if result['ready'] else 3)


@main.command('doctor')
@click.option('--json', 'as_json', is_flag=True, help='Emit structured health checks and suggested actions.')
@click.option('--session', 'sessions', multiple=True, help='Check this full session ID; repeatable. Defaults to all sessions.')
@click.option('--audit', 'check_audit', is_flag=True, help='Also validate audit logs, including archived logs unless scoped by --session.')
def doctor(as_json, sessions, check_audit):
    """Diagnose configuration and retained snapshots without changing files."""
    report = diagnostics.inspect(Path.cwd(), sessions=sessions, check_audit=check_audit)
    if as_json:
        click.echo(json.dumps(report, ensure_ascii=False))
    else:
        click.echo(f"Health: {report['status']}; errors: {report['errors']}; warnings: {report['warnings']}")
        for row in report['checks']:
            # JSON quoting prevents filenames and error messages injecting terminal controls.
            click.echo(f"[{row['level']}] {row['code']}: " + json.dumps(row['message'], ensure_ascii=True))
            if 'session' in row:
                click.echo('  Session: ' + json.dumps(row['session'], ensure_ascii=True))
            for issue in row.get('object_issues', []):
                for reference in issue['references']:
                    name = json.dumps(reference['path'], ensure_ascii=True)
                    click.echo(f"  {reference['snapshot']} {name} ({issue['object']})")
            if 'action' in row:
                click.echo('  ' + row['action'])
    raise click.exceptions.Exit(1 if report['errors'] else 3 if report['warnings'] else 0)


@main.command('audit')
@click.option('--session', help='Full session ID; defaults to the latest retained session.')
@click.option('--all-sessions', is_flag=True, help='Search all available session logs, including archived logs.')
@click.option('--json', 'as_json', is_flag=True, help='Emit recorded decisions as JSON.')
@click.option('--limit', type=click.IntRange(min=1), default=100, show_default=True,
              help='Return at most this many matching events.')
@click.option('--source', 'sources', type=click.Choice(audit.SOURCES), multiple=True,
              help='Match this event source; repeatable.')
@click.option('--event', 'events', multiple=True, help='Match this exact event name; repeatable.')
@click.option('--decision', 'decisions', type=click.Choice(audit.DECISIONS), multiple=True,
              help='Match this recorded decision; repeatable.')
def audit_command(session, all_sessions, as_json, limit, sources, events, decisions):
    """Read recent recorded decisions, optionally across all session logs."""
    if all_sessions and session is not None:
        raise click.UsageError('--all-sessions cannot be combined with --session.')
    root = Path.cwd()
    core.config(root)
    if all_sessions:
        rows = audit.read_all(root, limit, sources=sources, events=events, decisions=decisions)
    else:
        if session is None:
            session = inspection.select(core.records(root, contents=False))['id']
        rows = audit.read(root, session, limit, sources=sources, events=events, decisions=decisions)
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=True))
    elif not rows:
        click.echo('No recorded audit events.')
    else:
        for row in rows:
            click.echo(json.dumps(row, ensure_ascii=True))


@main.command('profiles')
@click.option('--json', 'as_json', is_flag=True, help='Emit profile capabilities without verification command arguments.')
def profiles_command(as_json):
    """List named run configurations and their capabilities."""
    settings = core.config(Path.cwd())
    rows = [profiles.summary(name, profiles.resolve(settings, name, {}))
            for name in sorted(settings.get('profiles', {}))]
    if as_json:
        click.echo(json.dumps(rows))
    elif not rows:
        click.echo('No run profiles configured.')
    else:
        for row in rows:
            flags = ', '.join(key for key in profiles.BOOLEAN_OPTIONS if row[key]) or 'none'
            click.echo(f"{row['name']}: enabled={flags}; verification={row['verification_count']}; timeout={row['verify_timeout']}")


def set_session_pin(session, pinned):
    root = Path.cwd()
    core.config(root)
    with workspace_lock(core.store(root)):
        record = inspection.select(core.records(root), session)
        if record.get('pinned', False) != pinned:
            record['pinned'] = pinned
            core.save(root, record)
    click.echo(('Pinned' if pinned else 'Unpinned') + ' session ' + record['id'])


@main.command('pin')
@click.option('--session', help='Full session ID; defaults to the latest retained session.')
def pin_command(session):
    """Keep a session outside automatic and manual history limits."""
    set_session_pin(session, True)


@main.command('unpin')
@click.option('--session', help='Full session ID; defaults to the latest retained session.')
def unpin_command(session):
    """Remove an explicit pin; unresolved recovery data remains protected."""
    set_session_pin(session, False)


@main.command('prune')
@click.option('--dry-run', is_flag=True, help='Preview session manifests that exceed the history limit.')
@click.option('--json', 'as_json', is_flag=True, help='Emit candidates and protected sessions with reasons.')
@click.option('--expect-fingerprint', help='Require the prune plan to match a previous JSON preview.')
def prune_command(dry_run, as_json, expect_fingerprint):
    """Trim ordinary session manifests; retain pinned and unresolved sessions."""
    root = Path.cwd()
    settings = core.config(root)
    with workspace_lock(core.store(root)):
        report = retention.prune(root, settings.get('snapshots', {}).get('max_history', 30), dry_run,
                                 expect_fingerprint=expect_fingerprint)
    if as_json:
        click.echo(json.dumps(report))
    else:
        action = 'Would remove' if dry_run else 'Removed'
        click.echo(f"{action} {len(report['candidates'])} session manifests; {len(report['protected'])} protected sessions retained.")
        for session in report['candidates']:
            click.echo('  ' + session)
        click.echo('Run gc separately to reclaim unreferenced content objects.')


@main.command('audit-prune')
@click.option('--keep', 'keep_archived', type=click.IntRange(min=0), help='Keep this many newest archived logs; config or 30 by default.')
@click.option('--dry-run', is_flag=True, help='Preview old archived logs without deleting them.')
@click.option('--json', 'as_json', is_flag=True, help='Emit candidate bytes and retained session logs as JSON.')
@click.option('--expect-fingerprint', help='Require the audit prune plan to match a previous JSON preview.')
def audit_prune_command(keep_archived, dry_run, as_json, expect_fingerprint):
    """Trim archived audit logs, preserving every retained snapshot's log."""
    root = Path.cwd()
    settings = core.config(root)
    if keep_archived is None:
        keep_archived = settings.get('audit', {}).get('max_archived_sessions', 30)
    with workspace_lock(core.store(root)):
        report = audit.prune(root, keep_archived, dry_run, expect_fingerprint=expect_fingerprint)
    if as_json:
        click.echo(json.dumps(report))
    else:
        action = 'Would remove' if dry_run else 'Removed'
        click.echo(f"{action} {len(report['candidates'])} archived audit logs ({report['candidate_bytes']} bytes).")
        click.echo(f"Retained {len(report['snapshot_linked'])} snapshot-linked and {len(report['retained_archived'])} archived logs.")
        for item in report['candidates']:
            click.echo('  ' + item['session'])


if __name__ == '__main__':
    main()
