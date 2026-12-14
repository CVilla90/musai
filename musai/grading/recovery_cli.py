"""Local recovery runner. Opening dates never triggers grading or SEGA uploads.

python -m musai.grading.recovery_cli --group GROUP --inspect
python -m musai.grading.recovery_cli --group GROUP --open [--apply]
python -m musai.grading.recovery_cli --group GROUP --preview evidence.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sqlmodel import Session, select

from musai.audit import log
from musai.automation.credentials import resolve
from musai.coursedates import recovery as dates
from musai.db import engine
from musai.grading.recovery import prepare, preview
from musai.models import Activity, Course, Partial, Professor, RecoveryWindow
from musai.semesters import active_semester


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--inspect", action="store_true")
    action.add_argument("--open", action="store_true")
    action.add_argument("--preview", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and not args.open:
        parser.error("--apply only opens dates; grading and uploads are separate manual actions.")
    identity = resolve()
    # Create only the additive table; never run schema repair against the working gradebook.
    RecoveryWindow.__table__.create(engine, checkfirst=True)
    with Session(engine, expire_on_commit=False) as sess:
        semester = active_semester(sess)
        course = sess.exec(select(Course).where(
            Course.group_code == args.group, Course.semester_id == semester.id)).one()
        professor = sess.get(Professor, course.professor_id)
        if not professor or professor.email.split("@")[0].casefold() != identity.username.casefold():
            raise ValueError("This course does not belong to the local Moodle identity.")
        partial = sess.exec(select(Partial).where(
            Partial.course_id == course.id, Partial.name == "Parcial 1")).one()
        window = prepare(sess, course, partial, actor=professor.email)
        baseline = json.loads(window.baseline_json)
        backup = Path(__file__).resolve().parents[2] / "backups" / f"recovery_baseline_{course.id}_{partial.id}.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        if backup.exists():
            if json.loads(backup.read_text(encoding="utf-8")) != baseline:
                raise ValueError("Original baseline backup differs; review before continuing.")
        else:
            from musai.grading.workbook_workflow import _atomic_json
            _atomic_json(backup, baseline)
        if args.inspect:
            if json.loads(window.inspection_json):
                raise ValueError("Original deadlines are already preserved. Use --open to verify/reuse them.")
            inspection = dates.inspect(course, baseline["activities"], identity=identity)
            dates.plan(inspection)
            window.inspection_json = json.dumps(inspection, ensure_ascii=False)
            window.status = "ready"
            log(sess, "recovery.inspect", actor=professor.email, target=str(course.id),
                detail={"activities": len(inspection["activities"]), "closes_at": inspection["closes_at"]})
        elif args.open:
            original = json.loads(window.inspection_json)
            if not original:
                raise ValueError("Inspect and preserve original deadlines first.")
            if args.apply:
                previous = json.loads(window.result_json)
                if not previous.get("ok") or not previous.get("dry_run"):
                    raise ValueError("A successful opening dry run is required before applying.")
            fresh = dates.inspect(course, baseline["activities"], identity=identity)
            if fresh["closes_at"] != original["closes_at"]:
                raise ValueError("Partial 2 close changed; review the recovery plan.")
            by_id = {a["activity_id"]: a for a in fresh["activities"]}
            for old in original["activities"]:
                current = by_id[old["activity_id"]]
                permitted = {old["original_due"]}
                if old["modname"] == "quiz":
                    permitted.add(old["recovery_close"])
                if current["original_due"] not in permitted or not dates.same_controls(current["controls"], old["controls"]):
                    raise ValueError(f"Activity settings changed since inspection: {old['name']}; "
                                     f"deadline={current['original_due']}; "
                                     f"before={old['controls']}; now={current['controls']}")
            if "assignment_inventory" not in original:
                from musai.grading.activity_grader import read_assignment
                original["assignment_inventory"] = {}
                for a in baseline["activities"]:
                    if a["moodle_modname"] == "assign":
                        original["assignment_inventory"][str(a["id"])] = read_assignment(
                            course=course, activity=sess.get(Activity, a["id"]), identity=identity)
                window.inspection_json = json.dumps(original, ensure_ascii=False, default=str)
                sess.add(window)
                sess.commit()
            # Mark unknown BEFORE a potentially mutating operation; a killed runner cannot say ready.
            if args.apply:
                window.status = "unknown"
                sess.add(window)
                log(sess, "recovery.open.started", actor=professor.email, target=str(course.id), dry_run=False)
                sess.commit()
            result = dates.open_window(original, dry_run=not args.apply, identity=identity)
            window.result_json = json.dumps(result, ensure_ascii=False, default=str)
            if args.apply:
                window.status = "open" if result.get("ok") else "unknown"
            log(sess, "recovery.open", actor=professor.email, target=str(course.id),
                dry_run=not args.apply, detail=result)
        else:
            evidence = json.loads(args.preview.read_text(encoding="utf-8"))
            proposal = preview(window, evidence)
            window.proposal_json = json.dumps(proposal, ensure_ascii=False)
            log(sess, "recovery.preview", actor=professor.email, target=str(course.id),
                detail={"evidence_rows": len(evidence), "official_grades_changed": False})
        sess.add(window)
        sess.commit()
        print(json.dumps({"group": course.group_code, "window_id": window.id,
                          "status": window.status, "students": len(baseline["students"]),
                          "activities": len(baseline["activities"]),
                          "closes_at": json.loads(window.inspection_json).get("closes_at"),
                          "grade_upload": "manual, deferred until after Partial 2"}, indent=2))
        if args.open and not result.get("ok"):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
