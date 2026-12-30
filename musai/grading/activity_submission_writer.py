"""Verified one-row Moodle writer for an approved vision-grade draft.

The writer does not grade.  It accepts one already reviewed plan, re-reads the complete Moodle
table, re-downloads and hashes the submitted artifact, fills exactly one grade and feedback pair,
submits once, and verifies both values from a fresh page.  A timeout is unknown until that read;
it is never a reason to retry the save.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional

from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.grading import comments
from musai.grading.activity_grader import (
    InventoryRefused,
    read_meta_on_page,
    read_rows_on_page,
)
from musai.grading import student_work
from musai.grading.activity_writer import SAVE_CONTROL, save_once
from musai.grading.activity_submission import assignment_maximum, fetch_artifacts_on_page, matricula_from_identity, open_mapped_course


def _decimal(value) -> Decimal:
    try:
        return Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        raise InventoryRefused(f"{value!r} is not a valid grade.")


def _numeric_equal(left, right) -> bool:
    try:
        return _decimal(left) == _decimal(right)
    except InventoryRefused:
        return False


def artifact_fingerprint(artifacts: list[dict]) -> str:
    shaped = [{
        "sha256": str(item.get("sha256") or ""),
        "bytes": int(item.get("bytes") or 0),
        "content_type": str(item.get("content_type") or ""),
        "original_name": str(item.get("original_name") or ""),
    } for item in artifacts]
    raw = json.dumps(shaped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


# Compatibility for the already-live verified writer internals and tests.
_artifact_fingerprint = artifact_fingerprint


def build_submission_plan(
    download: dict,
    *,
    maximum_points: float,
    grade: float,
    feedback: str,
    criteria: list[dict],
    allow_existing: bool = False,
) -> dict:
    """Create a JSON-safe, artifact-bound draft ready for explicit approval."""
    if not download.get("ok") or not download.get("artifacts"):
        raise InventoryRefused("A complete private submission download is required.")
    current_grade = str(download.get("current_grade") or "").strip()
    current_comment = str(download.get("current_comment") or "").strip()
    if not allow_existing and (current_grade or current_comment):
        raise InventoryRefused(
            "The submitted row already has a grade or feedback; an explicit regrade is required.")
    maximum = _decimal(maximum_points)
    proposed = _decimal(grade)
    if maximum <= 0 or proposed < 0 or proposed > maximum:
        raise InventoryRefused("The proposed grade is outside the assignment's range.")
    comment = (feedback or "").strip()
    if not comment:
        raise InventoryRefused("A submitted-work grade requires explanatory feedback.")
    if len(comment) > 5_000:
        raise InventoryRefused("The proposed feedback is longer than 5,000 characters.")

    artifacts = [{key: item.get(key) for key in (
        "sha256", "bytes", "content_type", "original_name")}
        for item in download["artifacts"]]
    return {
        "ok": True,
        "mode": "submission_dryrun",
        "outcome": "planned",
        "course_id": download.get("course_id"),
        "activity_id": download.get("activity_id"),
        "moodle_cmid": download.get("moodle_cmid"),
        "activity_name": download.get("activity_name"),
        "moodle_user_id": str(download.get("moodle_user_id") or ""),
        "full_name": str(download.get("full_name") or ""),
        "email": str(download.get("email") or ""),
        "submitted_at": str(download.get("submitted_at") or ""),
        "file_names": list(download.get("file_names") or []),
        # A regrade may replace an earlier no-submission zero, but only while these two
        # fields still exactly match what the draft saw.  A later teacher edit wins.
        "expected_current_grade": current_grade,
        "expected_current_comment": current_comment,
        "artifacts": artifacts,
        "artifact_fingerprint": _artifact_fingerprint(artifacts),
        "maximum_points": str(maximum),
        "proposed_grade": str(proposed),
        "proposed_feedback": comment,
        "criteria": criteria,
    }


def prepare_submission_form(page, *, moodle_user_id: str, grade: str, feedback: str | None,
                            expected_current_grade: str = "",
                            expected_current_comment: str = ""):
    """Fill only one approved row and return its unique quick-grading save control."""
    grade_field = page.locator(f'input[name="quickgrade_{moodle_user_id}"]')
    comment_field = page.locator(
        f'textarea[name="quickgrade_comments_{moodle_user_id}"]')
    comment_count = comment_field.count()
    if grade_field.count() != 1 or comment_count > 1 or (feedback is not None and comment_count != 1):
        raise InventoryRefused("The approved grade/feedback row is no longer unique.")
    current_grade = (grade_field.input_value() or "").strip()
    current_comment = (comment_field.input_value() or "").strip() if comment_count else ""
    if current_grade != (expected_current_grade or "").strip():
        raise InventoryRefused("The approved row's grade changed before the save.")
    if not _same_comment(current_comment, expected_current_comment):
        raise InventoryRefused("The approved row's feedback changed before the save.")
    form = grade_field.locator("xpath=ancestor::form[1]")
    if comment_count and form.locator(
            f'textarea[name="quickgrade_comments_{moodle_user_id}"]').count() != 1:
        raise InventoryRefused("The grade and feedback fields are not in the same form.")
    save = form.locator(SAVE_CONTROL)
    if save.count() != 1:
        raise InventoryRefused("The approved row has no unique quick-grading save control.")
    grade_field.fill(str(grade))
    if feedback is not None:
        comment_field.fill(feedback)
    return save


def limit_to_submission_marks(save, user_ids: list[str], commented=()):
    """Send only these students' marks, and the comments of `commented`: every other row stays out of the form."""
    form = save.locator("xpath=ancestor::form[1]")
    ready = form.evaluate(r"""(form, {ids, commented}) => {
      if (!ids.every(id => ['quickgrade_', 'grademodified_', 'gradeattempt_'].every(prefix =>
          form.elements.namedItem(prefix + id) instanceof HTMLInputElement))) return false;
      const allowed = new Set(ids.flatMap(id => ['quickgrade_', 'grademodified_', 'gradeattempt_']
        .map(prefix => prefix + id)).concat(commented.map(id => 'quickgrade_comments_' + id)));
      for (const field of form.elements) {
        if (/^(quickgrade_|grademodified_|gradeattempt_|outcome_)/.test(field.name) &&
            !allowed.has(field.name)) field.disabled = true;
      }
      return true;
    }""", {"ids": user_ids, "commented": sorted(commented)})
    if not ready:
        raise InventoryRefused("The Moodle form could not identify the exact submissions to grade.")


def _same_comment(left: str, right: str) -> bool:
    def clean(value: str) -> str:
        return (value or "").replace("\r\n", "\n").strip()
    return clean(left) == clean(right)


def _fetch_again(context, page, host: str, plan: dict) -> list[dict]:
    """The student's work as it is now, read the way the draft read it. Work that can no longer be opened reads as
    nothing, so it never matches the draft."""
    try:
        return fetch_artifacts_on_page(context, page, host=host, moodle_user_id=str(plan["moodle_user_id"]),
                                       **({"whole_work": True} if plan.get("whole_work") else {}))
    except student_work.Unread:
        return []


def write_submission_plan(
    *,
    course,
    activity,
    identity,
    expected_plan: dict,
    headless: bool = True,
    on_step: Optional[Callable[[str], None]] = None,
) -> dict:
    """Save one approved submitted-work grade once and verify it from a fresh page."""
    if expected_plan.get("mode") != "submission_dryrun":
        raise InventoryRefused("The approved job is not a submitted-work dry run.")
    if (int(expected_plan.get("course_id") or 0) != int(course.id) or
            int(expected_plan.get("activity_id") or 0) != int(activity.id) or
            int(expected_plan.get("moodle_cmid") or 0) != int(activity.moodle_cmid or 0)):
        raise InventoryRefused("The approved plan belongs to a different course or activity.")
    if _decimal(expected_plan.get("maximum_points")) != _decimal(activity.max_points):
        raise InventoryRefused("The assignment maximum changed since the draft was built.")

    def step(message: str) -> None:
        if on_step:
            on_step(message)

    ensure_subprocess_capable_loop()
    step("Re-reading the complete Moodle table and submitted artifact…")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        try:
            context = browser.new_context(accept_downloads=False)
            page, host = open_mapped_course(context, course, identity)
            expected_host = (course.moodle_server or "").strip().lower()
            if expected_host:
                expected_host = (expected_host if "." in expected_host
                                 else f"{expected_host}.uach.mx")
                if host != expected_host:
                    raise InventoryRefused(
                        f"Course mapping says {expected_host}, but Moodle opened {host}.")

            meta = read_meta_on_page(page, host=host, activity=activity)
            rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            uid = str(expected_plan.get("moodle_user_id") or "")
            matches = [row for row in rows if row["moodle_user_id"] == uid]
            if len(matches) != 1:
                return {"ok": True, "mode": "submission_apply", "outcome": "refused",
                        "reason": "The approved student row is no longer unique."}
            target = matches[0]
            expected_row = {
                "status": "submitted",
                "submitted_at": str(expected_plan.get("submitted_at") or ""),
                "file_names": list(expected_plan.get("file_names") or []),
                "current_grade": str(expected_plan.get("expected_current_grade") or ""),
                "current_comment": str(expected_plan.get("expected_current_comment") or ""),
            }
            current_row = {key: target.get(key) for key in expected_row}
            if current_row != expected_row:
                return {"ok": True, "mode": "submission_apply", "outcome": "refused",
                        "reason": "The submitted row, files, grade or feedback changed since "
                                  "the vision draft. Refresh and grade the new state."}

            artifacts = _fetch_again(context, page, host, expected_plan)
            fingerprint = _artifact_fingerprint(artifacts)
            if fingerprint != expected_plan.get("artifact_fingerprint"):
                return {"ok": True, "mode": "submission_apply", "outcome": "refused",
                        "reason": "The submitted file content changed since the vision draft."}

            proposed_grade = str(expected_plan.get("proposed_grade") or "")
            proposed_feedback = str(expected_plan.get("proposed_feedback") or "")
            save = prepare_submission_form(
                page, moodle_user_id=uid, grade=proposed_grade,
                feedback=proposed_feedback,
                expected_current_grade=expected_row["current_grade"],
                expected_current_comment=expected_row["current_comment"])
            step("Saving one approved grade and feedback pair once…")
            save_timed_out = save_once(page, save)

            step("Verifying the grade and feedback on a freshly fetched Moodle page…")
            verified_rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            verified = next((row for row in verified_rows
                             if row["moodle_user_id"] == uid), None)
            grade_saved = bool(verified and _numeric_equal(
                verified["current_grade"], proposed_grade))
            feedback_saved = bool(verified and _same_comment(
                verified["current_comment"], proposed_feedback))
            return {
                "ok": True,
                "mode": "submission_apply",
                "outcome": "saved" if grade_saved and feedback_saved else "unknown",
                "moodle_user_id": uid,
                "proposed_grade": proposed_grade,
                "grade_verified": grade_saved,
                "feedback_verified": feedback_saved,
                "save_timed_out": save_timed_out,
                "artifact_fingerprint": fingerprint,
            }
        finally:
            browser.close()


def write_submission_plans(
    *,
    course,
    activity,
    identity,
    expected_plans: list[dict],
    headless: bool = True,
    on_step: Optional[Callable[[str], None]] = None,
    marks_only: bool = False,
) -> dict:
    """Save an approved batch in Moodle's one quick-grading form and verify every row.

    The preflight is all-or-nothing: if any row, artifact or current grade changed, no field is
    filled and the whole batch is refused.  After the single submit, verification is reported
    per student because Moodle may accept only part of a form without saying so.

    With `marks_only`, a comment goes only with a plan written for the student (`comments.of`), and its mark counts
    as saved with or without it.
    """
    if not expected_plans:
        raise InventoryRefused("At least one approved submitted-work plan is required.")
    ids = [str(plan.get("moodle_user_id") or "") for plan in expected_plans]
    if any(not uid.isdigit() for uid in ids) or len(ids) != len(set(ids)):
        raise InventoryRefused("Approved Moodle student ids are missing or duplicated.")
    for plan in expected_plans:
        if plan.get("mode") != "submission_dryrun":
            raise InventoryRefused("An approved job is not a submitted-work dry run.")
        if (int(plan.get("course_id") or 0) != int(course.id) or
                int(plan.get("activity_id") or 0) != int(activity.id) or
                int(plan.get("moodle_cmid") or 0) != int(activity.moodle_cmid or 0)):
            raise InventoryRefused("An approved plan belongs to a different course or activity.")
        if marks_only and (plan.get("expected_current_grade") or plan.get("expected_current_comment")
                           or not plan.get("matricula")):
            raise InventoryRefused("Automatic saving only accepts ungraded submissions with a verified student ID.")
        if not marks_only and _decimal(plan.get("maximum_points")) != _decimal(activity.max_points):
            raise InventoryRefused("The assignment maximum changed since a draft was built.")

    def step(message: str) -> None:
        if on_step:
            on_step(message)

    ensure_subprocess_capable_loop()
    step("Re-reading the complete Moodle table and every approved artifact…")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        try:
            context = browser.new_context(accept_downloads=False)
            page, host = open_mapped_course(context, course, identity)
            expected_host = (course.moodle_server or "").strip().lower()
            if expected_host:
                expected_host = (expected_host if "." in expected_host
                                 else f"{expected_host}.uach.mx")
                if host != expected_host:
                    raise InventoryRefused(
                        f"Course mapping says {expected_host}, but Moodle opened {host}.")

            if marks_only:
                maximum = _decimal(assignment_maximum(page, host, course, activity))
                for plan in expected_plans:
                    mark = _decimal(plan.get("proposed_grade"))
                    if _decimal(plan.get("maximum_points")) != maximum or not mark.is_finite() or not 0 <= mark <= maximum:
                        raise InventoryRefused("The assignment point value or proposed mark is no longer valid.")
            meta = read_meta_on_page(page, host=host, activity=activity)
            rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            by_id = {row["moodle_user_id"]: row for row in rows}

            # Complete every expensive/hash check before filling even one grade field.
            for plan in expected_plans:
                uid = str(plan["moodle_user_id"])
                target = by_id.get(uid)
                if target is None or (marks_only and matricula_from_identity(target["email"]) != plan["matricula"]):
                    return {"ok": True, "mode": "submission_batch_apply",
                            "outcome": "refused", "reason":
                            "An approved student row is no longer present."}
                expected_row = {
                    "status": "submitted",
                    "submitted_at": str(plan.get("submitted_at") or ""),
                    "file_names": list(plan.get("file_names") or []),
                    "current_grade": str(plan.get("expected_current_grade") or ""),
                    "current_comment": str(plan.get("expected_current_comment") or ""),
                }
                current_row = {key: target.get(key) for key in expected_row}
                if current_row != expected_row:
                    return {"ok": True, "mode": "submission_batch_apply",
                            "outcome": "refused", "moodle_user_id": uid, "reason":
                            "A submitted row, file, grade or feedback changed since drafting."}
                artifacts = _fetch_again(context, page, host, plan)
                if _artifact_fingerprint(artifacts) != plan.get("artifact_fingerprint"):
                    return {"ok": True, "mode": "submission_batch_apply",
                            "outcome": "refused", "moodle_user_id": uid, "reason":
                            "A submitted file's content changed since drafting."}

            save_controls = page.locator(SAVE_CONTROL)
            if save_controls.count() != 1:
                raise InventoryRefused(
                    "The approved batch has no unique quick-grading save control.")
            words = {str(plan["moodle_user_id"]): comments.to_html(comments.of(plan)) for plan in expected_plans
                     if marks_only and comments.of(plan)}
            for plan in expected_plans:
                prepare_submission_form(
                    page,
                    moodle_user_id=str(plan["moodle_user_id"]),
                    grade=str(plan["proposed_grade"]),
                    feedback=(words.get(str(plan["moodle_user_id"])) if marks_only
                              else str(plan.get("proposed_feedback") or "")),
                    expected_current_grade=str(plan.get("expected_current_grade") or ""),
                    expected_current_comment=str(plan.get("expected_current_comment") or ""),
                )
            if marks_only:
                limit_to_submission_marks(save_controls.first, ids, words)

            step(f"Saving {len(expected_plans)} assignment marks in Moodle…" if marks_only else
                 f"Saving {len(expected_plans)} approved grade/comment pairs once…")
            save_timed_out = save_once(page, save_controls.first)

            step("Verifying every grade and comment on a freshly fetched Moodle page…")
            verified_rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            verified_by_id = {row["moodle_user_id"]: row for row in verified_rows}
            results = []
            for plan in expected_plans:
                uid = str(plan["moodle_user_id"])
                verified = verified_by_id.get(uid)
                grade_saved = bool(verified and _numeric_equal(
                    verified["current_grade"], plan.get("proposed_grade")))
                expected_comment = "expected_current_comment" if marks_only else "proposed_feedback"
                feedback_saved = bool(verified and (
                    comments.same(verified["current_comment"], words[uid]) if uid in words else
                    _same_comment(verified["current_comment"], str(plan.get(expected_comment) or ""))))
                results.append({
                    "moodle_user_id": uid,
                    "proposed_grade": str(plan.get("proposed_grade") or ""),
                    "grade_verified": grade_saved,
                    "feedback_verified": feedback_saved,
                    "commented": uid in words and grade_saved and feedback_saved,
                    "outcome": "saved" if grade_saved and (feedback_saved or uid in words) else "unknown",
                })
            outcome = "saved" if all(r["outcome"] == "saved" for r in results) else "unknown"
            return {
                "ok": True,
                "mode": "submission_batch_apply",
                "outcome": outcome,
                "save_timed_out": save_timed_out,
                "results": results,
            }
        finally:
            browser.close()
