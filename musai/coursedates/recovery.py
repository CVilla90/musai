"""Read and reopen only mapped first-partial activities using the existing date writer."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json

from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.coursebuild.publish import enter_course
from musai.coursedates.apply import _READ_FIELD_JS, _FORM_IDENTITY_JS, _as_datetime, apply_plan
from musai.coursedates.discover import read_course_structure
from musai.coursedates.plan import ActivityPlan, CoursePlan, FieldChange, PLANNED

# UACH campus wall clock, made explicit in persisted evidence. No workstation-time inference.
UACH_TIME = timezone(timedelta(hours=-6))


def same_controls(left: dict, right: dict) -> bool:
    """Moodle serializes an empty availability tree as either blank or {c: []}."""
    def normalized(controls):
        result = dict(controls)
        restrictions = json.loads(result.get("availabilityconditionsjson") or "{}")
        result["availabilityconditionsjson"] = restrictions if restrictions.get("c") else {}
        return result
    return normalized(left) == normalized(right)


def _iso(raw: dict | None) -> str | None:
    value = _as_datetime(raw)
    return value.replace(tzinfo=UACH_TIME).isoformat() if value else None


def inspect(course, activities: list[dict], *, identity=None, on_step=print) -> dict:
    """Fresh settings read. Quiz attempts/limits are retained; grades are never submitted."""
    ensure_subprocess_capable_loop()
    structure = read_course_structure(str(course.moodle_course_id), identity=identity)
    live = {str(a["cmid"]): {**a, "section": s["section"], "tab": s["name"]}
            for s in structure["sections"] for a in s["activities"]}
    # A native Exam 2 tab is the measured boundary; never use a suggested calendar.
    exams = [a for a in live.values() if a["modname"] == "quiz"
             and a["tab"].strip().casefold() in ("exam 2", "examen 2")]
    if len(exams) != 1:
        raise ValueError(f"Expected one quiz in Exam 2, found {len(exams)}; review course mapping.")
    targets = []
    for activity in activities:
        found = live.get(str(activity["moodle_cmid"]))
        if not found or found["modname"] != activity["moodle_modname"]:
            raise ValueError(f"Mapped activity {activity['id']} is absent or changed type.")
        if found["modname"] not in ("quiz", "assign"):
            raise ValueError(f"Recovery dates unsupported for {found['modname']}: {found['name']}")
        targets.append((activity, found))
    rows = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        try:
            page, host = enter_course(context, context.new_page(), str(course.moodle_course_id), identity=identity)

            def read_form(act):
                page.goto(f"https://{host}/course/modedit.php?update={act['cmid']}",
                          wait_until="domcontentloaded", timeout=60000)
                page.wait_for_selector("#id_submitbutton2", timeout=30000)
                ident = page.evaluate(_FORM_IDENTITY_JS)
                if str(ident["update"]) != str(act["cmid"]) or ident["modulename"] != act["modname"]:
                    raise ValueError("Wrong Moodle settings form.")
                fields = ("timeopen", "timeclose") if act["modname"] == "quiz" else (
                    "allowsubmissionsfromdate", "duedate", "cutoffdate", "gradingduedate")
                values = {f: page.evaluate(_READ_FIELD_JS, f) for f in fields}
                if any(v is None for v in values.values()):
                    raise ValueError(f"Unreadable date fields: {act['name']}")
                controls = page.evaluate("""() => Object.fromEntries(
                    ['attempts','grademethod','visible','availabilityconditionsjson'].map(n => {
                    const e = document.querySelector('[name="'+n+'"]');
                    return [n, e ? e.value : null]; }))""")
                return values, controls

            exam_values, _ = read_form(exams[0])
            closes = _iso(exam_values["timeclose"])
            if not closes:
                raise ValueError("Exam 2 has no readable enabled close date.")
            for activity, act in targets:
                values, controls = read_form(act)
                original = _iso(values["timeclose" if act["modname"] == "quiz" else "duedate"])
                if not original:
                    raise ValueError(f"Original deadline is unknown: {act['name']}")
                # Respect the assignment form's real minute options, as the shared writer does.
                close = datetime.fromisoformat(closes)
                field = "timeclose" if act["modname"] == "quiz" else "cutoffdate"
                minutes = values[field].get("opts", {}).get("minute", [])
                if minutes:
                    close = close.replace(minute=max(m for m in minutes if m <= close.minute))
                rows.append({"activity_id": activity["id"], "cmid": str(act["cmid"]),
                             "name": act["name"], "modname": act["modname"],
                             "section": act["section"], "tab": act["tab"],
                             "original_due": original, "recovery_close": close.isoformat(),
                             "values": values, "controls": controls})
                on_step(f"Read {len(rows)}/{len(targets)}: {act['name']} -> {close.isoformat()}")
        finally:
            context.close()
            browser.close()
    return {"read_at": datetime.now(timezone.utc).isoformat(), "timezone": "UTC-06:00",
            "moodle_course_id": str(course.moodle_course_id), "exam2_cmid": str(exams[0]["cmid"]),
            "closes_at": closes, "activities": rows}


def plan(inspection: dict) -> CoursePlan:
    result = CoursePlan(idc=inspection["moodle_course_id"])
    seen = set()
    for row in inspection["activities"]:
        if row["cmid"] in seen:
            raise ValueError("Duplicate recovery target.")
        seen.add(row["cmid"])
        due, close = map(datetime.fromisoformat, (row["original_due"], row["recovery_close"]))
        if close <= due:
            raise ValueError("Recovery close must follow original deadline.")
        mod = row["modname"]
        if mod not in ("assign", "quiz"):
            raise ValueError("Unsupported recovery activity.")
        controls = row.get("controls", {})
        if controls.get("visible") != "1":
            raise ValueError(f"Activity is not visible to students: {row['name']}")
        restrictions = json.loads(controls.get("availabilityconditionsjson") or "{}")
        if restrictions.get("c"):
            raise ValueError(f"Availability restrictions need review: {row['name']}")
        field = "cutoffdate" if mod == "assign" else "timeclose"
        # Date controls consume campus wall-clock values, not UTC.
        result.activities.append(ActivityPlan(
            cmid=row["cmid"], modname=mod, name=row["name"], section=row["section"],
            tab_label=row["tab"], status=PLANNED,
            changes=[FieldChange(field, True, close.replace(tzinfo=None))]))
    if not result.activities:
        raise ValueError("Empty recovery plan.")
    return result


def open_window(inspection: dict, *, dry_run=True, identity=None, on_step=None) -> dict:
    return apply_plan(idc=inspection["moodle_course_id"], plan=plan(inspection),
                      dry_run=dry_run, identity=identity, verify=True, on_step=on_step)
