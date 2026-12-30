"""Score submitted work, verify Moodle saves, then import Moodle's official grade."""

from collections import Counter, defaultdict

from playwright.sync_api import Error as BrowserError
from sqlmodel import Session

from musai import jobs
from musai.audit import log as audit_log
from musai.grading import activity_submission_writer, assignment_drafts, comments, forum_drafts, queue, quiz_drafts, quiz_writer, status
from musai.grading.activity_grader import InventoryRefused
from musai.grading.ingest import protected_activity_ids
from musai.models import Course
from musai.moodle_spaces import course_host


#: Saving refuses these, so the preview says it first instead of drafting marks nobody can save.
IN_RECOVERY = "This activity is managed through the recovery grading workflow."


def _check_scope(engine, course, activity, action):
    with Session(engine) as sess:
        current = sess.get(Course, course.id)
        if not current or (current.professor_id, course_host(current), current.moodle_course_id) != (
                course.professor_id, course_host(course), course.moodle_course_id):
            raise InventoryRefused("The course mapping changed during grading.")
        row = next((row for row in queue.rows(sess, course.id) if row["activity"].id == activity.id), None)
        if (not row or row["action"] != action or status.binding(current, row["activity"]) != status.binding(course, activity)
                or row["activity"].partial_id != activity.partial_id or row["activity"].rubric != activity.rubric):
            raise InventoryRefused("The activity mapping or grading guide changed during grading.")
        if activity.id in protected_activity_ids(sess, course.id):
            raise InventoryRefused(IN_RECOVERY)


def drafter(modname):
    """The module that drafts this kind of activity's grades: quiz essays, forums, or homework."""
    return {"quiz": quiz_drafts, "forum": forum_drafts}.get(modname, assignment_drafts)


def _write(course, activity, identity, plans, step):
    if activity.moodle_modname == "quiz":
        return quiz_writer.save_marks(course, activity, identity, plans, on_step=step)
    if activity.moodle_modname == "forum":
        return forum_drafts.save_marks(course, activity, identity, plans, on_step=step)
    receipt = activity_submission_writer.write_submission_plans(
        course=course, activity=activity, identity=identity, expected_plans=plans, marks_only=True, on_step=step)
    verified = {row["moodle_user_id"] for row in receipt.get("results", ()) if row["outcome"] == "saved"}
    return {"saved": [plan for plan in plans if plan["moodle_user_id"] in verified],
            "uncertain": sum(row["outcome"] == "unknown" for row in receipt.get("results", ())),
            "commented": sum(bool(row.get("commented")) for row in receipt.get("results", ())),
            "reason": receipt.get("reason")}


def run(engine, job_id, professor, course, rows, results, identity, student, import_grades, *, draft_options=None,
        approved=None):
    """Draft, save and import. With `approved` (`{activity_id: {"plans", "unavailable"}}`), nothing is drafted: the
    marks the professor saw and confirmed are the ones saved, and each writer refuses work that changed since.

    The comments to the students go with the marks while the professor keeps them on in Settings, on a schedule too."""
    def step(message):
        jobs.update(job_id, step=message)

    with Session(engine) as sess:
        send, forum_private = comments.wanted(sess, professor.id), comments.private(sess, professor.id)

    targets = {}
    notes = defaultdict(list)
    imports = []
    status_targets = {}
    for row in rows:
        activity, action = row["activity"], row["action"]
        key = str(activity.id)
        try:
            _check_scope(engine, course, activity, action)
            if action == "check":
                imports.append(activity.id)
                continue
            draft = approved.get(activity.id, {"plans": [], "unavailable": [], "state": "unavailable"}) \
                if approved is not None else drafter(activity.moodle_modname).draft(
                    course, activity, identity, owner=professor.email, is_admin=professor.is_admin, student=student,
                    on_step=step, for_save=True, **comments.asked(send, activity.moodle_modname, forum_private),
                    **((draft_options or {}).get(activity.id, {})))
        except forum_drafts.GradedInMoodle as exc:
            # On its own schedule, a forum the professor grades in Moodle is read like any other mark given there,
            # and never stops the rest of the period.
            if draft_options is not None:
                imports.append(activity.id)
            else:
                results[key] = {"state": "unavailable", "reason": str(exc)}
            continue
        except InventoryRefused as exc:
            results[key] = {"state": "unavailable", "reason": str(exc)}
            continue
        except (BrowserError, RuntimeError):
            results[key] = {"state": "unavailable"}
            continue
        plans, unavailable = comments.settle(draft["plans"], send, forum_private), draft["unavailable"]
        if not plans:
            results[key] = {"state": "unavailable" if unavailable else draft.get("state", "no_pending"),
                            "unavailable": unavailable}
            if not unavailable and not student:
                imports.append(activity.id)
            continue
        try:
            _check_scope(engine, course, activity, action)
            with Session(engine) as sess:
                audit_log(sess, "moodle_auto_grade_started", actor=professor.email,
                          target=f"course:{course.id} activity:{activity.id}", env=course.moodle_env,
                          dry_run=False, detail={"job_id": job_id, "marks": len(plans)})
                sess.commit()
            jobs.update(job_id, result={"activities": {**results, key: {"state": "moodle_save_pending"}}})
            written = _write(course, activity, identity, plans, step)
        except InventoryRefused as exc:
            results[key] = {"state": "unavailable", "reason": str(exc), "unavailable": unavailable}
            continue
        except (BrowserError, RuntimeError):
            results[key] = {"state": "moodle_save_pending", "unavailable": unavailable}
            continue

        saved = written["saved"]
        planned_by_student = Counter(plan["matricula"] for plan in plans)
        saved_by_student = Counter(plan["matricula"] for plan in saved)
        blocked = {item.get("matricula") for item in unavailable}
        complete = {uid for uid, count in saved_by_student.items() if count == planned_by_student[uid] and uid not in blocked}
        if complete:
            imports.append(activity.id)
            targets[activity.id] = complete
        for plan in saved:
            note = (plan.get("instructor_note") or "").strip()
            if note and plan["matricula"] in complete:
                notes[activity.id, plan["matricula"]].append(note)
        results[key] = {"state": "moodle_saved" if saved else "moodle_save_pending" if written["uncertain"] else "unavailable",
                        "saved_marks": len(saved), "unsaved_marks": len(plans) - len(saved), "unavailable": unavailable,
                        "reason": written.get("reason")}
        meant = sum(bool(comments.of(plan)) for plan in saved)
        if meant:
            # Said, never a reason to hold the marks: a period goes on to the Gradebook and SEGA without its comments.
            results[key]["comments"] = {"sent": min(written.get("commented", 0), meant), "meant": meant}
        if saved and status.can_check(course, activity):
            status_targets[activity.id] = (activity, status.binding(course, activity))
        with Session(engine) as sess:
            audit_log(sess, "moodle_auto_grade_verified", actor=professor.email,
                      target=f"course:{course.id} activity:{activity.id}", env=course.moodle_env,
                      dry_run=False, detail={"job_id": job_id, "saved": len(saved), "uncertain": written["uncertain"],
                                             "comments": written.get("commented", 0),
                                             "public": any(plan.get("public") for plan in saved)})
            sess.commit()
        jobs.update(job_id, result={"activities": results})

    if imports:
        step("Importing official Moodle grades into Gradebook…")
        try:
            instructor_notes = {key: "AI grading: " + "\n".join(dict.fromkeys(values))[:1500] for key, values in notes.items()}
            captured = import_grades(imports, student_targets=targets, instructor_notes=instructor_notes)
        except (BrowserError, RuntimeError, ValueError):
            captured = {}
        for activity_id in imports:
            result = results[str(activity_id)]
            count = len(captured.get("captured_students", {}).get(activity_id, ()))
            if activity_id in targets:
                result["captured_grades"] = count
                if count == len(targets[activity_id]) and result["unsaved_marks"] == 0 and not result["unavailable"]:
                    result["state"] = "moodle_captured"
            elif result["state"] == "changed":
                result["state"] = "gradebook" if activity_id in captured.get("matched_activity_ids", ()) else "unavailable"
    if status_targets:
        try:
            checked = status.read(course, [item[0] for item in status_targets.values()], identity, on_step=step)
            status.save(engine, course, {key: item[1] for key, item in status_targets.items()}, checked)
        except (BrowserError, RuntimeError):
            pass
    return {"ok": True, "activities": results}
