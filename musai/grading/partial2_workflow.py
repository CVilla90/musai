"""Local group-session preparation for the approved Partial 2 grading workflow."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.moodle_export import (
    _login_campusvirtual, _find_tile, _open_course, resolve_landed_host,
)
from musai.automation.messaging import _STUDENT_EMAIL
from musai.config import settings
from musai.grading.activity_grader import InventoryRefused, read_meta_on_page, read_rows_on_page
from musai.grading.activity_submission import fetch_artifacts_on_page
from musai.grading.activity_submission_writer import (
    artifact_fingerprint, prepare_submission_form, _numeric_equal, _same_comment,
)
from musai.grading.activity_writer import parse_deadline


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def check_roster(rows: list[dict], expected_matriculas: set[str]) -> None:
    matches = [_STUDENT_EMAIL.match(row['email']) for row in rows]
    if not all(matches):
        raise InventoryRefused('An assignment row has no institutional matrícula identity.')
    ids = [m.group(1) for m in matches]
    if len(ids) != len(set(ids)) or set(ids) != expected_matriculas:
        raise InventoryRefused('The complete assignment roster differs from the gradebook export.')


ROW_KEYS = ('moodle_user_id', 'full_name', 'email', 'status', 'submitted_at',
            'file_names', 'current_grade', 'current_comment')


def row_fingerprint(rows: list[dict]) -> str:
    content = [{k: r.get(k) for k in ROW_KEYS} for r in rows]
    content.sort(key=lambda r: r['moodle_user_id'])
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def preflight(plans, *, original_rows, fresh_rows, course, activity):
    """Pure all-or-nothing preflight before any grade/comment field is filled."""
    if row_fingerprint(original_rows) != row_fingerprint(fresh_rows):
        raise InventoryRefused('The roster, submission, existing grade or comment changed.')
    by_id = {r['moodle_user_id']: r for r in fresh_rows}
    seen = set()
    for plan in plans:
        uid = str(plan['moodle_user_id'])
        if uid not in by_id or uid in seen:
            raise InventoryRefused('A planned student row is absent or duplicated.')
        seen.add(uid)
        if any(int(plan[k]) != int(value) for k, value in (
            ('course_id', course.id), ('activity_id', activity.id),
            ('moodle_cmid', activity.moodle_cmid))):
            raise InventoryRefused('A plan belongs to another course or activity.')
        if float(plan['maximum_points']) != float(activity.max_points):
            raise InventoryRefused('A plan uses a different grade maximum.')
        grade = float(plan['proposed_grade'])
        if not 0 <= grade <= float(activity.max_points) or not plan['proposed_feedback'].strip():
            raise InventoryRefused('A planned grade or feedback is invalid.')
        row = by_id[uid]
        if row['current_grade'] or row['current_comment']:
            raise InventoryRefused('An existing grade or feedback requires explicit regrading.')
        if plan['mode'] == 'missing_dryrun':
            if row['status'] != 'missing' or row['file_names'] or grade != 0:
                raise InventoryRefused('A zero target is no longer missing work.')
        elif plan['mode'] == 'submission_dryrun':
            if row['status'] != 'submitted' or any(row[k] != plan[k] for k in (
                'submitted_at', 'file_names', 'full_name', 'email')):
                raise InventoryRefused('Submitted-work identity or evidence metadata differs.')
        else:
            raise InventoryRefused('Unsupported activity plan.')


class GroupSession:
    """One sequential authenticated browser context; never starts a grade save itself."""
    def __init__(self, course, identity):
        self.course, self.identity = course, identity

    def __enter__(self):
        ensure_subprocess_capable_loop()
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(headless=True)
        self.context = self.browser.new_context(accept_downloads=True)
        self.page = self.context.new_page()
        try:
            _login_campusvirtual(self.page, settings.moodle_base_url_prod,
                                 self.identity.username, self.identity.password)
            try:
                self.page.wait_for_load_state('networkidle', timeout=15000)
            except Exception:
                pass
            tile, hint = _find_tile(self.page, str(self.course.moodle_course_id), None, None)
            if tile is None:
                raise InventoryRefused('The exact owned course tile is absent.')
            self.page = _open_course(self.context, self.page, tile, hint)
            self.page.wait_for_url('**/course/view.php?**',
                                   wait_until='domcontentloaded', timeout=60000)
            self.host = resolve_landed_host(self.page, hint=hint,
                                            idc=str(self.course.moodle_course_id))
            expected = (self.course.moodle_server or '').strip().lower()
            if expected and self.host != (expected if '.' in expected else expected + '.uach.mx'):
                raise InventoryRefused('The landed Moodle host differs from the owned course.')
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        self.browser.close()
        self.pw.stop()

    def inventory(self, activity, assessed: dict, expected_matriculas: set[str]) -> dict:
        """Bind both actual edit-form identity and reviewed description heading."""
        self.page.goto(f'https://{self.host}/course/modedit.php?update={activity.moodle_cmid}',
                       wait_until='domcontentloaded', timeout=60000)
        title = self.page.locator('input[name="name"]')
        maximum = self.page.locator('[name="grade[modgrade_point]"]')
        if title.count() != 1 or title.input_value().strip() != activity.name.strip():
            raise InventoryRefused('The actual assignment edit-form name differs from the map.')
        if maximum.count() != 1 or float(maximum.input_value()) != float(activity.max_points):
            raise InventoryRefused('The live assignment maximum differs from the approved map.')
        description_title = assessed['description'].splitlines()[0].strip()
        meta = read_meta_on_page(self.page, host=self.host, activity=activity,
                                 expected_description_title=description_title)
        if meta['description'].strip() != assessed['description'].strip():
            raise InventoryRefused('The live task instructions changed since assessment.')
        rows = read_rows_on_page(self.page, host=self.host, activity=activity,
                                 participants=meta['participants'])
        check_roster(rows, expected_matriculas)
        return {'ok': True, 'course_id': self.course.id, 'activity_id': activity.id,
                'moodle_cmid': activity.moodle_cmid, 'activity_name': activity.name,
                'description': meta['description'], 'deadline': meta['deadline'],
                'participants': len(rows), 'inventory_rows': rows, 'downloads': []}

    def prepare(self, activity, assessed: dict, expected_matriculas: set[str],
                destination: Path, output: Path) -> dict:
        batch = self.inventory(activity, assessed, expected_matriculas)
        destination.mkdir(parents=True, exist_ok=True)
        prior = json.loads(output.read_text(encoding='utf-8')) if output.exists() else {}
        old = {r['moodle_user_id']: r for r in prior.get('downloads', [])}
        atomic_json(output, batch)
        for target in batch['inventory_rows']:
            if target['current_grade'] or target['current_comment']:
                continue  # Never overwrite an existing grade or comment implicitly.
            if target['status'] != 'submitted':
                continue
            uid = target['moodle_user_id']
            opaque = hashlib.sha256(f'{activity.moodle_cmid}:{uid}'.encode()).hexdigest()[:16]
            row_dir = destination / opaque
            row_dir.mkdir(exist_ok=True)
            previous = old.get(uid)
            unchanged = previous and all(previous.get(k) == target.get(k) for k in (
                'submitted_at', 'file_names', 'current_grade', 'current_comment'))
            intact = unchanged and all(Path(a['path']).is_file() and hashlib.sha256(
                Path(a['path']).read_bytes()).hexdigest() == a['sha256']
                for a in previous['artifacts'])
            if intact:
                artifacts = previous['artifacts']
            else:
                artifacts = fetch_artifacts_on_page(self.context, self.page, host=self.host,
                                                    moodle_user_id=uid, destination=row_dir,
                                                    max_artifact_bytes=50 * 1024 * 1024)
            if [a['original_name'] for a in artifacts] != target['file_names']:
                raise InventoryRefused('The downloaded filenames differ from the live row.')
            batch['downloads'].append({
                **{k: batch[k] for k in ('ok', 'course_id', 'activity_id', 'moodle_cmid',
                                        'activity_name', 'description', 'deadline', 'participants')},
                **target, 'artifacts': artifacts,
                'artifact_fingerprint': artifact_fingerprint(artifacts),
            })
            atomic_json(output, batch)
            print('PRIVATE_DOWNLOAD', activity.moodle_cmid, len(batch['downloads']), flush=True)
        atomic_json(output, batch)
        return batch

    def write(self, activity, assessed, expected_matriculas, batch, plans, result_path):
        """Write the explicitly approved mixed missing/submitted batch once and verify all rows."""
        if not plans:
            return {'outcome': 'nothing_to_save', 'results': []}
        if result_path.exists():
            prior = json.loads(result_path.read_text(encoding='utf-8'))
            if prior.get('outcome') in ('unknown', 'saving'):
                raise InventoryRefused('A prior save has an uncertain outcome: read before any retry.')
            if prior.get('outcome') == 'saved':
                return prior
        fresh = self.inventory(activity, assessed, expected_matriculas)
        preflight(plans, original_rows=batch['inventory_rows'], fresh_rows=fresh['inventory_rows'],
                  course=self.course, activity=activity)
        if any(p['mode'] == 'missing_dryrun' for p in plans):
            deadline = parse_deadline(fresh['deadline'], timezone='America/Mexico_City')
            if deadline is None or datetime.now(timezone.utc) <= deadline:
                raise InventoryRefused('Missing-work zeroes require a known past deadline.')
        # All expensive content checks finish before any form field is filled.
        for plan in plans:
            if plan['mode'] == 'submission_dryrun':
                current = fetch_artifacts_on_page(self.context, self.page, host=self.host,
                                                  moodle_user_id=plan['moodle_user_id'],
                                                  max_artifact_bytes=50 * 1024 * 1024)
                if artifact_fingerprint(current) != plan['artifact_fingerprint']:
                    raise InventoryRefused('A submitted artifact changed since grading.')
        for plan in plans:
            prepare_submission_form(self.page, moodle_user_id=plan['moodle_user_id'],
                                    grade=plan['proposed_grade'], feedback=plan['proposed_feedback'])
        save = self.page.locator('[name="savequickgrades"]')
        if save.count() != 1:
            raise InventoryRefused('The quick-grading save control is not unique.')
        # Persist uncertainty before the one possible remote mutation.
        result = {'outcome': 'unknown', 'course_id': self.course.id,
                  'activity_id': activity.id, 'moodle_cmid': activity.moodle_cmid,
                  'planned': len(plans), 'results': []}
        atomic_json(result_path, result)
        try:
            with self.page.expect_navigation(wait_until='domcontentloaded', timeout=60000):
                save.click()
        except PWTimeout:
            result['save_timed_out'] = True
        verified = read_rows_on_page(self.page, host=self.host, activity=activity,
                                     participants=len(expected_matriculas))
        check_roster(verified, expected_matriculas)
        by_id = {r['moodle_user_id']: r for r in verified}
        for plan in plans:
            row = by_id[plan['moodle_user_id']]
            grade_ok = _numeric_equal(row['current_grade'], plan['proposed_grade'])
            comment_ok = _same_comment(row['current_comment'], plan['proposed_feedback'])
            result['results'].append({'moodle_user_id': plan['moodle_user_id'],
                                      'grade_verified': grade_ok, 'feedback_verified': comment_ok,
                                      'outcome': 'saved' if grade_ok and comment_ok else 'unknown'})
        target_ids = {p['moodle_user_id'] for p in plans}
        unchanged = all(r['current_grade'] == by_id[r['moodle_user_id']]['current_grade'] and
                        _same_comment(r['current_comment'], by_id[r['moodle_user_id']]['current_comment'])
                        for r in batch['inventory_rows'] if r['moodle_user_id'] not in target_ids)
        result['untargeted_rows_unchanged'] = unchanged
        result['outcome'] = 'saved' if unchanged and all(
            r['outcome'] == 'saved' for r in result['results']) else 'unknown'
        atomic_json(result_path, result)
        return result
