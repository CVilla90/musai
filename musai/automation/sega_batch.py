"""Sequential SEGA batches: dry-run default, compact checkpoints, no uncertain retries.

An apply still uses the existing writer and all of its per-row safeguards. Its fresh,
separately authenticated snapshot supplies both verification and the final diff.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from musai.automation.sega import (
    _complete_roster_diff, _go_to_group_list, _open_group, _record_dry_run,
    _select_evaluacion, _snapshot, diff_summary,
)
from musai.automation.sega_session import sega_session
from musai.automation.sega_writer import SaveRefused, _load_operation, save_grades
from musai.config import settings


def _fingerprint(operation):
    keys = ('course_id', 'professor_id', 'semester_id', 'partial_id', 'sega_group',
            'evaluacion', 'sega_date', 'materia', 'computed')
    raw = json.dumps({key: operation[key] for key in keys}, sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _checkpoint(path, report):
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8') as output:
        json.dump(report, output, indent=2, allow_nan=False)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def _read(page, operation):
    _go_to_group_list(page, settings.sega_base_url)
    if not _open_group(page, operation['materia'], operation['sega_group']):
        raise SaveRefused('The exact SEGA group could not be opened.')
    if not _select_evaluacion(page, operation['evaluacion']):
        raise SaveRefused('The exact SEGA evaluación could not be selected.')
    live = _snapshot(page)
    diff = diff_summary(operation['computed'], live)
    _record_dry_run(operation['partial_id'], operation['group_code'], operation['evaluacion'],
                    operation['env'], operation['computed'], live, diff)
    return diff


def run_batch(groups, partial_name, *, manifest, apply=False, authorizations=(),
              headless=True, emit=None):
    """Dry-run or explicitly save a same-owner batch; never reapply an unknown save."""
    if not groups or len(set(groups)) != len(groups):
        raise SaveRefused('Supply a nonempty list of unique groups.')
    operations = [_load_operation(group, partial_name, require_date=apply) for group in groups]
    scopes = {(op['professor_id'], op['semester_id']) for op in operations}
    if len(scopes) != 1 or any(value is None for value in next(iter(scopes))):
        raise SaveRefused('A batch must belong to one identified owner and current semester.')
    if any(not op['computed'] for op in operations):
        raise SaveRefused('Every group must have a complete nonempty local grade plan.')
    expected = {f"SAVE {op['sega_group']} {op['evaluacion']}" for op in operations}
    supplied = [token.strip().upper() for token in authorizations]
    if apply and (set(supplied) != expected or len(supplied) != len(operations)):
        raise SaveRefused('Apply requires one exact SAVE group/evaluación token per group.')

    path = Path(manifest)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive claim lasts through browser cleanup, so two processes cannot share a run.
    lock = path.with_suffix(path.suffix + '.lock')
    with lock.open('x', encoding='utf-8') as claim:
        try:
            entries = [{'group': op['group_code'], 'fingerprint': _fingerprint(op),
                        'students': len(op['computed']), 'stage': 'prepared'} for op in operations]
            report = {'version': 1, 'apply': apply, 'partial': partial_name, 'groups': entries}
            if path.exists():
                previous = json.loads(path.read_text(encoding='utf-8'))
                identity = lambda r: (r['version'], r['apply'], r['partial'],
                                      [(e['group'], e['fingerprint']) for e in r['groups']])
                if identity(previous) != identity(report):
                    raise SaveRefused('The checkpoint belongs to a different plan or mode.')
                if any(e['stage'] in {'saving', 'unknown'} for e in previous['groups']):
                    raise SaveRefused('Uncertain save: use a read-only diff; no automatic retry.')
                report = previous
            _checkpoint(path, report)
            pending = [(op, entry) for op, entry in zip(operations, report['groups'])
                       if entry['stage'] not in {'verified', 'dry_run_complete'}]
            if not pending:
                return report
            with sega_session(headless=headless) as session:
                for operation, entry in pending:
                    def progress(stage):
                        entry['stage'] = stage
                        _checkpoint(path, report)
                        if emit:
                            emit({'group': entry['group'], 'stage': stage})

                    started = time.monotonic()
                    try:
                        progress('reading')
                        diff = _read(session[2], operation)
                        entry['dry_run'] = diff
                        if not apply:
                            progress('dry_run_complete' if _complete_roster_diff(diff) else 'refused')
                            continue
                        if not _complete_roster_diff(diff) or diff['differs']:
                            raise SaveRefused('Live diff is incomplete or contains conflicting grades.')
                        # Persist before entering the writer, including its one permitted click.
                        progress('saving')
                        result = save_grades(
                            operation['group_code'], partial_name, session=session,
                            authorization=f"SAVE {operation['sega_group']} {operation['evaluacion']}",
                            headless=headless, expected_operation=operation,
                        )
                        entry['result'] = result
                        verification_diff = result.get('verification_diff')
                        complete = (
                            result['outcome'] == 'saved' and
                            result['verification'].get('complete') and verification_diff and
                            verification_diff['matches'] == diff['active_total'] and
                            not any(verification_diff[k] for k in
                                    ('differs', 'blank', 'unreadable', 'missing_in_sega', 'extra_in_sega'))
                        )
                        progress('verified' if complete else 'unknown')
                    except SaveRefused as error:
                        entry['error'] = str(error)
                        progress('refused')
                    except Exception as error:
                        entry['error'] = f'{type(error).__name__}: {error}'
                        progress('unknown' if entry['stage'] == 'saving' else 'read_error')
                    finally:
                        entry['elapsed_seconds'] = round(time.monotonic() - started, 3)
                        _checkpoint(path, report)
            return report
        finally:
            claim.close()
            lock.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--groups', nargs='+', required=True)
    parser.add_argument('--partial', required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--authorization', action='append', default=[])
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--headed', action='store_true')
    args = parser.parse_args()
    args.manifest.parent.mkdir(parents=True, exist_ok=True)
    # Detailed browser logs stay private; stdout contains compact machine-readable events.
    console = sys.stdout
    def emit(event):
        print(json.dumps(event), file=console, flush=True)
    log_path = args.manifest.with_suffix(args.manifest.suffix + '.log')
    with log_path.open('a', encoding='utf-8', buffering=1) as output:
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                report = run_batch(args.groups, args.partial, manifest=args.manifest,
                                   apply=args.apply, authorizations=args.authorization,
                                   headless=not args.headed, emit=emit)
            except Exception as error:
                emit({'stage': 'refused', 'error': f'{type(error).__name__}: {error}'})
                raise SystemExit(1)
    successful = 'verified' if args.apply else 'dry_run_complete'
    ok = all(entry['stage'] == successful for entry in report['groups'])
    emit({'stage': 'complete' if ok else 'needs_attention',
          'mode': 'apply' if args.apply else 'dry_run',
          'groups': len(report['groups']), 'completed': sum(
              entry['stage'] == successful for entry in report['groups'])})
    raise SystemExit(0 if ok else 1)


if __name__ == '__main__':
    main()
