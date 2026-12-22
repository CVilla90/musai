"""A course MUS+AI doesn't know yet, met in the chat: read it, then say where its activities count.

"Cambia el cierre de la Tarea 1" on a new course used to be answered with a question about periods,
because MUS+AI had no list of its activities and no period for any of them, and said neither. Now
the turn reads the course first (the Activities page's own read: Moodle is only looked at), and when
the change needs to know where activities count, it offers the Activities page's suggestions as the
mapping card. Approve saves them in MUS+AI only, and the chat goes on with what was asked.
"""

from __future__ import annotations

import re
import time

from musai.db import engine

#: A course is read tab by tab, usually in under a minute.
WAIT_S = 240
#: Names listed per period on the card; the review page has them all.
LISTED = 12

STILL_READING = "MUS+AI is still reading your course from Moodle. Ask again in a minute."

EMPTY = ("I read your course in Moodle. It has no activities that can count toward the grade yet (assignments, quizzes, "
         "graded forums, workshops or lessons). Ask me to create one.")

#: Sentences built here, for the i18n audit (`musai/i18n/audit.py`).
WORDS = (
    STILL_READING,
    "I read your course in Moodle: {count} activities that can count toward the grade.",
    "I read your course in Moodle: 1 activity that can count toward the grade.",
    EMPTY,
    "Before changing dates, MUS+AI needs to know where each activity counts.",
    "**This is what the course's tabs suggest.** Nothing is saved yet.",
    "- **{period}**: {names}", "- **Does not count**: {names}", "{names} and {count} more",
    "I couldn't tell where these count: {names}. Tell me, for example: “{name} counts in {period}”.",
    "Approve to save it in MUS+AI and go on with your request. Moodle and SEGA stay as they are.",
    "“{name}” is set as not counting toward the grade, and MUS+AI only changes the dates of activities that count in a "
    "period. If it should count, tell me where: “{name} counts in {period}”.",
    "Assign them on the Activities page",
)


def ensure_read(professor, course, on_step, *, structure: bool = False) -> tuple[bool, str]:
    """`(read now, error)`. Reads the course when MUS+AI has no activities for it, or no tabs (`structure`)."""
    from sqlmodel import Session, select

    from musai import activitysync, jobs
    from musai.coursedates import store
    from musai.models import Activity
    from musai.web import routes_course

    with Session(engine, expire_on_commit=False) as sess:
        known = sess.exec(select(Activity.id).where(Activity.course_id == course.id)).first() is not None
        if (known and not structure) or store.snapshot(sess, course.id) or not course.moodle_course_id:
            return False, ""
    # A read the Activities page started is joined, never doubled.
    running = jobs.running_for(professor.email, routes_course.ACTIVITY_IMPORT, target=course.id)
    sync = activitysync.receipt(course, None)
    job_id = running["id"] if running else jobs.start(
        routes_course.ACTIVITY_IMPORT, owner=professor.email, params={"target": course.id, "group": course.group_code},
        work=lambda jid: routes_course._import_work(jid, professor.id, sync))
    deadline, seen = time.monotonic() + WAIT_S, 0
    while True:
        job = jobs.get(job_id, owner=professor.email) or {}
        steps = (job.get("result") or {}).get("steps") or []
        for step in steps[seen:]:
            if on_step:
                on_step(step.get("msg") or "")
        seen = len(steps)
        if not job.get("running"):
            break
        if time.monotonic() > deadline:
            return False, STILL_READING
        time.sleep(0.5)
    result = job.get("result") or {}
    return (True, "") if result.get("ok") else (False, result.get("error") or "Moodle could not be read. Try again in a moment.")


def named(prompt: str, name: str) -> bool:
    """Whether a request names this activity: "Tarea 1: My routine" is called "Tarea 1"."""
    from musai.activitymap import _norm, short_name

    whole, short = _norm(name), _norm(short_name(name))
    keys = {whole} | ({short} if re.search(r"\d| ", short) else set())
    asked = _norm(prompt)
    return any(len(key) > 3 and re.search(rf"(?<!\w){re.escape(key)}(?!\w)", asked) for key in keys)


def suggestions(sess, course, lang: str) -> tuple[list[dict], list[str], dict]:
    """`(changes, names nobody can place, mapping state)`, exactly as the Activities page pre-fills them."""
    from sqlmodel import select

    from musai import activitymap
    from musai.coursedates import store
    from musai.grading import mapping_prompt, queue
    from musai.models import Partial
    from musai.sega_periods import evaluation_label

    state = mapping_prompt.course_state(sess, course.id)
    records = queue.rows(sess, course.id)
    ids = {evaluation_label(partial.sega_evaluacion): str(partial.id)
           for partial in sess.exec(select(Partial).where(Partial.course_id == course.id))}
    # A make-up exam's tab names its period, which may not have a row yet.
    exam_tab = {row["activity"].id: ids.get(row["settings"]["period"], row["settings"]["period"])
                for row in records if row["settings"]["period"]}
    keep = activitymap.legacy_periods(sess, course.id)
    changes, unknown = [], []
    for item in activitymap.propose(sess, course, store.snapshot(sess, course.id), language=lang):
        before = state["activities"][item.activity_id]
        period = exam_tab.get(item.activity_id) or (str(item.partial_id) if item.partial_id else "")
        if period not in state["periods"]:
            unknown.append(item.name)
            continue
        changes.append({"activity": item.activity_id, "name": item.name,
                        "from": {"period": before["period"], "category": before["category"]},
                        "to": {"period": period, "category": activitymap.suggested_category(item, keep)}})
    return changes, unknown, state


def _names(names: list[str], t) -> str:
    shown = "; ".join(names[:LISTED])
    return t("{names} and {count} more", names=shown, count=len(names) - LISTED) if len(names) > LISTED else shown


def assign_first(*, professor, course, prompt: str, lang: str, chat_job: int | None, read_now: bool,
                 only_if_none: bool = False) -> dict | None:
    """The turn that asks where activities count, or None when this request can go on without it.

    It is asked when no activity of the course has a period yet, or when the request names one
    that has none. `only_if_none` leaves a named activity to the mapping turn itself.
    """
    from secrets import token_hex

    from sqlmodel import Session, select

    from musai import activitymap, i18n
    from musai.assistant import course_mapping
    from musai.grading import weights
    from musai.models import Activity, GradebookProposal

    def t(text, **values):
        return i18n.translate(text, lang, **values)

    def turn(lines, memo, **extra) -> dict:
        text = "\n".join(lines)
        answer = {"text": text, "sources": [], "tools": [], **extra.pop("answer", {})}
        return {"ok": True, "route": "mapping", "answer": answer, **extra,
                "proposal": {"message": course_mapping._clip(text, 500), "actions": [], "notes": [],
                             "memo": course_mapping._clip(memo, 300)}}

    with Session(engine, expire_on_commit=False) as sess:
        rows = [act for act in sess.exec(select(Activity).where(Activity.course_id == course.id))
                if act.moodle_modname != weights.LOCAL]
        if not rows:
            return turn([t(EMPTY)], "Read the course: it has nothing to grade or date yet.") if read_now else None
        asked = [act for act in rows if named(prompt, act.name)]
        placed = [act for act in rows if act.partial_id]
        waiting = [act for act in asked if not act.partial_id]
        if only_if_none and (asked or placed) or not only_if_none and placed and not waiting:
            return None
        changes, unknown, state = suggestions(sess, course, lang)
        off = activitymap.unassigned_ids(sess, course.id)
    ordinary = [name for key, name in state["periods"].items() if key.isdigit()] or ["Parcial 1"]

    def example(name):
        """A sentence to copy: the first period, or the last one for a final exam."""
        return {"name": activitymap.short_name(name)[:60], "period": t(ordinary[-1 if "final" in name.casefold() else 0])}

    if waiting and all(act.id in off for act in waiting):
        return turn([t("“{name}” is set as not counting toward the grade, and MUS+AI only changes the dates of activities that "
                       "count in a period. If it should count, tell me where: “{name} counts in {period}”.",
                       **example(waiting[0].name))],
                    f"Said {waiting[0].name} does not count, so its dates can't be changed: " + prompt)
    if not changes and not unknown:
        return None
    lines = []
    if read_now:
        lines += [t("I read your course in Moodle: 1 activity that can count toward the grade.") if len(rows) == 1 else
                  t("I read your course in Moodle: {count} activities that can count toward the grade.", count=len(rows)), ""]
    if not only_if_none:
        lines += [t("Before changing dates, MUS+AI needs to know where each activity counts."), ""]
    if changes:
        lines += [t("**This is what the course's tabs suggest.** Nothing is saved yet."), ""]
        for key, name in state["periods"].items():
            here = [change["name"] for change in changes
                    if change["to"]["period"] == key and change["to"]["category"] != weights.UNASSIGNED]
            if here:
                lines.append(t("- **{period}**: {names}", period=t(name), names=_names(here, t)))
        idle = [change["name"] for change in changes if change["to"]["category"] == weights.UNASSIGNED]
        if idle:
            lines.append(t("- **Does not count**: {names}", names=_names(idle, t)))
        lines.append("")
    if unknown:
        lines += [t("I couldn't tell where these count: {names}. Tell me, for example: “{name} counts in {period}”.",
                    names=_names(unknown, t), **example(unknown[0])), ""]
    if not changes:
        return turn(lines, "Asked where the course's activities count: " + prompt,
                    answer={"review_url": f"/courses/{course.id}/activities",
                            "review_label": t("Assign them on the Activities page")})
    lines.append(t("Approve to save it in MUS+AI and go on with your request. Moodle and SEGA stay as they are."))
    token = token_hex(16)
    with Session(engine) as sess:
        sess.add(GradebookProposal(token=token, course_id=course.id,
                                   payload={"kind": "mapping", "prompt": prompt, "chat_job": chat_job, "message": "",
                                            "changes": changes}))
        sess.commit()
    card = {"token": token, "count": len(changes), "saved": False, "then": prompt}
    summary = "; ".join(f"{change['name']} → {course_mapping.place(change['to'], state['periods'], state['categories'], 'en')}"
                        for change in changes)
    return turn(lines, f"{course_mapping._PENDING_MEMO} {summary}", mapping=card,
                answer={"review_url": f"/courses/{course.id}/activities/proposal/{token}", "applicable": True,
                        "review_label": t("Review on the Activities page")})
