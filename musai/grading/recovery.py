"""Recovery policy and immutable baselines. No browser, AI, scheduler or grade writes."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from decimal import Decimal

from sqlmodel import Session, select

from musai.audit import log
from musai.grading import weights
from musai.grading.engine import ActivityResult, pct_to_10
from musai.models import Activity, Enrollment, Grade, PartialGrade, RecoveryWindow, Student

MULTIPLIER = Decimal("0.80")


def timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Submission evidence must include its UTC offset.")
    return result


def score(*, raw_pct: float, submitted_at: str, original_due: str,
          closes_at: str, baseline_pct: float | None, on_time_protected: bool = False,
          multiplier=MULTIPLIER, opens_at: str | None = None) -> dict:
    """Scale the RAW rubric result once, preserve earned credit, never infer submission time."""
    if not math.isfinite(raw_pct) or not 0 <= raw_pct <= 100:
        raise ValueError("Raw score must be finite and between 0 and 100.")
    if baseline_pct is not None and (not math.isfinite(baseline_pct) or not 0 <= baseline_pct <= 100):
        raise ValueError("Invalid baseline score.")
    due, close, submitted = map(timestamp, (original_due, closes_at, submitted_at))
    if close <= due:
        raise ValueError("Recovery must close after the original deadline.")
    rate = Decimal(str(multiplier))
    if not rate.is_finite() or not 0 <= rate <= 1:
        raise ValueError("Recovery multiplier must be between 0 and 1.")
    opened = timestamp(opens_at) if opens_at is not None else None
    if opened is not None and not due <= opened < close:
        raise ValueError("Recovery must open between the original deadline and course end.")
    base = baseline_pct or 0.0
    if on_time_protected and baseline_pct is not None:
        return {"status": "protected", "effective_pct": base, "raw_pct": raw_pct}
    late = submitted > due
    if submitted > close or (late and opened is not None and submitted < opened):
        return {"status": "outside_window", "effective_pct": base, "raw_pct": raw_pct}
    adjusted = float(Decimal(str(raw_pct)) * (rate if late else Decimal(1)))
    return {"status": "recovery" if late else "on_time", "raw_pct": raw_pct,
            "adjusted_pct": adjusted, "effective_pct": max(base, adjusted),
            "multiplier": float(rate) if late else 1.0}


def prepare(sess: Session, course, partial, *, actor: str) -> RecoveryWindow:
    if partial.course_id != course.id:
        raise ValueError("Partial does not belong to course.")
    previous = sess.exec(select(RecoveryWindow).where(RecoveryWindow.partial_id == partial.id)).first()
    if previous:
        return previous
    activities = sess.exec(select(Activity).where(
        Activity.course_id == course.id, Activity.partial_id == partial.id)).all()
    if not activities or any(not a.moodle_cmid for a in activities):
        raise ValueError("Map every partial activity to Moodle before preparing recovery.")
    if len({a.moodle_cmid for a in activities}) != len(activities):
        raise ValueError("Duplicate Moodle activity identity.")
    enrollments = sess.exec(select(Enrollment).where(Enrollment.course_id == course.id)).all()
    originals = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == partial.id)).all()
    if not enrollments or {e.student_id for e in enrollments} != {g.student_id for g in originals}:
        raise ValueError("A complete original partial grade is required for the current roster.")
    plan = weights.for_period(weights.settings_for(sess, course.id), partial, activities, sess)
    binding = plan.binding(activities)
    if any(not weights.matches_computation(grade, binding) for grade in originals):
        raise ValueError("Recompute grades using the current weights and mappings before preparing recovery.")
    grades = sess.exec(select(Grade).where(Grade.activity_id.in_([a.id for a in activities]))).all()
    if len({(g.student_id, g.activity_id) for g in grades}) != len(grades):
        raise ValueError("Duplicate activity grades must be resolved first.")
    baseline = {
        "version": 1, "multiplier": float(MULTIPLIER), "manual_grading": True,
        "course_id": course.id, "moodle_course_id": course.moodle_course_id,
        "partial": partial.model_dump(mode="json"),
        "weight_plan": {"shares": plan.shares, "legacy": plan.legacy},
        "activities": [a.model_dump(mode="json") for a in activities],
        "students": [sess.get(Student, e.student_id).model_dump(mode="json") for e in enrollments],
        "grades": [g.model_dump(mode="json") for g in grades],
        "partial_grades": [g.model_dump(mode="json") | {"recorded_value": g.sega_value} for g in originals],
        "gradebook_ingested_at": str(course.gradebook_ingested_at),
    }
    window = RecoveryWindow(course_id=course.id, partial_id=partial.id,
                            baseline_json=json.dumps(baseline, ensure_ascii=False))
    sess.add(window)
    log(sess, "recovery.prepare", actor=actor, target=str(course.id), dry_run=False,
        detail={"partial_id": partial.id, "students": len(enrollments), "activities": len(activities)})
    sess.commit()
    sess.refresh(window)
    return window


def windows(sess: Session, course_id: int) -> list[dict]:
    """Each prepared window's status for the assistants. "closed" once its close passed; read-only."""
    told = []
    for row in sess.exec(select(RecoveryWindow).where(RecoveryWindow.course_id == course_id)).all():
        baseline, inspection = json.loads(row.baseline_json), json.loads(row.inspection_json)
        closes, status = inspection.get("closes_at"), row.status
        if status == "open" and closes and datetime.fromisoformat(closes) < datetime.now(timezone.utc):
            status = "awaiting_manual_grading"
        told.append({"partial": baseline["partial"]["name"], "status": status, "closes_at": closes,
                     "late_multiplier": baseline["multiplier"], "preserved_students": len(baseline["students"]),
                     "activities": len(baseline["activities"]),
                     "has_manual_proposal": bool(json.loads(row.proposal_json))})
    return told


def preview(window: RecoveryWindow, evidence: list[dict]) -> dict:
    """Explicit manual preview from identified, timestamped raw evidence. No official writes.

    Evidence binds student/activity, original submission protection and raw (never penalized)
    score. Ambiguous attempts or replacement files must be reviewed before reaching here.
    """
    baseline = json.loads(window.baseline_json)
    inspection = json.loads(window.inspection_json)
    activities = {a["id"]: a for a in baseline["activities"]}
    students = {s["id"] for s in baseline["students"]}
    originals = {(g["student_id"], g["activity_id"]): g["value"] for g in baseline["grades"]}
    dates = {int(a["activity_id"]): a for a in inspection.get("activities", [])}
    effective = dict(originals)
    decisions, seen = [], set()
    for item in evidence:
        key = (item["student_id"], item["activity_id"])
        if key in seen or key[0] not in students or key[1] not in activities:
            raise ValueError("Duplicate or out-of-scope recovery evidence.")
        seen.add(key)
        if item.get("score_basis") != "raw_rubric" or not item.get("evidence_ref"):
            raise ValueError("Raw rubric score and evidence reference required.")
        if item.get("original_submission") not in ("on_time", "missing", "late"):
            raise ValueError("Original submission status needs review; a zero is not proof of missing work.")
        if key[1] not in dates:
            raise ValueError("No preserved original deadline for this activity.")
        decision = score(raw_pct=item["raw_pct"], submitted_at=item["submitted_at"],
                         original_due=dates[key[1]]["original_due"],
                         closes_at=dates[key[1]]["recovery_close"],
                         baseline_pct=originals.get(key),
                         multiplier=baseline.get("multiplier", MULTIPLIER),
                         on_time_protected=item["original_submission"] == "on_time")
        effective[key] = decision["effective_pct"]
        decisions.append({**item, **decision})
    partial = baseline["partial"]
    saved_plan = baseline.get("weight_plan")
    plan = weights.PeriodWeights(**saved_plan) if saved_plan else weights.PeriodWeights(
        {key: partial[f"weight_{key}"] for key in ("general", "special", "exam")}, legacy=True)
    totals = []
    for old in baseline["partial_grades"]:
        student = old["student_id"]
        value, _, _ = plan.breakdown([
            ActivityResult(a["id"], a["category"], a["name"], effective.get((student, a["id"])))
            for a in activities.values()])
        totals.append({"student_id": student, "recorded": old["recorded_value"],
                       "proposed_exact": pct_to_10(value),
                       "adjustment_review": old["curve_mode"] != "none" or bool(old["extra_points"])})
    return {"status": "draft", "decisions": decisions, "totals": totals,
            "created_at": datetime.utcnow().isoformat() + "Z", "official_grades_changed": False}


def draft_workbook(*, window: RecoveryWindow, batch: dict, course, partial, activity,
                   profile, output, submission_evidence: dict, on_step=None) -> dict:
    """Manual recovery entry point reusing cached Gemini transcription and deterministic rubric.

    submission_evidence maps Moodle user ids to reviewed student_id, submitted_at (ISO offset),
    original_submission and evidence_ref. Timestamp parsing never goes to Gemini. Output is
    a separate recovery proposal, never an automatically approved Moodle write plan.
    """
    from musai.grading.workbook_workflow import draft_batch, _atomic_json
    if window.course_id != course.id or window.partial_id != partial.id:
        raise ValueError("Recovery window does not belong to this course/partial.")
    original = json.loads(window.baseline_json)
    if activity.id not in {a["id"] for a in original["activities"]}:
        raise ValueError("Workbook is outside the recovery partial.")
    due = next(a for a in json.loads(window.inspection_json)["activities"]
               if a["activity_id"] == activity.id)
    selected, evidence_by_user = [], {}
    for download in batch["downloads"]:
        uid = str(download["moodle_user_id"])
        evidence = submission_evidence.get(uid)
        if not evidence or evidence.get("original_submission") not in ("missing", "late", "on_time"):
            raise ValueError("Review original submission status before calling workbook AI.")
        if evidence["original_submission"] == "on_time":
            continue
        submitted = timestamp(evidence["submitted_at"])
        if submitted > timestamp(due["recovery_close"]):
            continue
        selected.append(download)
        evidence_by_user[uid] = evidence
    if not selected:
        result = {"mode": "recovery_proposal", "status": "no_eligible_submissions",
                  "ai_calls": 0, "evidence": []}
        _atomic_json(output, result)
        return result
    # A dedicated raw draft file keeps recovery arithmetic out of the vision cache/resume key.
    drafts = draft_batch(batch={**batch, "downloads": selected}, course=course, partial=partial,
                         activity=activity, profile=profile, output=output, on_step=on_step,
                         allow_existing=True)
    evidence_rows, needs_review = [], []
    for row in drafts["rows"]:
        if row["decision"] != "approved":
            needs_review.append(row)
            continue
        uid = str(row["plan"]["moodle_user_id"])
        evidence_rows.append({**evidence_by_user[uid], "activity_id": activity.id,
                              "raw_pct": row["vision"]["proposed_grade"], "score_basis": "raw_rubric"})
    result = {"mode": "recovery_proposal", "status": "needs_review" if needs_review else "draft",
            "usage": drafts["usage"], "needs_review": needs_review,
            "evidence": evidence_rows, "proposal": preview(window, evidence_rows)}
    # Do not leave raw 100-point plans looking like approved recovery grades on disk.
    # Cached visual evidence remains reusable even though the final file is a proposal.
    _atomic_json(output, result)
    return result
